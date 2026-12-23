"""readsb ADS-B commands for SoapySDR devices (#387)."""

import pytest

from utils.sdr.airspy import AirspyCommandBuilder
from utils.sdr.base import SDRDevice, SDRType
from utils.sdr.bladerf import BladeRFCommandBuilder
from utils.sdr.hydrasdr import HydraSDRCommandBuilder
from utils.sdr.limesdr import LimeSDRCommandBuilder
from utils.sdr.sdrplay import SDRPlayCommandBuilder
from utils.sdr.usrp import USRPCommandBuilder

BUILDERS = [
    (AirspyCommandBuilder, SDRType.AIRSPY),
    (BladeRFCommandBuilder, SDRType.BLADE_RF),
    (HydraSDRCommandBuilder, SDRType.HYDRA_SDR),
    (LimeSDRCommandBuilder, SDRType.LIME_SDR),
    (SDRPlayCommandBuilder, SDRType.SDRPLAY),
    (USRPCommandBuilder, SDRType.USRP),
]


@pytest.mark.parametrize("builder, sdr_type", BUILDERS, ids=lambda v: getattr(v, "__name__", None))
def test_readsb_command_matches_current_readsb(builder, sdr_type):
    device = SDRDevice(
        sdr_type=sdr_type,
        index=0,
        name="test",
        serial="abc123",
        driver=sdr_type.value,
        capabilities=builder.CAPABILITIES,
    )
    cmd = builder().build_adsb_command(device, gain=30)

    # wiedehopf readsb rejects "soapy"; a SoapySDR-only build has no --device
    assert cmd[cmd.index("--device-type") + 1] == "soapysdr"
    assert "--device" not in cmd
    assert "--soapy-device" in cmd
    # readsb 3.16 defaults --net-sbs-port to 0; INTERCEPT reads SBS on 30003
    assert cmd[cmd.index("--net-sbs-port") + 1] == "30003"


@pytest.mark.parametrize("builder, sdr_type", BUILDERS, ids=lambda v: getattr(v, "__name__", None))
def test_readsb_bias_tee_option(builder, sdr_type):
    device = SDRDevice(
        sdr_type=sdr_type,
        index=0,
        name="test",
        serial="abc123",
        driver=sdr_type.value,
        capabilities=builder.CAPABILITIES,
    )
    cmd = builder().build_adsb_command(device, gain=30, bias_t=True)
    # readsb rejects --enable-bias-t; its option is --enable-biastee
    assert "--enable-bias-t" not in cmd


def _rsp(serial="2401015D60"):
    return SDRDevice(
        sdr_type=SDRType.SDRPLAY,
        index=0,
        name="RSP1B",
        serial=serial,
        driver="sdrplay",
        capabilities=SDRPlayCommandBuilder.CAPABILITIES,
    )


def test_sdrplay_ais_command_uses_the_native_backend():
    """AIS-catcher reads ``-d`` as a serial; a SoapySDR string made it refuse to start."""
    cmd = SDRPlayCommandBuilder().build_ais_command(_rsp(), gain=40, tcp_port=10110)
    assert cmd[cmd.index("-d") + 1] == "2401015D60"
    assert not any("soapysdr" in part or "driver=" in part for part in cmd)
    assert cmd[cmd.index("-S") + 1 : cmd.index("-S") + 4] == ["10110", "JSON_FULL", "on"]
    assert cmd[cmd.index("-gs") + 1 :][:2] == ["GRDB", "40"]
    assert "-gr" not in cmd


def test_sdrplay_ais_command_without_serial_or_gain():
    cmd = SDRPlayCommandBuilder().build_ais_command(_rsp("N/A"), gain=None, udp_host="10.0.0.2", udp_port=10110)
    assert "-d" not in cmd and "-gs" not in cmd
    assert cmd[-3:] == ["-u", "10.0.0.2", "10110"]
