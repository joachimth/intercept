"""WebSocket-based waterfall streaming with I/Q capture and server-side FFT."""

from __future__ import annotations

import json
import queue
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from contextlib import suppress
from typing import Any

import numpy as np
from flask import Flask

try:
    from flask_sock import Sock

    WEBSOCKET_AVAILABLE = True
except ImportError:
    WEBSOCKET_AVAILABLE = False
    Sock = None

from utils.iq_stream import (
    build_retunable_iq_command,
    gain_argument,
    is_device_busy_error,
    wait_for_first_samples,
)
from utils.iq_stream import retune as retune_iq_capture
from utils.iq_stream import set_gain as set_iq_capture_gain
from utils.logging import get_logger
from utils.monitor_demod import MonitorDemodulator
from utils.process import register_process, safe_terminate, unregister_process
from utils.sdr import SDRFactory, SDRType
from utils.sdr.base import SDRCapabilities, SDRDevice
from utils.sdr.device_config import apply_device_defaults
from utils.validation import validate_ppm
from utils.waterfall_fft import (
    build_binary_frame,
    compute_power_spectrum,
    cs8_to_complex,
    cs16_to_complex,
    cu8_to_complex,
    quantize_to_uint8,
)

logger = get_logger("intercept.waterfall_ws")

AUDIO_SAMPLE_RATE = 48000
# A capture tool needs time to hand the device back: an SDRplay takes a little
# over a second to close cleanly, and one that is killed mid-close leaves the
# receiver locked for several seconds.
IQ_STOP_TIMEOUT = 5.0
# Attempts to open a device that reports itself busy (0.75 s apart).
IQ_BUSY_ATTEMPTS = 9
# Samples dropped after an in-place retune: what was already in the pipe.
IQ_RETUNE_SKIP_SECONDS = 0.05
# No samples for this long while the capture runs: restart it from scratch.
IQ_STALL_SECONDS = 4.0
_shared_state_lock = threading.Lock()
_shared_audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=20)
_shared_state: dict[str, Any] = {
    "running": False,
    "device": None,
    "center_mhz": 0.0,
    "span_mhz": 0.0,
    "sample_rate": 0,
    "monitor_enabled": False,
    "monitor_freq_mhz": 0.0,
    "monitor_modulation": "wfm",
    "monitor_squelch": 0,
}
# Generation counter to prevent stale WebSocket handlers from clobbering
# shared state set by a newer handler (e.g. old handler's finally block
# running after a new connection has already started capture).
_capture_generation: int = 0

# Maximum bandwidth per SDR type (Hz)
MAX_BANDWIDTH = {
    SDRType.RTL_SDR: 2400000,
    SDRType.HACKRF: 20000000,
    SDRType.LIME_SDR: 20000000,
    SDRType.AIRSPY: 10000000,
    SDRType.SDRPLAY: 2000000,
    SDRType.USRP: 25000000,
    SDRType.BLADE_RF: 40000000,
    SDRType.HYDRA_SDR: 10000000,
}


# A client that vanished without closing (sleeping laptop, dropped route) is
# given up after this long with unacknowledged data, instead of the kernel's
# own ~15 minutes, during which its session would keep the receiver.
WS_DEAD_PEER_MS = 10000
# How long a new session waits for the one it replaces to hand the device back.
SESSION_HANDOVER_SECONDS = 8.0

_sessions_lock = threading.Lock()
_sessions: dict[int, dict[str, Any]] = {}


def _register_session(session: dict[str, Any]) -> None:
    with _sessions_lock:
        _sessions[id(session)] = session


def _unregister_session(session: dict[str, Any]) -> None:
    with _sessions_lock:
        _sessions.pop(id(session), None)
    session["done"].set()


def stop_other_sessions(current: dict[str, Any] | None = None, timeout: float = SESSION_HANDOVER_SECONDS) -> int:
    """End every waterfall session but ``current`` and wait for their cleanup.

    One capture is shared by the whole app, so a second session can only run
    by taking over: the newest request wins. Returns how many were ended.
    """
    with _sessions_lock:
        others = [s for s in _sessions.values() if s is not current]
    for other in others:
        with suppress(Exception):
            other["kick"]()
    deadline = time.monotonic() + max(0.0, timeout)
    for other in others:
        other["done"].wait(max(0.0, deadline - time.monotonic()))
    return len(others)


def _clear_shared_audio_queue() -> None:
    while True:
        try:
            _shared_audio_queue.get_nowait()
        except queue.Empty:
            break


def _set_shared_capture_state(
    *,
    running: bool,
    device: int | None = None,
    center_mhz: float | None = None,
    span_mhz: float | None = None,
    sample_rate: int | None = None,
    generation: int | None = None,
) -> int:
    """Update shared capture state.

    Returns the current generation counter.  When *running* is True and
    *generation* is None the counter is bumped; callers should capture
    the returned value and pass it back when setting running=False so
    that stale handlers cannot clobber a newer session.
    """
    global _capture_generation
    with _shared_state_lock:
        if not running and generation is not None:
            # Only allow the matching generation to clear the state.
            if generation != _capture_generation:
                return _capture_generation
        if running and generation is None:
            _capture_generation += 1
        _shared_state["running"] = bool(running)
        _shared_state["device"] = device if running else None
        if center_mhz is not None:
            _shared_state["center_mhz"] = float(center_mhz)
        if span_mhz is not None:
            _shared_state["span_mhz"] = float(span_mhz)
        if sample_rate is not None:
            _shared_state["sample_rate"] = int(sample_rate)
        if not running:
            _shared_state["monitor_enabled"] = False
        gen = _capture_generation
    if not running:
        _clear_shared_audio_queue()
    return gen


def _set_shared_monitor(
    *,
    enabled: bool,
    frequency_mhz: float | None = None,
    modulation: str | None = None,
    squelch: int | None = None,
) -> None:
    was_enabled = False
    freq_changed = False
    with _shared_state_lock:
        was_enabled = bool(_shared_state.get("monitor_enabled"))
        _shared_state["monitor_enabled"] = bool(enabled)
        if frequency_mhz is not None:
            old_freq = float(_shared_state.get("monitor_freq_mhz", 0.0) or 0.0)
            _shared_state["monitor_freq_mhz"] = float(frequency_mhz)
            if abs(float(frequency_mhz) - old_freq) > 1e-6:
                freq_changed = True
        if modulation is not None:
            _shared_state["monitor_modulation"] = str(modulation).lower().strip()
        if squelch is not None:
            _shared_state["monitor_squelch"] = max(0, min(100, int(squelch)))
    if (was_enabled and not enabled) or (enabled and freq_changed):
        _clear_shared_audio_queue()


def get_shared_capture_status() -> dict[str, Any]:
    with _shared_state_lock:
        return {
            "running": bool(_shared_state["running"]),
            "device": _shared_state["device"],
            "center_mhz": float(_shared_state.get("center_mhz", 0.0) or 0.0),
            "span_mhz": float(_shared_state.get("span_mhz", 0.0) or 0.0),
            "sample_rate": int(_shared_state.get("sample_rate", 0) or 0),
            "monitor_enabled": bool(_shared_state.get("monitor_enabled")),
            "monitor_freq_mhz": float(_shared_state.get("monitor_freq_mhz", 0.0) or 0.0),
            "monitor_modulation": str(_shared_state.get("monitor_modulation", "wfm")),
            "monitor_squelch": int(_shared_state.get("monitor_squelch", 0) or 0),
        }


def start_shared_monitor_from_capture(
    *,
    device: int,
    frequency_mhz: float,
    modulation: str,
    squelch: int,
) -> tuple[bool, str]:
    with _shared_state_lock:
        if not _shared_state["running"]:
            return False, "Waterfall IQ stream not active"
        if _shared_state["device"] != device:
            return False, "Waterfall stream is using a different SDR device"
        _shared_state["monitor_enabled"] = True
        _shared_state["monitor_freq_mhz"] = float(frequency_mhz)
        _shared_state["monitor_modulation"] = str(modulation).lower().strip()
        _shared_state["monitor_squelch"] = max(0, min(100, int(squelch)))
    _clear_shared_audio_queue()
    return True, "started"


def stop_shared_monitor_from_capture() -> None:
    _set_shared_monitor(enabled=False)


def read_shared_monitor_audio_chunk(timeout: float = 1.0) -> bytes | None:
    with _shared_state_lock:
        if not _shared_state["running"] or not _shared_state["monitor_enabled"]:
            return None
    try:
        return _shared_audio_queue.get(timeout=max(0.0, float(timeout)))
    except queue.Empty:
        return None


def _snapshot_monitor_config() -> dict[str, Any] | None:
    with _shared_state_lock:
        if not (_shared_state["running"] and _shared_state["monitor_enabled"]):
            return None
        return {
            "center_mhz": float(_shared_state["center_mhz"]),
            "monitor_freq_mhz": float(_shared_state["monitor_freq_mhz"]),
            "modulation": str(_shared_state["monitor_modulation"]),
            "squelch": int(_shared_state["monitor_squelch"]),
        }


def _push_shared_audio_chunk(chunk: bytes) -> None:
    if not chunk:
        return
    if _shared_audio_queue.full():
        with suppress(queue.Empty):
            _shared_audio_queue.get_nowait()
    with suppress(queue.Full):
        _shared_audio_queue.put_nowait(chunk)


# Set when something about the signal path changed (gain, mode, frequency), so
# that the reader logs the levels soon after rather than at its next interval.
_level_report_due = threading.Event()


def _signal_report(samples: np.ndarray, sample_rate: int, offset_hz: float | None, audio_chunk: bytes | None) -> str:
    """One log line on how the receiver is driven and how good the monitored
    signal is. Without it a log cannot tell too little gain from too much, or
    a weak station from a fault."""
    magnitude = np.abs(samples)
    rms = float(np.sqrt(np.mean(magnitude * magnitude)))
    text = (
        f"I/Q level: {20 * np.log10(max(rms, 1e-6)):.0f} dBFS average, "
        f"{20 * np.log10(max(float(magnitude.max()), 1e-6)):.0f} dBFS peak, "
        f"{100 * float(np.mean(magnitude > 0.98)):.2f} % clipped"
    )
    if offset_hz is not None and samples.size >= 8192:
        size = 8192
        blocks = samples[: samples.size // size * size].reshape(-1, size)[:8]
        power = np.mean(np.abs(np.fft.fft(blocks * np.hanning(size), axis=1)) ** 2, axis=0)
        freqs = np.fft.fftfreq(size, 1.0 / sample_rate)
        channel = power[np.abs(freqs - offset_hz) <= 90000.0]
        floor = float(np.percentile(power, 15))
        if channel.size and floor > 0:
            text += (
                f"; monitored channel at {offset_hz / 1000:+.1f} kHz is "
                f"{10 * np.log10(max(float(channel.mean()), 1e-20) / floor):.0f} dB above the noise floor"
            )
    if audio_chunk:
        audio = np.frombuffer(audio_chunk, dtype=np.int16).astype(np.float32) / 32768.0
        if audio.size > 1:
            energy = float(np.mean(audio * audio))
            # White noise scores 2, speech and music well under 0.5.
            roughness = float(np.mean(np.diff(audio) ** 2)) / energy if energy > 1e-9 else 0.0
            text += (
                f"; audio {10 * np.log10(max(energy, 1e-9)):.0f} dBFS average, "
                f"{20 * np.log10(max(float(np.abs(audio).max()), 1e-5)):.0f} dBFS peak, roughness {roughness:.2f}"
            )
    return text


def _parse_center_freq_mhz(payload: dict[str, Any]) -> float:
    """Parse center frequency from mixed legacy/new payload formats."""
    if payload.get("center_freq_mhz") is not None:
        return float(payload["center_freq_mhz"])

    if payload.get("center_freq_hz") is not None:
        return float(payload["center_freq_hz"]) / 1e6

    raw = float(payload.get("center_freq", 100.0))
    # Backward compatibility: some clients still send center_freq in Hz.
    if raw > 100000:
        return raw / 1e6
    return raw


def _parse_gain(raw: Any) -> float | None:
    """Gain from a client: None for automatic, otherwise a number.

    The command builders read a gain of zero as "not set", so the bottom of
    the slider is nudged just above zero to stay a manual setting.
    """
    if raw is None or str(raw).strip().lower() in ("", "auto"):
        return None
    return max(float(raw), 0.01)


def _parse_span_mhz(payload: dict[str, Any]) -> float:
    """Parse display span in MHz from mixed payload formats."""
    if payload.get("span_hz") is not None:
        return float(payload["span_hz"]) / 1e6
    return float(payload.get("span_mhz", 2.0))


def _pick_sample_rate(span_hz: int, caps: SDRCapabilities, sdr_type: SDRType) -> int:
    """Pick a valid hardware sample rate nearest the requested span."""
    valid_rates = sorted({int(r) for r in caps.sample_rates if int(r) > 0})
    if valid_rates:
        return min(valid_rates, key=lambda rate: abs(rate - span_hz))

    max_bw = MAX_BANDWIDTH.get(sdr_type, 2400000)
    return max(62500, min(span_hz, max_bw))


def _resolve_sdr_type(sdr_type_str: str) -> SDRType:
    """Convert client sdr_type string to SDRType enum."""
    mapping = {
        "rtlsdr": SDRType.RTL_SDR,
        "rtl_sdr": SDRType.RTL_SDR,
        "hackrf": SDRType.HACKRF,
        "limesdr": SDRType.LIME_SDR,
        "lime_sdr": SDRType.LIME_SDR,
        "airspy": SDRType.AIRSPY,
        "sdrplay": SDRType.SDRPLAY,
        "usrp": SDRType.USRP,
        "bladerf": SDRType.BLADE_RF,
        "hydrasdr": SDRType.HYDRA_SDR,
    }
    return mapping.get(sdr_type_str.lower(), SDRType.RTL_SDR)


def _build_dummy_device(device_index: int, sdr_type: SDRType) -> SDRDevice:
    """Build a minimal SDRDevice for command building."""
    builder = SDRFactory.get_builder(sdr_type)
    caps = builder.get_capabilities()
    return SDRDevice(
        sdr_type=sdr_type,
        index=device_index,
        name=f"{sdr_type.value}-{device_index}",
        serial="N/A",
        driver=sdr_type.value,
        capabilities=caps,
    )


def _log_capture_stderr(stream, limit: int = 400) -> None:
    """Log what the capture tool says, and keep its stderr pipe from filling.

    The retunable helper reports each retune and why it stops; without this a
    capture that dies mid-session leaves nothing behind. Only the first
    ``limit`` lines are logged, so a tool that prints continuously cannot
    flood the log.
    """

    def _pump() -> None:
        logged = 0
        buffer = b""
        with suppress(Exception):
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if logged >= limit:
                    continue
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                for line in lines:
                    text = line.decode("utf-8", errors="replace").strip()
                    if text and logged < limit:
                        logged += 1
                        logger.info(f"I/Q capture: {text}")

    threading.Thread(target=_pump, daemon=True).start()


def _retune_key(payload: dict[str, Any]) -> tuple | None:
    """What a running capture must share with a start request to be retuned in place.

    Everything except the centre frequency: device, sample rate, gain and
    bias tee are fixed when the capture opens. None means the request is not
    valid, and it is left to the normal start path to report why.
    """
    try:
        data = apply_device_defaults(dict(payload))
        if _parse_center_freq_mhz(data) <= 0:
            return None
        span_mhz = _parse_span_mhz(data)
        if span_mhz <= 0:
            return None
        sdr_type_str = str(data.get("sdr_type", "rtlsdr"))
        sdr_type = _resolve_sdr_type(sdr_type_str)
        caps = SDRFactory.get_builder(sdr_type).get_capabilities()
        gain_raw = data.get("gain")
        gain = _parse_gain(gain_raw)
        ppm = data.get("ppm")
        if ppm is not None:
            ppm = validate_ppm(ppm)
        return (
            sdr_type_str,
            int(data.get("device", 0)),
            _pick_sample_rate(max(1000, int(span_mhz * 1e6)), caps, sdr_type),
            gain,
            ppm,
            bool(data.get("bias_t", False)),
        )
    except (TypeError, ValueError):
        return None


_TUNE_CMDS = ("tune", "set_vfo")


def _coalesce_commands(batch: list[dict]) -> list[dict]:
    """Of the commands waiting on the socket, the ones still worth running.

    A start restarts the SDR capture, which takes a second or more. Clicking
    along the waterfall faster than that queued a start per click, and each
    was run in turn, so the radio visited every frequency on the way to the
    last. Only the latest intent matters: a start supersedes earlier starts
    and tunes, a tune supersedes earlier tunes, and a stop supersedes
    everything before it. Other commands keep their place.
    """
    kept: list[dict] = []
    for command in batch:
        cmd = command.get("cmd")
        if cmd == "stop":
            kept = [c for c in kept if c.get("cmd") not in ("start", "stop", *_TUNE_CMDS)]
        elif cmd == "start":
            kept = [c for c in kept if c.get("cmd") not in ("start", *_TUNE_CMDS)]
        elif cmd in _TUNE_CMDS:
            kept = [c for c in kept if c.get("cmd") not in _TUNE_CMDS]
        kept.append(command)
    return kept


def _drain_waiting(ws, limit: int = 64) -> list[dict]:
    """Commands already waiting on the socket, without blocking."""
    waiting = []
    for _ in range(limit):
        try:
            msg = ws.receive(timeout=0.001)
        except Exception:
            break
        if msg is None:
            break
        with suppress(json.JSONDecodeError, TypeError):
            data = json.loads(msg)
            if isinstance(data, dict):
                waiting.append(data)
    return waiting


def init_waterfall_websocket(app: Flask):
    """Initialize WebSocket waterfall streaming."""
    if not WEBSOCKET_AVAILABLE:
        logger.warning("flask-sock not installed, WebSocket waterfall disabled")
        return

    sock = Sock(app)

    @sock.route("/ws/waterfall")
    def waterfall_stream(ws):
        """WebSocket endpoint for real-time waterfall streaming."""
        from utils.ws_socket import serialize_writes

        serialize_writes(ws)
        logger.info("WebSocket waterfall client connected")
        with suppress(Exception):
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, WS_DEAD_PEER_MS)

        evicted = threading.Event()

        def _kick() -> None:
            # Called from another session or from kill-all: leave the loop,
            # and wake a send that is blocked on a client that stopped reading.
            evicted.set()
            with suppress(Exception):
                ws.sock.shutdown(socket.SHUT_RDWR)

        session: dict[str, Any] = {"kick": _kick, "done": threading.Event()}
        _register_session(session)

        # Import app module for device claiming
        import app as app_module

        iq_process = None
        # Set while iq_process is a capture that can be retuned without a restart
        iq_retune_key = None
        iq_sample_bytes = 2  # bytes per I/Q sample on the capture's pipe
        iq_bytes_read = [0]
        # Monotonic time the reader last got samples; watched by the main loop
        iq_last_data = [time.monotonic()]
        last_start_payload = None
        stall_restarts = 0
        reader_thread = None
        stop_event = threading.Event()
        claimed_device = None
        claimed_sdr_type = "rtlsdr"
        my_generation = None  # tracks which capture generation this handler owns
        capture_center_mhz = 0.0
        capture_start_freq = 0.0
        capture_end_freq = 0.0
        # Queue for outgoing messages — only the main loop touches ws.send()
        send_queue = queue.Queue(maxsize=120)
        # Commands received but not yet run, already coalesced
        pending: deque[dict] = deque()

        try:
            while True:
                if evicted.is_set():
                    logger.info("Waterfall session ended: replaced by a newer one or by kill-all")
                    break
                # Drain send queue first (non-blocking)
                while True:
                    try:
                        outgoing = send_queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        ws.send(outgoing)
                    except Exception:
                        stop_event.set()
                        break

                # A capture that runs but delivers nothing (seen on a real SDRplay
                # after an in-place retune) is restarted the ordinary way.
                if (
                    not pending
                    and iq_process is not None
                    and iq_process.poll() is None
                    and last_start_payload is not None
                    and not stop_event.is_set()
                    and time.monotonic() - iq_last_data[0] > IQ_STALL_SECONDS
                ):
                    stalled_for = time.monotonic() - iq_last_data[0]
                    iq_last_data[0] = time.monotonic()
                    if stall_restarts < 3:
                        stall_restarts += 1
                        logger.warning(
                            f"No I/Q samples for {stalled_for:.1f} s (reader alive: "
                            f"{bool(reader_thread and reader_thread.is_alive())}, bytes read: {iq_bytes_read[0]}); "
                            f"restarting the capture ({stall_restarts}/3)"
                        )
                        iq_retune_key = None
                        pending.append(dict(last_start_payload))
                    else:
                        logger.error(f"No I/Q samples for {stalled_for:.1f} s and three restarts did not help")
                        last_start_payload = None

                if pending:
                    # Clicks that arrived during the last restart are folded in too
                    waiting = _drain_waiting(ws)
                    if waiting:
                        pending = deque(_coalesce_commands([*pending, *waiting]))
                    data = pending.popleft()
                    cmd = data.get("cmd")
                    msg = None
                else:
                    cmd = None
                try:
                    msg = None if cmd else ws.receive(timeout=0.01)
                except Exception as e:
                    err = str(e).lower()
                    if "closed" in err:
                        break
                    if "timed out" not in err:
                        logger.error(f"WebSocket receive error: {e}")
                    continue

                if cmd is None:
                    if msg is None:
                        # simple-websocket returns None on timeout AND on
                        # close; check ws.connected to tell them apart.
                        if not ws.connected:
                            break
                        if stop_event.is_set():
                            break
                        continue

                    try:
                        data = json.loads(msg)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(data, dict):
                        continue

                    # Anything else already sent (a burst of clicks) is folded in,
                    # so the capture goes straight to the latest request.
                    pending.extend(_coalesce_commands([data, *_drain_waiting(ws)]))
                    data = pending.popleft()
                    cmd = data.get("cmd")

                if cmd:
                    # What the client asked for, so a session can be replayed.
                    shown = {k: v for k, v in data.items() if k != "cmd" and isinstance(v, (int, float, str, bool))}
                    logger.info(f"Waterfall command {cmd}: {json.dumps(shown, sort_keys=True)[:300]}")

                if cmd == "start":
                    last_start_payload = dict(data)
                    shared_before = get_shared_capture_status()
                    keep_monitor_enabled = bool(shared_before.get("monitor_enabled"))
                    keep_monitor_modulation = str(shared_before.get("monitor_modulation", "wfm"))
                    keep_monitor_squelch = int(shared_before.get("monitor_squelch", 0) or 0)
                    # A running capture that only needs a new centre frequency is
                    # retuned where it is: the device stays open and claimed.
                    retune_key = _retune_key(data)
                    retune_in_place = (
                        iq_process is not None
                        and iq_process.poll() is None
                        and iq_retune_key is not None
                        and retune_key == iq_retune_key
                    )
                    # Stop any existing capture
                    was_restarting = iq_process is not None and not retune_in_place
                    stop_event.set()
                    if reader_thread and reader_thread.is_alive():
                        reader_thread.join(timeout=2)
                    if not retune_in_place:
                        if iq_process:
                            safe_terminate(iq_process, timeout=IQ_STOP_TIMEOUT)
                            unregister_process(iq_process)
                            iq_process = None
                        iq_retune_key = None
                        if claimed_device is not None:
                            app_module.release_sdr_device(claimed_device, claimed_sdr_type)
                            claimed_device = None
                            claimed_sdr_type = "rtlsdr"
                        _set_shared_capture_state(running=False, generation=my_generation)
                        my_generation = None
                    # A new event for the new reader. Clearing the old one could
                    # revive a reader still blocked in a read (a retune leaves a
                    # gap in the samples), and two readers on one pipe split the
                    # stream between them.
                    stop_event = threading.Event()
                    # Flush stale frames from previous capture
                    while not send_queue.empty():
                        try:
                            send_queue.get_nowait()
                        except queue.Empty:
                            break
                    # Allow USB device to be released by the kernel
                    if was_restarting:
                        time.sleep(0.5)

                    data = apply_device_defaults(data)

                    # Parse config
                    try:
                        center_freq_mhz = _parse_center_freq_mhz(data)
                        requested_vfo_mhz = float(
                            data.get(
                                "vfo_freq_mhz",
                                data.get("frequency_mhz", center_freq_mhz),
                            )
                        )
                        span_mhz = _parse_span_mhz(data)
                        gain_raw = data.get("gain")
                        gain = _parse_gain(gain_raw)
                        device_index = int(data.get("device", 0))
                        sdr_type_str = data.get("sdr_type", "rtlsdr")
                        fft_size = int(data.get("fft_size", 1024))
                        fps = int(data.get("fps", 25))
                        avg_count = int(data.get("avg_count", 4))
                        ppm = data.get("ppm")
                        if ppm is not None:
                            ppm = validate_ppm(ppm)
                        bias_t = bool(data.get("bias_t", False))
                        db_min = data.get("db_min")
                        db_max = data.get("db_max")
                        if db_min is not None:
                            db_min = float(db_min)
                        if db_max is not None:
                            db_max = float(db_max)
                    except (TypeError, ValueError) as exc:
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": f"Invalid waterfall configuration: {exc}",
                                }
                            )
                        )
                        continue

                    # Clamp and normalize runtime settings
                    fft_size = max(256, min(8192, fft_size))
                    fps = max(2, min(60, fps))
                    avg_count = max(1, min(32, avg_count))
                    if center_freq_mhz <= 0 or span_mhz <= 0:
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": "center_freq_mhz and span_mhz must be > 0",
                                }
                            )
                        )
                        continue

                    # Resolve SDR type and choose a valid sample rate
                    sdr_type = _resolve_sdr_type(sdr_type_str)
                    builder = SDRFactory.get_builder(sdr_type)
                    caps = builder.get_capabilities()
                    requested_span_hz = max(1000, int(span_mhz * 1e6))
                    sample_rate = _pick_sample_rate(requested_span_hz, caps, sdr_type)

                    # Compute effective frequency range
                    effective_span_mhz = sample_rate / 1e6
                    start_freq = center_freq_mhz - effective_span_mhz / 2
                    end_freq = center_freq_mhz + effective_span_mhz / 2
                    target_vfo_mhz = requested_vfo_mhz
                    if not (start_freq <= target_vfo_mhz <= end_freq):
                        target_vfo_mhz = center_freq_mhz

                    if retune_in_place:
                        logger.info(f"Retuning I/Q capture in place: {center_freq_mhz:.6f} MHz")
                    if retune_in_place and not retune_iq_capture(iq_process, center_freq_mhz):
                        # The capture went away under us: restart it the ordinary way.
                        safe_terminate(iq_process, timeout=IQ_STOP_TIMEOUT)
                        unregister_process(iq_process)
                        iq_process = None
                        iq_retune_key = None
                        if claimed_device is not None:
                            app_module.release_sdr_device(claimed_device, claimed_sdr_type)
                            claimed_device = None
                            claimed_sdr_type = "rtlsdr"
                        _set_shared_capture_state(running=False, generation=my_generation)
                        my_generation = None
                        retune_in_place = False
                        was_restarting = True

                    # Claim the device (retry when restarting to allow
                    # the kernel time to release the USB handle).
                    max_claim_attempts = 0 if retune_in_place else (4 if was_restarting else 1)
                    claim_err = None
                    for _claim_attempt in range(max_claim_attempts):
                        claim_err = app_module.claim_sdr_device(device_index, "waterfall", sdr_type_str)
                        if not claim_err:
                            break
                        if _claim_attempt < max_claim_attempts - 1:
                            time.sleep(0.4)
                    if claim_err and "in use by waterfall" in claim_err:
                        # Another waterfall session holds the receiver: a page
                        # that was reloaded, a second tab, or a client that is
                        # gone. The newest request takes over.
                        replaced = stop_other_sessions(session)
                        logger.info(f"Receiver held by another waterfall session; took over from {replaced}")
                        claim_err = app_module.claim_sdr_device(device_index, "waterfall", sdr_type_str)
                    if claim_err:
                        logger.warning(f"Waterfall start refused: {claim_err}")
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": claim_err,
                                    "error_type": "DEVICE_BUSY",
                                }
                            )
                        )
                        continue
                    claimed_device = device_index
                    claimed_sdr_type = sdr_type_str

                    # Build I/Q capture command
                    try:
                        device = _build_dummy_device(device_index, sdr_type)
                        iq_cmd = builder.build_iq_capture_command(
                            device=device,
                            frequency_mhz=center_freq_mhz,
                            sample_rate=sample_rate,
                            gain=gain,
                            ppm=ppm,
                            bias_t=bias_t,
                        )
                    except NotImplementedError as e:
                        app_module.release_sdr_device(device_index, sdr_type_str)
                        claimed_device = None
                        claimed_sdr_type = "rtlsdr"
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": str(e),
                                }
                            )
                        )
                        continue

                    # Without SoapySDR (no rx_sdr), a HackRF can still stream
                    # I/Q through hackrf_transfer, which outputs signed bytes
                    to_complex = cu8_to_complex
                    if sdr_type == SDRType.HACKRF and not shutil.which(iq_cmd[0]):
                        iq_cmd = builder.build_hackrf_transfer_iq_command(
                            device=device,
                            frequency_mhz=center_freq_mhz,
                            sample_rate=sample_rate,
                            gain=gain,
                            bias_t=bias_t,
                        )
                        to_complex = cs8_to_complex

                    # Pre-flight: check the capture binary exists
                    if not shutil.which(iq_cmd[0]):
                        app_module.release_sdr_device(device_index, sdr_type_str)
                        claimed_device = None
                        claimed_sdr_type = "rtlsdr"
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": f'Required tool "{iq_cmd[0]}" not found. Install SoapySDR tools (rx_sdr).',
                                }
                            )
                        )
                        continue

                    # Prefer a capture that can be retuned in place, where the
                    # helper is installed; rx_sdr stays as the fallback.
                    # The helper is asked for 16-bit samples: eight bits are too
                    # few for a receiver whose automatic gain keeps well below
                    # full scale.
                    retunable_cmd = (
                        build_retunable_iq_command(iq_cmd, sample_bits=16) if to_complex is cu8_to_complex else None
                    )
                    use_retunable = retunable_cmd is not None
                    if retune_in_place:
                        if iq_sample_bytes == 4:
                            to_complex = cs16_to_complex
                    elif use_retunable:
                        to_complex = cs16_to_complex

                    # Spawn I/Q capture process (retry to handle USB release lag)
                    max_attempts = 3 if was_restarting else 1
                    attempt = 0
                    try:
                        while not retune_in_place:
                            logger.info(
                                f"Starting I/Q capture: {center_freq_mhz:.6f} MHz, "
                                f"span={effective_span_mhz:.1f} MHz, "
                                f"sr={sample_rate}, fft={fft_size}" + (" (retunable)" if use_retunable else "")
                            )
                            iq_process = subprocess.Popen(
                                retunable_cmd if use_retunable else iq_cmd,
                                stdin=subprocess.PIPE if use_retunable else None,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                bufsize=0,
                            )
                            register_process(iq_process)

                            # Started once it produces samples; a slow device is
                            # given a few seconds rather than a fixed 0.3 s.
                            if wait_for_first_samples(iq_process):
                                if iq_process.stderr:
                                    _log_capture_stderr(iq_process.stderr)
                                iq_retune_key = retune_key if use_retunable else None
                                iq_sample_bytes = 4 if use_retunable else 2
                                iq_bytes_read = [0]
                                break  # Process started successfully

                            # Everything it wrote, and how it ended: a tool
                            # killed by a signal leaves no message of its own.
                            exit_code = None
                            with suppress(Exception):
                                exit_code = iq_process.wait(timeout=2)
                            stderr_out = ""
                            if iq_process.stderr:
                                with suppress(Exception):
                                    chunks = []
                                    while True:
                                        chunk = iq_process.stderr.read(65536)
                                        if not chunk:
                                            break
                                        chunks.append(chunk)
                                    stderr_out = b"".join(chunks).decode("utf-8", errors="replace").strip()
                            if exit_code is None:
                                safe_terminate(iq_process, timeout=IQ_STOP_TIMEOUT)
                                stderr_out = f"{stderr_out} (did not exit; stopped)".strip()
                            elif exit_code != 0:
                                stderr_out = f"{stderr_out} (exit code {exit_code})".strip()
                            unregister_process(iq_process)
                            iq_process = None
                            attempt += 1
                            # A device that was just released can stay locked for
                            # seconds, so a busy device earns more attempts.
                            busy = is_device_busy_error(stderr_out)
                            if attempt < (IQ_BUSY_ATTEMPTS if busy else max_attempts):
                                logger.info(
                                    f"I/Q process exited immediately, "
                                    f"retrying ({attempt}/{IQ_BUSY_ATTEMPTS if busy else max_attempts})..."
                                    + (f" stderr: {stderr_out}" if stderr_out else "")
                                )
                                time.sleep(0.75 if busy else 0.5)
                                continue
                            if use_retunable and not busy:
                                logger.warning(
                                    "Retunable I/Q capture failed, falling back to rx_sdr"
                                    + (f": {stderr_out}" if stderr_out else "")
                                )
                                use_retunable = False
                                attempt = 0
                                continue
                            detail = f": {stderr_out}" if stderr_out else ""
                            raise RuntimeError(f"I/Q capture process exited immediately{detail}")
                    except Exception as e:
                        logger.error(f"Failed to start I/Q capture: {e}")
                        if iq_process:
                            safe_terminate(iq_process, timeout=IQ_STOP_TIMEOUT)
                            unregister_process(iq_process)
                            iq_process = None
                        iq_retune_key = None
                        app_module.release_sdr_device(device_index, sdr_type_str)
                        claimed_device = None
                        claimed_sdr_type = "rtlsdr"
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": f"Failed to start I/Q capture: {e}",
                                }
                            )
                        )
                        continue

                    capture_center_mhz = center_freq_mhz
                    capture_start_freq = start_freq
                    capture_end_freq = end_freq

                    my_generation = _set_shared_capture_state(
                        running=True,
                        device=device_index,
                        center_mhz=center_freq_mhz,
                        span_mhz=effective_span_mhz,
                        sample_rate=sample_rate,
                    )
                    _set_shared_monitor(
                        enabled=keep_monitor_enabled,
                        frequency_mhz=target_vfo_mhz,
                        modulation=keep_monitor_modulation,
                        squelch=keep_monitor_squelch,
                    )

                    # Send started confirmation
                    ws.send(
                        json.dumps(
                            {
                                "status": "started",
                                "center_mhz": center_freq_mhz,
                                "start_freq": start_freq,
                                "end_freq": end_freq,
                                "fft_size": fft_size,
                                "sample_rate": sample_rate,
                                "effective_span_mhz": effective_span_mhz,
                                "db_min": db_min,
                                "db_max": db_max,
                                "vfo_freq_mhz": target_vfo_mhz,
                                "monitor_enabled": bool(keep_monitor_enabled),
                            }
                        )
                    )

                    # Start reader thread — puts frames on queue, never calls ws.send()
                    def fft_reader(
                        proc,
                        _send_q,
                        stop_evt,
                        _fft_size,
                        _avg_count,
                        _fps,
                        _sample_rate,
                        _start_freq,
                        _end_freq,
                        _center_mhz,
                        _db_min=None,
                        _db_max=None,
                        _to_complex=cu8_to_complex,
                        _skip_bytes=0,
                        _consumed=None,
                        _last_data=None,
                        _sample_bytes=2,
                    ):
                        """Read I/Q from subprocess, compute FFT, enqueue binary frames."""
                        required_fft_samples = _fft_size * _avg_count
                        timeslice_samples = max(required_fft_samples, int(_sample_rate / max(1, _fps)))
                        bytes_per_frame = timeslice_samples * _sample_bytes
                        frame_interval = 1.0 / _fps
                        monitor_demod = None
                        report_at = _fps

                        if _consumed is None:
                            _consumed = [0]
                        if _last_data is None:
                            _last_data = [0.0]
                        _last_data[0] = time.monotonic()
                        frames_out = 0
                        try:
                            # The reader before this one may have stopped in the
                            # middle of a sample. I and Q alternate byte by byte,
                            # so starting on the wrong byte swaps them: a mirrored
                            # spectrum and no audio. Step back onto an I byte.
                            # (With 16-bit samples, back onto a whole sample.)
                            misaligned = _consumed[0] % _sample_bytes
                            if misaligned:
                                _consumed[0] += len(proc.stdout.read(_sample_bytes - misaligned))
                            # After an in-place retune the pipe still holds samples
                            # from the old frequency; they must not be drawn at the new one.
                            while _skip_bytes > 0 and not stop_evt.is_set():
                                stale = proc.stdout.read(min(_skip_bytes, 65536))
                                if not stale:
                                    break
                                _skip_bytes -= len(stale)
                                _consumed[0] += len(stale)

                            while not stop_evt.is_set():
                                if proc.poll() is not None:
                                    break

                                frame_start = time.monotonic()

                                # Read raw I/Q bytes
                                raw = b""
                                remaining = bytes_per_frame
                                while remaining > 0 and not stop_evt.is_set():
                                    chunk = proc.stdout.read(min(remaining, 65536))
                                    if not chunk:
                                        break
                                    raw += chunk
                                    remaining -= len(chunk)
                                    _consumed[0] += len(chunk)
                                    _last_data[0] = time.monotonic()

                                if len(raw) < _fft_size * _sample_bytes:
                                    if not stop_evt.is_set():
                                        logger.warning(
                                            f"I/Q stream ended (capture exit code {proc.poll()}); waterfall stops"
                                        )
                                    break

                                # Process FFT pipeline
                                samples = _to_complex(raw[: len(raw) - len(raw) % _sample_bytes])
                                fft_samples = (
                                    samples[-required_fft_samples:] if len(samples) > required_fft_samples else samples
                                )
                                power_db = compute_power_spectrum(
                                    fft_samples,
                                    fft_size=_fft_size,
                                    avg_count=_avg_count,
                                )
                                quantized = quantize_to_uint8(
                                    power_db,
                                    db_min=_db_min,
                                    db_max=_db_max,
                                )
                                frame = build_binary_frame(
                                    _start_freq,
                                    _end_freq,
                                    quantized,
                                )

                                # Drop frame if main loop cannot keep up.
                                with suppress(queue.Full):
                                    _send_q.put_nowait(frame)
                                frames_out += 1
                                if frames_out == 1:
                                    logger.info(f"Waterfall frames flowing at {_center_mhz:.6f} MHz")

                                monitor_cfg = _snapshot_monitor_config()
                                if monitor_cfg:
                                    center_mhz_cfg = float(monitor_cfg.get("center_mhz", _center_mhz))
                                    monitor_mhz_cfg = float(monitor_cfg.get("monitor_freq_mhz", _center_mhz))
                                    offset_hz = (monitor_mhz_cfg - center_mhz_cfg) * 1e6
                                    modulation_cfg = str(monitor_cfg.get("modulation", "wfm")).lower()
                                    if monitor_demod is None or monitor_demod.requested_modulation != modulation_cfg:
                                        monitor_demod = MonitorDemodulator(_sample_rate, modulation_cfg, offset_hz)
                                    else:
                                        monitor_demod.set_offset(offset_hz)
                                    audio_chunk = monitor_demod.process(
                                        samples, squelch=int(monitor_cfg.get("squelch", 0))
                                    )
                                    if audio_chunk:
                                        _push_shared_audio_chunk(audio_chunk)
                                else:
                                    monitor_demod = None
                                    offset_hz = None
                                    audio_chunk = None

                                # Levels, a second after starting, then every
                                # 15 s, and soon after anything changed.
                                if _level_report_due.is_set():
                                    _level_report_due.clear()
                                    report_at = frames_out + max(1, _fps // 2)
                                if frames_out == report_at:
                                    report_at = frames_out + _fps * 15
                                    logger.info(_signal_report(samples, _sample_rate, offset_hz, audio_chunk))

                                # Pace to target FPS
                                elapsed = time.monotonic() - frame_start
                                sleep_time = frame_interval - elapsed
                                if sleep_time > 0:
                                    stop_evt.wait(sleep_time)

                        except Exception as e:
                            logger.exception(f"Waterfall reader stopped on an error: {e}")

                    reader_thread = threading.Thread(
                        target=fft_reader,
                        args=(
                            iq_process,
                            send_queue,
                            stop_event,
                            fft_size,
                            avg_count,
                            fps,
                            sample_rate,
                            start_freq,
                            end_freq,
                            center_freq_mhz,
                            db_min,
                            db_max,
                            to_complex,
                            int(sample_rate * IQ_RETUNE_SKIP_SECONDS) * iq_sample_bytes if retune_in_place else 0,
                            iq_bytes_read,
                            iq_last_data,
                            iq_sample_bytes,
                        ),
                        daemon=True,
                    )
                    iq_last_data[0] = time.monotonic()
                    reader_thread.start()

                elif cmd in ("tune", "set_vfo"):
                    if not iq_process or claimed_device is None or iq_process.poll() is not None:
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": "Waterfall capture is not running",
                                }
                            )
                        )
                        continue
                    try:
                        shared = get_shared_capture_status()
                        vfo_freq_mhz = float(
                            data.get(
                                "vfo_freq_mhz",
                                data.get("frequency_mhz", data.get("center_freq_mhz", capture_center_mhz)),
                            )
                        )
                        squelch = int(data.get("squelch", shared.get("monitor_squelch", 0)))
                        modulation = str(data.get("modulation", shared.get("monitor_modulation", "wfm")))
                    except (TypeError, ValueError) as exc:
                        ws.send(
                            json.dumps(
                                {
                                    "status": "error",
                                    "message": f"Invalid tune request: {exc}",
                                }
                            )
                        )
                        continue

                    if not (capture_start_freq <= vfo_freq_mhz <= capture_end_freq):
                        ws.send(
                            json.dumps(
                                {
                                    "status": "retune_required",
                                    "message": "Frequency outside current capture span",
                                    "capture_start_freq": capture_start_freq,
                                    "capture_end_freq": capture_end_freq,
                                    "vfo_freq_mhz": vfo_freq_mhz,
                                }
                            )
                        )
                        continue

                    monitor_enabled = bool(shared.get("monitor_enabled"))
                    _level_report_due.set()
                    _set_shared_monitor(
                        enabled=monitor_enabled,
                        frequency_mhz=vfo_freq_mhz,
                        modulation=modulation,
                        squelch=squelch,
                    )
                    ws.send(
                        json.dumps(
                            {
                                "status": "tuned",
                                "vfo_freq_mhz": vfo_freq_mhz,
                                "start_freq": capture_start_freq,
                                "end_freq": capture_end_freq,
                                "center_mhz": capture_center_mhz,
                            }
                        )
                    )

                elif cmd == "gain":
                    # Gain changes on the running capture: nothing restarts and
                    # the audio carries on.
                    if not iq_process or iq_process.poll() is not None or iq_retune_key is None:
                        # A capture that takes its gain only when it starts
                        # (rtl_sdr, rx_sdr): the client restarts it.
                        ws.send(json.dumps({"status": "gain", "restart": True}))
                        continue
                    try:
                        gain_raw = data.get("gain")
                        new_gain = _parse_gain(gain_raw)
                        gain_sdr_type = _resolve_sdr_type(str(iq_retune_key[0]))
                        gain_cmd = SDRFactory.get_builder(gain_sdr_type).build_iq_capture_command(
                            device=_build_dummy_device(int(iq_retune_key[1]), gain_sdr_type),
                            frequency_mhz=capture_center_mhz,
                            sample_rate=int(iq_retune_key[2]),
                            gain=new_gain,
                        )
                    except (TypeError, ValueError, NotImplementedError) as exc:
                        ws.send(json.dumps({"status": "error", "message": f"Invalid gain: {exc}"}))
                        continue
                    if not set_iq_capture_gain(iq_process, gain_argument(gain_cmd)):
                        ws.send(json.dumps({"status": "error", "message": "Could not set gain"}))
                        continue
                    # A later start that asks for this gain finds the capture as it wants it.
                    iq_retune_key = (*iq_retune_key[:3], new_gain, *iq_retune_key[4:])
                    _level_report_due.set()
                    ws.send(json.dumps({"status": "gain", "gain": "auto" if new_gain is None else new_gain}))

                elif cmd == "stop":
                    stop_event.set()
                    if reader_thread and reader_thread.is_alive():
                        reader_thread.join(timeout=2)
                        reader_thread = None
                    if iq_process:
                        safe_terminate(iq_process, timeout=IQ_STOP_TIMEOUT)
                        unregister_process(iq_process)
                        iq_process = None
                    iq_retune_key = None
                    if claimed_device is not None:
                        app_module.release_sdr_device(claimed_device, claimed_sdr_type)
                        claimed_device = None
                        claimed_sdr_type = "rtlsdr"
                    _set_shared_capture_state(running=False, generation=my_generation)
                    my_generation = None
                    stop_event = threading.Event()
                    ws.send(json.dumps({"status": "stopped"}))

        except Exception as e:
            logger.info(f"WebSocket waterfall closed: {e}")
        finally:
            # Cleanup — use generation guard so a stale handler cannot
            # clobber shared state owned by a newer WS connection.
            stop_event.set()
            if reader_thread and reader_thread.is_alive():
                reader_thread.join(timeout=2)
            if iq_process:
                safe_terminate(iq_process, timeout=IQ_STOP_TIMEOUT)
                unregister_process(iq_process)
            if claimed_device is not None:
                app_module.release_sdr_device(claimed_device, claimed_sdr_type)
            _set_shared_capture_state(running=False, generation=my_generation)
            # Complete WebSocket close handshake, then shut down the
            # raw socket so Werkzeug cannot write its HTTP 200 response
            # on top of the WebSocket stream (which browsers see as
            # "Invalid frame header").
            with suppress(Exception):
                ws.close()
            with suppress(Exception):
                ws.sock.shutdown(socket.SHUT_RDWR)
            with suppress(Exception):
                ws.sock.close()
            _unregister_session(session)
            logger.info("WebSocket waterfall client disconnected")
