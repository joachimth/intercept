"""Retunable I/Q capture via the bundled ``soapy_iq_stream`` helper.

``rx_sdr`` takes its frequency once, at start. Retuning the waterfall
therefore meant closing the receiver and opening it again, which costs a
second or more and, on receivers that sit behind a vendor service (SDRplay),
regularly fails because the device has not been released yet.

``soapy_iq_stream`` (``tools/soapy_iq_stream.c``) keeps the device open and
retunes on a command written to its stdin. It writes the same unsigned 8-bit
I/Q as ``rx_sdr -F CU8``, or signed 16-bit on request. It is optional: where
it is not installed the callers keep using ``rx_sdr``.
"""

from __future__ import annotations

import os
import select
import subprocess
import time
from typing import Any

from utils.dependencies import get_tool_path

HELPER_NAME = "soapy_iq_stream"

# stderr fragments that mean "the device exists but could not be opened right
# now". A receiver that was just released, or whose previous user was killed,
# can stay locked for several seconds (about six on an SDRplay RSP1B).
DEVICE_BUSY_MARKERS = (
    "soapysdrdevice_make failed",
    "failed to open sdr device",
    "usb_claim_interface",
    "resource busy",
)


def is_device_busy_error(stderr_text: str) -> bool:
    """Whether a capture tool's stderr says the device was busy or locked."""
    lowered = (stderr_text or "").lower()
    return any(marker in lowered for marker in DEVICE_BUSY_MARKERS)


def gain_argument(rx_sdr_cmd: list[str]) -> str:
    """The gain a capture command asks for, as the helper spells it.

    Empty when the command leaves the gain to the receiver.
    """
    for i, arg in enumerate(rx_sdr_cmd[:-1]):
        if arg == "-g":
            return str(rx_sdr_cmd[i + 1])
    return ""


def build_retunable_iq_command(rx_sdr_cmd: list[str], sample_bits: int = 8) -> list[str] | None:
    """Translate an ``rx_sdr`` capture command into one for the helper.

    Each SDR builder already knows its device string and how its gain is
    spelled (``IFGR=40``, ``LNA=16,VGA=20``, a plain number), so the helper
    command is derived from the command the builder produced. Returns None
    when the helper is not installed or the command is not an ``rx_sdr`` CU8
    capture, in which case the caller keeps the command it has.
    """
    if not rx_sdr_cmd or os.path.basename(rx_sdr_cmd[0]) != "rx_sdr":
        return None
    helper = get_tool_path(HELPER_NAME)
    if not helper:
        return None

    taken: dict[str, str] = {}
    bias_t = False
    args = rx_sdr_cmd[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-d", "-f", "-s", "-g", "-F") and i + 1 < len(args):
            taken[arg] = args[i + 1]
            i += 2
            continue
        if arg == "-T":
            bias_t = True
        elif arg != "-":
            return None  # an option the helper does not know: leave it to rx_sdr
        i += 1

    if taken.get("-F", "CU8").upper() != "CU8" or not all(k in taken for k in ("-d", "-f", "-s")):
        return None

    cmd = [helper, "-d", taken["-d"], "-f", taken["-f"], "-s", taken["-s"]]
    if "-g" in taken:
        cmd.extend(["-g", taken["-g"]])
    if bias_t:
        cmd.append("-T")
    if sample_bits == 16:
        cmd.extend(["-b", "16"])
    return cmd


def set_gain(process: Any, gain: str) -> bool:
    """Ask a running helper to change gain. Empty means automatic."""
    if process is None or process.poll() is not None or process.stdin is None:
        return False
    try:
        process.stdin.write(f"G {gain or 'auto'}\n".encode())
        process.stdin.flush()
    except (OSError, ValueError):
        return False
    return True


def retune(process: Any, frequency_mhz: float) -> bool:
    """Ask a running helper to move to a new centre frequency."""
    if process is None or process.poll() is not None or process.stdin is None:
        return False
    try:
        process.stdin.write(f"F {int(frequency_mhz * 1e6)}\n".encode())
        process.stdin.flush()
    except (OSError, ValueError):
        return False
    return True


def wait_for_first_samples(process: subprocess.Popen, timeout: float = 3.0, fallback_delay: float = 0.3) -> bool:
    """Wait until a capture process produces data or exits.

    Returns False if it exited. A process that is still running when the
    timeout passes is taken to have started; slow devices get the benefit of
    the doubt, as before.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            ready, _, _ = select.select([process.stdout], [], [], 0.05)
        except (TypeError, ValueError, OSError):
            # Not a real pipe (tests, odd platforms): fall back to a short wait.
            time.sleep(fallback_delay)
            return process.poll() is None
        if ready:
            # A pipe is also "readable" at end of file, which is what a tool
            # that failed to open the device leaves behind: make sure it lives.
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                return True
            return False
    return process.poll() is None
