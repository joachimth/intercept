"""tools/pager_watch.py: counts logged pager messages and reports only news."""

import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location(
    "pager_watch", pathlib.Path(__file__).resolve().parent.parent / "tools" / "pager_watch.py"
)
pager_watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pager_watch)

FIRST = "2026-12-24 10:00:01 | POCSAG1200 | 123 | first"
SECOND = "2026-12-24 10:05:09 | FLEX | 9 | second"


def test_counts_messages_and_reports_each_only_once(tmp_path):
    log, state = tmp_path / "pager_messages.log", tmp_path / "state.json"
    assert pager_watch.logged(log) == []
    assert pager_watch.report([], state) == []

    log.write_text(FIRST + "\n" + SECOND + "\n")
    lines = pager_watch.logged(log)
    assert pager_watch.report(lines, state) == [
        "NEW: 2 new pager message(s), 2 in the log, latest at 2026-12-24 10:05:09"
    ]
    assert pager_watch.report(lines, state) == []


def test_messages_are_printed_only_when_asked_for_and_then_once(tmp_path):
    state = tmp_path / "state.json"
    pager_watch.report([FIRST], state)  # counted earlier, without the text
    out = pager_watch.report([FIRST, SECOND], state, show=True)
    assert out[0].startswith("NEW: 2 new")
    assert out[1:] == ["MSG: " + FIRST, "MSG: " + SECOND]
    assert pager_watch.report([FIRST, SECOND], state, show=True) == []


def test_a_log_that_started_over_is_reported_from_zero(tmp_path):
    state = tmp_path / "state.json"
    pager_watch.report([FIRST] * 7, state)
    assert pager_watch.report([SECOND], state)[0].startswith("NEW: 1 new")


def test_only_pager_lines_count_and_the_old_log_is_carried_over(tmp_path):
    (tmp_path / "pager_messages.log").write_text(FIRST + "\n2026-12-24 10:01:00 | Acurite-Tower | {}\n")
    pager_watch.use_lasting_log(tmp_path)
    new = tmp_path / "instance" / "pager_messages.log"
    assert pager_watch.logged(new) == [FIRST]
    new.write_text(SECOND + "\n")
    pager_watch.use_lasting_log(tmp_path)  # never overwrites the lasting log
    assert pager_watch.logged(new) == [SECOND]
