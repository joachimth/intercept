"""The waterfall's monitor audio: clean, continuous and at the right rate."""

import numpy as np
import pytest

from utils.monitor_demod import AUDIO_SAMPLE_RATE, MonitorDemodulator
from utils.waterfall_fft import cs16_to_complex

FS = 2_000_000
SLICE = FS // 20  # what the waterfall hands over at 20 frames a second


def _broadcast_fm(tone_hz: float, offset_hz: float, seconds: float = 1.5) -> np.ndarray:
    """A station as it is on the air: audio, stereo pilot, stereo difference
    signal and RDS, with a stronger neighbour 300 kHz away."""
    t = np.arange(int(FS * seconds)) / FS

    def station(tone, deviation=75000.0):
        multiplex = (
            0.45 * np.sin(2 * np.pi * tone * t)
            + 0.09 * np.sin(2 * np.pi * 19000 * t)
            + 0.35 * np.sin(2 * np.pi * 3100 * t) * np.sin(2 * np.pi * 38000 * t)
            + 0.05 * np.sin(2 * np.pi * 57000 * t)
        )
        return np.exp(1j * 2 * np.pi * deviation * np.cumsum(multiplex) / FS)

    wanted = station(tone_hz) * np.exp(1j * 2 * np.pi * offset_hz * t)
    neighbour = 1.5 * station(2300.0) * np.exp(1j * 2 * np.pi * (offset_hz + 300e3) * t)
    return (0.2 * (wanted + neighbour)).astype(np.complex64)


def _run(demod: MonitorDemodulator, iq: np.ndarray) -> np.ndarray:
    out = b""
    for start in range(0, iq.size, SLICE):
        chunk = demod.process(iq[start : start + SLICE])
        if chunk:
            out += chunk
    return np.frombuffer(out, dtype=np.int16).astype(np.float64) / 32768.0


def _sinad_db(audio: np.ndarray, tone_hz: float) -> float:
    audio = audio[AUDIO_SAMPLE_RATE // 5 :]
    spectrum = np.abs(np.fft.rfft(audio * np.hanning(audio.size))) ** 2
    freqs = np.fft.rfftfreq(audio.size, 1.0 / AUDIO_SAMPLE_RATE)
    tone = spectrum[np.abs(freqs - tone_hz) < 20].sum()
    band = spectrum[(freqs > 50) & (freqs < 15000)].sum()
    return 10 * np.log10(tone / (band - tone))


def test_broadcast_fm_is_clean():
    """Slice boundaries, the stereo multiplex and a strong neighbour must not
    be heard. The per-slice demodulator this replaced managed about 6 dB."""
    iq = _broadcast_fm(1000.0, offset_hz=-401_500.0)
    audio = _run(MonitorDemodulator(FS, "wfm", -401_500.0), iq)
    assert _sinad_db(audio, 1000.0) > 40.0


def test_level_is_steady_and_not_clipped():
    iq = _broadcast_fm(1000.0, offset_hz=0.0)
    audio = _run(MonitorDemodulator(FS, "wfm", 0.0), iq)[AUDIO_SAMPLE_RATE // 5 :]
    blocks = audio[: audio.size // 2400 * 2400].reshape(-1, 2400)
    rms = np.sqrt((blocks**2).mean(axis=1))
    assert np.max(np.abs(audio)) < 0.99
    assert rms.min() > 0.1
    assert rms.max() / rms.min() < 1.1  # the old one rescaled every slice


def test_output_rate_matches_the_input():
    """Audio must come out at 48 kHz exactly, or the player drifts."""
    iq = _broadcast_fm(1000.0, offset_hz=0.0, seconds=2.0)
    audio = _run(MonitorDemodulator(FS, "wfm", 0.0), iq)
    assert abs(audio.size - 2 * AUDIO_SAMPLE_RATE) < 400


@pytest.mark.parametrize("mode", ["fm", "am", "usb", "lsb"])
def test_other_modes_produce_audio(mode):
    t = np.arange(FS) / FS
    if mode == "fm":
        iq = np.exp(1j * 2 * np.pi * 2500 * np.cumsum(np.sin(2 * np.pi * 1000 * t)) / FS)
    elif mode == "am":
        iq = (1 + 0.5 * np.sin(2 * np.pi * 1000 * t)).astype(np.complex128)
    else:
        iq = np.exp(1j * 2 * np.pi * (1000 if mode == "usb" else -1000) * t)
    audio = _run(MonitorDemodulator(FS, mode, 0.0), (0.3 * iq).astype(np.complex64))
    assert audio.size > AUDIO_SAMPLE_RATE * 0.9
    assert _sinad_db(audio, 1000.0) > 20.0


def test_moving_inside_the_capture_keeps_working():
    iq = _broadcast_fm(1000.0, offset_hz=200_000.0)
    demod = MonitorDemodulator(FS, "wfm", 0.0)
    demod.process(iq[:SLICE])
    demod.set_offset(200_000.0)
    audio = _run(demod, iq[SLICE:])
    assert _sinad_db(audio, 1000.0) > 40.0


def test_cs16_to_complex():
    raw = np.array([16384, -16384, 0, 32767], dtype=np.int16).tobytes()
    samples = cs16_to_complex(raw)
    assert samples.dtype == np.complex64
    assert samples[0] == pytest.approx(0.5 - 0.5j)
    assert samples[1].imag == pytest.approx(1.0, abs=1e-4)
