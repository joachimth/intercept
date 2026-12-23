#!/usr/bin/env python3
"""Self-test of the waterfall: start, monitor audio, retune - measured per second.

Runs against the INTERCEPT server on this machine the way the browser does
(WebSocket waterfall, /receiver/audio), but plays nothing: the audio is only
counted.  It prints a timeline of waterfall frames and audio bytes per second
around each retune, so a stall shows up as a row of zeros.

    python3 tools/selftest_waterfall.py [--sdr-type sdrplay] [--device 0]
        [--freq 100.0] [--retune 99.6] [--port 5050] [--force] [--no-modes]

Afterwards it runs tools/selftest_modes.py: pager, sensors, aircraft and ships
on the same receiver.  --busy only prints whether a receiver is in use.

Exit code: 0 passed, 1 a stall was seen, 2 could not run, 3 skipped because
the receiver is in use (override with --force).

It signs its own session cookie with the server's secret key, so it must run
as a user that can read it (inside the container, or the user running
INTERCEPT).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def session_cookie() -> str:
    """A signed 'logged in' session cookie, made with the server's own key."""
    key = os.environ.get("INTERCEPT_SECRET_KEY")
    if not key:
        key = (ROOT / "instance" / "secret.key").read_text().strip()
    from flask import Flask
    from flask.sessions import SecureCookieSessionInterface

    app = Flask("selftest")
    app.secret_key = key
    serializer = SecureCookieSessionInterface().get_signing_serializer(app)
    return "session=" + serializer.dumps({"logged_in": True})


class Bench:
    def __init__(self, args):
        self.args = args
        self.base = f"http://127.0.0.1:{args.port}"
        self.cookie = session_cookie()
        self.t0 = time.monotonic()
        self.lock = threading.Lock()
        self.frames: list[float] = []
        self.audio: list[tuple[float, int]] = []
        self.events: list[tuple[float, str]] = []
        self.ws = None
        self.audio_gen = 0
        self.token = int(time.time() * 1000)
        self.closed = False

    def now(self) -> float:
        return time.monotonic() - self.t0

    def note(self, text: str) -> None:
        with self.lock:
            self.events.append((self.now(), text))
        print(f"[{self.now():6.1f} s] {text}", flush=True)

    def http(self, path: str, body: dict | None = None, timeout: float = 15.0):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method="POST" if body is not None else "GET")
        req.add_header("Cookie", self.cookie)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "null")

    # -- waterfall -----------------------------------------------------------
    def connect(self) -> None:
        from simple_websocket import Client

        self.ws = Client.connect(f"ws://127.0.0.1:{self.args.port}/ws/waterfall", headers={"Cookie": self.cookie})
        threading.Thread(target=self._ws_reader, daemon=True).start()

    def _ws_reader(self) -> None:
        while not self.closed:
            try:
                msg = self.ws.receive(timeout=1.0)
            except Exception as exc:
                if not self.closed:
                    self.note(f"WebSocket closed: {exc}")
                return
            if msg is None:
                continue
            if isinstance(msg, (bytes, bytearray)):
                with self.lock:
                    self.frames.append(self.now())
            else:
                try:
                    data = json.loads(msg)
                except ValueError:
                    continue
                status = data.get("status")
                if status == "started":
                    self.note(
                        f"waterfall: started at {data.get('center_mhz')} MHz, sample rate {data.get('sample_rate')}"
                    )
                elif status:
                    self.note(f"waterfall: {status} {data.get('message', '')}".rstrip())

    def start(self, mhz: float) -> None:
        a = self.args
        self.note(f"-> start waterfall at {mhz} MHz")
        self.ws.send(
            json.dumps(
                {
                    "cmd": "start",
                    "center_freq_mhz": mhz,
                    "center_freq": mhz,
                    "vfo_freq_mhz": mhz,
                    "span_mhz": a.span,
                    "gain": a.gain,
                    "sdr_type": a.sdr_type,
                    "device": a.device,
                    "fft_size": 1024,
                    "fps": 25,
                    "avg_count": 4,
                    "ppm": 0,
                    "bias_t": False,
                }
            )
        )

    # -- monitor audio ---------------------------------------------------------
    def start_audio(self, mhz: float) -> None:
        a = self.args
        self.token += 1
        token = self.token
        try:
            reply = self.http(
                "/receiver/audio/start",
                {
                    "frequency": mhz,
                    "modulation": "wfm",
                    "squelch": 0,
                    "gain": a.gain,
                    "device": a.device,
                    "sdr_type": a.sdr_type,
                    "bias_t": False,
                    "request_token": token,
                },
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.note(f"audio start failed: {exc}")
            return
        self.note(f"audio: {reply.get('status')} (source {reply.get('source')}) {reply.get('message', '')}".rstrip())
        self.audio_gen += 1
        threading.Thread(target=self._audio_reader, args=(token, self.audio_gen), daemon=True).start()

    def _audio_reader(self, token: int, gen: int) -> None:
        req = urllib.request.Request(f"{self.base}/receiver/audio/stream?fresh=1&t={token}&request_token={token}")
        req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                while not self.closed and gen == self.audio_gen:
                    chunk = resp.read1(8192)
                    if not chunk:
                        break
                    with self.lock:
                        self.audio.append((self.now(), len(chunk)))
        except Exception as exc:
            if not self.closed and gen == self.audio_gen:
                self.note(f"audio stream ended: {exc}")

    # -- reporting -------------------------------------------------------------
    def wait(self, seconds: float) -> None:
        time.sleep(seconds)

    def timeline(self) -> list[tuple[int, int, int]]:
        end = int(self.now()) + 1
        rows = []
        with self.lock:
            for sec in range(end):
                frames = sum(1 for t in self.frames if sec <= t < sec + 1)
                audio = sum(n for t, n in self.audio if sec <= t < sec + 1)
                rows.append((sec, frames, audio))
        return rows


def run(args) -> int:
    bench = Bench(args)
    print(f"=== waterfall self-test {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
    print(f"receiver: {args.sdr_type} device {args.device}, {args.freq} MHz -> {args.retune} MHz, span {args.span} MHz")
    try:
        devices = bench.http("/devices/status")
    except Exception as exc:
        print(f"CANNOT RUN: the server does not answer on port {args.port}: {exc}")
        return 2
    for d in devices or []:
        print(
            f"device: {d.get('sdr_type')}:{d.get('index')} {d.get('name', '')} in_use={d.get('in_use')} used_by={d.get('used_by')}"
        )
    busy = [d for d in devices or [] if d.get("in_use")]
    if busy and not args.force:
        print("SKIPPED: a receiver is in use - not disturbing it (run with --force to test anyway)")
        return 3

    marks: list[tuple[float, str]] = []
    try:
        bench.connect()
        bench.start(args.freq)
        marks.append((bench.now(), f"start {args.freq}"))
        bench.wait(8)
        bench.start_audio(args.freq)
        bench.wait(6)
        # The browser's order on a frequency change: waterfall first, then audio.
        bench.start(args.retune)
        marks.append((bench.now(), f"retune {args.retune}"))
        bench.start_audio(args.retune)
        bench.wait(args.watch)
        for i in range(args.hops):
            mhz = round(args.freq + 0.2 * ((i % 5) - 2), 3)
            bench.start(mhz)
            marks.append((bench.now(), f"retune {mhz}"))
            bench.start_audio(mhz)
            bench.wait(1.5)
        bench.wait(8)
    finally:
        bench.closed = True
        try:
            bench.http("/receiver/audio/stop", {})
        except Exception:
            pass
        try:
            bench.ws.send(json.dumps({"cmd": "stop"}))
            time.sleep(1.0)
            bench.ws.close()
        except Exception:
            pass

    rows = bench.timeline()
    print("\nsecond  frames  audio-bytes")
    for sec, frames, audio in rows:
        here = "; ".join(text for t, text in marks if sec <= t < sec + 1)
        print(f"{sec:6d}  {frames:6d}  {audio:11d}  {'<- ' + here if here else ''}")

    # A stall: three whole seconds in a row without a frame, later than five
    # seconds after the first start (a slow device may take that long).
    stalled_frames = stalled_audio = 0
    run_f = run_a = 0
    audio_from = next((t for t, _ in bench.audio), None)
    for sec, frames, audio in rows[5:-1]:
        run_f = run_f + 1 if frames == 0 else 0
        stalled_frames = max(stalled_frames, run_f)
        if audio_from is not None and sec > audio_from + 2:
            run_a = run_a + 1 if audio == 0 else 0
            stalled_audio = max(stalled_audio, run_a)
    print(
        f"\nlongest gap: waterfall {stalled_frames} s, audio {stalled_audio} s"
        f"   frames in all: {len(bench.frames)}, audio bytes in all: {sum(n for _, n in bench.audio)}"
    )

    print("\nprocesses:")
    with_ps = subprocess.run(["ps", "-eo", "pid,pcpu,rss,etime,args"], capture_output=True, text=True)
    for line in with_ps.stdout.splitlines():
        if any(word in line for word in ("soapy_iq_stream", "rx_sdr", "rx_fm", "rtl_", "sdrplay_apiService")):
            print("  " + line[:160])

    ok = stalled_frames < 3 and stalled_audio < 3 and bench.frames
    print("\nRESULT: " + ("PASSED" if ok else "STALL SEEN"))
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--sdr-type", default="sdrplay")
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--freq", type=float, default=100.0)
    parser.add_argument("--retune", type=float, default=99.6)
    parser.add_argument("--span", type=float, default=2.0)
    parser.add_argument("--gain", type=float, default=40)
    parser.add_argument("--port", type=int, default=int(os.environ.get("INTERCEPT_PORT", "5050")))
    parser.add_argument("--watch", type=float, default=20.0, help="seconds to watch after the first retune")
    parser.add_argument("--hops", type=int, default=6, help="quick retunes at the end")
    parser.add_argument("--force", action="store_true", help="run even when a receiver is in use")
    parser.add_argument("--busy", action="store_true", help="only print busy/free: is a receiver in use right now?")
    parser.add_argument("--no-modes", action="store_true", help="skip the decoder modes (tools/selftest_modes.py)")
    args = parser.parse_args()
    if args.busy:
        try:
            print("busy" if any(d.get("in_use") for d in Bench(args).http("/devices/status") or []) else "free")
        except Exception:
            print("unknown")
        return 0
    try:
        rc = run(args)
        if rc in (0, 1) and not args.no_modes:
            # The waterfall is one user of the receiver; the decoder modes are the others.
            import selftest_modes

            # The server gives the receiver back a moment after the stop: the
            # capture process is ended first.  Longer than 20 s is a fault.
            bench, asked = Bench(args), time.time()
            while time.time() - asked < 20 and any(d.get("in_use") for d in bench.http("/devices/status") or []):
                time.sleep(0.5)
            still = [d.get("used_by") for d in bench.http("/devices/status") or [] if d.get("in_use")]
            if still:
                print(f"\nFAULT: the receiver is still held by {still} 20 s after the waterfall was stopped")
                rc = 1
            else:
                print(f"\nreceiver given back {time.time() - asked:.1f} s after the waterfall test")
            print()
            modes_rc = selftest_modes.run(
                argparse.Namespace(
                    sdr_type=args.sdr_type,
                    device=args.device,
                    gain=args.gain,
                    port=args.port,
                    force=args.force,
                    listen=float(os.environ.get("SELFTEST_MODE_SECONDS", "20")),
                    modes=os.environ.get("SELFTEST_MODES", "pager,sensor,adsb,ais"),
                    pager_freq=os.environ.get("SELFTEST_PAGER_FREQ", "169.8"),
                )
            )
            rc = rc or (1 if modes_rc else 0)
        return rc
    except Exception as exc:  # the report must say why, not just end
        print(f"CANNOT RUN: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
