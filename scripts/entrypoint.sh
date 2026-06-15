#!/usr/bin/env bash
#
# Entrypoint / process supervisor for NOAA Weather Radio service.
#
# Manages the full pipeline:
#   rtl_fm -> tee -> [FIFO for signal monitor]
#                 -> [FIFO for SAME decoder]
#                 -> lame -> ezstream -> Icecast
#
# All processes are supervised. If any critical process exits,
# the entire pipeline is torn down and restarted with backoff.
# The SDR is retried with exponential backoff if unavailable.
#

set -uo pipefail

# ---------------------------------------------------------------------------
# Configuration (from environment)
# ---------------------------------------------------------------------------

RTL_SDR_DEVICE_INDEX="${RTL_SDR_DEVICE_INDEX:-0}"
RTL_SDR_PPM="${RTL_SDR_PPM:-0}"
RTL_SDR_GAIN="${RTL_SDR_GAIN:-auto}"
NOAA_FREQ="${NOAA_FREQ:-162.550M}"
SAMPLE_RATE="${SAMPLE_RATE:-22050}"

ICECAST_HOST="${ICECAST_HOST:-localhost}"
ICECAST_PORT="${ICECAST_PORT:-8000}"
ICECAST_MOUNT="${ICECAST_MOUNT:-/noaa}"
ICECAST_PASSWORD="${ICECAST_PASSWORD:-hackme}"
ICECAST_SOURCE_PASSWORD="${ICECAST_SOURCE_PASSWORD:-${ICECAST_PASSWORD}}"

LAME_BITRATE="${LAME_BITRATE:-32}"

# FIFOs for splitting audio
FIFO_SIGNAL="/tmp/signal_audio"
FIFO_ICECAST="/tmp/icecast_audio"
SIGNAL_STATUS_FILE="/tmp/signal_status"

# Backoff config
MAX_BACKOFF=300  # 5 minutes max
INITIAL_BACKOFF=2

# Export for child scripts
export SIGNAL_STATUS_FILE SAMPLE_RATE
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

# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

CHILD_PIDS=()
SHUTTING_DOWN=0

cleanup() {
    SHUTTING_DOWN=1
    log "Cleaning up child processes..."
    for pid in "${CHILD_PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
        fi
    done
    # Wait briefly, then force-kill stragglers
    sleep 1
    for pid in "${CHILD_PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            kill -9 "$pid" 2>/dev/null || true
        fi
    done
    CHILD_PIDS=()
    rm -f "$FIFO_SIGNAL" "$FIFO_ICECAST"
}

trap cleanup EXIT INT TERM

# ---------------------------------------------------------------------------
# SDR availability check with exponential backoff
# ---------------------------------------------------------------------------

wait_for_sdr() {
    local backoff=$INITIAL_BACKOFF
    local probe_output
    while true; do
        # Use rtl_eeprom to probe — it queries the device and exits immediately
        probe_output=$(rtl_eeprom -d "$RTL_SDR_DEVICE_INDEX" 2>&1)
        log "SDR probe output: $(echo "$probe_output" | head -5 | tr '\n' ' ')"
        if echo "$probe_output" | grep -qi "Using device"; then
            log "RTL-SDR device $RTL_SDR_DEVICE_INDEX found"
            return 0
        fi
        log_warn "RTL-SDR device $RTL_SDR_DEVICE_INDEX not found, retrying in ${backoff}s..."
        sleep "$backoff"
        backoff=$((backoff * 2))
        if (( backoff > MAX_BACKOFF )); then
            backoff=$MAX_BACKOFF
        fi
    done
}

# ---------------------------------------------------------------------------
# Icecast availability check
# ---------------------------------------------------------------------------

wait_for_icecast() {
    local backoff=$INITIAL_BACKOFF
    local max_attempts=10
    local attempt=0
    while (( attempt < max_attempts )); do
        if nc -z "$ICECAST_HOST" "$ICECAST_PORT" 2>/dev/null; then
            log "Icecast server at $ICECAST_HOST:$ICECAST_PORT is reachable"
            return 0
        fi
        log_warn "Icecast not reachable at $ICECAST_HOST:$ICECAST_PORT, retrying in ${backoff}s..."
        sleep "$backoff"
        backoff=$((backoff * 2))
        if (( backoff > 30 )); then
            backoff=30
        fi
        attempt=$((attempt + 1))
    done
    log_warn "Icecast not available after $max_attempts attempts, proceeding anyway (ezstream will retry)"
    return 0
}

# ---------------------------------------------------------------------------
# Build rtl_fm command
# ---------------------------------------------------------------------------

build_rtl_fm_args() {
    RTL_FM_ARGS=(
        -d "$RTL_SDR_DEVICE_INDEX"
        -f "$NOAA_FREQ"
        -M fm
        -s "$SAMPLE_RATE"
        -E dc
        -l 0
        -p "$RTL_SDR_PPM"
    )

    if [[ "$RTL_SDR_GAIN" != "auto" ]]; then
        RTL_FM_ARGS+=(-g "$RTL_SDR_GAIN")
    fi
}

# ---------------------------------------------------------------------------
# Run the pipeline
# ---------------------------------------------------------------------------

run_pipeline() {
    log "Starting audio pipeline..."
    log "Frequency: $NOAA_FREQ | Gain: $RTL_SDR_GAIN | PPM: $RTL_SDR_PPM"
    log "Icecast: $ICECAST_HOST:$ICECAST_PORT$ICECAST_MOUNT"

    # Create FIFOs
    rm -f "$FIFO_SIGNAL" "$FIFO_ICECAST"
    mkfifo "$FIFO_SIGNAL"
    mkfifo "$FIFO_ICECAST"

    # Start signal monitor (reads from FIFO_SIGNAL)
    /app/scripts/signal_monitor.sh &
    local signal_pid=$!
    CHILD_PIDS+=("$signal_pid")
    log "Signal monitor started (PID $signal_pid)"

    # Start Icecast encoder (reads raw PCM from FIFO, encodes MP3, streams)
    local icecast_url="icecast://source:${ICECAST_SOURCE_PASSWORD}@${ICECAST_HOST}:${ICECAST_PORT}${ICECAST_MOUNT}"
    (ffmpeg -hide_banner -loglevel warning \
        -f s16le -ar "$SAMPLE_RATE" -ac 1 -i "$FIFO_ICECAST" \
        -c:a libmp3lame -b:a "${LAME_BITRATE}k" \
        -af "lowpass=f=2122:poles=1,lowpass=f=4000" \
        -content_type audio/mpeg \
        -ice_name "NOAA Weather Radio" \
        -ice_description "NOAA Weather Radio - ${NOAA_FREQ}" \
        -ice_genre "Weather" \
        -ice_public 0 \
        -f mp3 "$icecast_url" 2>&1 | while read -r line; do
        echo "$(date -u +%Y-%m-%dT%H:%M:%S) [ffmpeg] $line" >&2
    done) &
    local icecast_pid=$!
    CHILD_PIDS+=("$icecast_pid")
    log "Icecast encoder started (PID $icecast_pid)"

    # Build rtl_fm arguments
    build_rtl_fm_args
    log "rtl_fm args: ${RTL_FM_ARGS[*]}"

    # Main pipeline: rtl_fm -> tee (signal FIFO, icecast FIFO) -> multimon-ng -> same_handler
    # multimon-ng is on tee's stdout (direct pipe, matching reference architecture)
    (rtl_fm "${RTL_FM_ARGS[@]}" 2>/dev/null | \
        tee "$FIFO_SIGNAL" "$FIFO_ICECAST" | \
        stdbuf -oL multimon-ng -t raw -a EAS - | \
        python3 -u /app/scripts/same_handler.py) &
    local main_pid=$!
    CHILD_PIDS+=("$main_pid")
    log "Main pipeline started (PID $main_pid) — rtl_fm | tee | multimon-ng | same_handler"

    # Wait for any process to exit
    while true; do
        if (( SHUTTING_DOWN )); then
            return 0
        fi

        # Check if main pipeline is still alive
        if ! kill -0 "$main_pid" 2>/dev/null; then
            log_error "Main pipeline process exited"
            return 1
        fi

        # Check if Icecast encoder is still alive
        if ! kill -0 "$icecast_pid" 2>/dev/null; then
            log_warn "Icecast encoder exited, restarting it..."
            (ffmpeg -hide_banner -loglevel warning \
                -f s16le -ar "$SAMPLE_RATE" -ac 1 -i "$FIFO_ICECAST" \
                -c:a libmp3lame -b:a "${LAME_BITRATE}k" \
                -af "lowpass=f=2122:poles=1,lowpass=f=4000" \
                -content_type audio/mpeg \
                -ice_name "NOAA Weather Radio" \
                -ice_description "NOAA Weather Radio - ${NOAA_FREQ}" \
                -ice_genre "Weather" \
                -ice_public 0 \
                -f mp3 "$icecast_url" 2>&1 | while read -r line; do
                echo "$(date -u +%Y-%m-%dT%H:%M:%S) [ffmpeg] $line" >&2
            done) &
            icecast_pid=$!
            CHILD_PIDS+=("$icecast_pid")
            log "Icecast encoder restarted (PID $icecast_pid)"
        fi

        sleep 5
    done
}

# ---------------------------------------------------------------------------
# Main loop with restart and backoff
# ---------------------------------------------------------------------------

main() {
    log "===== NOAA Weather Radio Service Starting ====="
    log "Configuration:"
    log "  SDR Device: $RTL_SDR_DEVICE_INDEX"
    log "  Frequency: $NOAA_FREQ"
    log "  Gain: $RTL_SDR_GAIN"
    log "  PPM correction: $RTL_SDR_PPM"
    log "  Sample rate: $SAMPLE_RATE"
    log "  Icecast: $ICECAST_HOST:$ICECAST_PORT$ICECAST_MOUNT"
    log "  HA URL: ${HA_URL:-not configured}"
    log "  HA Entity: ${HA_ENTITY_ID:-not configured}"

    local backoff=$INITIAL_BACKOFF

    while true; do
        if (( SHUTTING_DOWN )); then
            log "Shutdown requested, exiting main loop"
            break
        fi

        # Wait for SDR to be available
        wait_for_sdr

        # Check Icecast availability (non-blocking — we proceed anyway)
        wait_for_icecast

        # Run the pipeline
        if run_pipeline; then
            # Clean exit (shutdown signal)
            break
        fi

        # Pipeline failed — clean up and restart with backoff
        cleanup
        SHUTTING_DOWN=0  # Reset for next iteration

        log_warn "Pipeline failed, restarting in ${backoff}s..."
        sleep "$backoff"
        backoff=$((backoff * 2))
        if (( backoff > MAX_BACKOFF )); then
            backoff=$MAX_BACKOFF
        fi
    done

    log "===== NOAA Weather Radio Service Stopped ====="
}

main "$@"
