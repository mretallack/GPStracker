"""Minimal 1NCE Management API client for the Belle Tracker SIM.

Read-only. Covers the four calls the tracker needs for its NB-IoT SIM:

    POST /oauth/token                  OAuth2 client-credentials
    GET  /v1/sims/{iccid}/status       network state, operator, cell, last seen
    GET  /v1/sims/{iccid}/quota/data   data allowance and expiry
    GET  /v1/sims/{iccid}              SIM record: IMEI, MSISDN, quota state

Two shapes in that API are easy to get wrong, so the helpers below hide them:

  * ``status`` is an object (``{"description": "ONLINE"}``), not the plain
    string older builds returned. ``status_description`` copes with both.
  * the packet contexts live under ``pdp_contexts`` (plural, an array). Older
    payloads used a single ``pdp_context`` object; ``first_context`` reads
    either.

The access token is opaque and lasts about an hour, so it is cached and
re-fetched on expiry, or once on a 401. Stdlib only: no extra dependency.
"""

import base64
import json
import time
import urllib.error
import urllib.request


class NCEAuthError(RuntimeError):
    """Raised when 1NCE rejects the client credentials."""


class NCEClient:
    """Small client for the read-only parts of the 1NCE Management API."""

    def __init__(self, base_url, client_id, client_secret, iccid,
                 timeout=30, opener=None):
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.iccid = iccid
        self.timeout = timeout
        # injectable so tests never touch the network
        self._open = opener or urllib.request.urlopen
        self._token = None
        self._token_expires = 0.0

    # -- auth --------------------------------------------------------------

    def _basic_header(self):
        raw = f"{self.client_id}:{self.client_secret}".encode()
        return base64.b64encode(raw).decode()

    def _fetch_token(self):
        request = urllib.request.Request(
            f"{self.base_url}/oauth/token",
            data=json.dumps({"grant_type": "client_credentials"}).encode(),
            method="POST",
            headers={
                "Authorization": f"Basic {self._basic_header()}",
                "Content-Type": "application/json",
            },
        )
        try:
            with self._open(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as err:
            raise NCEAuthError(
                f"1NCE token request failed: {err.code} {err.reason}"
            ) from err

        token = payload.get("access_token")
        if not token:
            raise NCEAuthError("1NCE token response carried no access_token")

        # Refresh a minute early, so a poll never starts on a dying token.
        self._token = token
        self._token_expires = time.monotonic() + max(
            60, int(payload.get("expires_in", 3600)) - 60
        )
        return token

    def token(self):
        """Current access token, fetched or refreshed as needed."""
        if not self._token or time.monotonic() >= self._token_expires:
            self._fetch_token()
        return self._token

    # -- reads -------------------------------------------------------------

    def _get(self, path):
        for attempt in (1, 2):
            request = urllib.request.Request(
                f"{self.base_url}{path}",
                headers={
                    "Authorization": f"Bearer {self.token()}",
                    "Accept": "application/json",
                },
            )
            try:
                with self._open(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode())
            except urllib.error.HTTPError as err:
                # A cached token can be revoked early: refresh once, then give up.
                if err.code == 401 and attempt == 1:
                    self._token = None
                    continue
                raise
        raise RuntimeError("unreachable")

    def status(self):
        return self._get(f"/v1/sims/{self.iccid}/status")

    def quota(self):
        return self._get(f"/v1/sims/{self.iccid}/quota/data")

    def sim(self):
        return self._get(f"/v1/sims/{self.iccid}")


# --- payload helpers ------------------------------------------------------
# Pure functions, so the test suite can pin the real API shapes.

def status_description(payload):
    """SIM network state, e.g. 'ONLINE'."""
    value = payload.get("status")
    if isinstance(value, dict):
        return value.get("description", "")
    return value or ""


def operator_name(payload):
    return ((payload.get("location") or {}).get("operator") or {}).get("name", "")


def country_name(payload):
    return ((payload.get("location") or {}).get("country") or {}).get("name", "")


def traffic_limit_state(payload):
    return (payload.get("data_traffic_limit_state") or {}).get("description", "")


def last_seen(payload):
    """ISO 8601 timestamp of the SIM's last network contact."""
    return (payload.get("location") or {}).get("last_updated", "")


def first_context(payload):
    """First PDP context, from either the new array or the old object."""
    contexts = payload.get("pdp_contexts")
    if isinstance(contexts, list) and contexts:
        return contexts[0]
    singular = payload.get("pdp_context")
    if isinstance(singular, dict):
        return singular
    return {}


def network_type(payload):
    """Radio access type, e.g. '2G'."""
    return (first_context(payload).get("rat_type") or {}).get("description", "")


def cell_id(payload):
    """LAC and cell id as 'lac-ci', for a human-readable cell sensor."""
    context = first_context(payload)
    parts = [context.get("lac"), context.get("ci")]
    if not any(parts):
        return ""
    return "-".join(str(part) for part in parts)


def cell_attributes(payload):
    """Everything about the current cell, for one JSON attributes topic."""
    context = first_context(payload)
    location = payload.get("location") or {}
    return {
        "iccid": location.get("iccid", ""),
        "imsi": location.get("imsi", ""),
        "operator": (location.get("operator") or {}).get("name", ""),
        "mcc": context.get("mcc", ""),
        "mnc": context.get("mnc", ""),
        "lac": context.get("lac", ""),
        "ci": context.get("ci", ""),
        "rat_type": (context.get("rat_type") or {}).get("description", ""),
        "ue_ip_address": context.get("ue_ip_address", ""),
        "created": context.get("created", ""),
    }


def quota_status(payload):
    """SIM record quota state, e.g. 'Quota is at or above threshold percentage'."""
    return (payload.get("quota_status") or {}).get("description", "")


def to_mb(value):
    """Float megabytes, or 0.0 for a missing/blank field."""
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return 0.0


def data_left_mb(payload):
    return to_mb(payload.get("volume"))


def data_total_mb(payload):
    return to_mb(payload.get("total_volume"))


def data_used_mb(payload):
    """Allowance minus what is left, never negative."""
    return round(max(0.0, data_total_mb(payload) - data_left_mb(payload)), 3)


def quota_attributes(payload):
    """Allowance detail that does not deserve its own sensor."""
    return {
        "expiry_date": payload.get("expiry_date", ""),
        "threshold_percentage": payload.get("threshold_percentage", ""),
        "accumulated_total_volume": payload.get("accumulated_total_volume", ""),
        "last_volume_added": payload.get("last_volume_added", ""),
    }
