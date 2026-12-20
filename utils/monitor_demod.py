"""Monitor audio from the waterfall's I/Q stream.

The waterfall hands over its samples a slice at a time (50 ms at 20 frames a
second). Demodulating each slice on its own, as was done before, is audible:

* levels were set per slice (each one scaled to its own peak), so the volume
  jumped twenty times a second and quiet passages were turned up to full;
* nothing carried over between slices, so every boundary clicked;
* the signal was brought down to the audio rate without a filter, which folds
  everything above the audio band back into it: for broadcast FM that is the
  stereo pilot, the stereo difference signal, RDS and the noise above them;
* broadcast FM was played without de-emphasis, so it hissed.

``MonitorDemodulator`` keeps its state from one slice to the next and does the
job in the usual order: shift the wanted channel to zero, filter and decimate
it, demodulate, filter to the audio band (with de-emphasis for broadcast FM),
resample to the output rate, and set the level with a slow gain rather than a
per-slice one.
"""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

AUDIO_SAMPLE_RATE = 48000

# Broadcast FM in Europe is pre-emphasised with a 50 µs time constant.
WFM_DEEMPHASIS_SECONDS = 50e-6
WFM_DEVIATION_HZ = 75000.0

# (channel half-width in Hz, channel sample rate to aim for, audio cutoff in Hz)
_MODES = {
    "wfm": (100000.0, 240000.0, 15000.0),
    "fm": (7500.0, 48000.0, 3400.0),
    "am": (5000.0, 48000.0, 4500.0),
    "usb": (3000.0, 48000.0, 3000.0),
    "lsb": (3000.0, 48000.0, 3000.0),
}


def _lowpass_taps(num_taps: int, cutoff_hz: float, fs: float) -> np.ndarray:
    """Windowed-sinc low-pass with unity gain at DC."""
    n = np.arange(num_taps, dtype=np.float64) - (num_taps - 1) / 2.0
    taps = np.sinc(2.0 * cutoff_hz / fs * n) * np.blackman(num_taps)
    return (taps / np.sum(taps)).astype(np.float32)


def _audio_taps(num_taps: int, cutoff_hz: float, fs: float, deemphasis_seconds: float = 0.0) -> np.ndarray:
    """Audio low-pass, optionally with the de-emphasis curve folded in."""
    taps = _lowpass_taps(num_taps, cutoff_hz, fs).astype(np.float64)
    if deemphasis_seconds > 0:
        # Shape the low-pass by the single-pole de-emphasis response.
        size = 1 << int(np.ceil(np.log2(num_taps * 8)))
        freqs = np.fft.rfftfreq(size, d=1.0 / fs)
        response = 1.0 / np.sqrt(1.0 + (2.0 * np.pi * freqs * deemphasis_seconds) ** 2)
        shaped = np.fft.irfft(response, size)
        shaped = np.roll(shaped, num_taps // 2)[:num_taps] * np.blackman(num_taps)
        shaped /= np.sum(shaped)
        taps = np.convolve(taps, shaped)
        taps /= np.sum(taps)
    return taps.astype(np.float32)


class _FirDecimator:
    """A FIR filter that keeps its history between calls and decimates."""

    def __init__(self, taps: np.ndarray, decimation: int = 1):
        self._taps = np.ascontiguousarray(taps[::-1])
        self._decimation = max(1, int(decimation))
        self._pending = np.zeros(0, dtype=taps.dtype)

    def process(self, samples: np.ndarray) -> np.ndarray:
        buf = np.concatenate((self._pending, samples)) if self._pending.size else samples
        width = self._taps.size
        if buf.size < width:
            self._pending = buf.copy()
            return np.zeros(0, dtype=buf.dtype)
        count = (buf.size - width) // self._decimation + 1
        windows = sliding_window_view(buf, width)[:: self._decimation][:count]
        out = windows @ self._taps
        self._pending = buf[count * self._decimation :].copy()
        return out


class MonitorDemodulator:
    """Turns successive slices of I/Q into 16-bit mono audio at 48 kHz.

    One instance serves one tuning: the caller makes a new one when the sample
    rate, the mode or the capture's centre frequency changes, and after a gap
    in the samples. Moving the monitored frequency inside the capture only
    needs ``set_offset``.
    """

    def __init__(self, sample_rate: int, modulation: str = "wfm", offset_hz: float = 0.0):
        self.sample_rate = int(sample_rate)
        self.requested_modulation = str(modulation or "wfm").lower()
        self.modulation = self.requested_modulation.strip()
        if self.modulation not in _MODES:
            self.modulation = "wfm"
        self.offset_hz = float(offset_hz)
        self._phase = 0.0

        half_width, target_rate, audio_cutoff = _MODES[self.modulation]
        fs = float(self.sample_rate)
        decimation = max(1, int(fs // target_rate))
        self._channel_rate = fs / decimation
        half_width = min(half_width, self._channel_rate * 0.42)
        channel_taps = max(31, min(1025, 12 * decimation + 1))
        self._channel = _FirDecimator(_lowpass_taps(channel_taps, half_width, fs).astype(np.complex64), decimation)

        audio_cutoff = min(audio_cutoff, self._channel_rate * 0.42)
        # Enough taps to be well down at the 19 kHz stereo pilot for broadcast FM.
        transition = 4000.0 if self.modulation == "wfm" else max(600.0, audio_cutoff * 0.35)
        audio_taps = int(min(511, max(31, 4.0 * self._channel_rate / transition))) | 1
        deemphasis = WFM_DEEMPHASIS_SECONDS if self.modulation == "wfm" else 0.0
        self._audio = _FirDecimator(_audio_taps(audio_taps, audio_cutoff, self._channel_rate, deemphasis), 1)

        self._last_iq = None  # previous channel sample, for the discriminator
        self._dc = 0.0
        self._dc_started = False
        self._gain = 0.0  # slow gain for the modes whose level depends on the signal
        self._resample_pos = 0.0
        self._resample_last = None

    def set_offset(self, offset_hz: float) -> None:
        """Monitor another frequency inside the same capture."""
        if abs(float(offset_hz) - self.offset_hz) < 0.5:
            return
        self.offset_hz = float(offset_hz)
        # The filters still hold the old channel: start them clean rather
        # than let a burst of it through.
        self.__init__(self.sample_rate, self.requested_modulation, self.offset_hz)

    def _shift(self, samples: np.ndarray) -> np.ndarray:
        if self.offset_hz == 0.0:
            return samples.astype(np.complex64, copy=False)
        step = 2.0 * np.pi * self.offset_hz / float(self.sample_rate)
        phases = self._phase + step * np.arange(samples.size, dtype=np.float64)
        self._phase = float((self._phase + step * samples.size) % (2.0 * np.pi))
        return (samples * np.exp(-1j * phases)).astype(np.complex64)

    def _detect(self, channel: np.ndarray) -> np.ndarray:
        mod = self.modulation
        if mod in ("wfm", "fm"):
            previous = channel[:1] if self._last_iq is None else np.array([self._last_iq], dtype=channel.dtype)
            joined = np.concatenate((previous, channel))
            self._last_iq = channel[-1]
            return np.angle(joined[1:] * np.conj(joined[:-1])).astype(np.float32)
        if mod == "am":
            return np.abs(channel).astype(np.float32)
        if mod == "lsb":
            return -np.real(channel).astype(np.float32)
        return np.real(channel).astype(np.float32)

    def _remove_dc(self, audio: np.ndarray) -> np.ndarray:
        """Follow the average slowly; a per-slice average would click."""
        mean = float(np.mean(audio))
        target = self._dc + 0.2 * (mean - self._dc) if self._dc_started else mean
        ramp = np.linspace(self._dc if self._dc_started else mean, target, audio.size, dtype=np.float32)
        self._dc = target
        self._dc_started = True
        return audio - ramp

    def _level(self, audio: np.ndarray) -> np.ndarray:
        if self.modulation == "wfm":
            # The discriminator output is proportional to deviation, so a
            # fixed scale gives every station its own, correct, loudness.
            full_scale = 2.0 * np.pi * WFM_DEVIATION_HZ / self._channel_rate
            return audio * np.float32(0.9 / full_scale)

        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        wanted = min(200.0, 0.7 / peak) if peak > 1e-6 else self._gain
        if self.modulation == "fm":
            # Narrow FM: deviation of a few kHz. Do not turn noise up further.
            wanted = min(wanted, self._channel_rate / (2.0 * np.pi * 2500.0))
        if self._gain <= 0.0:
            new_gain = wanted
        elif wanted < self._gain:
            new_gain = wanted  # too loud: come down within this slice
        else:
            new_gain = self._gain + 0.05 * (wanted - self._gain)  # recover over a second or so
        ramp = np.linspace(self._gain if self._gain > 0.0 else new_gain, new_gain, audio.size, dtype=np.float32)
        self._gain = new_gain
        return audio * ramp

    def _resample(self, audio: np.ndarray) -> np.ndarray:
        """Linear interpolation to 48 kHz with the position carried over.

        The input is band-limited far below its own rate by the audio filter,
        where linear interpolation is accurate.
        """
        if self._resample_last is not None:
            audio = np.concatenate((np.array([self._resample_last], dtype=np.float32), audio))
        if audio.size < 2:
            if audio.size:
                self._resample_last = float(audio[-1])
            return np.zeros(0, dtype=np.float32)
        step = self._channel_rate / float(AUDIO_SAMPLE_RATE)
        last_index = audio.size - 1
        count = int(np.floor((last_index - self._resample_pos) / step)) + 1 if self._resample_pos <= last_index else 0
        positions = self._resample_pos + step * np.arange(count, dtype=np.float64)
        positions = positions[positions < last_index]
        out = np.interp(positions, np.arange(audio.size, dtype=np.float64), audio).astype(np.float32)
        next_pos = self._resample_pos + step * positions.size
        self._resample_pos = next_pos - last_index
        self._resample_last = float(audio[-1])
        return out

    def process(self, samples: np.ndarray, squelch: int = 0) -> bytes | None:
        """Demodulate one slice. Returns PCM bytes, or None if there is nothing yet."""
        if samples.size < 2 or self.sample_rate <= 0:
            return None
        if abs(self.offset_hz) > self.sample_rate * 0.49:
            return None

        channel = self._channel.process(self._shift(samples))
        if channel.size == 0:
            return None
        detected = self._detect(channel)
        audio = self._audio.process(detected)
        if audio.size == 0:
            return None
        audio = self._remove_dc(audio)
        audio = self._level(audio)
        audio = self._resample(audio)
        if audio.size == 0:
            return None

        if squelch > 0:
            rms = float(np.sqrt(np.mean(audio * audio) + 1e-12))
            if min(100.0, rms * 450.0) < float(squelch):
                audio = np.zeros_like(audio)

        return (np.clip(audio, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
