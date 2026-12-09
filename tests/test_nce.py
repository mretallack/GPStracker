"""Tests for the 1NCE SIM client and the tracker's SIM publishing.

Every payload here is a REAL response captured from api.1nce.com on
2026-12-09, not one copied from documentation. The two shapes that broke the
old Home Assistant rest sensors are pinned deliberately:

  * status is an object, ``{"description": "ONLINE"}``, not a plain string
  * the packet contexts are ``pdp_contexts``, an array
"""

import json
import urllib.error

import pytest

import nce
from nce import NCEClient, NCEAuthError
from tracker import (
    belle_device_id,
    build_nce_discovery_configs,
    publish_sim_details,
    publish_sim_quota,
    publish_sim_status,
    _device_block,
)


# --- real captured payloads ------------------------------------------------

STATUS = {
    "status": {"description": "ONLINE"},
    "services": ["GPRS"],
    "data_traffic_limit_state": {"description": "NOT_REACHED"},
    "location": {
        "iccid": "8988228066602550160",
        "imsi": "901405102550160",
        "last_updated": "2026-12-09T08:29:25.000Z",
        "operator": {"id": 0, "name": "Vodafone"},
        "country": {"name": "United Kingdom", "iso_code": "gb", "mcc": "234"},
    },
    "pdp_contexts": [
        {
            "created": "2026-12-09T08:29:48.000Z",
            "mcc": "234",
            "mnc": "15",
            "lac": "263",
            "ci": "19385",
            "sac": "0",
            "rac": "0",
            "ue_ip_address": "10.173.191.1",
            "imeisv": "8622550619864431",
            "rat_type": {"rat_type_id": "2", "description": "2G"},
            "region": "eu-central-1",
            "apn": "",
        }
    ],
}

QUOTA = {
    "accumulated_total_volume": 500,
    "created_at": "2022-08-12T11:05:46Z",
    "expiry_date": "2032-11-12T00:00:00Z",
    "last_volume_added": 500,
    "service": "data",
    "status": {"description": "ACTIVE", "id": 1},
    "threshold_percentage": 20,
    "threshold_volume": 100,
    "total_volume": 500,
    "volume": 450.101265,
}

SIM = {
    "activation_date": "2026-11-18T06:10:29.464Z",
    "iccid": "8988228066602550160",
    "imei": "8622550619864431",
    "imsi": "901405102550160",
    "ip_address": "10.173.191.1",
    "msisdn": "882285102550160",
    "quota_status": {"id": 0, "description": "Quota is at or above threshold percentage"},
    "status": "Enabled",
}


class RecordingClient:
    """Stands in for a paho client, recording what would be published."""

    def __init__(self):
        self.calls = []

    def publish(self, topic, payload, retain=False):
        self.calls.append({"topic": topic, "payload": payload, "retain": retain})

    def value(self, topic):
        for call in self.calls:
            if call["topic"] == topic:
                return call["payload"]
        raise AssertionError(f"nothing published to {topic}")


# --- payload helpers -------------------------------------------------------

def test_status_description_reads_the_object_form():
    """The API wraps the state in an object; the old HA template did not know."""
    assert nce.status_description(STATUS) == "ONLINE"


def test_status_description_still_reads_a_plain_string():
    """Defensive: older builds returned a bare string."""
    assert nce.status_description({"status": "ATTACHED"}) == "ATTACHED"


def test_status_description_tolerates_a_missing_field():
    assert nce.status_description({}) == ""


def test_operator_and_country():
    assert nce.operator_name(STATUS) == "Vodafone"
    assert nce.country_name(STATUS) == "United Kingdom"


def test_traffic_limit_state():
    assert nce.traffic_limit_state(STATUS) == "NOT_REACHED"


def test_last_seen_is_the_iso_timestamp():
    assert nce.last_seen(STATUS) == "2026-12-09T08:29:25.000Z"


def test_network_type_comes_from_the_context_array():
    assert nce.network_type(STATUS) == "2G"


def test_first_context_falls_back_to_the_old_singular_object():
    legacy = {"pdp_context": {"mcc": "234", "rat_type": {"description": "4G"}}}
    assert nce.first_context(legacy)["mcc"] == "234"
    assert nce.network_type(legacy) == "4G"


def test_first_context_is_empty_when_there_is_no_context():
    assert nce.first_context({}) == {}
    assert nce.network_type({}) == ""


def test_cell_id_joins_lac_and_cell():
    assert nce.cell_id(STATUS) == "263-19385"


def test_cell_attributes_carry_the_cell_detail():
    attrs = nce.cell_attributes(STATUS)
    assert attrs["mcc"] == "234"
    assert attrs["mnc"] == "15"
    assert attrs["lac"] == "263"
    assert attrs["ci"] == "19385"
    assert attrs["rat_type"] == "2G"
    assert attrs["operator"] == "Vodafone"
    assert attrs["iccid"] == "8988228066602550160"


def test_data_allowance_numbers():
    assert nce.data_left_mb(QUOTA) == 450.101
    assert nce.data_total_mb(QUOTA) == 500.0
    assert nce.data_used_mb(QUOTA) == 49.899


def test_data_helpers_survive_missing_and_blank_fields():
    assert nce.data_left_mb({}) == 0.0
    assert nce.data_left_mb({"volume": ""}) == 0.0
    assert nce.data_left_mb({"volume": "not a number"}) == 0.0
    assert nce.data_used_mb({}) == 0.0


def test_data_used_never_goes_negative():
    """A quota top-up can leave more reported left than total."""
    assert nce.data_used_mb({"total_volume": 100, "volume": 120}) == 0.0


def test_quota_status_from_the_sim_record():
    assert nce.quota_status(SIM) == "Quota is at or above threshold percentage"


def test_quota_attributes():
    attrs = nce.quota_attributes(QUOTA)
    assert attrs["expiry_date"] == "2032-11-12T00:00:00Z"
    assert attrs["threshold_percentage"] == 20


# --- the HTTP client -------------------------------------------------------

class FakeResponse:
    def __init__(self, body, status=200):
        self._body = body.encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeTransport:
    """Answers the four 1NCE endpoints without touching the network."""

    def __init__(self, fail_first_authed=False):
        self.urls = []
        self.token_requests = 0
        self.fail_first_authed = fail_first_authed
        self._authed_calls = 0

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)

        if url.endswith("/oauth/token"):
            self.token_requests += 1
            return FakeResponse(json.dumps(
                {"status_code": 200, "access_token": "tok-1", "expires_in": 3600}
            ))

        self._authed_calls += 1
        if self.fail_first_authed and self._authed_calls == 1:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

        if url.endswith("/status"):
            return FakeResponse(json.dumps(STATUS))
        if url.endswith("/quota/data"):
            return FakeResponse(json.dumps(QUOTA))
        return FakeResponse(json.dumps(SIM))


def make_client(transport):
    return NCEClient(
        base_url="https://api.1nce.com/management-api",
        client_id="81023082_mainapi",
        client_secret="secret",
        iccid="8988228066602550160",
        opener=transport,
    )


def test_client_reads_each_endpoint():
    transport = FakeTransport()
    client = make_client(transport)

    assert nce.status_description(client.status()) == "ONLINE"
    assert nce.data_left_mb(client.quota()) == 450.101
    assert client.sim()["imei"] == "8622550619864431"


def test_token_is_fetched_once_and_reused():
    """The token lasts about an hour; polling must not re-auth every call."""
    transport = FakeTransport()
    client = make_client(transport)

    client.status()
    client.status()
    client.quota()

    assert transport.token_requests == 1


def test_a_401_refreshes_the_token_once_then_retries():
    transport = FakeTransport(fail_first_authed=True)
    client = make_client(transport)

    assert nce.status_description(client.status()) == "ONLINE"
    assert transport.token_requests == 2


def test_bad_credentials_raise_auth_error():
    def reject(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)

    client = NCEClient("https://api.1nce.com/management-api", "id", "bad", "1",
                       opener=reject)
    with pytest.raises(NCEAuthError):
        client.token()


def test_token_uses_basic_auth_of_the_client_credentials():
    seen = {}

    def capture(request, timeout=None):
        seen["auth"] = request.headers.get("Authorization")
        return FakeResponse(json.dumps({"access_token": "t", "expires_in": 3600}))

    client = NCEClient("https://api.1nce.com/management-api", "user", "pass", "1",
                       opener=capture)
    client.token()

    # base64("user:pass")
    assert seen["auth"] == "Basic dXNlcjpwYXNz"


# --- discovery -------------------------------------------------------------

def test_nce_discovery_names_keep_the_existing_entity_ids():
    """The old YAML sensors were sensor.belle_tracker_data_left and _sim_status.

    HA builds the entity id from the device name plus the entity name, so
    these two names must not drift.
    """
    names = {
        payload["name"]
        for topic, payload in build_nce_discovery_configs()
        if topic.startswith("homeassistant/sensor/")
    }
    assert "SIM status" in names
    assert "Data left" in names


def test_nce_discovery_topics_use_the_prefix_and_device_id():
    for topic, _ in build_nce_discovery_configs():
        assert topic.startswith("homeassistant/sensor/")
        assert f"/{belle_device_id}_" in topic
        assert topic.endswith("/config")


def test_nce_discovery_entities_share_the_device_block():
    for _, payload in build_nce_discovery_configs():
        assert payload["device"]["identifiers"] == [belle_device_id]
        assert payload["unique_id"].startswith(belle_device_id)


def test_device_block_omits_serial_number_without_an_imei():
    """The SIM entities publish before any packet, so there is no IMEI yet."""
    block = _device_block()
    assert "serial_number" not in block
    assert block["identifiers"] == [belle_device_id]


def test_device_block_keeps_the_serial_number_when_given_one():
    assert _device_block("862255061986441")["serial_number"] == "862255061986441"


def test_discovery_configs_are_json_serialisable():
    for _, payload in build_nce_discovery_configs():
        json.dumps(payload)


# --- publishing ------------------------------------------------------------

def test_publish_sim_status_maps_every_topic():
    client = RecordingClient()
    publish_sim_status(client, STATUS)

    assert client.value(f"{belle_device_id}/simStatus") == "ONLINE"
    assert client.value(f"{belle_device_id}/simOperator") == "Vodafone"
    assert client.value(f"{belle_device_id}/simCountry") == "United Kingdom"
    assert client.value(f"{belle_device_id}/simNetwork") == "2G"
    assert client.value(f"{belle_device_id}/simTrafficLimit") == "NOT_REACHED"
    assert client.value(f"{belle_device_id}/simCell") == "263-19385"
    assert client.value(f"{belle_device_id}/simLastSeen") == "2026-12-09T08:29:25.000Z"


def test_publish_sim_status_attributes_are_json():
    client = RecordingClient()
    publish_sim_status(client, STATUS)

    attrs = json.loads(client.value(f"{belle_device_id}/simAttributes"))
    assert attrs["ci"] == "19385"


def test_publish_sim_quota_numbers():
    client = RecordingClient()
    publish_sim_quota(client, QUOTA)

    assert client.value(f"{belle_device_id}/simDataLeft") == 450.101
    assert client.value(f"{belle_device_id}/simDataUsed") == 49.899
    assert client.value(f"{belle_device_id}/simDataTotal") == 500.0


def test_publish_sim_details():
    client = RecordingClient()
    api = make_client(FakeTransport())
    publish_sim_details(client, api)

    assert client.value(f"{belle_device_id}/simImei") == "8622550619864431"
    assert client.value(f"{belle_device_id}/simMsisdn") == "882285102550160"
    assert client.value(f"{belle_device_id}/simQuotaStatus").startswith("Quota is at")


def test_sim_topics_are_retained():
    """Same reason as the device topics: HA must survive a restart."""
    client = RecordingClient()
    publish_sim_status(client, STATUS)
    publish_sim_quota(client, QUOTA)

    assert all(call["retain"] is True for call in client.calls)
