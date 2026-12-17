"""Tests for discovery re-announce (broker restart / HA birth message).

The failure being pinned here happened for real on 2026-12-16: the MQTT
broker restarted, the retained discovery payloads were lost, and the tracker
-- which announced once, at startup -- never put them back. Home Assistant
was left with "restored" placeholder entities showing ``unavailable``.

Two hooks close that hole: re-announce on MQTT (re)connect, and re-announce
when Home Assistant publishes its own birth message.
"""

import pytest

import tracker
from tracker import (
    HA_STATUS_TOPIC,
    belle_device_id,
    build_discovery_configs,
    build_nce_discovery_configs,
    known_imei,
    on_connect,
    on_message,
    publish_all_discovery,
    remember_imei,
)

IMEI = "862255061986441"


class RecordingClient:
    """Stands in for a paho client, recording publishes and subscriptions."""

    def __init__(self):
        self.calls = []
        self.subscriptions = []

    def publish(self, topic, payload, retain=False):
        self.calls.append({"topic": topic, "payload": payload, "retain": retain})

    def subscribe(self, topic, *args):
        self.subscriptions.append(topic)

    def topics(self):
        return [call["topic"] for call in self.calls]


class FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode()


@pytest.fixture(autouse=True)
def _forget_imei():
    """Each test starts with no remembered IMEI."""
    remember_imei(None)
    yield
    remember_imei(None)


# --- remembering the IMEI --------------------------------------------------

def test_imei_is_unknown_until_a_report_arrives():
    assert known_imei() is None


def test_imei_is_remembered():
    remember_imei(IMEI)
    assert known_imei() == IMEI


# --- what gets re-announced ------------------------------------------------

def test_every_config_is_published_retained():
    client = RecordingClient()
    publish_all_discovery(client, IMEI)

    expected = len(build_nce_discovery_configs()) + len(build_discovery_configs(IMEI))
    assert len(client.calls) == expected
    assert all(call["retain"] is True for call in client.calls)


def test_sim_configs_go_out_without_an_imei():
    """SIM entities come from the API, so they never wait for the device."""
    client = RecordingClient()
    publish_all_discovery(client)

    assert f"{tracker.HA_PREFIX}/sensor/{belle_device_id}_simStatus/config" in client.topics()
    # packet-driven configs are skipped while the IMEI is unknown
    assert f"{tracker.HA_PREFIX}/sensor/{belle_device_id}_battery/config" not in client.topics()


def test_packet_configs_use_the_remembered_imei():
    remember_imei(IMEI)
    client = RecordingClient()
    publish_all_discovery(client)

    assert f"{tracker.HA_PREFIX}/sensor/{belle_device_id}_battery/config" in client.topics()
    assert f"{tracker.HA_PREFIX}/device_tracker/{belle_device_id}/config" in client.topics()


def test_republished_config_carries_the_device_serial():
    client = RecordingClient()
    publish_all_discovery(client, IMEI)

    payload = next(
        call["payload"]
        for call in client.calls
        if call["topic"].endswith(f"{belle_device_id}_battery/config")
    )
    assert IMEI in payload


# --- the two triggers ------------------------------------------------------

def test_connect_subscribes_to_the_ha_status_topic():
    client = RecordingClient()
    on_connect(client, None, {}, "Success")
    assert client.subscriptions == [HA_STATUS_TOPIC]


def test_connect_reannounces_discovery():
    client = RecordingClient()
    on_connect(client, None, {}, "Success")
    assert client.calls, "nothing was re-published on connect"


def test_ha_birth_message_reannounces_discovery():
    remember_imei(IMEI)
    client = RecordingClient()
    on_message(client, None, FakeMessage(HA_STATUS_TOPIC, "online"))
    assert f"{tracker.HA_PREFIX}/sensor/{belle_device_id}_battery/config" in client.topics()


def test_ha_offline_message_does_nothing():
    client = RecordingClient()
    on_message(client, None, FakeMessage(HA_STATUS_TOPIC, "offline"))
    assert client.calls == []


def test_unrelated_topics_are_left_alone():
    client = RecordingClient()
    on_message(client, None, FakeMessage(f"{belle_device_id}/batteryVoltage", "4.1"))
    assert client.calls == []


def test_status_topic_uses_the_configured_prefix():
    assert HA_STATUS_TOPIC == f"{tracker.HA_PREFIX}/status"
