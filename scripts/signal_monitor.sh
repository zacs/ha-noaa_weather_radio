#!/usr/bin/env bash
#
# Signal quality monitor for NOAA Weather Radio.
#
# Continuously reads raw PCM audio from a named pipe (FIFO) and
# periodically analyzes audio levels. Writes signal status to a
# shared file that same_handler.py reads.
#
# IMPORTANT: This script must continuously consume data from the
# FIFO to prevent blocking the tee/pipeline. It reads all data
# but only analyzes periodic samples.
#
# It also touches AUDIO_HEARTBEAT_FILE whenever audio arrives. The
# supervisor uses that to spot a stalled rtl_fm (which hangs rather
# than exits when its USB device disappears).
#

set -uo pipefail

SIGNAL_STATUS_FILE="${SIGNAL_STATUS_FILE:-/tmp/signal_status}"
SIGNAL_FIFO="${SIGNAL_FIFO:-/tmp/signal_audio}"
CHECK_INTERVAL="${SIGNAL_CHECK_INTERVAL:-10}"
SAMPLE_RATE="${SAMPLE_RATE:-22050}"
AUDIO_HEARTBEAT_FILE="${AUDIO_HEARTBEAT_FILE:-/tmp/audio_heartbeat}"

log() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%S) [signal_monitor] $*" >&2
}

echo "unknown" > "$SIGNAL_STATUS_FILE"
log "Signal monitor started, reading from $SIGNAL_FIFO"

# Continuously read from the FIFO using sox, which outputs stats
# for each chunk. sox -t raw ... - -n stat processes data and
# outputs to stderr. We use the 'trim' and 'repeat' effects to
# analyze in chunks.
#
# Strategy: pipe the FIFO through sox in a way that consumes
# continuously. We use a small Python helper for continuous
# RMS analysis since sox stat blocks until EOF.

exec python3 -u - "$SIGNAL_FIFO" "$SIGNAL_STATUS_FILE" "$SAMPLE_RATE" "$CHECK_INTERVAL" "$AUDIO_HEARTBEAT_FILE" << 'PYEOF'
import sys
import struct
import math
import time
import os

fifo_path = sys.argv[1]
status_file = sys.argv[2]
sample_rate = int(sys.argv[3])
check_interval = int(sys.argv[4])
heartbeat_file = sys.argv[5]

def log(msg):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    print(f"{ts} [signal_monitor] {msg}", file=sys.stderr, flush=True)

def write_status(status):
    try:
        with open(status_file, 'w') as f:
            f.write(status)
    except Exception:
        pass

last_heartbeat = 0.0

def heartbeat():
    """Record that audio is flowing (at most once a second)."""
    global last_heartbeat
    now = time.monotonic()
    if now - last_heartbeat < 1:
        return
    last_heartbeat = now
    try:
        with open(heartbeat_file, 'a'):
            os.utime(heartbeat_file, None)
    except Exception:
        pass

prev_status = "unknown"
write_status(prev_status)

while True:
    try:
        with open(fifo_path, 'rb') as fifo:
            log("Connected to audio FIFO")
            # Analyze in chunks of check_interval seconds
            chunk_samples = sample_rate * check_interval
            chunk_bytes = chunk_samples * 2  # 16-bit = 2 bytes

            while True:
                data = b''
                while len(data) < chunk_bytes:
                    # read1: return whatever has arrived, so the heartbeat stays fresh
                    block = fifo.read1(chunk_bytes - len(data))
                    if not block:
                        raise IOError("FIFO closed")
                    data += block
                    heartbeat()

                # Calculate RMS using bulk unpack
                n_samples = len(data) // 2
                if n_samples == 0:
                    continue

                samples = struct.unpack(f'<{n_samples}h', data[:n_samples * 2])
                sum_sq = sum(s * s for s in samples) / (32768.0 * 32768.0)
                rms = math.sqrt(sum_sq / n_samples)

                if rms < 0.002:
                    status = "no_signal"
                elif rms > 0.5:
                    status = "noise"
                else:
                    status = "good"

                write_status(status)

                if status != prev_status:
                    log(f"Signal status changed: {prev_status} -> {status} (RMS: {rms:.6f})")
                    prev_status = status

    except IOError as e:
        log(f"FIFO read error: {e}, reconnecting...")
        write_status("no_signal")
        time.sleep(2)
    except Exception as e:
        log(f"Unexpected error: {e}, reconnecting...")
        write_status("unknown")
        time.sleep(2)
PYEOF
