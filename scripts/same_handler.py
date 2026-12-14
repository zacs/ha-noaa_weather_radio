#!/usr/bin/env python3
"""
SAME Alert Handler for NOAA Weather Radio.

Reads multimon-ng output from stdin, parses SAME/EAS messages,
resolves all codes to human-readable text, and fires each message
as a `noaa_weather_radio` event in Home Assistant via its REST API.

Also monitors signal quality by analyzing audio level data
written to a shared file by the signal monitor.
"""

import json
import os
import re
import sys
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HA_URL = os.environ.get("HA_URL", "http://192.168.1.100:8123")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
SIGNAL_STATUS_FILE = os.environ.get("SIGNAL_STATUS_FILE", "/tmp/signal_status")

# Every decoded SAME message is fired as this Home Assistant event type.
HA_EVENT_TYPE = "noaa_weather_radio"
HA_EVENT_URL = f"{HA_URL.rstrip('/')}/api/events/{HA_EVENT_TYPE}"
# Home Assistant wants the "state" string kept under 255 characters.
MAX_STATE_LEN = 254

# Retry config for HA API calls
HA_MAX_RETRIES = 5
HA_RETRY_BACKOFF = 2  # seconds, doubles each retry

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [same_handler] %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stderr,
)
log = logging.getLogger("same_handler")

# ---------------------------------------------------------------------------
# Load lookup tables
# ---------------------------------------------------------------------------


def load_json(filename):
    path = Path(DATA_DIR) / filename
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as e:
        log.error("Failed to load %s: %s", path, e)
        return {}


EVENT_CODES = load_json("event_codes.json")
ORIGINATOR_CODES = load_json("originator_codes.json")
FIPS_CODES = load_json("fips_codes.json")

log.info(
    "Loaded lookup tables: %d events, %d originators, %d FIPS codes",
    len(EVENT_CODES),
    len(ORIGINATOR_CODES),
    len(FIPS_CODES),
)

# ---------------------------------------------------------------------------
# SAME message parsing
# ---------------------------------------------------------------------------

# SAME header format: ZCZC-ORG-EVT-PSSCCC-PSSCCC+TTTT-JJJHHMM-CALLSIGN-
# Where:
#   ORG = originator code (3 chars)
#   EVT = event code (3 chars)
#   PSSCCC = location code (6 digits each, can be multiple separated by -)
#   TTTT = purge time (4 digits: hours and minutes)
#   JJJHHMM = Julian day + UTC time
#   CALLSIGN = station callsign

SAME_HEADER_RE = re.compile(
    r"ZCZC-"
    r"([A-Z]{3})-"           # originator
    r"([A-Z]{3})-"           # event
    r"([\d\-]+)"             # location codes (dash-separated 6-digit codes)
    r"\+"
    r"(\d{4})-"              # purge time HHMM
    r"(\d{7})-"              # issue time JJJHHMM
    r"([A-Za-z0-9/\- ]+)"   # callsign
    r"-?"
)

# multimon-ng outputs lines like:
# EAS: ZCZC-WXR-TOR-029095-029101+0030-1051800-KWBC/NWS-
# or sometimes with EAS: prefix
MULTIMON_EAS_RE = re.compile(r"EAS:\s*(ZCZC-.*)")
MULTIMON_EOM_RE = re.compile(r"EAS:\s*NNNN")


def parse_locations(loc_str):
    """Parse dash-separated 6-digit SAME location codes."""
    locations = []
    codes = re.findall(r"\d{6}", loc_str)
    for code in codes:
        part = code[0]  # P: part-of-county indicator
        ssccc = code[1:]  # SSCCC: state + county FIPS
        county_name = FIPS_CODES.get(ssccc, f"Unknown ({ssccc})")
        if part != "0":
            county_name = f"Part of {county_name}"
        locations.append({"fips": code, "name": county_name})
    return locations


def parse_purge_time(purge_str):
    """Parse HHMM purge time into a timedelta."""
    try:
        hours = int(purge_str[:2])
        minutes = int(purge_str[2:])
        return timedelta(hours=hours, minutes=minutes)
    except (ValueError, IndexError):
        return None


def parse_issue_time(issue_str):
    """Parse JJJHHMM issue time into a datetime (UTC)."""
    try:
        julian_day = int(issue_str[:3])
        hour = int(issue_str[3:5])
        minute = int(issue_str[5:7])
        # Use current year
        year = datetime.now(timezone.utc).year
        dt = datetime(year, 1, 1, hour, minute, tzinfo=timezone.utc) + timedelta(
            days=julian_day - 1
        )
        return dt
    except (ValueError, IndexError):
        return None


def parse_same_message(raw_msg):
    """Parse a raw SAME header string into a structured dict."""
    match = SAME_HEADER_RE.search(raw_msg)
    if not match:
        log.warning("Could not parse SAME message: %s", raw_msg)
        return None

    org_code = match.group(1)
    evt_code = match.group(2)
    loc_str = match.group(3)
    purge_str = match.group(4)
    issue_str = match.group(5)
    callsign = match.group(6).strip().rstrip("-")

    # Resolve codes
    originator = ORIGINATOR_CODES.get(org_code, f"Unknown ({org_code})")
    event = EVENT_CODES.get(evt_code, f"Unknown ({evt_code})")
    locations = parse_locations(loc_str)

    # Parse times
    issue_time = parse_issue_time(issue_str)
    purge_delta = parse_purge_time(purge_str)

    expires = None
    if issue_time and purge_delta:
        expires = issue_time + purge_delta

    location_names = [loc["name"] for loc in locations]

    return {
        "event": event,
        "event_code": evt_code,
        "originator": originator,
        "originator_code": org_code,
        "locations": location_names,
        "location_codes": [loc["fips"] for loc in locations],
        "issued": issue_time.isoformat() if issue_time else None,
        "expires": expires.isoformat() if expires else None,
        "purge_time": purge_str,
        "callsign": callsign,
        "raw_same": raw_msg,
    }


# ---------------------------------------------------------------------------
# Signal status
# ---------------------------------------------------------------------------


def read_signal_status():
    """Read signal status from the shared status file."""
    try:
        with open(SIGNAL_STATUS_FILE) as f:
            return f.read().strip()
    except FileNotFoundError:
        return "unknown"
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# Home Assistant integration
# ---------------------------------------------------------------------------


def response_message(body):
    """The "message" from a Home Assistant JSON reply, else the raw body."""
    try:
        return json.loads(body)["message"]
    except (ValueError, KeyError, TypeError):
        return body.strip()


def fire_ha_event(state, attributes):
    """Fire a noaa_weather_radio event in Home Assistant, with retries.

    The event data is {"state": ..., "attributes": {...}}. Home Assistant
    treats a new attributes["raw_same"] as a new message.
    """
    if not HA_URL or not HA_TOKEN:
        log.warning("HA_URL or HA_TOKEN not configured, not firing HA event")
        return False

    payload = json.dumps(
        {
            "state": state[:MAX_STATE_LEN],
            "attributes": {
                "friendly_name": "NOAA Weather Radio",
                "icon": "mdi:weather-hurricane",
                **attributes,
            },
        }
    ).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {HA_TOKEN}",
        "Content-Type": "application/json",
    }

    for attempt in range(HA_MAX_RETRIES):
        try:
            req = Request(HA_EVENT_URL, data=payload, headers=headers, method="POST")
            with urlopen(req, timeout=10) as resp:
                reply = response_message(resp.read(4096).decode("utf-8", "replace"))
                if resp.status == 200:
                    log.info("HA event fired: state=%s raw_same=%s (%s)",
                             state, attributes.get("raw_same"), reply)
                    return True
                log.warning("HA API returned status %d: %s", resp.status, reply)
        except HTTPError as e:
            body = e.read(4096).decode("utf-8", "replace") if e.fp else ""
            log.error("HA API HTTP error: %s %s %s", e.code, e.reason, response_message(body))
        except URLError as e:
            log.error("HA API connection error: %s", e.reason)
        except Exception as e:
            log.error("HA API unexpected error: %s", e)

        if attempt < HA_MAX_RETRIES - 1:
            wait = HA_RETRY_BACKOFF * (2**attempt)
            log.info("Retrying HA API in %ds (attempt %d/%d)", wait, attempt + 2, HA_MAX_RETRIES)
            time.sleep(wait)

    log.error("Failed to fire HA event after %d attempts; message dropped: %s",
              HA_MAX_RETRIES, attributes.get("raw_same"))
    return False


def send_alert(alert_data):
    """Fire a decoded SAME message (tests included) as a Home Assistant event."""
    state = alert_data["event"]
    attributes = {
        "event": alert_data["event"],
        "event_code": alert_data["event_code"],
        "originator": alert_data["originator"],
        "originator_code": alert_data["originator_code"],
        "locations": alert_data["locations"],
        "location_codes": alert_data["location_codes"],
        "issued": alert_data["issued"],
        "expires": alert_data["expires"],
        "purge_time": alert_data["purge_time"],
        "callsign": alert_data["callsign"],
        "raw_same": alert_data["raw_same"],
        "last_received": datetime.now(timezone.utc).isoformat(),
        "signal_status": read_signal_status(),
    }
    return fire_ha_event(state, attributes)


# ---------------------------------------------------------------------------
# Duplicate detection
# ---------------------------------------------------------------------------

# Track recently seen messages to avoid duplicate alerts.
# SAME transmits each header 3 times; multimon-ng may decode multiple copies.
_recent_messages = {}
DEDUP_WINDOW_SECS = 60


def is_duplicate(raw_msg):
    """Return True if this message was seen within the dedup window."""
    now = time.time()
    # Clean old entries
    expired = [k for k, v in _recent_messages.items() if now - v > DEDUP_WINDOW_SECS]
    for k in expired:
        del _recent_messages[k]

    if raw_msg in _recent_messages:
        return True
    _recent_messages[raw_msg] = now
    return False


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    log.info("SAME handler started, reading from stdin")
    log.info("HA target: %s", HA_EVENT_URL)

    import select

    lines_received = 0
    last_heartbeat = time.time()

    while True:
        # Use select with timeout so we can emit heartbeats even when
        # multimon-ng produces no output
        ready, _, _ = select.select([sys.stdin], [], [], 60)

        now = time.time()
        if now - last_heartbeat >= 300:
            log.info("Heartbeat: %d lines received from multimon-ng", lines_received)
            last_heartbeat = now

        if not ready:
            continue

        line = sys.stdin.readline()
        if not line:
            log.warning("stdin closed (multimon-ng exited?)")
            break

        line = line.strip()
        if not line:
            continue

        lines_received += 1
        log.info("multimon-ng output: %s", line)

        # Check for SAME header
        eas_match = MULTIMON_EAS_RE.search(line)
        if eas_match:
            raw_msg = eas_match.group(1)
            log.info("SAME header received: %s", raw_msg)

            if is_duplicate(raw_msg):
                log.info("Duplicate message suppressed")
                continue

            alert = parse_same_message(raw_msg)
            if alert:
                log.info(
                    "Decoded alert: %s - %s for %s",
                    alert["event"],
                    alert["originator"],
                    ", ".join(alert["locations"][:3]),
                )
                send_alert(alert)
            continue

        # Check for End of Message
        if MULTIMON_EOM_RE.search(line):
            log.info("SAME End-of-Message (EOM) received")
            continue


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("SAME handler shutting down")
    except Exception as e:
        log.error("SAME handler crashed: %s", e, exc_info=True)
        sys.exit(1)
