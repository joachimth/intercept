"""Tests for the retunable I/Q capture helper glue."""

import subprocess
import sys

import pytest

import utils.iq_stream as iq_stream
from routes.waterfall_websocket import _build_dummy_device, _retune_key
from utils.sdr import SDRFactory, SDRType


@pytest.fixture
def helper_installed(monkeypatch):
    monkeypatch.setattr(iq_stream, "get_tool_path", lambda name: f"/usr/local/bin/{name}")


def _rx_sdr_cmd(sdr_type, **kwargs):
    builder = SDRFactory.get_builder(sdr_type)
    cmd = builder.build_iq_capture_command(
        device=_build_dummy_device(0, sdr_type), frequency_mhz=98.0, sample_rate=2000000, **kwargs
    )
    cmd[0] = "/usr/local/bin/rx_sdr"
    return cmd


def test_sdrplay_command_keeps_device_and_gain_spelling(helper_installed):
    cmd = iq_stream.build_retunable_iq_command(_rx_sdr_cmd(SDRType.SDRPLAY, gain=40, bias_t=True))
    assert cmd == [
        "/usr/local/bin/soapy_iq_stream",
        "-d",
        "driver=sdrplay",
        "-f",
        "98000000",
        "-s",
        "2000000",
        "-g",
        "RFGR=3,IFGR=33,AGC=0",
        "-T",
    ]


@pytest.mark.parametrize(
    "sdr_type",
    [SDRType.SDRPLAY, SDRType.HACKRF, SDRType.AIRSPY, SDRType.LIME_SDR, SDRType.USRP, SDRType.BLADE_RF],
)
def test_every_soapy_builder_translates(helper_installed, sdr_type):
    rx_sdr = _rx_sdr_cmd(sdr_type, gain=20)
    cmd = iq_stream.build_retunable_iq_command(rx_sdr)
    assert cmd is not None
    assert cmd[cmd.index("-d") + 1] == rx_sdr[rx_sdr.index("-d") + 1]
    assert cmd[cmd.index("-g") + 1] == rx_sdr[rx_sdr.index("-g") + 1]
    assert "-" not in cmd and "-F" not in cmd


def test_auto_gain_passes_no_gain(helper_installed):
    cmd = iq_stream.build_retunable_iq_command(_rx_sdr_cmd(SDRType.SDRPLAY))
    assert "-g" not in cmd


def test_no_helper_means_no_command(monkeypatch):
    monkeypatch.setattr(iq_stream, "get_tool_path", lambda name: None)
    assert iq_stream.build_retunable_iq_command(_rx_sdr_cmd(SDRType.SDRPLAY)) is None


def test_other_tools_and_formats_are_left_alone(helper_installed):
    assert iq_stream.build_retunable_iq_command(["rtl_sdr", "-f", "98000000", "-"]) is None
    assert iq_stream.build_retunable_iq_command(["hackrf_transfer", "-r", "-"]) is None
    assert iq_stream.build_retunable_iq_command(["rx_sdr", "-d", "x", "-f", "1", "-s", "2", "-F", "CS16", "-"]) is None
    assert iq_stream.build_retunable_iq_command(["rx_sdr", "-d", "x", "-f", "1", "-s", "2", "-p", "5", "-"]) is None
    assert iq_stream.build_retunable_iq_command([]) is None


def test_busy_errors_are_recognised():
    assert iq_stream.is_device_busy_error(
        "SoapySDRDevice_make failed\nFailed to open sdr device matching 'driver=sdrplay'."
    )
    assert iq_stream.is_device_busy_error("usb_claim_interface error -6")
    assert not iq_stream.is_device_busy_error("Unsupported sample rate")
    assert not iq_stream.is_device_busy_error("")


def test_retune_writes_frequency_in_hz():
    proc = subprocess.Popen([sys.executable, "-c", "import sys; print(sys.stdin.readline().strip())"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # fmt: skip
    assert iq_stream.retune(proc, 100.3) is True
    assert proc.stdout.readline().strip() == b"F 100300000"
    proc.wait(timeout=5)
    proc.stdout.close()
    proc.stdin.close()
    assert iq_stream.retune(proc, 100.3) is False
    assert iq_stream.retune(None, 100.3) is False


def test_wait_for_first_samples_sees_data_and_early_exit():
    streaming = subprocess.Popen(
        [sys.executable, "-c", "import sys,time; time.sleep(0.2); sys.stdout.write('x'); sys.stdout.flush(); time.sleep(5)"],
        stdout=subprocess.PIPE,
    )  # fmt: skip
    try:
        assert iq_stream.wait_for_first_samples(streaming, timeout=3.0) is True
    finally:
        streaming.kill()
        streaming.wait()
        streaming.stdout.close()

    failed = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"], stdout=subprocess.PIPE)
    assert iq_stream.wait_for_first_samples(failed, timeout=3.0) is False
    failed.stdout.close()


def test_retune_key_ignores_frequency_only():
    base = {"center_freq_mhz": 98.0, "span_mhz": 2.0, "sdr_type": "sdrplay", "device": 0, "gain": 40}
    assert _retune_key(base) is not None
    assert _retune_key(base) == _retune_key({**base, "center_freq_mhz": 433.92, "vfo_freq_mhz": 433.9})
    assert _retune_key(base) != _retune_key({**base, "gain": 30})
    assert _retune_key(base) != _retune_key({**base, "span_mhz": 0.5})
    assert _retune_key(base) != _retune_key({**base, "device": 1})
    assert _retune_key(base) != _retune_key({**base, "bias_t": True})


def test_retune_key_rejects_invalid_requests():
    assert _retune_key({"center_freq_mhz": 0, "sdr_type": "sdrplay"}) is None
    assert _retune_key({"center_freq_mhz": "abc", "sdr_type": "sdrplay"}) is None
    assert _retune_key({"center_freq_mhz": 98.0, "span_mhz": -1, "sdr_type": "sdrplay"}) is None


def test_sixteen_bit_samples_on_request(helper_installed):
    cmd = iq_stream.build_retunable_iq_command(_rx_sdr_cmd(SDRType.SDRPLAY), sample_bits=16)
    assert cmd[-2:] == ["-b", "16"]
    assert "-b" not in iq_stream.build_retunable_iq_command(_rx_sdr_cmd(SDRType.SDRPLAY))


def test_sdrplay_gain_chooses_the_rf_step_and_keeps_agc():
    """More gain is a lower RF gain-reduction step; the IF stage stays automatic."""
    builder = SDRFactory.get_builder(SDRType.SDRPLAY)
    assert builder.capture_gain(60) == "RFGR=0,IFGR=20,AGC=0"
    assert builder.capture_gain(40) == "RFGR=3,IFGR=33,AGC=0"
    assert builder.capture_gain(0) == "RFGR=9,IFGR=59,AGC=0"
    assert iq_stream.gain_argument(_rx_sdr_cmd(SDRType.SDRPLAY, gain=20)) == "RFGR=6,IFGR=46,AGC=0"
    assert iq_stream.gain_argument(_rx_sdr_cmd(SDRType.SDRPLAY)) == ""


def test_set_gain_writes_a_command():
    class Pipe:
        def __init__(self):
            self.written = b""

        def write(self, data):
            self.written += data

        def flush(self):
            pass

    class Proc:
        stdin = Pipe()

        def poll(self):
            return None

    proc = Proc()
    assert iq_stream.set_gain(proc, "RFGR=2,AGC=1")
    assert iq_stream.set_gain(proc, "")
    assert proc.stdin.written == b"G RFGR=2,AGC=1\nG auto\n"
    assert not iq_stream.set_gain(None, "1")
