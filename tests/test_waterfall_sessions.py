"""A newer waterfall session, or kill-all, ends the sessions before it."""

import threading

from routes import waterfall_websocket as wf


def _session(kicked: list, name: str, finishes: bool = True) -> dict:
    session = {"done": threading.Event()}

    def kick() -> None:
        kicked.append(name)
        if finishes:
            wf._unregister_session(session)

    session["kick"] = kick
    wf._register_session(session)
    return session


def test_newer_session_ends_the_others_and_keeps_itself():
    kicked: list = []
    old = _session(kicked, "old")
    new = _session(kicked, "new")
    try:
        assert wf.stop_other_sessions(new, timeout=1.0) == 1
        assert kicked == ["old"]
        assert old["done"].is_set() and not new["done"].is_set()
    finally:
        wf._unregister_session(new)


def test_kill_all_ends_every_session():
    kicked: list = []
    _session(kicked, "a")
    _session(kicked, "b")
    assert wf.stop_other_sessions(None, timeout=1.0) == 2
    assert sorted(kicked) == ["a", "b"]
    assert wf.stop_other_sessions(None, timeout=1.0) == 0


def test_a_session_that_never_finishes_does_not_block_forever():
    kicked: list = []
    stuck = _session(kicked, "stuck", finishes=False)
    try:
        assert wf.stop_other_sessions(None, timeout=0.2) == 1
        assert kicked == ["stuck"]
    finally:
        wf._unregister_session(stuck)
