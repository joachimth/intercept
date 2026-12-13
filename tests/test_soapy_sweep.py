"""Spectrum sweep on SoapySDR receivers (utils/soapy_sweep.py)."""

import sys
import textwrap

import numpy as np
import pytest

from utils import soapy_sweep
from utils.soapy_sweep import SoapySweeper, SweepError, fft_size_for, pick_sample_rate, power_row, step_centres

RATE = 2_000_000


def _tone(offset_hz: float, count: int, amplitude: float = 0.5) -> bytes:
    """Unsigned 8-bit I/Q of a carrier ``offset_hz`` from the centre."""
    t = np.arange(count) / RATE
    iq = amplitude * np.exp(2j * np.pi * offset_hz * t)
    out = np.empty(count * 2, dtype=np.uint8)
    out[0::2] = np.clip(iq.real * 127.5 + 127.5, 0, 255)
    out[1::2] = np.clip(iq.imag * 127.5 + 127.5, 0, 255)
    return out.tobytes()


def test_sample_rate_prefers_about_two_megasamples():
    assert pick_sample_rate([250_000, 1_024_000, 2_048_000, 2_400_000, 3_200_000]) == 2_400_000
    assert pick_sample_rate([2_500_000, 10_000_000]) == 2_500_000
    assert pick_sample_rate([3_000_000, 6_000_000]) == 3_000_000
    assert pick_sample_rate([]) == soapy_sweep.DEFAULT_SAMPLE_RATE
    assert pick_sample_rate(None) == soapy_sweep.DEFAULT_SAMPLE_RATE


def test_fft_size_gives_bins_no_wider_than_asked():
    assert RATE / fft_size_for(RATE, 100_000) <= 100_000
    assert RATE / fft_size_for(RATE, 10_000) <= 10_000
    assert fft_size_for(RATE, 5_000_000) == soapy_sweep.MIN_FFT_SIZE
    assert fft_size_for(RATE, 1) == soapy_sweep.MAX_FFT_SIZE


def test_steps_cover_the_band_without_gaps():
    centres = step_centres(88_000_000, 108_000_000, RATE)
    usable = RATE * soapy_sweep.USABLE_FRACTION
    assert centres[0] - usable / 2 == pytest.approx(88_000_000, abs=1)
    assert centres[-1] + usable / 2 >= 108_000_000
    assert all(b - a == pytest.approx(usable, abs=1) for a, b in zip(centres, centres[1:]))
    assert len(step_centres(433_000_000, 434_000_000, RATE)) == 1


def test_carrier_is_found_at_its_frequency():
    centre = 433_500_000
    hz_low, hz_step, values = power_row(_tone(250_000, 65536), centre, RATE, 256)
    peak = int(np.argmax(values))
    assert hz_low + peak * hz_step == pytest.approx(centre + 250_000, abs=hz_step)
    assert max(values) - float(np.median(values)) > 30
    assert -20 < max(values) < 0  # dB relative to full scale


def test_receiver_dc_spike_is_not_reported():
    # A constant offset, as a zero-IF receiver adds at its centre frequency.
    raw = (np.frombuffer(_tone(250_000, 65536, amplitude=0.05), dtype=np.uint8).astype(np.int16) + 40).clip(0, 255)
    hz_low, hz_step, values = power_row(raw.astype(np.uint8).tobytes(), 100_000_000, RATE, 256)
    centre_bin = round((100_000_000 - hz_low) / hz_step)
    assert max(values[centre_bin - 2 : centre_bin + 3]) < max(values) - 20


def test_too_little_data_gives_no_row():
    assert power_row(b"\x80" * 100, 100_000_000, RATE, 256) is None


# A stand-in for soapy_iq_stream: a carrier fixed at 100.0 MHz, seen from
# whatever centre frequency it was last told to tune to.
FAKE_HELPER = textwrap.dedent(
    """
    import os, select, sys
    import numpy as np
    rate, centre, carrier = 2_000_000, float(sys.argv[1]), 100_000_000
    mode = sys.argv[2] if len(sys.argv) > 2 else "ok"
    if mode == "busy":
        sys.stderr.write("SoapySDRDevice_make failed: device busy\\n")
        sys.exit(1)
    n, phase, sent = 16384, 0.0, 0
    rng = np.random.default_rng(1)
    out = sys.stdout.buffer
    while True:
        while select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline()
            if not line or line.startswith("Q"):
                sys.exit(0)
            if line.startswith("F "):
                centre = float(line.split()[1])
        step = 2 * np.pi * (carrier - centre) / rate
        ph = phase + step * np.arange(n)
        phase = (phase + step * n) % (2 * np.pi)
        buf = np.empty(n * 2, dtype=np.uint8)
        level = 60 if abs(carrier - centre) < rate / 2 else 0  # out of the passband: noise only
        buf[0::2] = np.cos(ph) * level + 127.5 + rng.normal(0, 2, n)
        buf[1::2] = np.sin(ph) * level + 127.5 + rng.normal(0, 2, n)
        out.write(buf.tobytes()); out.flush()
        sent += n
        if mode == "stall" and sent > rate:
            select.select([], [], [], 60)
    """
)


@pytest.fixture
def fake_helper(tmp_path):
    script = tmp_path / "fake_soapy_iq_stream.py"
    script.write_text(FAKE_HELPER)
    return lambda *args: [sys.executable, str(script), *args]


def test_sweep_finds_a_carrier_and_retunes_one_process(fake_helper):
    with SoapySweeper(fake_helper("88000000"), RATE) as sweeper:
        rows = sweeper.band(98_000_000, 102_000_000, 10_000)
        process = sweeper._process
        quiet = sweeper.band(433_000_000, 434_000_000, 10_000)
        assert sweeper._process is process  # retuned, not reopened
    assert process.poll() is not None  # closed with the sweeper

    assert len(rows) == 3
    assert rows[0][0] >= 98_000_000
    assert rows[-1][0] + rows[-1][1] * (len(rows[-1][2]) - 1) <= 102_000_000
    best = max(((db, hz_low + i * step) for hz_low, step, values in rows for i, db in enumerate(values)))
    assert best[1] == pytest.approx(100_000_000, abs=10_000)

    # The carrier is far outside this band: nothing stands out.
    ((_, _, values),) = quiet
    assert max(values) - float(np.median(values)) < 15


def test_stop_check_ends_the_band_early(fake_helper):
    calls = []

    def stop():
        calls.append(1)
        return len(calls) > 2

    with SoapySweeper(fake_helper("88000000"), RATE) as sweeper:
        rows = sweeper.band(88_000_000, 108_000_000, 100_000, stop)
    assert len(rows) == 2


def test_receiver_that_cannot_be_opened_is_reported(fake_helper):
    with SoapySweeper(fake_helper("88000000", "busy"), RATE) as sweeper, pytest.raises(SweepError, match="in use"):
        sweeper.band(88_000_000, 90_000_000, 100_000)


def test_receiver_that_stops_delivering_is_reported(fake_helper, monkeypatch):
    monkeypatch.setattr(soapy_sweep, "READ_TIMEOUT", 0.5)
    with SoapySweeper(fake_helper("88000000", "stall"), RATE) as sweeper, pytest.raises(SweepError, match="stopped"):
        sweeper.band(88_000_000, 108_000_000, 100_000)
