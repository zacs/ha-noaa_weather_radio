# ha-noaa_weather-radio

Receives NOAA Weather Radio via an RTL-SDR USB dongle, streams the audio to an Icecast server, and decodes SAME (Specific Area Message Encoding) alert data, forwarding it as human-readable JSON to the Home Assistant REST API.

## Requirements

- An RTL-SDR USB dongle (any RTL2832U-based receiver).
- A host that can pass the USB device through to Docker (Linux is simplest; the container runs `privileged` for USB access and bind-mounts `/dev/bus/usb` so it can reconnect to a dongle that was unplugged or power-cycled).
- Docker with the Compose plugin (`docker compose`).
- An Icecast server to receive the audio stream (optional — the SAME decoder works without it).
- A Home Assistant instance with a long-lived access token (optional — used to send alerts).

## Architecture

```
RTL-SDR USB Dongle
       │
       ▼
    rtl_fm (FM demodulation, raw PCM output)
       │
       ▼
     tee ──┬──▶ FIFO ──▶ signal_monitor.sh   (audio RMS analysis + audio heartbeat)
           │
           ├──▶ FIFO ──▶ icecast_relay.py ──▶ ffmpeg (libmp3lame) ──▶ Icecast Server
           │
           └──▶ stdout ──▶ multimon-ng (SAME/EAS) ──▶ same_handler.py ──▶ Home Assistant API
```

### Two Outputs

1. **Audio stream → Icecast**: Continuous NOAA Weather Radio audio as MP3 (32 kbps CBR mono, with lowpass filtering to tame hiss).
2. **SAME alerts → Home Assistant**: Every decoded SAME message, weekly tests included, is fired as a `noaa_weather_radio` event carrying the decoded details.

### Components

| Component | Tool | Purpose |
|-----------|------|---------|
| FM Demodulation | `rtl_fm` | Receives and demodulates NOAA WB radio signal |
| Audio Encoding & Streaming | `ffmpeg` (libmp3lame) | Encodes raw PCM to MP3 and pushes to Icecast in one process |
| SAME Decoding | `multimon-ng` | Decodes SAME/EAS digital headers from audio |
| Alert Processing | `same_handler.py` | Parses SAME codes, resolves to human-readable text, fires HA events |
| Icecast Isolation | `icecast_relay.py` | Feeds ffmpeg without ever blocking the decoder; restarts ffmpeg if Icecast goes away |
| Signal Monitoring | `signal_monitor.sh` | Monitors audio RMS levels for signal quality; heartbeat for the stall watchdog |
| SDR Selection | `sdr_device.py` | Finds the dongle by serial (or index), checks it can really be opened, lists serials |
| Process Supervisor | `entrypoint.sh` | Manages all processes with restart/backoff and a stall watchdog |
| Decode Self-Test | `same_test.py` | Synthetic and live SAME decode verification |

## Docker Image

A multi-arch image (x86-64, 64-bit ARM, and 32-bit ARM such as Raspberry Pi OS) is published to GitHub Container Registry, so you don't need to clone or build anything. Reference it from your own compose file:

```yaml
services:
  ha-noaa_weather-radio:
    image: ghcr.io/zacs/ha-noaa_weather_radio:latest
    container_name: ha-noaa_weather-radio
    privileged: true
    restart: always
    environment:
      RTL_SDR_SERIAL: "NOAA"            # see "Selecting the SDR by Serial Number"
      NOAA_FREQ: "162.550M"
      ICECAST_HOST: "192.168.1.100"
      ICECAST_PORT: "8000"
      ICECAST_MOUNT: "/noaa"
      ICECAST_PASSWORD: "your_icecast_source_password"
      HA_URL: "http://192.168.1.100:8123"
      HA_TOKEN: "your_long_lived_access_token"
    volumes:
      - /dev/bus/usb:/dev/bus/usb       # lets it reconnect after the dongle is re-plugged
```

| Tag | Contents |
|-----|----------|
| `latest` | Newest commit on `main` |
| `sha-<commit>` | One exact commit (e.g. `sha-1a2b3c4`), for pinning |
| `1.2.3`, `1.2`, `1` | Releases, published when a `v1.2.3` git tag is pushed |
| `<branch>` | Newest commit on another branch (`/` becomes `-`) |

To update: `docker compose pull && docker compose up -d`.

## Quick Start

1. **Find your NOAA frequency**: Look up your local NOAA Weather Radio station at [weather.gov/nwr/station_listing](https://www.weather.gov/nwr/station_listing).

2. **Configure environment**. Copy the example file and edit it — `docker compose` reads variables from `.env` automatically:

```bash
cp .env.example .env
```

```bash
RTL_SDR_SERIAL=               # optional, see "Selecting the SDR by Serial Number"
NOAA_FREQ=162.550M
ICECAST_HOST=192.168.1.100
ICECAST_PORT=8000
ICECAST_MOUNT=/noaa
ICECAST_PASSWORD=your_icecast_source_password
HA_URL=http://192.168.1.100:8123
HA_TOKEN=your_long_lived_access_token
```

   You can also set these values directly in [docker-compose.yml](docker-compose.yml) if you prefer.

3. **Plug in the RTL-SDR USB dongle**.

4. **Start the service** (pulls the published image):

```bash
docker compose up -d
```

   To run your own build instead, add `build: .` to the service in [docker-compose.yml](docker-compose.yml) and use `docker compose up -d --build`.

5. **Check logs**:

```bash
docker compose logs -f
```

## Configuration

All configuration is via environment variables.

### RTL-SDR Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `RTL_SDR_SERIAL` | *(empty)* | Serial number of the RTL-SDR to use. Recommended; takes precedence over `RTL_SDR_DEVICE_INDEX` |
| `RTL_SDR_DEVICE_INDEX` | `0` | RTL-SDR device index, used only when `RTL_SDR_SERIAL` is empty. Indexes can change when dongles are re-plugged |
| `RTL_SDR_PPM` | `0` | Frequency correction in PPM |
| `RTL_SDR_GAIN` | `auto` | RF gain in dB, or `auto` for automatic gain |
| `NOAA_FREQ` | `162.550M` | NOAA Weather Radio frequency |

### Icecast Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `ICECAST_HOST` | `localhost` | Icecast server hostname/IP |
| `ICECAST_PORT` | `8000` | Icecast server port |
| `ICECAST_MOUNT` | `/noaa` | Icecast mount point |
| `ICECAST_PASSWORD` | `hackme` | Icecast source password |
| `ICECAST_SOURCE_PASSWORD` | *(falls back to `ICECAST_PASSWORD`)* | Override the source-user password if it differs from the admin password |

### Home Assistant Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `HA_URL` | `http://192.168.1.100:8123` | Home Assistant base URL |
| `HA_TOKEN` | *(empty)* | Long-lived access token |

### Advanced Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `LAME_BITRATE` | `32` | MP3 bitrate in kbps (passed to ffmpeg's libmp3lame encoder) |
| `SAMPLE_RATE` | `22050` | Audio sample rate in Hz |
| `SIGNAL_CHECK_INTERVAL` | `10` | Seconds between signal quality checks |
| `SDR_STALL_TIMEOUT` | `30` | Restart the pipeline if no audio arrives from `rtl_fm` for this many seconds (minimum 10) |
| `DATA_DIR` | `/app/data` | Directory containing SAME lookup tables |

### Selecting the SDR by Serial Number

Device indexes depend on USB enumeration order, so they can shuffle when dongles are re-plugged or a hub is power-cycled. A serial number always picks the same dongle. List the dongles and their serials (this works while the service is running):

```bash
docker compose exec ha-noaa_weather-radio python3 /app/scripts/sdr_device.py list
```

```
Found 2 RTL-SDR device(s):

  index  serial               manufacturer     product
  0      00000001             Realtek          RTL2838UHIDIR
  1      NOAA                 RTLSDRBlog       Blog V4
```

Then set `RTL_SDR_SERIAL` (for example `RTL_SDR_SERIAL=NOAA` in `.env`) and run `docker compose up -d`.

Many dongles ship with the same serial (often `00000001`). To give one a unique serial, stop the service, write the new serial to the dongle's EEPROM, then unplug and re-plug it:

```bash
docker compose stop ha-noaa_weather-radio
docker compose run --rm ha-noaa_weather-radio rtl_eeprom -d 0 -s NOAA   # -d is the index from the list above
# unplug and re-plug the dongle, then:
docker compose up -d
```

`sdr_device.py` matches serials exactly, so a numeric serial such as `00000001` is never mistaken for a device index.

## Home Assistant Events

Every decoded SAME message is fired as a Home Assistant event of type `noaa_weather_radio`. Tests are included: Required Weekly Tests (`RWT`) arrive like any alert, so the last one tells you the receiver is alive. The request is:

```
POST {HA_URL}/api/events/noaa_weather_radio
Authorization: Bearer {HA_TOKEN}
Content-Type: application/json
```

Home Assistant answers `200` with `{"message": "Event noaa_weather_radio fired."}`. Each SAME header is broadcast three times, so repeats within 60 seconds are sent once. Nothing is sent at startup, on End-of-Message (`NNNN`), or when an alert expires.

The event data is:

```json
{
  "state": "Severe Thunderstorm Warning",
  "attributes": {
    "event": "Severe Thunderstorm Warning",
    "event_code": "SVR",
    "originator": "National Weather Service",
    "originator_code": "WXR",
    "locations": ["Jackson County, Missouri"],
    "location_codes": ["029095"],
    "issued": "2026-04-15T18:00:00+00:00",
    "expires": "2026-04-15T18:45:00+00:00",
    "purge_time": "0045",
    "callsign": "KEAX/NWS",
    "raw_same": "ZCZC-WXR-SVR-029095+0045-1051800-KEAX/NWS-",
    "last_received": "2026-04-15T18:00:04.512345+00:00",
    "signal_status": "good",
    "friendly_name": "NOAA Weather Radio",
    "icon": "mdi:weather-hurricane"
  }
}
```

- `state` — the event name (always under 255 characters)
- `raw_same` — the full SAME header. It is different for every message, so a change in it means a new message.
- `event` / `event_code` — the event name and its 3-letter SAME code (`SVR`, `TOR`, `RWT`, …)
- `originator` / `originator_code` — who issued it
- `locations` / `location_codes` — place names and their 6-digit `PSSCCC` codes
- `issued` / `expires` — ISO 8601 timestamps; `purge_time` is the raw `HHMM` duration
- `callsign` — the transmitter's call sign
- `last_received` — when this container decoded it
- `signal_status` — signal quality at that moment (`good`, `noise`, `no_signal`, `unknown`)

### Example: a sensor that holds the last message

A trigger-based template sensor turns the events into `sensor.noaa_weather_radio`:

```yaml
template:
  - trigger:
      - trigger: event
        event_type: noaa_weather_radio
    sensor:
      - name: "NOAA Weather Radio"
        unique_id: noaa_weather_radio
        icon: mdi:weather-hurricane
        state: "{{ trigger.event.data.state }}"
        attributes:
          raw_same: "{{ trigger.event.data.attributes.raw_same }}"
          event: "{{ trigger.event.data.attributes.event }}"
          event_code: "{{ trigger.event.data.attributes.event_code }}"
          expires: "{{ trigger.event.data.attributes.expires }}"
          location_codes: "{{ trigger.event.data.attributes.location_codes }}"
          locations: "{{ trigger.event.data.attributes.locations }}"
          callsign: "{{ trigger.event.data.attributes.callsign }}"
```

### Example: notify on local alerts

```yaml
automation:
  - alias: "Weather Alert Notification"
    triggers:
      - trigger: event
        event_type: noaa_weather_radio
    variables:
      alert: "{{ trigger.event.data.attributes }}"
      my_codes: ["029095", "029101"]   # your PSSCCC location codes
    conditions:
      - condition: template
        value_template: >
          {{ alert.event_code not in ['RWT', 'RMT']
             and alert.location_codes | select('in', my_codes) | list | count > 0 }}
    actions:
      - action: notify.notify
        data:
          title: "NOAA Weather Alert"
          message: >
            {{ alert.event }} for {{ alert.locations | join(', ') }}.
            Expires: {{ alert.expires }}
```

### Sending a test event

To check your Home Assistant side without waiting for a broadcast, feed the handler a made-up SAME header. It fires a real event with the container's `HA_URL` and `HA_TOKEN`, decoded exactly like a broadcast. The header's time comes from the clock, so `raw_same` is new on each run. Use a location outside your area, so that your alert automations ignore it; here it is `041051` (Multnomah County, Oregon):

```bash
docker compose exec ha-noaa_weather-radio sh -c \
  'echo "EAS: ZCZC-WXR-DMO-041051+0600-$(date -u +%j%H%M)-TESTONLY-" | python3 /app/scripts/same_handler.py'
```

Its output should include `HA event fired: state=Demo/Practice Warning … (Event noaa_weather_radio fired.)`.

## Fault Tolerance

### Process Supervision

All pipeline components are supervised by [scripts/entrypoint.sh](scripts/entrypoint.sh). The whole pipeline (`rtl_fm`, `tee`, `multimon-ng`, `same_handler.py`, the signal monitor and the Icecast relay) runs in its own process group, so it is always started and stopped as one unit and never leaves a stray `rtl_fm` holding the dongle. If any part of it exits, or no audio arrives for `SDR_STALL_TIMEOUT` seconds:
- The failure is logged
- The entire pipeline is torn down (processes that ignore `SIGTERM` are killed after 5s)
- A restart is attempted with exponential backoff (2s → 4s → 8s → ... → 60s max). The backoff resets once the pipeline has run healthily for a minute.

### SDR Recovery

- Before starting `rtl_fm`, [scripts/sdr_device.py](scripts/sdr_device.py) finds the configured dongle (by `RTL_SDR_SERIAL`, or by `RTL_SDR_DEVICE_INDEX`) and confirms it can actually be opened. While the dongle is missing or can't be opened, it is checked again every few seconds (at most 15s apart), and the reason is logged.
- When the USB device disappears, `rtl_fm` hangs instead of exiting. The stall watchdog notices that audio has stopped and restarts the pipeline, which then waits for the dongle to come back.
- When it comes back, the dongle has a new USB device number and therefore a new node under `/dev/bus/usb`. A privileged container's `/dev` is a snapshot taken when the container started, so [docker-compose.yml](docker-compose.yml) bind-mounts the host's `/dev/bus/usb` to keep it live. Without that mount, the service creates the missing node itself, which needs `privileged: true`.
- Recovery is fully automatic: plug the dongle back in (or power the hub back up) and the service resumes, usually within 15 seconds.

### Icecast Resilience

- Icecast is optional and can come and go: [scripts/icecast_relay.py](scripts/icecast_relay.py) always keeps reading its share of the audio, so a missing, restarting or slow Icecast server never stalls SAME decoding.
- If `ffmpeg` exits (Icecast unreachable, restarted, wrong password) or stops accepting audio for 30s, the relay discards audio and restarts `ffmpeg` with backoff (2s → 60s max). The rest of the pipeline keeps running.

### Home Assistant Resilience

- If HA is unreachable when a message is decoded, the handler retries 5 times with exponential backoff (about 30 seconds in all). If every try fails, that message is logged and dropped; it is not sent again later.
- Failures are logged but don't crash the pipeline.
- Duplicate SAME headers (each transmission is sent 3 times) are suppressed within a 60-second window.

### Signal Quality

- The signal monitor analyzes audio RMS levels every `SIGNAL_CHECK_INTERVAL` seconds (default 10).
- Reports `good`, `noise`, `no_signal`, or `unknown`.
- Status is included in every HA event (`signal_status`).
- The stream continues regardless of signal quality.

## SAME Code Resolution

All SAME codes are resolved to human-readable text at decode time:

- **Event codes** → Full descriptions (e.g., `TOR` → `"Tornado Warning"`)
- **Location codes** → County and state names (e.g., `029095` → `"Jackson County, Missouri"`); a leading non-zero digit becomes a `"Part of …"` prefix.
- **Originator codes** → Full names (e.g., `WXR` → `"National Weather Service"`)
- **Timestamps** → ISO 8601 format (UTC)
- **Purge times** → Used to calculate expiration timestamps

All lookup tables ([data/event_codes.json](data/event_codes.json), [data/originator_codes.json](data/originator_codes.json), [data/fips_codes.json](data/fips_codes.json)) are embedded in the Docker image at build time. No internet access is required.

## Testing the Decoder

A self-test script is included:

```bash
# Synthetic test: generate a SAME tone in-process and verify multimon-ng decodes it
docker compose exec ha-noaa_weather-radio python3 /app/scripts/same_test.py

# Live capture: requires the main pipeline to be stopped (the SDR is a single-consumer device)
docker compose stop ha-noaa_weather-radio
docker compose run --rm ha-noaa_weather-radio python3 /app/scripts/same_test.py --live 30
```

Required Weekly Tests (RWT) are broadcast on most NOAA channels and are an excellent live target.

## Troubleshooting

### No audio in Icecast

- Check that the RTL-SDR dongle is connected: `docker compose logs | grep "RTL-SDR"`
- Verify the frequency is correct for your location
- Check Icecast server is running and reachable
- Look for `[ffmpeg]` connection errors in the logs

### No SAME alerts decoding

- SAME alerts are relatively infrequent — the service may run for hours without one.
- Check signal quality: `docker compose logs | grep signal_monitor`
- Verify multimon-ng is producing output: `docker compose logs | grep multimon-ng`
- Run the synthetic decode self-test (see [Testing the Decoder](#testing-the-decoder)).
- Required Weekly Tests (RWT) happen every week and are good for verifying end-to-end decoding.

### High CPU usage

- The default settings (32 kbps CBR, mono, 22050 Hz) are optimized for low CPU.
- If CPU is still high, check for repeated pipeline restarts in the logs.

### SDR device not found

- The supervisor logs why it is waiting: `docker compose logs | grep supervisor`.
- List what the container can see: `docker compose exec ha-noaa_weather-radio python3 /app/scripts/sdr_device.py list`.
- On the host, check `lsusb` for the RTL-SDR device.
- The container uses `privileged: true` for USB access, and needs the `/dev/bus/usb` bind mount from [docker-compose.yml](docker-compose.yml) to reconnect after the dongle is unplugged or power-cycled.
- "device busy" means another program (or another container) has the dongle open.
- The kernel DVB driver (`dvb_usb_rtl28xxu`) can grab the device. Blacklist it **on the host** (`echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf`) if `rtl_fm` reports that the kernel driver is active.
- If using multiple SDR dongles, set `RTL_SDR_SERIAL` (see [Selecting the SDR by Serial Number](#selecting-the-sdr-by-serial-number)).

## License

Released under the [MIT License](LICENSE).
