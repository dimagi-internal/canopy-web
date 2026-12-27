"""A runner's warnings reach canopy-web's log in its own fixed words; the rest stays on the box."""
from __future__ import annotations

import importlib.util

import pytest

SECRET = "sk-ant-what-the-error-said"


@pytest.fixture
def box(cloud_runner):
    cloud_runner._WARNINGS.clear()
    return cloud_runner


def test_a_warning_is_sent_as_its_words_a_plain_name_and_the_errors_class(box, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(box, "_api", lambda m, path, body, **k: (sent.append(body), (200, None))[1])

    for _ in range(2):
        try:
            raise ValueError(SECRET)
        except ValueError:
            box._lifecycle("t-1", "lease_renew_failed", post=False, http=422)
    box._send_machine_samples("r1")
    assert [(w["said"], w["error"], w["count"]) for w in sent[0]["warnings"]] == [
        ("turn t-1 lease_renew_failed http=422", "ValueError", 2)]
    assert not box._WARNINGS and SECRET not in str(sent)


#: `_fixed_words` reads the file the call is in, so the calls under test live in a file of their own.
CALLS = '''
def one_line(slug, exc): _log(f"warn: could not stage {slug}'s login ({exc})")
def split(turn_id, status, reply):
    _log(f"finish of turn {turn_id[:8]} not delivered (canopy said {status}) — "
         "will retry" + f" with {reply['x']}")
def words_in_a_name(slug): _log(f"é warn: {slug} failed")
def built_elsewhere(text): _log(text)
'''


def _calls(box, tmp_path):
    path = tmp_path / "calls.py"
    path.write_text(CALLS)
    spec = importlib.util.spec_from_file_location("calls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._log = box._log
    box.__dict__["__file__"] = str(path)
    box._SOURCE_STAMP = path.stat().st_mtime_ns
    return mod, path


def _said(box):
    out = [w["said"] for w in box._warnings_waiting()]
    box._WARNINGS.clear()
    return out


def test_only_the_files_own_words_and_plain_names_are_kept(box, tmp_path):
    calls, path = _calls(box, tmp_path)
    calls.one_line("hal", SECRET)
    calls.split("abcdef0123456789", 503, {"x": SECRET})
    calls.words_in_a_name("a sentence somebody wrote")
    calls.built_elsewhere(f"could not: {SECRET}")
    assert _said(box) == [
        "warn: could not stage hal's login ({exc})",
        "finish of turn abcdef0123456789 not delivered (canopy said 503) — will retry with {reply['x']}",
        "é warn: {slug} failed",
        "{text}",
    ]
    path.write_text("\n" + CALLS)      # an update replaced the file under the running daemon
    box._SOURCE_STAMP -= 1
    calls.one_line("hal", "x")
    assert _said(box) == [""]


def test_an_ordinary_line_is_not_a_warning(box, capsys):
    try:
        raise ValueError("the old key expired")
    except ValueError:
        box._log("using the next credential")
    box._log("paired new runner")
    assert not box._WARNINGS
    assert capsys.readouterr().out == "[cloud-runner] using the next credential\n[cloud-runner] paired new runner\n"


def test_the_journal_gets_the_priority(box, monkeypatch, capsys):
    monkeypatch.setattr(box, "_TO_JOURNAL", True)
    box._log("warn: x")
    box._log("x")
    assert capsys.readouterr().out == "<4>[cloud-runner] warn: x\n[cloud-runner] x\n"


def test_a_flood_stays_small_and_says_so(box):
    for n in range(box.WARNINGS_KEPT + 50):
        box._log("warn: x", said=f"kind {n}")
    waiting = box._warnings_waiting()
    assert len(waiting) == box.WARNINGS_KEPT + 1
    assert waiting[-1]["count"] == 50 and "more kinds" in waiting[-1]["said"]


def test_a_warning_repeated_during_a_send_is_not_lost(box):
    def say():
        box._log("warn: x", said="again")

    say()
    sent = box._warnings_waiting()
    say()
    box._warnings_sent(sent)
    assert sum(w["count"] for w in box._warnings_waiting()) == 1


def test_a_box_for_sensitive_data_keeps_everything_to_itself(box, monkeypatch):
    monkeypatch.setattr(box, "SENSITIVE_DATA_MODE", True)
    box._log("warn: x")
    assert not box._WARNINGS


@pytest.mark.parametrize("line", [
    "COULD NOT FINISH turn 1234 (failed here; canopy-web said 500)",
    "turn 1234 NOT run — no login",
    "WARNING: build-info.json names no sha",
    "REFUSING to check it out: not a commit on main",
])
def test_an_emphatic_line_is_a_warning(box, line):
    box._log(line)
    assert len(box._WARNINGS) == 1


@pytest.mark.parametrize("line", [
    "POST /turns/1/events -> 503: b''",
    "turn 1234 not finished yet (done here; canopy-web said 0) — the finish is kept",
    "transcript POST turn=1234 batch=2 -> 503; retry 1/3",
    "finished turn 1234: done",
])
def test_a_line_said_on_every_try_is_not(box, line):
    box._log(line)
    assert not box._WARNINGS
