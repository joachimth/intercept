#!/usr/bin/env python3
"""Self-test of the decoder modes on the real receiver: pager, sensors, aircraft, ships.

For each mode it does what the browser does - start, listen, stop - against
the INTERCEPT server on this machine, and checks what can be checked without
knowing what is on the air:

  * the mode starts on the receiver (the decoder is installed and accepts it),
  * it is still running at the end of the listening time,
  * the receiver is marked as in use by that mode while it runs,
  * it stops, and the receiver is free again afterwards.

What was decoded meanwhile (messages, sensors, aircraft, ships) is printed as
information: an empty band is not a fault.

    python3 tools/selftest_modes.py [--sdr-type sdrplay] [--device 0]
        [--listen 20] [--modes pager,sensor,adsb,ais] [--port 5050] [--force]

Exit code: 0 passed, 1 a fault was seen, 2 could not run, 3 skipped because
the receiver is in use (override with --force).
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from selftest_waterfall import session_cookie  # noqa: E402

# name: (start path, start body, stop path, status path, key that says "running", event stream, what a decode is called)
MODES = {
    "pager": (
        "/start",
        {"frequency": "{pager_freq}", "protocols": ["POCSAG512", "POCSAG1200", "POCSAG2400", "FLEX"]},
        "/stop",
        "/status",
        "running",
        "/stream",
        "messages",
    ),
    "sensor": (
        "/start_sensor",
        {"frequency": "433.92"},
        "/stop_sensor",
        "/sensor/status",
        "running",
        "/stream_sensor",
        "sensor readings",
    ),
    "adsb": ("/adsb/start", {}, "/adsb/stop", "/adsb/session", "tracking_active", None, "aircraft"),
    "ais": ("/ais/start", {}, "/ais/stop", "/ais/status", "process_running", None, "ship messages"),
}
DECODERS = (
    "multimon-ng",
    "rtl_433",
    "dump1090",
    "readsb",
    "AIS-catcher",
    "rx_fm",
    "rx_sdr",
    "rtl_fm",
    "soapy_iq_stream",
)


class Api:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"
        self.cookie = session_cookie()
        self.t0 = time.monotonic()

    def say(self, text: str) -> None:
        print(f"[{time.monotonic() - self.t0:6.1f} s] {text}", flush=True)

    def call(self, path: str, body: dict | None = None, timeout: float = 30.0) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method="POST" if body is not None else "GET")
        req.add_header("Cookie", self.cookie)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw, code = resp.read().decode("utf-8", "replace"), resp.status
        except urllib.error.HTTPError as exc:
            raw, code = exc.read().decode("utf-8", "replace"), exc.code
        except (urllib.error.URLError, OSError) as exc:
            return 0, {"message": str(exc)}
        try:
            parsed = json.loads(raw or "null")
        except ValueError:
            parsed = {"message": raw[:200]}
        return code, parsed if isinstance(parsed, dict) else {"data": parsed}

    def devices(self) -> list[dict]:
        code, body = self.call("/devices/status")
        return body.get("data", []) if code == 200 else []

    def count_events(self, path: str, stop: threading.Event, seen: list) -> None:
        """Count decoded events on a server-sent event stream until told to stop."""
        req = urllib.request.Request(self.base + path)
        req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                while not stop.is_set():
                    try:
                        line = resp.readline()
                    except OSError:  # the read timed out: nothing was sent, look again
                        continue
                    if not line:
                        return
                    if not line.startswith(b"data:"):
                        continue
                    try:
                        msg = json.loads(line[5:].decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    kind = msg.get("type") if isinstance(msg, dict) else None
                    if kind in ("keepalive", "status", "info", "scope", "raw", "error"):
                        if kind == "error":
                            seen.append(("error", str(msg.get("text") or msg.get("message") or msg)[:160]))
                        continue
                    seen.append(("event", json.dumps(msg)[:160]))
        except (urllib.error.URLError, OSError):
            return


def decoder_processes() -> list[str]:
    out = subprocess.run(["ps", "-eo", "pcpu,rss,etime,args"], capture_output=True, text=True).stdout
    return [line.strip()[:150] for line in out.splitlines() if any(f"{d}" in line for d in DECODERS)]


def test_mode(api: Api, name: str, args) -> tuple[str, str]:
    """Returns (verdict, one line of detail); verdict is 'ok', 'fault' or 'missing'."""
    start_path, start_body, stop_path, status_path, running_key, stream, noun = MODES[name]
    body = {k: (v.format(pager_freq=args.pager_freq) if isinstance(v, str) else v) for k, v in start_body.items()}
    body.update({"sdr_type": args.sdr_type, "device": args.device, "gain": str(args.gain)})
    key = f"{args.sdr_type}:{args.device}"
    api.say(f"--- {name}: start {json.dumps(body)}")
    began = time.monotonic()
    code, resp = api.call(start_path, body, timeout=90)
    took = time.monotonic() - began
    if code != 200 or resp.get("status") not in ("started", "already_running"):
        message = str(resp.get("message") or resp)[:200]
        api.say(f"{name}: start refused (HTTP {code}): {message}")
        api.call(stop_path, {})
        if resp.get("error_type") == "TOOL_MISSING" or "not found" in message:
            return "missing", f"decoder not installed: {message}"
        return "fault", f"did not start (HTTP {code}): {message}"
    api.say(f"{name}: started after {took:.1f} s")

    stop, seen = threading.Event(), []
    if stream:
        threading.Thread(target=api.count_events, args=(stream, stop, seen), daemon=True).start()
    faults: list[str] = []
    used_by, died_at, last = None, None, {}
    end = time.monotonic() + args.listen
    while time.monotonic() < end:
        time.sleep(2)
        code, last = api.call(status_path)
        if code != 200 or not last.get(running_key):
            died_at = time.monotonic() - began
            break
        for d in api.devices():
            if f"{d.get('sdr_type')}:{d.get('index')}" == key and d.get("in_use"):
                used_by = d.get("used_by")
    stop.set()
    if died_at is not None:
        faults.append(f"stopped by itself after {died_at:.0f} s")
    elif not used_by:
        faults.append("the receiver was never marked as in use")
    for line in decoder_processes():
        api.say(f"{name}: process {line}")

    # What was heard - information only.
    if name == "adsb":
        code, air = api.call("/adsb/aircraft")
        heard = air.get("count", 0) if code == 200 else 0
    elif name == "ais":
        heard = last.get("messages_received", 0) or 0
        if last.get("vessel_count"):
            noun = f"ship messages ({last['vessel_count']} ships)"
    else:
        heard = sum(1 for kind, _ in seen if kind == "event")
        for kind, text in seen[:3]:
            api.say(f"{name}: {kind}: {text}")
    for kind, text in seen:
        if kind == "error":
            faults.append(f"the decoder reported: {text}")
            break

    code, resp = api.call(stop_path, {}, timeout=30)
    if code != 200:
        faults.append(f"stop was refused (HTTP {code}: {str(resp.get('message'))[:120]})")
    freed = None
    began = time.monotonic()
    while time.monotonic() - began < 10:
        if not any(d.get("in_use") for d in api.devices() if f"{d.get('sdr_type')}:{d.get('index')}" == key):
            freed = time.monotonic() - began
            break
        time.sleep(0.5)
    if freed is None:
        faults.append("the receiver was still in use 10 s after stop")
    time.sleep(1.5)  # the receiver needs a moment before the next program opens it
    detail = f"started in {took:.1f} s, ran {args.listen:.0f} s as '{used_by}', {heard} {noun}, " + (
        f"receiver free {freed:.1f} s after stop" if freed is not None else "receiver not freed"
    )
    if faults:
        api.say(f"{name}: FAULT - " + "; ".join(faults))
        return "fault", "; ".join(faults) + f" ({detail})"
    api.say(f"{name}: ok - {detail}")
    return "ok", detail


def run(args) -> int:
    api = Api(args.port)
    print(f"=== decoder mode self-test {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
    devices = api.devices()
    if not devices:
        code, body = api.call("/devices/status")
        if code != 200:
            print(f"CANNOT RUN: the server does not answer on port {args.port}: HTTP {code} {body.get('message', '')}")
            return 2
    for d in devices:
        print(
            f"device: {d.get('sdr_type')}:{d.get('index')} {d.get('name', '')} in_use={d.get('in_use')} used_by={d.get('used_by')}"
        )
    if not any(d.get("sdr_type") == args.sdr_type and d.get("index") == args.device for d in devices):
        print(f"CANNOT RUN: no {args.sdr_type} receiver number {args.device} is connected")
        return 2
    if any(d.get("in_use") for d in devices) and not args.force:
        print("SKIPPED: a receiver is in use - not disturbing it (run with --force to test anyway)")
        return 3

    results = {}
    for name in [m.strip() for m in args.modes.split(",") if m.strip()]:
        if name not in MODES:
            print(f"unknown mode: {name}")
            continue
        try:
            results[name] = test_mode(api, name, args)
        except Exception as exc:  # one mode must not take the others with it
            results[name] = ("fault", f"{type(exc).__name__}: {exc}")
            api.call(MODES[name][2], {})

    print("\nmode     result   detail")
    for name, (verdict, detail) in results.items():
        print(f"{name:<8} {verdict.upper():<8} {detail}")
    print("\n'ok' means the mode started on the receiver, kept running and gave the receiver back;")
    print("how much it decoded depends on what is on the air and on the antenna.")
    bad = [n for n, (v, _) in results.items() if v != "ok"]
    print("\nRESULT: " + ("PASSED" if not bad else "FAULT IN " + ", ".join(bad)))
    return 0 if not bad else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--sdr-type", default="sdrplay")
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--gain", type=float, default=40)
    parser.add_argument("--listen", type=float, default=20.0, help="seconds to listen in each mode")
    parser.add_argument("--modes", default=os.environ.get("SELFTEST_MODES", "pager,sensor,adsb,ais"))
    parser.add_argument("--pager-freq", default=os.environ.get("SELFTEST_PAGER_FREQ", "169.8"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("INTERCEPT_PORT", "5050")))
    parser.add_argument("--force", action="store_true", help="run even when a receiver is in use")
    try:
        return run(parser.parse_args())
    except Exception as exc:  # the report must say why, not just end
        print(f"CANNOT RUN: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
