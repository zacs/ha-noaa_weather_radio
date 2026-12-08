#!/usr/bin/env python3
"""
SAME/EAS decode test for NOAA Weather Radio.

Two modes:
  1. Synthetic test (default): Generates a SAME tone and verifies multimon-ng decodes it.
  2. Live capture (--live N): Records N seconds of live SDR audio and tests decoding.

Usage:
    docker compose exec ha-noaa_weather-radio python3 /app/scripts/same_test.py
    docker compose exec ha-noaa_weather-radio python3 /app/scripts/same_test.py --live 30
"""

import math
import os
import struct
import subprocess
import sys
import tempfile

SAMPLE_RATE = 22050
MARK_FREQ = 2083.3   # Hz
SPACE_FREQ = 1562.5   # Hz
BAUD_RATE = 520.83    # bits per second
SAMPLES_PER_BIT = SAMPLE_RATE / BAUD_RATE  # ~42.336
AMPLITUDE = 16000

# A realistic SAME header (Required Weekly Test from NWS for King County, WA)
TEST_MESSAGE = "ZCZC-WXR-RWT-053033+0030-0751430-KSEW/NWS-"


def generate_afsk(byte_sequence):
    """Generate AFSK audio with continuous phase for a sequence of bytes (LSB first)."""
    samples = []
    phase = 0.0
    for byte_val in byte_sequence:
        for bit_pos in range(8):
            bit = (byte_val >> bit_pos) & 1
            freq = MARK_FREQ if bit == 1 else SPACE_FREQ
            n_samples = int(SAMPLES_PER_BIT)
            for _ in range(n_samples):
                samples.append(int(AMPLITUDE * math.sin(phase)))
                phase += 2 * math.pi * freq / SAMPLE_RATE
            phase %= 2 * math.pi
    return samples


def generate_same_burst(message):
    """Generate one SAME burst: preamble + message."""
    byte_seq = [0xAB] * 16 + [ord(c) for c in message]
    return generate_afsk(byte_seq)


def generate_test_audio(message):
    """Generate full SAME transmission: 3 bursts with 1s silence between."""
    samples = []
    silence = [0] * SAMPLE_RATE  # 1 second

    samples.extend(silence)
    for i in range(3):
        samples.extend(generate_same_burst(message))
        samples.extend(silence)

    return struct.pack(f"<{len(samples)}h", *samples)


def run_synthetic_test():
    """Generate synthetic SAME tone and verify multimon-ng decodes it."""
    print(f"Generating SAME test tone: {TEST_MESSAGE}")
    audio = generate_test_audio(TEST_MESSAGE)
    print(f"Audio: {len(audio)} bytes, {len(audio) / 2 / SAMPLE_RATE:.1f}s")

    print("\n--- Synthetic test: multimon-ng raw decode ---")
    proc = subprocess.run(
        ["stdbuf", "-oL", "multimon-ng", "-t", "raw", "-a", "EAS", "-"],
        input=audio,
        capture_output=True,
        timeout=15,
    )
    stdout = proc.stdout.decode().strip()

    eas_lines = [l for l in stdout.splitlines() if l.startswith("EAS:")]
    if eas_lines:
        print(f"PASS — decoded {len(eas_lines)} message(s):")
        for line in eas_lines:
            print(f"  {line}")
    else:
        print("FAIL — no EAS output")
        if stdout:
            print(f"  stdout: {stdout[:200]}")
    return bool(eas_lines)


def run_live_test(duration):
    """Capture live audio from the running pipeline and test multimon-ng decoding.

    NOTE: The SDR is held by the running pipeline, so we cannot start a second
    rtl_fm. Instead, we read raw PCM directly from the Icecast FIFO path or
    use a brief separate SDR capture if the pipeline is stopped.
    """
    import time

    # Try to read from the icecast FIFO to grab live audio.
    # This won't work because the FIFO is already being consumed by ffmpeg.
    # Instead, capture directly from the SDR (requires stopping the pipeline first)
    # or from the signal FIFO. For safety, we'll try a separate SDR instance on
    # a different device, or note the limitation.

    # Simplest approach: stop the pipeline, capture, restart.
    # But that's disruptive. Instead, let's use a different approach:
    # Write a raw capture directly using the SDR.
    from sdr_device import READY, find_configured_device

    # Honors RTL_SDR_SERIAL (or RTL_SDR_DEVICE_INDEX), same as the service.
    status, sdr, messages = find_configured_device()
    for message in messages:
        print(message)
    if status != READY:
        print("FAIL — the configured RTL-SDR is not available "
              "(if the service is running, stop it first: docker compose stop)")
        return False
    device = str(sdr.index)
    freq = os.environ.get("NOAA_FREQ", "162.550M")
    ppm = os.environ.get("RTL_SDR_PPM", "0")
    gain = os.environ.get("RTL_SDR_GAIN", "auto")

    print(f"Capturing {duration}s of live audio from SDR device {device} @ {freq}...")
    print("NOTE: This requires the main pipeline to be stopped first:")
    print("  docker compose exec ha-noaa_weather-radio kill -STOP $(pidof rtl_fm)")
    print("  ... run this test ...")
    print("  docker compose exec ha-noaa_weather-radio kill -CONT $(pidof rtl_fm)")
    print("")
    print("Or stop the container, run rtl_fm manually, and pipe to this test.")
    print("Attempting capture anyway (will fail if SDR is in use)...\n")

    rtl_args = [
        "rtl_fm", "-d", device, "-f", freq, "-M", "fm",
        "-s", str(SAMPLE_RATE), "-E", "dc", "-l", "0", "-p", ppm,
    ]
    if gain != "auto":
        rtl_args.extend(["-g", gain])

    try:
        proc = subprocess.Popen(
            rtl_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        time.sleep(duration)
        proc.terminate()
        audio, stderr = proc.communicate(timeout=5)
    except Exception as e:
        print(f"Error capturing audio: {e}")
        print("The SDR is likely in use by the running pipeline.")
        print("Stop the container first: docker compose stop")
        return False

    if not audio or len(audio) < 1000:
        stderr_text = stderr.decode() if stderr else ""
        print(f"FAIL — no audio captured from SDR")
        if "busy" in stderr_text.lower() or "error" in stderr_text.lower():
            print(f"  SDR error: {stderr_text[:200]}")
        return False

    n_samples = len(audio) // 2
    actual_duration = n_samples / SAMPLE_RATE
    print(f"Captured {len(audio)} bytes ({actual_duration:.1f}s)")

    # Compute RMS
    if n_samples > 0:
        samples = struct.unpack(f'<{n_samples}h', audio[:n_samples * 2])
        sum_sq = sum(s * s for s in samples) / (32768.0 * 32768.0)
        rms = math.sqrt(sum_sq / n_samples)
        print(f"Audio RMS: {rms:.6f}")
        if rms < 0.002:
            print("WARNING: Very low audio level — may be no signal")
        elif rms > 0.5:
            print("WARNING: Very high audio level — possible clipping")

    # Run multimon-ng on the captured audio
    print(f"\n--- Live audio decode test ({actual_duration:.0f}s capture) ---")
    proc = subprocess.run(
        ["stdbuf", "-oL", "multimon-ng", "-t", "raw", "-a", "EAS", "-"],
        input=audio,
        capture_output=True,
        timeout=30,
    )
    stdout = proc.stdout.decode().strip()

    eas_lines = [l for l in stdout.splitlines() if l.startswith("EAS:")]
    all_lines = [l for l in stdout.splitlines() if l.strip()]

    print(f"multimon-ng output lines: {len(all_lines)}")
    for line in all_lines:
        print(f"  {line}")

    if eas_lines:
        print(f"\nPASS — decoded {len(eas_lines)} EAS message(s) from live audio!")
    else:
        print("\nNo EAS messages decoded from this capture.")
        print("This is expected if no SAME alert was being broadcast during capture.")
        print("Try capturing during a known alert broadcast window.")

    # Save the raw audio for manual analysis
    raw_path = f"/tmp/live_capture_{duration}s.raw"
    with open(raw_path, "wb") as f:
        f.write(audio)
    print(f"\nRaw audio saved to {raw_path}")
    print(f"  Manual test: multimon-ng -t raw -a EAS {raw_path}")

    return bool(eas_lines)


def main():
    if "--live" in sys.argv:
        try:
            idx = sys.argv.index("--live")
            duration = int(sys.argv[idx + 1])
        except (IndexError, ValueError):
            duration = 30
        success = run_live_test(duration)
    else:
        success = run_synthetic_test()

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
