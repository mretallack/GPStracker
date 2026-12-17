import copy
import json
import os
import socket
import threading
import time
from datetime import datetime

import geopy.distance
import paho.mqtt.client as mqtt
import yaml

import nce

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")

# Used when config.yaml is absent or a key is missing, so the service always
# has something sane to start from. config.py ignores these blocks.
DEFAULTS = {
    "server": {"bind": "0.0.0.0", "port": 7700},
    "mqtt": {
        "host": "mqtt.retallack.org.uk",
        "port": 1883,
        "keepalive": 60,
        "discovery_prefix": "homeassistant",
    },
    "device": {"id": "belletracker", "name": "Belle Tracker"},
    "nce": {
        "base_url": "https://api.1nce.com/management-api",
        "client_id": "",
        "client_secret": "",
        "iccid": "",
        "status_seconds": 300,
        "quota_seconds": 3600,
    },
}


def load_config(path=CONFIG_PATH):
    """Load config.yaml, merged over DEFAULTS.

    A missing file is not fatal: the tracker still serves device reports on
    the default bind port and MQTT broker. Only the 1NCE polling is skipped,
    because that needs credentials.
    """
    config = copy.deepcopy(DEFAULTS)
    if not os.path.exists(path):
        print(f"Config {path} not found; using built-in defaults")
        return config

    with open(path) as handle:
        loaded = yaml.safe_load(handle) or {}

    for section, values in loaded.items():
        if isinstance(values, dict) and isinstance(config.get(section), dict):
            config[section].update(values)
        else:
            config[section] = values
    return config


CONFIG = load_config()

belle_device_id = CONFIG["device"]["id"]
trackername = CONFIG["device"]["name"]
HA_PREFIX = CONFIG["mqtt"]["discovery_prefix"]

# Report Event Status values observed in real traffic (see docs/notes).
# Charging-related states drive the "charging" binary sensor.
CHARGING_EVENTS = {"PLUG", "FULL"}      # device is on the charger
NOT_CHARGING_EVENTS = {"UNPLUG"}        # charger disconnected
# Movement/mode states we have actually seen: TOWED, HT, AUTO.

# Sample messages captured from the device, used by the test suite and for
# manual sanity checks. These are REAL observed payloads, not spec examples.
test_cases = [
    # GPS available (observed)
    "#862255061986441#MT710#0000#TOWED#1\r\n#3897$GPRMC,120953.00,A,5040.6991,N,00213.5055,W,0.70,5.50,211026,,,A*42\r\n##",
    # WiFi, single AP (observed)
    "#862255061986441#MT710#0000#HT#1\r\n#4038$WIFI,183626.00,A,-52,B0F208DFF4FE,,,,,,,,,191026*00\r\n##",
    # WiFi, two APs (observed)
    "#862255061986441#MT710#0000#TOWED#1\r\n#4051$WIFI,064551.00,A,-51,B0F208DFF4FE,-94,6CA0B4BDF3AA,,,,,,,201026*23\r\n##",
    # WiFi with empty time AND empty date (observed Oct 20 13:20)
    "#862255061986441#MT710#0000#HT#1\r\n#3997$WIFI,,A,-54,B0F208DFF4FE,,,,,,,,,*2D\r\n##",
    # Charger connected (observed)
    "#862255061986441#MT710#0000#PLUG#1\r\n#3756$WIFI,234102.00,A,-27,B0F208DFF4FE,,,,,,,,,021026*06",
    # Charger disconnected (observed)
    "#862255061986441#MT710#0000#UNPLUG#1\r\n#3756$WIFI,234111.00,A,-25,B0F208DFF4FE,-92,8072151B8072,,,,,,,021026*2C",
]


def to_float(value, default=0.0):
    """Best-effort float for a device field the MT710 may leave blank."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def convert_speed(speed_knots):
    """Return (knots, mph) for a raw $GPRMC speed field.

    The field is empty when the device has no speed reading. That must become
    0.0, never an empty MQTT payload: Home Assistant ignores an empty payload
    and keeps showing the previous, stale value.
    """
    knots = to_float(speed_knots)
    return knots, knots * 1.15078


def publish(client, topic, payload, retain=True):
    """Publish a tracker topic, retained by default.

    Retained state is what lets Home Assistant survive a restart. An unretained
    topic leaves HA with nothing to read back, so every tracker entity returns
    blank ("unknown"/"unavailable") and stays that way until the MT710 sends its
    next report -- which for a parked, idle device can be a long time. The
    broker must therefore hold the last known telemetry and position for us.

    The device's own reports drive everything else here, and they are
    infrequent, so last-known-good is far more useful than nothing.
    """
    client.publish(topic, payload, retain=retain)


def convert_latitude(lat_ddmm_mmmm):
    # Extract degrees and minutes from the input string
    degrees = int(lat_ddmm_mmmm[:2])
    minutes = float(lat_ddmm_mmmm[2:])

    # Convert minutes to decimal degrees
    decimal_degrees = degrees + (minutes / 60)

    return decimal_degrees


def convert_longitude(longitude_ddmm_mmmm):
    # Extract degrees and minutes from the input string
    degrees = int(longitude_ddmm_mmmm[:3])
    minutes = float(longitude_ddmm_mmmm[3:])

    # Convert minutes to decimal degrees
    decimal_degrees = degrees + (minutes / 60)

    return decimal_degrees


def parse_battery_voltage(raw):
    """Backup voltage. Observed form is always 4 digits, e.g. 3897 -> 3.897V."""
    if len(raw) == 4:
        return float(raw) / 1000
    # Fallback for shorter forms (e.g. 38 -> 3.8V)
    return float(raw) / 10


def battery_percent(voltage, lower_limit=3.59, upper_limit=4.19):
    """Battery percentage from voltage, clamped to 0-100.

    3.59 V is 0 % and 4.19 V is 100 %. Rounded, not truncated: the old int()
    call turned 4.154 V into 93 % when the true value is 94 %, because the
    float lands at 93.99999999999993.
    """
    try:
        volts = float(voltage)
    except (TypeError, ValueError):
        return 0
    span = upper_limit - lower_limit
    percent = (volts - lower_limit) / span * 100
    return int(round(min(100.0, max(0.0, percent))))


def parse_wifi(post_wifi):
    """Parse a $WIFI body.

    Observed layouts (note trailing commas padding to a fixed width, and that
    both the UTC time and trailing date can be empty):

        ,183626.00,A,-52,B0F208DFF4FE,,,,,,,,,191026
        ,064551.00,A,-51,B0F208DFF4FE,-94,6CA0B4BDF3AA,,,,,,,201026
        ,,A,-54,B0F208DFF4FE,,,,,,,,,            (empty time and date)

    Returns (status, utcTime, date, access_points) where access_points is a
    list of {"rssi": int, "mac": str} ordered as received (strongest first).
    """
    fields = post_wifi.split(",")
    # strip checksum off the final token if present (e.g. "191026*00")
    if fields and "*" in fields[-1]:
        fields[-1] = fields[-1].split("*")[0]

    # field 0 is the empty token before the first comma
    utcTime = fields[1] if len(fields) > 1 else ""
    status = fields[2] if len(fields) > 2 else ""

    access_points = []
    # RSSI/MAC pairs start at index 3 and run until the trailing date field.
    i = 3
    while i + 1 < len(fields):
        rssi = fields[i].strip()
        mac = fields[i + 1].strip()
        # A valid pair is a numeric RSSI followed by a MAC-looking token.
        if rssi and mac and (rssi.lstrip("-").isdigit()) and len(mac) == 12:
            access_points.append({"rssi": int(rssi), "mac": mac})
            i += 2
        else:
            i += 1

    # The date (DDMMYY) is the last non-empty numeric token that is not a pair.
    date = ""
    last = fields[-1].strip() if fields else ""
    if last.isdigit() and len(last) == 6:
        date = last

    return status, utcTime, date, access_points


def classify_charging(report_event_status):
    """Map an observed Report Event Status to a charging state.

    Returns True (charging), False (not charging), or None (event tells us
    nothing about charging, e.g. TOWED / HT / AUTO).
    """
    if report_event_status in CHARGING_EVENTS:
        return True
    if report_event_status in NOT_CHARGING_EVENTS:
        return False
    return None


def parse_line(data_string):
    """Parse an MT710 report (GPS or WiFi) into a dict, or None if unparseable.

    https://www.mictrack.com/downloads/protocols/Mictrack_Communication_Protocol_For_MT710_V1.0.pdf

    Example header + body:
    #862255061986441#MT710#0000#AUTO#1\r\n#4198$GPRMC,134020.00,A,...*42\r\n##\r\n
    """
    lines = data_string.splitlines()

    # parse the header
    header = lines[0].split("#")

    if len(header) < 6:
        raise Exception("Header is not of length 5")

    IMEI = header[1]
    GPRSUserName = header[2]
    GPRSPassword = header[3]
    ReportEventStatus = header[4]
    ReportIntervalTime = header[5]

    # now do the body
    body = lines[1]

    # ok, check that we have a seperator
    if body[0] != "#":
        raise Exception("No seperator found")

    body = body[1:]
    lbs = False

    pre_gprmc = None
    post_gprmc = None
    post_wifi = None
    result = None

    report_type = None

    # WiFi report?
    if "$WIFI" in body:
        report_type = "wifi"
        pre_gprmc = body.split("$WIFI")[0]
        post_wifi = body.split("$WIFI")[1]

    # GPS (GPRMC) report?
    if "$GPRMC" in body:
        report_type = "gps"
        pre_gprmc = body.split("$GPRMC")[0]
        post_gprmc = body.split("$GPRMC")[1]

    if pre_gprmc is None:
        # Neither GPS nor WiFi body recognised.
        return None

    # Backup Voltage - 38 means 3.8V, 3815 means 3.815V. If LBS is ON the
    # voltage is followed by a "#" (and then cell info).
    pre_gprmc = pre_gprmc.split("#")
    if len(pre_gprmc) == 2:
        lbs = True

    batteryVoltage = parse_battery_voltage(pre_gprmc[0])

    cellInfo = None
    if lbs:
        # MCC,MNC,LAC/TAC,Cell ID
        cellInfo = pre_gprmc[1]

    charging = classify_charging(ReportEventStatus)

    # Common fields present on every report type.
    result = {
        "IMEI": IMEI,
        "GPRSUserName": GPRSUserName,
        "GPRSPassword": GPRSPassword,
        "ReportEventStatus": ReportEventStatus,
        "ReportIntervalTime": ReportIntervalTime,
        "report_type": report_type,
        "batteryVoltage": batteryVoltage,
        "cellInfo": cellInfo,
        "lbs": lbs,
        "charging": charging,
    }

    if post_gprmc is not None:
        # GPRMC,134020.00,A,5040.6934,N,00213.9920,W,,,270224,,,A*42
        GPRMC = post_gprmc.split(",")

        utcTime = GPRMC[1]
        status = GPRMC[2]  # A=valid, V=invalid, L=last known position

        latitude = GPRMC[3]
        if len(latitude) > 0:
            latitude = convert_latitude(latitude)

        NS = GPRMC[4]
        if NS == "S" and latitude != "":
            latitude = latitude * -1

        longitude = GPRMC[5]
        if len(longitude) > 0:
            longitude = convert_longitude(longitude)

        EW = GPRMC[6]
        if EW == "W" and longitude != "":
            longitude = longitude * -1

        speed = GPRMC[7]
        course = GPRMC[8]
        date = GPRMC[9]

        # combine DDMMYY + hhmmss.ss (device-reported time, authoritative)
        completetime = date + utcTime

        result.update({
            "status": status,
            "latitude": latitude,
            "NS": NS,
            "longitude": longitude,
            "EW": EW,
            "speed": speed,
            "course": course,
            "timestamp": completetime,
        })

    elif post_wifi is not None:
        status, utcTime, date, access_points = parse_wifi(post_wifi)
        completetime = date + utcTime

        # strongest AP is the first one received
        strongest_rssi = access_points[0]["rssi"] if access_points else None

        result.update({
            "status": status,
            # WiFi reports carry no fix; do NOT fabricate lat/lon.
            "latitude": None,
            "longitude": None,
            "access_points": access_points,
            "mac_list": [ap["mac"] for ap in access_points],
            "rssi": strongest_rssi,
            "timestamp": completetime,
        })

    return result


# ---------------------------------------------------------------------------
# Home Assistant MQTT Discovery
# https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery
# ---------------------------------------------------------------------------

def _device_block(imei=None):
    """Shared device block so all entities group under one HA device.

    serial_number is optional: the SIM entities are polled from the 1NCE API
    and are published before the device has sent its first report, so they
    carry no IMEI. Home Assistant groups by identifiers, so they still land
    on the same device as the packet-driven entities.
    """
    block = {
        "identifiers": [belle_device_id],
        "name": trackername,
        "manufacturer": "Mictrack",
        "model": "MT710",
    }
    if imei:
        block["serial_number"] = imei
    return block


def build_discovery_configs(imei):
    """Return a list of (discovery_topic, config_payload) tuples.

    One shared device block ties every entity to the same HA device. Every
    entity gets a stable unique_id. Only data we actually receive is exposed.
    """
    dev = _device_block(imei)
    base = belle_device_id
    configs = []

    # device_tracker (position via JSON attributes)
    configs.append((
        f"{HA_PREFIX}/device_tracker/{base}/config",
        {
            "name": None,  # use the device name
            "unique_id": f"{base}_tracker",
            "json_attributes_topic": f"{base}/attributes",
            "device": dev,
        },
    ))

    # charging binary sensor (PLUG/UNPLUG/FULL)
    configs.append((
        f"{HA_PREFIX}/binary_sensor/{base}_charging/config",
        {
            "name": "Charging",
            "unique_id": f"{base}_charging",
            "state_topic": f"{base}/charging",
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "battery_charging",
            "device": dev,
        },
    ))

    # battery percentage
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_battery/config",
        {
            "name": "Battery",
            "unique_id": f"{base}_battery",
            "state_topic": f"{base}/batteryPercent",
            "device_class": "battery",
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "device": dev,
        },
    ))

    # battery voltage
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_voltage/config",
        {
            "name": "Battery voltage",
            "unique_id": f"{base}_voltage",
            "state_topic": f"{base}/batteryVoltage",
            "device_class": "voltage",
            "unit_of_measurement": "V",
            "state_class": "measurement",
            "device": dev,
        },
    ))

    # speed (mph)
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_speed/config",
        {
            "name": "Speed",
            "unique_id": f"{base}_speed",
            "state_topic": f"{base}/speedmph",
            "device_class": "speed",
            "unit_of_measurement": "mph",
            "state_class": "measurement",
            "device": dev,
        },
    ))

    # course / heading
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_course/config",
        {
            "name": "Course",
            "unique_id": f"{base}_course",
            "state_topic": f"{base}/course",
            "unit_of_measurement": "°",
            "state_class": "measurement",
            "device": dev,
        },
    ))

    # distance since the previous fix (km) -- feeds the "distance sum" helper
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_distance/config",
        {
            "name": "Distance",
            "unique_id": f"{base}_distance",
            "state_topic": f"{base}/distance",
            "unit_of_measurement": "km",
            "state_class": "measurement",
            "device": dev,
        },
    ))

    # report event status (TOWED / HT / AUTO / PLUG / UNPLUG ...)
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_event/config",
        {
            "name": "Report event",
            "unique_id": f"{base}_event",
            "state_topic": f"{base}/reportEventStatus",
            "icon": "mdi:information-outline",
            "device": dev,
        },
    ))

    # strongest WiFi RSSI
    configs.append((
        f"{HA_PREFIX}/sensor/{base}_rssi/config",
        {
            "name": "WiFi RSSI",
            "unique_id": f"{base}_rssi",
            "state_topic": f"{base}/rssi",
            "device_class": "signal_strength",
            "unit_of_measurement": "dBm",
            "state_class": "measurement",
            "device": dev,
        },
    ))

    return configs


def build_nce_discovery_configs():
    """Discovery for the 1NCE SIM entities, grouped on the same HA device.

    These come from the 1NCE API rather than from the device, so they are
    published at startup and do not wait for a UDP report. Names matter: the
    Home Assistant entity id is built from the device name plus the entity
    name, so "Data left" becomes sensor.belle_tracker_data_left.
    """
    dev = _device_block()
    base = belle_device_id
    configs = []

    def add(key, name, **extra):
        payload = {
            "name": name,
            "unique_id": f"{base}_{key}",
            "state_topic": f"{base}/{key}",
            "device": dev,
        }
        payload.update(extra)
        configs.append((f"{HA_PREFIX}/sensor/{base}_{key}/config", payload))

    add("simStatus", "SIM status", icon="mdi:sim")
    add("simOperator", "SIM operator", icon="mdi:radio-tower")
    add("simCountry", "SIM country", icon="mdi:earth")
    add("simNetwork", "SIM network", icon="mdi:signal")
    add("simTrafficLimit", "SIM traffic limit", icon="mdi:speedometer")
    add("simQuotaStatus", "SIM quota status", icon="mdi:database-alert")
    add("simCell", "SIM cell", icon="mdi:cell-tower",
        json_attributes_topic=f"{base}/simAttributes")
    add("simLastSeen", "SIM last seen", device_class="timestamp",
        icon="mdi:clock-outline")
    add("simDataLeft", "Data left", unit_of_measurement="MB",
        device_class="data_size", state_class="measurement", icon="mdi:sim")
    add("simDataUsed", "Data used", unit_of_measurement="MB",
        device_class="data_size", state_class="measurement", icon="mdi:chart-donut")
    add("simDataTotal", "Data total", unit_of_measurement="MB",
        device_class="data_size", state_class="total", icon="mdi:database",
        json_attributes_topic=f"{base}/simQuotaAttributes")
    add("simImei", "IMEI", entity_category="diagnostic", icon="mdi:identifier")
    add("simMsisdn", "MSISDN", entity_category="diagnostic", icon="mdi:phone")

    return configs


def publish_nce_discovery(client):
    for topic, payload in build_nce_discovery_configs():
        publish(client, topic, json.dumps(payload), retain=True)


def publish_sim_status(client, payload):
    """Publish network state, operator and cell for the SIM."""
    base = belle_device_id
    publish(client, f"{base}/simStatus", nce.status_description(payload))
    publish(client, f"{base}/simOperator", nce.operator_name(payload))
    publish(client, f"{base}/simCountry", nce.country_name(payload))
    publish(client, f"{base}/simNetwork", nce.network_type(payload))
    publish(client, f"{base}/simTrafficLimit", nce.traffic_limit_state(payload))
    publish(client, f"{base}/simCell", nce.cell_id(payload))
    publish(client, f"{base}/simLastSeen", nce.last_seen(payload))
    publish(client, f"{base}/simAttributes", json.dumps(nce.cell_attributes(payload)))


def publish_sim_details(client, api):
    """Publish the once-per-run SIM record: IMEI, MSISDN, quota state."""
    base = belle_device_id
    record = api.sim()
    publish(client, f"{base}/simImei", record.get("imei", ""))
    publish(client, f"{base}/simMsisdn", record.get("msisdn", ""))
    publish(client, f"{base}/simQuotaStatus", nce.quota_status(record))
    return record


def publish_sim_quota(client, payload):
    """Publish the data allowance: left, used, total, plus the detail."""
    base = belle_device_id
    publish(client, f"{base}/simDataLeft", nce.data_left_mb(payload))
    publish(client, f"{base}/simDataUsed", nce.data_used_mb(payload))
    publish(client, f"{base}/simDataTotal", nce.data_total_mb(payload))
    publish(client, f"{base}/simQuotaAttributes", json.dumps(nce.quota_attributes(payload)))


def nce_poll_loop(client, cfg):
    """Poll the 1NCE SIM API and publish retained state.

    Runs on its own thread, because the main loop blocks on recvfrom. Status
    is polled often (network state moves); the data quota rarely, because it
    only changes when the SIM transfers data. One failed poll never kills the
    thread, and never stops the other poll.
    """
    api = nce.NCEClient(
        base_url=cfg["base_url"],
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        iccid=cfg["iccid"],
    )
    status_seconds = max(30, int(cfg["status_seconds"]))
    quota_seconds = max(status_seconds, int(cfg["quota_seconds"]))

    discovery_sent = False
    details_sent = False
    next_status = 0.0
    next_quota = 0.0

    while True:
        now = time.monotonic()

        if not discovery_sent:
            publish_nce_discovery(client)
            discovery_sent = True

        if not details_sent:
            try:
                publish_sim_details(client, api)
                details_sent = True
            except Exception as err:
                print(f"1NCE SIM details failed: {err}")

        if now >= next_status:
            try:
                publish_sim_status(client, api.status())
            except Exception as err:
                print(f"1NCE status poll failed: {err}")
            next_status = time.monotonic() + status_seconds

        if now >= next_quota:
            try:
                publish_sim_quota(client, api.quota())
            except Exception as err:
                print(f"1NCE quota poll failed: {err}")
            next_quota = time.monotonic() + quota_seconds

        # Wake at most every 60s, so a config change or a recovery is prompt.
        time.sleep(min(60, max(5, next_status - time.monotonic())))


def start_nce_poller(client):
    """Start SIM polling in the background, when it is configured.

    Without credentials there is nothing to poll, so say so once and carry on
    serving device reports on the UDP socket.
    """
    cfg = CONFIG["nce"]
    missing = [key for key in ("client_id", "client_secret", "iccid") if not cfg.get(key)]
    if missing:
        print(
            "1NCE SIM polling is OFF: "
            f"set {', '.join('nce.' + key for key in missing)} in config.yaml to enable it"
        )
        return None

    thread = threading.Thread(
        target=nce_poll_loop, args=(client, cfg), name="nce-poll", daemon=True
    )
    thread.start()
    print(f"1NCE SIM polling started (status every {cfg['status_seconds']}s)")
    return thread


def publish_discovery(client, imei):
    for topic, payload in build_discovery_configs(imei):
        publish(client, topic, json.dumps(payload), retain=True)


# ---------------------------------------------------------------------------
# Discovery re-announce
#
# Home Assistant builds its entities from the retained discovery payloads, so
# the broker must hold them. A broker restart without persistence drops them,
# and nothing puts them back: this tracker announced once, at startup. Two
# cheap, idempotent hooks close that hole --
#
#   * on every MQTT (re)connect, which is what a broker restart produces
#   * on Home Assistant's own birth message ("homeassistant/status" = online),
#     which HA publishes, retained, each time it starts
#
# The device IMEI is only known once its first report arrives, so it is
# remembered as it comes in and re-used when the configs are re-sent.
# ---------------------------------------------------------------------------

HA_STATUS_TOPIC = f"{HA_PREFIX}/status"

_imei_lock = threading.Lock()
_last_imei = None


def remember_imei(imei):
    """Remember the device IMEI so a later re-announce can use it."""
    global _last_imei
    with _imei_lock:
        _last_imei = imei


def known_imei():
    with _imei_lock:
        return _last_imei


def publish_all_discovery(client, imei=None):
    """(Re)publish every discovery payload for this device, all retained.

    The SIM configs need nothing from the device, so they always go out. The
    packet-driven configs need the IMEI; without it they are skipped and the
    normal first-report path publishes them instead.
    """
    publish_nce_discovery(client)
    if imei is None:
        imei = known_imei()
    if imei:
        publish_discovery(client, imei)


def on_connect(client, userdata, flags, reason_code, properties=None):
    """Re-announce discovery whenever we (re)connect to the broker.

    A broker restart is the case that bit us: the retained configs vanish and
    this client reconnects, so this is the moment to put them back. Idempotent
    -- Home Assistant just rebuilds the same entities.
    """
    client.subscribe(HA_STATUS_TOPIC)
    print(f"MQTT connected ({reason_code}); re-announcing discovery")
    publish_all_discovery(client)


def on_message(client, userdata, message):
    """Act on Home Assistant's birth message."""
    if message.topic != HA_STATUS_TOPIC:
        return
    if message.payload.decode(errors="replace") == "online":
        print("Home Assistant is online; re-announcing discovery")
        publish_all_discovery(client)


def main():
    print("Starting Tracker")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(
        CONFIG["mqtt"]["host"],
        CONFIG["mqtt"]["port"],
        CONFIG["mqtt"]["keepalive"],
    )
    client.loop_start()

    start_nce_poller(client)

    discovery_sent = False
    last_pos = None
    last_pos_time = None

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((CONFIG["server"]["bind"], CONFIG["server"]["port"]))

        while True:
            print("Waiting for incomming message")
            bytesAddressPair = s.recvfrom(0x1000)
            message = bytesAddressPair[0]
            address = bytesAddressPair[1]

            try:
                print(f"New message from: {address}")
                print(message)

                data_string = message.decode()
                res = parse_line(data_string)

                if res is None:
                    continue

                print("got " + str(res))

                # publish HA discovery once we know the IMEI; also remember it
                # so a later re-announce (broker/HA restart) can resend it
                remember_imei(res["IMEI"])
                if not discovery_sent:
                    publish_discovery(client, res["IMEI"])
                    discovery_sent = True

                # Always-available telemetry (present on GPS and WiFi reports)
                publish(client, belle_device_id + "/imei", res["IMEI"])
                publish(client, belle_device_id + "/reportEventStatus", res["ReportEventStatus"])
                publish(client, belle_device_id + "/reportIntervalTime", res["ReportIntervalTime"])
                publish(client, belle_device_id + "/reportType", res["report_type"])
                publish(client, belle_device_id + "/batteryVoltage", res["batteryVoltage"])

                # charging binary sensor (only publish when the event tells us)
                if res["charging"] is True:
                    publish(client, belle_device_id + "/charging", "ON")
                elif res["charging"] is False:
                    publish(client, belle_device_id + "/charging", "OFF")

                # battery percent (3.59V = 0%, 4.19V = 100%)
                publish(
                    client,
                    belle_device_id + "/batteryPercent",
                    battery_percent(res["batteryVoltage"]),
                )

                publish(client, belle_device_id + "/timestamp", res["timestamp"])

                if res["report_type"] == "gps" and res.get("status") == "A":
                    current_pos = (res["latitude"], res["longitude"])

                    payload = {
                        "latitude": res["latitude"],
                        "longitude": res["longitude"],
                        "gps_accuracy": 1.2,
                        "source_type": "gps",
                    }
                    print("Sending location update...")

                    speed_knots, speed_mph = convert_speed(res["speed"])

                    distance = 0
                    if last_pos is not None and ((datetime.now() - last_pos_time).total_seconds() < 600):
                        distance = geopy.distance.geodesic(last_pos, current_pos).km

                    publish(client, belle_device_id + "/attributes", json.dumps(payload))
                    publish(client, belle_device_id + "/speed", speed_knots)
                    publish(client, belle_device_id + "/speedmph", speed_mph)
                    publish(client, belle_device_id + "/course", to_float(res["course"]))
                    publish(client, belle_device_id + "/distance", distance)

                    last_pos = current_pos
                    last_pos_time = datetime.now()

                elif res["report_type"] == "wifi":
                    # WiFi report: no fix. Expose the AP data, RSSI and status.
                    print("WiFi report (no position)...")
                    if res.get("rssi") is not None:
                        publish(client, belle_device_id + "/rssi", res["rssi"])
                    publish(client, 
                        belle_device_id + "/wifi",
                        json.dumps({
                            "status": res.get("status"),
                            "access_points": res.get("access_points", []),
                            "mac_list": res.get("mac_list", []),
                            "rssi": res.get("rssi"),
                        }),
                    )

            except Exception as e:
                print(e)


if __name__ == "__main__":
    main()
