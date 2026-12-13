"""Spectrum sweep for SoapySDR receivers (SDRplay, Airspy, LimeSDR, ...).

``rtl_power`` only drives RTL-SDR dongles and ``hackrf_sweep`` only a HackRF,
so a sweep had nothing to run on with any other receiver. This steps the
bundled ``soapy_iq_stream`` helper across a band, retuning it in place, and
turns each step into power-per-bin with an FFT. The rows it returns have the
same meaning as an ``rtl_power`` CSV line: lowest frequency, bin width and a
list of dB values.
"""

from __future__ import annotations

import contextlib
import os
import select
import subprocess
import tempfile
import time
from collections.abc import Callable

import numpy as np

from utils import iq_stream
from utils.process import register_process, safe_terminate, unregister_process

DEFAULT_SAMPLE_RATE = 2_000_000
# Share of the captured span that is kept; the rest is filter roll-off.
USABLE_FRACTION = 0.8
# Samples thrown away after a retune while the tuner settles.
SETTLE_SECONDS = 0.06
# Samples averaged for each step.
DWELL_SECONDS = 0.08
FIRST_DATA_TIMEOUT = 8.0
READ_TIMEOUT = 3.0
MIN_FFT_SIZE = 16
MAX_FFT_SIZE = 4096


class SweepError(RuntimeError):
    """The receiver could not be opened, or stopped delivering samples."""


def pick_sample_rate(supported: list[int] | None) -> int:
    """A rate near 2 MS/s that the receiver supports."""
    rates = sorted(r for r in (supported or []) if r >= 1_000_000)
    if not rates:
        return DEFAULT_SAMPLE_RATE
    modest = [r for r in rates if r <= 2_500_000]
    return modest[-1] if modest else rates[0]


def fft_size_for(sample_rate: int, bin_hz: int) -> int:
    """Power-of-two FFT size giving bins no wider than ``bin_hz``."""
    size = MIN_FFT_SIZE
    while size < MAX_FFT_SIZE and sample_rate / size > bin_hz:
        size *= 2
    return size


def step_centres(start_hz: int, end_hz: int, sample_rate: int) -> list[int]:
    """Centre frequencies whose usable spans cover start..end."""
    usable = sample_rate * USABLE_FRACTION
    count = max(1, int(np.ceil((end_hz - start_hz) / usable)))
    return [int(start_hz + usable * (i + 0.5)) for i in range(count)]


def power_row(raw: bytes, centre_hz: int, sample_rate: int, fft_size: int) -> tuple[int, float, list[float]] | None:
    """Average power spectrum of unsigned 8-bit I/Q as (hz_low, hz_step, dB values).

    dB is relative to full scale. The edges of the span are cropped, and the
    centre bins, where a zero-IF receiver puts its own DC spike, are filled
    in from their neighbours so the spike is not reported as a signal.
    """
    samples = np.frombuffer(raw, dtype=np.uint8)
    usable_pairs = (len(samples) // 2 // fft_size) * fft_size
    if usable_pairs == 0:
        return None
    iq = (samples[: usable_pairs * 2].astype(np.float32) - 127.5) / 127.5
    frames = (iq[0::2] + 1j * iq[1::2]).reshape(-1, fft_size)
    frames = frames - frames.mean(axis=1, keepdims=True)
    window = np.hanning(fft_size).astype(np.float32)
    spectrum = np.fft.fftshift(np.fft.fft(frames * window, axis=1), axes=1)
    power = (np.abs(spectrum) ** 2).mean(axis=0) / (window.sum() ** 2)

    mid = fft_size // 2
    power[mid - 1 : mid + 2] = (power[mid - 2] + power[mid + 2]) / 2

    keep = int(fft_size * USABLE_FRACTION / 2)
    cropped = power[mid - keep : mid + keep]
    db = 10 * np.log10(np.maximum(cropped, 1e-12))
    hz_step = sample_rate / fft_size
    hz_low = int(centre_hz - keep * hz_step)
    return hz_low, hz_step, [round(float(v), 2) for v in db]


class SoapySweeper:
    """One receiver, kept open for a whole sweep and retuned between steps."""

    def __init__(self, capture_command: list[str], sample_rate: int):
        """``capture_command`` is a ``soapy_iq_stream`` command line."""
        self.sample_rate = sample_rate
        self._command = capture_command
        self._process: subprocess.Popen | None = None
        self._stderr = None

    def __enter__(self) -> SoapySweeper:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _open(self) -> None:
        # stderr goes to a file: nothing reads it while the sweep runs, and a
        # full pipe would stall the receiver.
        self._stderr = tempfile.TemporaryFile()
        self._process = subprocess.Popen(
            self._command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            bufsize=0,
        )
        register_process(self._process)
        if not iq_stream.wait_for_first_samples(self._process, timeout=FIRST_DATA_TIMEOUT):
            raise SweepError(self._failure("could not open the receiver"))

    def _failure(self, fallback: str) -> str:
        process = self._process
        if process is None:
            return fallback
        text = ""
        if self._stderr is not None:
            with contextlib.suppress(OSError, ValueError):
                self._stderr.seek(0)
                text = self._stderr.read().decode("utf-8", errors="replace").strip()
        if iq_stream.is_device_busy_error(text):
            return "the receiver is in use or not found" + (f" ({text.splitlines()[-1][:160]})" if text else "")
        return text.splitlines()[-1][:200] if text else fallback

    def _read(self, count: int) -> bytes:
        """Exactly ``count`` bytes of I/Q, or raise if the stream stalls."""
        process = self._process
        fd = process.stdout.fileno()
        chunks: list[bytes] = []
        remaining = count
        deadline = time.monotonic() + READ_TIMEOUT
        while remaining > 0:
            ready, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                raise SweepError(self._failure("the receiver stopped delivering samples"))
            chunk = os.read(fd, min(remaining, 262144))
            if not chunk:
                raise SweepError(self._failure("the receiver stopped"))
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def band(
        self,
        start_hz: int,
        end_hz: int,
        bin_hz: int,
        stop_check: Callable[[], bool] | None = None,
    ) -> list[tuple[int, float, list[float]]]:
        """Sweep one band; returns a row per step."""
        fft_size = fft_size_for(self.sample_rate, bin_hz)
        settle = int(self.sample_rate * SETTLE_SECONDS) * 2
        dwell = max(fft_size * 8, int(self.sample_rate * DWELL_SECONDS)) * 2
        rows = []
        for centre in step_centres(start_hz, end_hz, self.sample_rate):
            if stop_check is not None and stop_check():
                break
            if self._process is None:
                self._open()
            if not iq_stream.retune(self._process, centre / 1e6):
                raise SweepError(self._failure("the receiver stopped"))
            self._read(settle)
            row = power_row(self._read(dwell), centre, self.sample_rate, fft_size)
            if row is None:
                continue
            hz_low, hz_step, values = row
            # Keep only the part of the last step that is inside the band.
            first = max(0, int(np.ceil((start_hz - hz_low) / hz_step)))
            last = min(len(values), int((end_hz - hz_low) / hz_step) + 1)
            if last > first:
                rows.append((int(hz_low + first * hz_step), hz_step, values[first:last]))
        return rows

    def close(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        with contextlib.suppress(OSError, ValueError):
            process.stdin.write(b"Q\n")
            process.stdin.flush()
        safe_terminate(process, timeout=5.0)
        unregister_process(process)
        for stream in (process.stdin, process.stdout, self._stderr):
            with contextlib.suppress(Exception):
                stream.close()
