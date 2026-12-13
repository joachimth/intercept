"""The clock the interface shows before the operator has chosen one."""

import importlib

import pytest

import config


@pytest.fixture
def reload_config(monkeypatch):
    def _reload(**env):
        for key in ("INTERCEPT_TIME_FORMAT", "INTERCEPT_TIMEZONE"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(config)

    yield _reload
    for key in ("INTERCEPT_TIME_FORMAT", "INTERCEPT_TIMEZONE"):
        monkeypatch.delenv(key, raising=False)
    importlib.reload(config)


def test_unset_leaves_the_choice_to_the_browser(reload_config):
    cfg = reload_config()
    assert cfg.DEFAULT_TIME_FORMAT == ""
    assert cfg.DEFAULT_TIMEZONE == ""


@pytest.mark.parametrize(("value", "expected"), [("24", "24"), ("12", "12"), ("24h", "24"), (" 12H ", "12")])
def test_time_format_is_read(reload_config, value, expected):
    got = reload_config(INTERCEPT_TIME_FORMAT=value).DEFAULT_TIME_FORMAT
    assert got == expected


@pytest.mark.parametrize("value", ["25", "military", "yes"])
def test_unknown_time_format_is_ignored(reload_config, value):
    assert reload_config(INTERCEPT_TIME_FORMAT=value).DEFAULT_TIME_FORMAT == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [("Europe/Copenhagen", "Europe/Copenhagen"), ("utc", "UTC"), ("Local", "local")],
)
def test_timezone_is_read(reload_config, value, expected):
    got = reload_config(INTERCEPT_TIMEZONE=value).DEFAULT_TIMEZONE
    assert got == expected


def test_unknown_timezone_is_ignored(reload_config):
    assert reload_config(INTERCEPT_TIMEZONE="Mars/Olympus_Mons").DEFAULT_TIMEZONE == ""


def test_pages_are_given_the_defaults(reload_config, client):
    reload_config(INTERCEPT_TIME_FORMAT="24", INTERCEPT_TIMEZONE="Europe/Copenhagen")
    with client.session_transaction() as session:
        session["logged_in"] = True
    page = client.get("/").get_data(as_text=True)
    assert 'window.INTERCEPT_TIME_DEFAULTS = {"hour12": false, "timezone": "Europe/Copenhagen"};' in page
    assert page.index("INTERCEPT_TIME_DEFAULTS") < page.index("js/core/utils.js")
