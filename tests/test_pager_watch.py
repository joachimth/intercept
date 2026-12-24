"""tools/pager_watch.py: counts logged pager messages and reports only news."""

import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location(
    "pager_watch", pathlib.Path(__file__).resolve().parent.parent / "tools" / "pager_watch.py"
)
pager_watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pager_watch)


def test_counts_messages_and_reports_each_only_once(tmp_path):
    log, state = tmp_path / "pager_messages.log", tmp_path / "state.json"
    assert pager_watch.logged(log) == (0, "")
    assert pager_watch.report(0, "", state) is None

    log.write_text("2026-12-24 10:00:01 | POCSAG1200 | 123 | first\n2026-12-24 10:05:09 | FLEX | 9 | second\n")
    count, latest = pager_watch.logged(log)
    assert (count, latest) == (2, "2026-12-24 10:05:09")
    news = pager_watch.report(count, latest, state)
    assert news.startswith("NEW: 2 new pager message(s), 2 in the log, latest at 2026-12-24 10:05:09")
    assert "first" not in news and "second" not in news
    assert pager_watch.report(count, latest, state) is None


def test_a_log_that_started_over_is_reported_from_zero(tmp_path):
    state = tmp_path / "state.json"
    pager_watch.report(7, "x", state)
    assert pager_watch.report(1, "2026-12-24 11:00:00", state).startswith("NEW: 1 new")
