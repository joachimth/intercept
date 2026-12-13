"""The GPS is the serial device that is a GPS, not the first serial port."""

import os
import threading
import time

import pytest

import utils.gps as gps

CONBEE = {"path": "/dev/ttyACM0", "description": "ConBee II", "is_gps": False}
UBLOX = {"path": "/dev/ttyACM1", "description": "u-blox 7 - GPS/GNSS Receiver", "is_gps": True}


def test_usb_identity_decides_known_devices():
    assert gps.classify_serial_device("u-blox 7 - GPS/GNSS Receiver", {"idVendor": "1546"}) is True
    assert gps.classify_serial_device("ttyACM1", {"idVendor": "1546"}) is True
    assert gps.classify_serial_device("ConBee II", {"idVendor": "1cf1"}) is False
    assert gps.classify_serial_device("ttyACM0", {"manufacturer": "dresden elektronik", "idVendor": "1cf1"}) is False
    assert gps.classify_serial_device("Sonoff Zigbee 3.0 USB Dongle Plus", {"idVendor": "10c4"}) is False
    assert gps.classify_serial_device("CP2102 USB to UART Bridge Controller", {"idVendor": "10c4"}) is None
    assert gps.classify_serial_device("ttyUSB0") is None


def test_gps_is_chosen_over_an_earlier_zigbee_stick(monkeypatch):
    monkeypatch.setattr(gps, "probe_nmea", lambda path: pytest.fail(f"{path} must not be opened"))
    assert gps.select_gps_device([dict(CONBEE), dict(UBLOX)])["path"] == "/dev/ttyACM1"


def test_a_lone_zigbee_stick_is_never_used_or_opened(monkeypatch):
    monkeypatch.setattr(gps, "probe_nmea", lambda path: pytest.fail(f"{path} must not be opened"))
    assert gps.select_gps_device([dict(CONBEE)]) is None
    assert gps.select_gps_device([]) is None


def test_unknown_device_is_used_only_if_it_speaks_nmea(monkeypatch):
    def unknown():
        return [
            {"path": "/dev/ttyUSB0", "description": "ttyUSB0", "is_gps": None},
            {"path": "/dev/ttyUSB1", "description": "ttyUSB1", "is_gps": None},
        ]

    monkeypatch.setattr(gps, "probe_nmea", lambda path: path == "/dev/ttyUSB1")
    assert gps.select_gps_device(unknown())["path"] == "/dev/ttyUSB1"
    monkeypatch.setattr(gps, "probe_nmea", lambda path: False)
    assert gps.select_gps_device(unknown()) is None


class _Pty:
    """A pseudo-terminal that keeps being sent the same bytes, like a receiver."""

    def __init__(self, data: bytes):
        self.master, self.slave = os.openpty()
        self.path = os.ttyname(self.slave)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._feed, args=(data,), daemon=True)
        self._thread.start()

    def _feed(self, data: bytes):
        while not self._stop.is_set():
            try:
                os.write(self.master, data)
            except OSError:
                return
            time.sleep(0.1)

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2)
        os.close(self.master)
        os.close(self.slave)


def test_probe_hears_nmea_on_a_real_tty():
    pty = _Pty(b"$GPGGA,,,,,,0,00,99.99,,,,,,*48\r\n$GPRMC,,V,,,,,,,,,,N*53\r\n")
    try:
        assert gps.probe_nmea(pty.path, seconds_per_rate=1.0) is True
    finally:
        pty.close()


def test_probe_rejects_a_device_that_says_something_else():
    pty = _Pty(b"\x2a\x10\x00\x07\x00\x08\x00 status frame\r\n")
    try:
        assert gps.probe_nmea(pty.path, seconds_per_rate=0.2) is False
    finally:
        pty.close()


def test_probe_of_a_missing_device_is_false():
    assert gps.probe_nmea("/dev/does-not-exist") is False
