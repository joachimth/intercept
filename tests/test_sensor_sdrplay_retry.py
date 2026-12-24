"""rtl_433 on an SDRplay is retried when it fails to open the receiver at once."""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

import app as app_module
from routes import sensor as sensor_routes


def _process(exits_at_once):
    proc = MagicMock()
    proc.stdout.readline.return_value = b""
    proc.stderr.__iter__.return_value = iter([])
    proc.stderr.read.return_value = b"sdr_open_soapy: Failed to open sdr device matching 'driver=sdrplay'."
    if exits_at_once:
        proc.wait.return_value = 1
    else:
        proc.wait.side_effect = subprocess.TimeoutExpired("rtl_433", 1.0)
    return proc


@pytest.fixture
def started(client):
    app_module.sensor_process = None
    with (
        patch.object(app_module, "claim_sdr_device", return_value=None),
        patch.object(app_module, "release_sdr_device"),
        patch.object(sensor_routes, "register_process"),
        patch.object(sensor_routes, "unregister_process"),
        patch.object(sensor_routes.time, "sleep") as sleep,
        patch.object(sensor_routes.subprocess, "Popen") as popen,
    ):
        yield client, popen, sleep
    app_module.sensor_process = None


def _start(client, sdr_type):
    return client.post("/start_sensor", json={"frequency": "433.92", "sdr_type": sdr_type, "device": 0, "gain": "40"})


def test_sdrplay_is_retried_until_rtl_433_stays_up(started):
    client, popen, sleep = started
    popen.side_effect = [_process(True), _process(False)]
    assert _start(client, "sdrplay").get_json()["status"] == "started"
    assert popen.call_count == 2
    sleep.assert_called_once_with(2)


def test_rtlsdr_is_started_once(started):
    client, popen, sleep = started
    popen.side_effect = [_process(True)]
    assert _start(client, "rtlsdr").get_json()["status"] == "started"
    assert popen.call_count == 1
    sleep.assert_not_called()
