"""The credentials doorbell, cloud half: a `credentials_changed` frame (a new Google login
in an agent's vault) runs the box's credentials pass as soon as no turn is in flight,
instead of at the 30-minute timer. Mid-turn it waits: the pass skips a busy runner, so
starting it then would do nothing, and the chores tick retries until it runs."""
from __future__ import annotations

import pytest


@pytest.fixture
def runner(tmp_path, monkeypatch, load_cloud_runner):
    monkeypatch.setenv("RUNNER_HOME", str(tmp_path))
    monkeypatch.setenv("BUILD_INFO_FILE", str(tmp_path / "build-info.json"))
    monkeypatch.setenv("IN_FLIGHT_FILE", str(tmp_path / "in-flight"))
    monkeypatch.delenv("CANOPY_RUNNER_INSTANCE", raising=False)
    mod = load_cloud_runner()
    mod._CREDENTIALS_PENDING.clear()
    return mod


@pytest.fixture
def kicks(runner, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "_start_update_unit", lambda: calls.append("unit"))
    monkeypatch.setattr(runner, "_request_update", lambda: calls.append("request"))
    return calls


def busy(runner, monkeypatch, ids):
    monkeypatch.setattr(runner, "_in_flight_ids", lambda: list(ids))


def test_an_idle_box_runs_the_pass_at_once(runner, kicks, monkeypatch):
    busy(runner, monkeypatch, [])
    assert runner._note_credentials_changed("eva") is True
    assert kicks == ["unit"]


def test_a_busy_box_waits_for_its_turn_to_end(runner, kicks, monkeypatch):
    busy(runner, monkeypatch, ["t1"])
    assert runner._note_credentials_changed("eva") is False
    assert kicks == []
    busy(runner, monkeypatch, [])
    assert runner._refresh_credentials_if_idle() is True
    assert kicks == ["unit"]


def test_one_pass_per_change(runner, kicks, monkeypatch):
    busy(runner, monkeypatch, [])
    runner._note_credentials_changed("eva")
    assert runner._refresh_credentials_if_idle() is False
    assert kicks == ["unit"]


def test_a_runner_sharing_its_machine_asks_roots_updater(runner, kicks, monkeypatch):
    monkeypatch.setenv("CANOPY_RUNNER_INSTANCE", "cu-1")
    busy(runner, monkeypatch, [])
    assert runner._note_credentials_changed("eva") is True
    assert kicks == ["request"]


def test_a_failed_start_never_raises(runner, monkeypatch):
    busy(runner, monkeypatch, [])

    def boom():
        raise OSError("no systemctl")

    monkeypatch.setattr(runner, "_start_update_unit", boom)
    assert runner._note_credentials_changed("eva") is False
