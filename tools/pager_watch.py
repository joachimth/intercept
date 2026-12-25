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
    count and the time of the latest message. The messages themselves are
    printed too (one ``MSG:`` line each, newest 60 at most) only when asked
    for with ``--show-messages``.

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
# Kept under instance/, which deployments keep in a volume: the log is then
# the lasting record of what was received, across restarts and new images.
LOG_FILE = "instance/pager_messages.log"
OLD_LOG_FILE = "pager_messages.log"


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


def logged(path: pathlib.Path) -> list[str]:
    """The logged pager messages, oldest first (other modes log to the same file)."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line for line in lines if line.split(" | ")[1:2] and line.split(" | ")[1].startswith(("POCSAG", "FLEX"))]


def use_lasting_log(root: pathlib.Path) -> None:
    """Make logs/ and carry over what was logged to the old place, once."""
    new, old = root / LOG_FILE, root / OLD_LOG_FILE
    new.parent.mkdir(exist_ok=True)
    if not new.exists() and old.exists():
        new.write_text(old.read_text(errors="replace"))


def report(lines: list[str], state_path: pathlib.Path, show: bool = False) -> list[str]:
    """The NEW line (and with show, the new messages) when there is news, else nothing.

    What was reported with and without the messages is kept apart, so switching
    --show-messages on sends the messages already counted once.
    """
    key = "shown" if show else "told"
    try:
        state = json.loads(state_path.read_text())
        told = int(state.get(key, 0))
    except (OSError, ValueError):
        state, told = {}, 0
    count = len(lines)
    if count < told:  # the log started over (new container)
        told = 0
    if count == told:
        return []
    state[key] = count
    state_path.write_text(json.dumps(state))
    latest = lines[-1].split(" | ", 1)[0]
    out = [f"NEW: {count - told} new pager message(s), {count} in the log, latest at {latest}"]
    if show:
        out += [f"MSG: {line[:300]}" for line in lines[told:][-60:]]
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--frequency", required=True, help="MHz, e.g. 171.3")
    parser.add_argument("--gain", default="40")
    parser.add_argument("--port", type=int, default=int(os.environ.get("INTERCEPT_PORT", "5050")))
    parser.add_argument("--state", default=str(ROOT / "instance" / "pager_watch.json"))
    parser.add_argument("--show-messages", action="store_true", help="print the new messages too")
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

    use_lasting_log(ROOT)
    if status.get("log_file") != str((ROOT / LOG_FILE).resolve()):
        call(base, cookie, "/logging", {"log_file": LOG_FILE})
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
    lines = logged(ROOT / LOG_FILE)
    print(f"state: {note}; {len(lines)} message(s) in the log")
    for line in report(lines, pathlib.Path(args.state), args.show_messages):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
