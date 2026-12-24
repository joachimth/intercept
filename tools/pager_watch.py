#!/usr/bin/env python3
"""Keep the pager decoder listening on one frequency and say when messages arrive.

Meant to be run every few minutes, inside the container, by whatever looks
after the machine:

    python3 tools/pager_watch.py --frequency 171.3

Each run
  * starts the pager decoder on that frequency when the receiver is free and
    nothing else is decoding (it never takes the receiver from another mode),
    with message logging switched on;
  * counts the messages logged so far and prints one line starting with
    ``NEW:`` when there are more than at the last report. The line holds the
    count and the time of the latest message, never the messages themselves.

Without news it prints a ``state:`` line only. Exit code 0 unless the server
cannot be reached.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from selftest_waterfall import ROOT, session_cookie  # noqa: E402

PROTOCOLS = ["POCSAG512", "POCSAG1200", "POCSAG2400", "FLEX"]


def call(base: str, cookie: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method="POST" if body is not None else "GET")
    req.add_header("Cookie", cookie)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw, code = resp.read().decode("utf-8", "replace"), resp.status
    except urllib.error.HTTPError as exc:
        raw, code = exc.read().decode("utf-8", "replace"), exc.code
    try:
        parsed = json.loads(raw or "null")
    except ValueError:
        parsed = {"message": raw[:200]}
    return code, parsed if isinstance(parsed, dict) else {"data": parsed}


def logged(path: pathlib.Path) -> tuple[int, str]:
    """Number of logged messages and the timestamp of the latest one."""
    try:
        lines = [line for line in path.read_text(errors="replace").splitlines() if " | " in line]
    except OSError:
        return 0, ""
    return len(lines), (lines[-1].split(" | ", 1)[0] if lines else "")


def report(count: int, latest: str, state_path: pathlib.Path) -> str | None:
    """The NEW line when there are more messages than at the last report, else None."""
    try:
        told = int(json.loads(state_path.read_text()).get("told", 0))
    except (OSError, ValueError):
        told = 0
    if count < told:  # the log started over (new container)
        told = 0
    if count == told:
        return None
    state_path.write_text(json.dumps({"told": count}))
    return f"NEW: {count - told} new pager message(s), {count} in the log, latest at {latest}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--frequency", required=True, help="MHz, e.g. 171.3")
    parser.add_argument("--gain", default="40")
    parser.add_argument("--port", type=int, default=int(os.environ.get("INTERCEPT_PORT", "5050")))
    parser.add_argument("--state", default=str(ROOT / "instance" / "pager_watch.json"))
    args = parser.parse_args()
    base, cookie = f"http://127.0.0.1:{args.port}", session_cookie()

    try:
        code, status = call(base, cookie, "/status")
    except (urllib.error.URLError, OSError) as exc:
        print(f"state: the server does not answer ({exc})")
        return 1
    if code != 200:
        print(f"state: the server answered {code} to /status")
        return 1

    note = "decoder already running"
    if not status.get("running"):
        _, devices = call(base, cookie, "/devices/status")
        devices = devices.get("data") or []
        busy = [d.get("used_by") for d in devices if d.get("in_use")]
        if not devices:
            note = "not started: no receiver found"
        elif busy:
            note = f"not started: the receiver is used by {busy}"
        else:
            dev = devices[0]
            call(base, cookie, "/logging", {"enabled": True})
            body = {"frequency": args.frequency, "protocols": PROTOCOLS, "gain": args.gain}
            body.update({"sdr_type": dev.get("sdr_type"), "device": dev.get("index")})
            code, resp = call(base, cookie, "/start", body)
            note = (
                f"started on {args.frequency} MHz" if code == 200 else f"start refused ({code}): {resp.get('message')}"
            )
    elif not status.get("logging"):
        call(base, cookie, "/logging", {"enabled": True})
        note += ", logging switched on"

    _, status = call(base, cookie, "/status")
    count, latest = logged(ROOT / str(status.get("log_file") or "pager_messages.log"))
    print(f"state: {note}; {count} message(s) in the log")
    news = report(count, latest, pathlib.Path(args.state))
    if news:
        print(news)
    return 0


if __name__ == "__main__":
    sys.exit(main())
