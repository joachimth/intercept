"""Signal levels arrive as text from some scanners and must not break the sweep."""

from utils.tscm.device_identity import _to_int_or_none, ingest_ble_dict, ingest_wifi_dict


def test_to_int_or_none():
    assert _to_int_or_none("-45") == -45
    assert _to_int_or_none(" -45 ") == -45
    assert _to_int_or_none(-45.6) == -45
    assert _to_int_or_none(-45) == -45
    assert _to_int_or_none("") is None
    assert _to_int_or_none("n/a") is None
    assert _to_int_or_none(None) is None


def test_wifi_rssi_as_text_gives_numeric_mean():
    session = None
    for power in ("-45", "-47", "-46"):
        session = ingest_wifi_dict({"src_mac": "02:11:22:33:44:55", "rssi": power, "frame_type": "beacon"})
    assert session.get_mean_rssi() == -46
    assert all(isinstance(v, int) for v in session.rssi_samples)
    session.to_dict()


def test_ble_rssi_as_text_gives_numeric_mean():
    session = None
    for power in ("-60", "-62"):
        session = ingest_ble_dict({"addr": "02:AA:BB:CC:DD:EE", "rssi": power})
    assert session.get_mean_rssi() == -61
