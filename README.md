# Introduction

This is a basic server for the Mictrack MT710 GPS tracker. It receives the
device's UDP reports, parses them, and publishes the data to MQTT for Home
Assistant.

For more information on the MT710 tracker see:

    https://shop.mictrack.com/product/catm1-nbiot-gps-tracker-mt710/

The protocol and user manual PDFs are in `docs/`.

# Components

- `config.py` — one-off tool to configure the MT710 (APN, server IP/port, mode)
  over the serial port. Settings come from `config.yaml` (see
  `config.yaml.template`).
- `tracker.py` — the UDP server. Listens on port `7700`, parses each report and
  publishes to MQTT.
- `nce.py` — read-only client for the 1NCE Management API, used to poll the
  SIM's network state and data allowance (see **SIM polling** below).

# Configuration

Settings live in `config.yaml`, which is gitignored — it holds the device
password and the 1NCE client secret.

Two programs read it, and they read different keys:

| Reader | Keys |
|---|---|
| `config.py` (serial setup) | `password`, `apn`, `protocol`, `host`, `port`, `mode`, `activeInterval`, `inactiveInterval` |
| `tracker.py` (the service) | `server`, `mqtt`, `device`, `nce` |

The top-level `host` and `port` are the **device's** target — what `config.py`
writes to the MT710. The tracker's own listen address is `server.bind` and
`server.port`. They are usually the same port but mean different things, so
they are kept apart.

`tracker.py` falls back to built-in defaults when `config.yaml` is missing or
a key is absent, so it can start without one.

# What the server handles

The parser is driven by what the device actually sends in practice (captured
from real traffic), not by the full protocol spec. Two report types are
handled:

- **GPS reports** (`$GPRMC`) — latitude/longitude, speed, course, UTC time and
  date, status (`A` valid / `V` invalid / `L` last-known). Only a valid (`A`)
  fix is published as a position.
- **WiFi reports** (`$WIFI`) — these carry **no** latitude/longitude, so the
  server does **not** fabricate a position. Instead it exposes what the report
  genuinely contains: battery, status, the nearby access-point list
  (`RSSI`/`MAC` pairs, strongest first), the strongest RSSI, and the device
  timestamp. WiFi reports with an empty UTC time and/or empty date are tolerated
  (the device does send these).

Both report types carry the **Report Event Status** (e.g. `TOWED`, `HT`,
`AUTO`, `PLUG`, `UNPLUG`, `FULL`) and the backup battery voltage.

## Charging (plug/unplug)

The `PLUG` / `FULL` / `UNPLUG` event statuses are mapped to a charging state and
exposed as a Home Assistant **binary sensor** (`device_class: battery_charging`):

- `PLUG` or `FULL` → `ON` (charging)
- `UNPLUG` → `OFF` (not charging)
- any other event (`TOWED`, `HT`, `AUTO`, ...) → charging state left unchanged

# Home Assistant MQTT Discovery

On the first report received, the server publishes
[MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery)
config for each entity. All entities share one `device` block (so they group
under a single "Belle Tracker" device in Home Assistant) and each has a stable
`unique_id`. Discovery configs are published with `retain` set.

Entities created:

| Entity | Component | Topic (state) |
|---|---|---|
| Device tracker | `device_tracker` | `belletracker/attributes` (JSON) |
| Charging | `binary_sensor` (`battery_charging`) | `belletracker/charging` |
| Battery | `sensor` (`battery`, %) | `belletracker/batteryPercent` |
| Battery voltage | `sensor` (`voltage`, V) | `belletracker/batteryVoltage` |
| Speed | `sensor` (`speed`, mph) | `belletracker/speedmph` |
| Course | `sensor` (°) | `belletracker/course` |
| Distance | `sensor` (km) | `belletracker/distance` |
| Report event | `sensor` | `belletracker/reportEventStatus` |
| WiFi RSSI | `sensor` (`signal_strength`, dBm) | `belletracker/rssi` |

Battery percentage is scaled from voltage (3.59 V = 0 %, 4.19 V = 100 %).

A device field the MT710 leaves blank is published as `0`, never as an empty
payload: Home Assistant ignores an empty payload and would keep showing the
previous, stale value.

## Re-announcing discovery

Retained configs live in the broker. A broker restart without persistence
drops them, and a tracker that announced only at startup never puts them
back -- Home Assistant is left with "restored" placeholder entities showing
`unavailable` until the tracker is restarted by hand. The server therefore
re-announces every config in two cases:

* on every MQTT (re)connect, which is what a broker restart produces
* when Home Assistant publishes its birth message
  (`homeassistant/status` = `online`)

Both are idempotent: Home Assistant simply rebuilds the same entities. The
SIM configs go out immediately; the packet-driven configs go out once the
device IMEI is known (remembered from the first report).

## SIM polling (1NCE API)

The NB-IoT SIM's state does not come from the device: it is polled from the
1NCE Management API and published on the same MQTT device. These entities are
announced at startup, so they do not wait for the device's first report.

| Entity | Topic (state) |
|---|---|
| SIM status | `belletracker/simStatus` |
| SIM operator | `belletracker/simOperator` |
| SIM country | `belletracker/simCountry` |
| SIM network | `belletracker/simNetwork` |
| SIM traffic limit | `belletracker/simTrafficLimit` |
| SIM quota status | `belletracker/simQuotaStatus` |
| SIM cell | `belletracker/simCell` (attributes `belletracker/simAttributes`) |
| SIM last seen | `belletracker/simLastSeen` |
| Data left | `belletracker/simDataLeft` (MB) |
| Data used | `belletracker/simDataUsed` (MB) |
| Data total | `belletracker/simDataTotal` (MB, attributes `belletracker/simQuotaAttributes`) |
| IMEI, MSISDN | `belletracker/simImei`, `belletracker/simMsisdn` (diagnostic) |

Polling is off unless `nce.client_id` and `nce.client_secret` are set in
`config.yaml`. When they are missing the tracker says so at startup and
carries on serving device reports. Status is polled every
`nce.status_seconds` (default 300) and the data allowance every
`nce.quota_seconds` (default 3600), because the quota only moves when the
SIM transfers data.

Note the API's shapes, which the old Home Assistant rest sensors got wrong:
the status field is an object (`{"description": "ONLINE"}`), not a string, and
the packet contexts are `pdp_contexts`, an array.

# Setup

Configure the tracker (serial) using `config.py` and `config.yaml`, then run the
server:

```bash
cp config.yaml.template config.yaml   # then fill it in
chmod 600 config.yaml                 # it holds the device password and API secret
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python tracker.py
```

> Note: `venv_config/` in this repo was created for a different project and is
> not used here. Create a fresh `venv` as above (both are gitignored).

# Tests

`parse_line`, the discovery/helper functions and the discovery re-announce
hooks are covered by a pytest suite
built from real observed payloads (GPS, single/multi-AP WiFi, empty time/date,
plug/unplug):

```bash
./venv/bin/python -m pytest tests/ -q
```
