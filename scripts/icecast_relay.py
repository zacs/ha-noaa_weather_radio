#!/usr/bin/env python3
"""
Icecast relay for NOAA Weather Radio.

Reads raw 16-bit mono PCM from a FIFO (one of tee's outputs) and feeds it to
an ffmpeg process that encodes MP3 and streams it to Icecast.

This process exists for isolation. It always keeps draining the FIFO, whether
ffmpeg is running, still connecting, or stuck on a slow network, so a missing
or flaky Icecast server can never back up tee and stall SAME decoding. While
ffmpeg is down, audio is discarded and ffmpeg is restarted with backoff.

Usage: icecast_relay.py <fifo>
Configuration comes from the ICECAST_*, LAME_BITRATE, SAMPLE_RATE and
NOAA_FREQ environment variables (see entrypoint.sh).
"""

import os
import signal
import subprocess
import sys
import threading
import time

READ_SIZE = 8192
MAX_PENDING_BYTES = 256 * 1024  # ~6s of audio; beyond this, new audio is dropped
WRITE_STALL_TIMEOUT = 30  # seconds ffmpeg may refuse input before it is restarted
INITIAL_BACKOFF = 2
MAX_BACKOFF = 60
HEALTHY_RUNTIME = 60  # an ffmpeg that ran this long resets the backoff
DROP_LOG_INTERVAL = 60


def timestamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


def log(msg):
    print(f"{timestamp()} [icecast] {msg}", file=sys.stderr, flush=True)


def ffmpeg_command():
    env = os.environ
    host = env.get("ICECAST_HOST", "localhost")
    port = env.get("ICECAST_PORT", "8000")
    mount = env.get("ICECAST_MOUNT", "/noaa")
    password = env.get("ICECAST_SOURCE_PASSWORD") or env.get("ICECAST_PASSWORD", "hackme")
    freq = env.get("NOAA_FREQ", "162.550M")
    target = f"{host}:{port}{mount}"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-f", "s16le", "-ar", env.get("SAMPLE_RATE", "22050"), "-ac", "1", "-i", "pipe:0",
        "-c:a", "libmp3lame", "-b:a", f"{env.get('LAME_BITRATE', '32')}k",
        "-af", "lowpass=f=2122:poles=1,lowpass=f=4000",
        "-content_type", "audio/mpeg",
        "-ice_name", "NOAA Weather Radio",
        "-ice_description", f"NOAA Weather Radio - {freq}",
        "-ice_genre", "Weather",
        "-ice_public", "0",
        "-f", "mp3", f"icecast://source:{password}@{target}",
    ]
    return cmd, target, password


def forward_stderr(stream, secret):
    for raw in iter(stream.readline, b""):
        line = raw.decode(errors="replace").rstrip()
        if secret:
            line = line.replace(f":{secret}@", ":***@")
        if line:
            print(f"{timestamp()} [ffmpeg] {line}", file=sys.stderr, flush=True)
    stream.close()


class Encoder:
    """Owns the ffmpeg process. feed() never blocks."""

    def __init__(self):
        self.cmd, self.target, self.password = ffmpeg_command()
        self.proc = None
        self.fd = -1
        self.pending = bytearray()
        self.started_at = 0.0
        self.last_progress = 0.0
        self.backoff = INITIAL_BACKOFF
        self.next_start = 0.0
        self.dropped = 0
        self.last_drop_log = 0.0

    def _start(self):
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError as e:
            log(f"Could not start ffmpeg: {e}")
            self._schedule_restart(0.0)
            return
        self.fd = self.proc.stdin.fileno()
        os.set_blocking(self.fd, False)
        threading.Thread(
            target=forward_stderr, args=(self.proc.stderr, self.password), daemon=True
        ).start()
        self.started_at = self.last_progress = time.monotonic()
        self.pending.clear()
        log(f"Streaming to Icecast at {self.target} (ffmpeg PID {self.proc.pid})")

    def _schedule_restart(self, ran_for):
        if ran_for >= HEALTHY_RUNTIME:
            self.backoff = INITIAL_BACKOFF
        log(f"Discarding audio; retrying Icecast in {self.backoff}s (SAME decoding is unaffected)")
        self.next_start = time.monotonic() + self.backoff
        self.backoff = min(self.backoff * 2, MAX_BACKOFF)

    def _stop(self, reason):
        proc, self.proc = self.proc, None
        self.pending.clear()
        ran_for = time.monotonic() - self.started_at
        try:
            proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
        try:
            status = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            status = proc.wait()
        log(f"ffmpeg stopped after {ran_for:.0f}s ({reason}, exit status {status})")
        self._schedule_restart(ran_for)

    def feed(self, chunk):
        now = time.monotonic()
        if self.proc is not None and self.proc.poll() is not None:
            self._stop("exited")
        if self.proc is None:
            if now < self.next_start:
                return
            self._start()
            if self.proc is None:
                return

        if len(self.pending) + len(chunk) > MAX_PENDING_BYTES:
            self.dropped += len(chunk)
        else:
            self.pending += chunk

        try:
            written = os.write(self.fd, self.pending)
            if written:
                del self.pending[:written]
                self.last_progress = now
        except BlockingIOError:
            pass
        except (BrokenPipeError, OSError):
            self._stop("stopped reading audio")
            return

        if self.pending and now - self.last_progress > WRITE_STALL_TIMEOUT:
            self._stop(f"accepted no audio for {WRITE_STALL_TIMEOUT}s")
        elif self.dropped and now - self.last_drop_log >= DROP_LOG_INTERVAL:
            log(f"ffmpeg is not keeping up; dropped {self.dropped // 1024} KiB of audio")
            self.dropped = 0
            self.last_drop_log = now

    def close(self):
        if self.proc is None:
            return
        proc, self.proc = self.proc, None
        try:
            proc.stdin.close()  # EOF first: ffmpeg blocked on a read exits at once
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    encoder = Encoder()
    try:
        with open(sys.argv[1], "rb", buffering=0) as fifo:
            carry = b""
            while True:
                data = fifo.read(READ_SIZE)
                if not data:
                    log("Audio FIFO closed, exiting")
                    return 0
                # Only hand over whole 16-bit samples, so dropping or restarting
                # never shifts the byte alignment ffmpeg sees.
                data = carry + data
                usable = len(data) & ~1
                carry = data[usable:]
                if usable:
                    encoder.feed(data[:usable])
    finally:
        encoder.close()


if __name__ == "__main__":
    sys.exit(main())
