#!/usr/bin/env bash
#
# Entrypoint / process supervisor for NOAA Weather Radio service.
#
# The pipeline:
#
#   rtl_fm -> tee -+-> FIFO -> signal_monitor.sh   (signal level + audio heartbeat)
#                  +-> FIFO -> icecast_relay.py -> ffmpeg -> Icecast
#                  +-> multimon-ng -> same_handler.py -> Home Assistant
#
# runs in its own session/process group, so it is always started and torn
# down as one unit and never leaves a stray rtl_fm holding the dongle.
#
# The supervisor:
#   - waits until the configured RTL-SDR (by serial or index) is on the USB
#     bus AND can actually be opened before starting rtl_fm;
#   - restarts the pipeline if any part of it exits, or if no audio has
#     arrived for SDR_STALL_TIMEOUT seconds (rtl_fm hangs, rather than exits,
#     when its USB device disappears);
#   - backs off between restarts, and resets the backoff once the pipeline
#     has run healthily.
#
# Icecast problems never take SAME decoding down: icecast_relay.py keeps
# draining its FIFO and restarts ffmpeg on its own.
#

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"

# ---------------------------------------------------------------------------
# Configuration (from environment)
# ---------------------------------------------------------------------------

RTL_SDR_SERIAL="${RTL_SDR_SERIAL:-}"
RTL_SDR_DEVICE_INDEX="${RTL_SDR_DEVICE_INDEX:-0}"
RTL_SDR_PPM="${RTL_SDR_PPM:-0}"
RTL_SDR_GAIN="${RTL_SDR_GAIN:-auto}"
NOAA_FREQ="${NOAA_FREQ:-162.550M}"
SAMPLE_RATE="${SAMPLE_RATE:-22050}"
SDR_STALL_TIMEOUT="${SDR_STALL_TIMEOUT:-30}"

ICECAST_HOST="${ICECAST_HOST:-localhost}"
ICECAST_PORT="${ICECAST_PORT:-8000}"
ICECAST_MOUNT="${ICECAST_MOUNT:-/noaa}"
ICECAST_PASSWORD="${ICECAST_PASSWORD:-hackme}"
ICECAST_SOURCE_PASSWORD="${ICECAST_SOURCE_PASSWORD:-${ICECAST_PASSWORD}}"

LAME_BITRATE="${LAME_BITRATE:-32}"

# FIFOs for splitting audio, and files shared with child processes
FIFO_SIGNAL="/tmp/signal_audio"
FIFO_ICECAST="/tmp/icecast_audio"
SIGNAL_STATUS_FILE="/tmp/signal_status"
AUDIO_HEARTBEAT_FILE="/tmp/audio_heartbeat"
SDR_PROBE_LOG="/tmp/sdr_probe.log"

# Backoff config (seconds)
INITIAL_BACKOFF=2
MAX_BACKOFF=60          # between pipeline restarts
SDR_PROBE_MAX_DELAY=15  # between checks for the SDR while it is missing
HEALTHY_RUNTIME=60      # a pipeline that ran this long resets the backoff
STATUS_LOG_INTERVAL=300 # repeat an unchanged "still waiting" message this often

# Export for child scripts
export SIGNAL_STATUS_FILE AUDIO_HEARTBEAT_FILE SAMPLE_RATE NOAA_FREQ
export ICECAST_HOST ICECAST_PORT ICECAST_MOUNT ICECAST_SOURCE_PASSWORD LAME_BITRATE
export SIGNAL_FIFO="$FIFO_SIGNAL"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%S) [supervisor] INFO $*" >&2
}

log_error() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%S) [supervisor] ERROR $*" >&2
}

log_warn() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%S) [supervisor] WARN $*" >&2
}

# Prefix each line of stdin with a timestamp and tag, and send it to the log.
log_stream() {
    local tag=$1 line
    while IFS= read -r line; do
        echo "$(date -u +%Y-%m-%dT%H:%M:%S) [$tag] $line" >&2
    done
}

# ---------------------------------------------------------------------------
# The pipeline itself. Runs as `entrypoint.sh __pipeline <device-index>` in
# its own session (see start_pipeline). Exits as soon as any part of it does.
# ---------------------------------------------------------------------------

run_pipeline_group() {
    local device_index=$1

    rm -f "$FIFO_SIGNAL" "$FIFO_ICECAST"
    mkfifo "$FIFO_SIGNAL" "$FIFO_ICECAST"

    "$SCRIPT_DIR/signal_monitor.sh" &
    local signal_pid=$!

    python3 -u "$SCRIPT_DIR/icecast_relay.py" "$FIFO_ICECAST" &
    local relay_pid=$!

    local rtl_fm_args=(
        -d "$device_index"
        -f "$NOAA_FREQ"
        -M fm
        -s "$SAMPLE_RATE"
        -E dc
        -l 0
        -p "$RTL_SDR_PPM"
    )
    if [[ "$RTL_SDR_GAIN" != "auto" ]]; then
        rtl_fm_args+=(-g "$RTL_SDR_GAIN")
    fi
    log "rtl_fm args: ${rtl_fm_args[*]}"

    # Main pipeline: rtl_fm -> tee (signal FIFO, icecast FIFO) -> multimon-ng -> same_handler
    rtl_fm "${rtl_fm_args[@]}" 2> >(log_stream rtl_fm >/dev/null) | \
        tee "$FIFO_SIGNAL" "$FIFO_ICECAST" | \
        stdbuf -oL multimon-ng -t raw -a EAS - | \
        python3 -u "$SCRIPT_DIR/same_handler.py" &
    local decoder_pid=$!

    local exited_pid="" status name
    wait -n -p exited_pid
    status=$?
    case "$exited_pid" in
        "$signal_pid") name="Signal monitor" ;;
        "$relay_pid") name="Icecast relay" ;;
        "$decoder_pid") name="Decoder (rtl_fm | tee | multimon-ng | same_handler)" ;;
        *) name="Pipeline process ${exited_pid:-?}" ;;
    esac
    log_error "$name exited with status $status"
    exit 1
}

if [[ "${1:-}" == "__pipeline" ]]; then
    run_pipeline_group "$2"
elif (( $# > 0 )); then
    # `docker compose run --rm <service> <command...>`: run that instead of the
    # service, e.g. rtl_eeprom or /app/scripts/same_test.py --live 30.
    exec "$@"
fi

# ---------------------------------------------------------------------------
# Supervisor state and helpers
# ---------------------------------------------------------------------------

PIPELINE_PID=""     # also the pipeline's process group ID
SDR_INDEX=""
SHUTTING_DOWN=0

# Sleep that returns early when SIGTERM/SIGINT arrives.
nap() {
    sleep "$1" &
    local pid=$!
    wait "$pid" 2>/dev/null
    kill "$pid" 2>/dev/null
    return 0
}

start_pipeline() {
    touch "$AUDIO_HEARTBEAT_FILE"   # grace period starts now
    setsid "$SELF" __pipeline "$1" &
    PIPELINE_PID=$!
    log "Pipeline started on RTL-SDR #$1 (process group $PIPELINE_PID)"
}

stop_pipeline() {
    [[ -n "$PIPELINE_PID" ]] || return 0
    local pgid=$PIPELINE_PID i
    PIPELINE_PID=""

    kill -TERM -- "-$pgid" 2>/dev/null
    for (( i = 0; i < 20; i++ )); do
        pgrep -g "$pgid" >/dev/null || break
        sleep 0.25
    done
    if pgrep -g "$pgid" >/dev/null; then
        log_warn "Pipeline did not stop within 5s, killing it"
        kill -KILL -- "-$pgid" 2>/dev/null
    fi
    wait "$pgid" 2>/dev/null
    rm -f "$FIFO_SIGNAL" "$FIFO_ICECAST"
}

# Seconds since audio last arrived from rtl_fm.
audio_age() {
    local mtime
    mtime=$(stat -c %Y "$AUDIO_HEARTBEAT_FILE" 2>/dev/null) || { echo 999999; return; }
    echo $(( $(date +%s) - mtime ))
}

# ---------------------------------------------------------------------------
# SDR availability check with exponential backoff
# ---------------------------------------------------------------------------

# Blocks until the configured SDR can be opened, then sets SDR_INDEX to its
# current device index. Returns non-zero only on shutdown.
wait_for_sdr() {
    local delay=$INITIAL_BACKOFF index status message last_message="" last_logged=0 line

    while (( ! SHUTTING_DOWN )); do
        index=$(python3 "$SCRIPT_DIR/sdr_device.py" resolve 2>"$SDR_PROBE_LOG")
        status=$?
        message=$(<"$SDR_PROBE_LOG")

        if (( status == 0 )); then
            while IFS= read -r line; do log "$line"; done <<< "$message"
            SDR_INDEX=$index
            return 0
        fi

        # Log the problem when it changes, then only every few minutes.
        if [[ "$message" != "$last_message" ]] || (( SECONDS - last_logged >= STATUS_LOG_INTERVAL )); then
            while IFS= read -r line; do log_warn "$line"; done <<< "$message"
            log_warn "Waiting for the RTL-SDR (checking every ${SDR_PROBE_MAX_DELAY}s or sooner)..."
            last_message=$message
            last_logged=$SECONDS
        fi

        nap "$delay"
        delay=$(( delay * 2 > SDR_PROBE_MAX_DELAY ? SDR_PROBE_MAX_DELAY : delay * 2 ))
    done
    return 1
}

# Returns when the pipeline has exited or stalled, or on shutdown.
supervise_pipeline() {
    local age
    while (( ! SHUTTING_DOWN )); do
        nap 5
        (( SHUTTING_DOWN )) && return

        if ! kill -0 "$PIPELINE_PID" 2>/dev/null; then
            log_error "Pipeline exited"
            return
        fi

        age=$(audio_age)
        if (( age >= SDR_STALL_TIMEOUT )); then
            log_error "No audio from rtl_fm for ${age}s; the SDR was probably unplugged or reset"
            return
        fi
    done
}

# ---------------------------------------------------------------------------
# Main loop with restart and backoff
# ---------------------------------------------------------------------------

main() {
    log "===== NOAA Weather Radio Service Starting ====="
    log "Configuration:"
    if [[ -n "$RTL_SDR_SERIAL" ]]; then
        log "  SDR: serial $RTL_SDR_SERIAL"
    else
        log "  SDR: device index $RTL_SDR_DEVICE_INDEX"
    fi
    log "  Frequency: $NOAA_FREQ"
    log "  Gain: $RTL_SDR_GAIN"
    log "  PPM correction: $RTL_SDR_PPM"
    log "  Sample rate: $SAMPLE_RATE"
    log "  Stall timeout: ${SDR_STALL_TIMEOUT}s"
    log "  Icecast: $ICECAST_HOST:$ICECAST_PORT$ICECAST_MOUNT"
    log "  HA URL: ${HA_URL:-not configured}"
    log "  HA Entity: ${HA_ENTITY_ID:-not configured}"

    if ! [[ "$SDR_STALL_TIMEOUT" =~ ^[0-9]+$ ]] || (( SDR_STALL_TIMEOUT < 10 )); then
        log_warn "SDR_STALL_TIMEOUT must be a whole number of seconds >= 10; using 30"
        SDR_STALL_TIMEOUT=30
    fi

    trap 'SHUTTING_DOWN=1' INT TERM
    trap stop_pipeline EXIT

    local backoff=$INITIAL_BACKOFF started

    while (( ! SHUTTING_DOWN )); do
        wait_for_sdr || break

        start_pipeline "$SDR_INDEX"
        started=$SECONDS
        supervise_pipeline
        stop_pipeline
        (( SHUTTING_DOWN )) && break

        if (( SECONDS - started >= HEALTHY_RUNTIME )); then
            backoff=$INITIAL_BACKOFF
        fi
        log_warn "Restarting pipeline in ${backoff}s..."
        nap "$backoff"
        backoff=$(( backoff * 2 > MAX_BACKOFF ? MAX_BACKOFF : backoff * 2 ))
    done

    log "===== NOAA Weather Radio Service Stopped ====="
}

main "$@"
