"""Root repairs the once-only first-boot pieces of a box of runners (`heal_box`).

A warm-pool fleet spare reported only "holds no copy of the key" for 17 hours and never
updated: what first boot makes once (root's canopy-web clone, kms_broker.py, the broker
running) had nothing that noticed or repaired it. Pinned here: each missing piece is
repaired, a clone is retried at most every BOX_HEAL_RETRY_SECONDS, a broken clone is
only replaced once a good one exists, a silent updater is named, and every runner
reports what root found as its `box` check.
"""
from __future__ import annotations

import json
import subprocess

import pytest


class FakeBox:
    """subprocess.run for git/systemctl/chown, with the box's state in attributes."""

    def __init__(self, cr, tmp_path, *, clone_ok=True, enabled=True, active=True, clone_works=True):
        self.cr, self.repo = cr, tmp_path / "canopy-web"
        self.clone_ok, self.enabled, self.active, self.clone_works = clone_ok, enabled, active, clone_works
        self.calls: list[list[str]] = []
        if clone_ok:
            (self.repo / ".git").mkdir(parents=True, exist_ok=True)

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        rc, out = 0, ""
        if argv[:2] == ["git", "clone"]:
            if self.clone_works:
                (pathlib_of(argv[-1]) / ".git").mkdir(parents=True)
                self.clone_ok = True
            else:
                rc = 128
        elif argv[0] == "git" and "cat-file" in argv:
            rc = 0 if self.clone_ok and (self.repo / ".git").is_dir() else 128
        elif argv[0] == "git" and "show" in argv:
            rc, out = (0, "#!/usr/bin/env python3\n") if self.clone_ok else (128, "")
        elif argv[:2] == ["systemctl", "is-enabled"]:
            rc = 0 if self.enabled else 1
        elif argv[:2] == ["systemctl", "is-active"]:
            rc = 0 if self.active else 3
        elif argv[:2] == ["systemctl", "restart"]:
            self.active = True
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="" if rc == 0 else "boom")


def pathlib_of(p):
    import pathlib

    return pathlib.Path(p)


@pytest.fixture
def box(cloud_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_runner, "CANOPY_WEB_REPO_DIR", str(tmp_path / "canopy-web"))
    monkeypatch.setattr(cloud_runner, "RUNNER_HOME", tmp_path)
    monkeypatch.setattr(cloud_runner, "BOX_HEAL_FILE", tmp_path / "box-heal.json")
    monkeypatch.setattr(cloud_runner, "UPDATE_DECISION_FILE", tmp_path / "update-last.json")
    monkeypatch.setattr(cloud_runner, "build_info", lambda: {})
    (tmp_path / "kms_broker.py").write_text("#!/usr/bin/env python3\n")
    return cloud_runner, tmp_path


def _decided(tmp_path, at):
    (tmp_path / "update-last.json").write_text(json.dumps({"verdict": "current", "at": at}))


def test_a_sound_box_reports_nothing_and_changes_nothing(box):
    cr, tmp = box
    fake = FakeBox(cr, tmp)
    _decided(tmp, 1000.0)
    report = cr.heal_box(run=fake, now=1000.0, boot_age=99999)
    assert report["problems"] == [] and report["fixed"] == []
    assert not any(c[:2] in (["git", "clone"], ["systemctl", "restart"]) for c in fake.calls)


def test_a_missing_clone_is_recloned_and_swapped_in(box):
    cr, tmp = box
    fake = FakeBox(cr, tmp, clone_ok=False)
    report = cr.heal_box(run=fake, now=1000.0, boot_age=60)
    assert report["problems"] == []
    assert any("re-cloned" in f for f in report["fixed"])
    assert (tmp / "canopy-web" / ".git").is_dir()
    assert not (tmp / "canopy-web.heal").exists() and not (tmp / "canopy-web.broken").exists()


def test_a_failed_clone_keeps_the_old_dir_and_is_not_retried_every_minute(box):
    cr, tmp = box
    (tmp / "canopy-web").mkdir()
    (tmp / "canopy-web" / "left-behind").write_text("x")
    fake = FakeBox(cr, tmp, clone_ok=False, clone_works=False)
    first = cr.heal_box(run=fake, now=1000.0, boot_age=60)
    assert "never updates" in first["problems"][0] and "git clone failed" in first["problems"][0]
    assert (tmp / "canopy-web" / "left-behind").exists()
    fake.calls.clear()
    second = cr.heal_box(run=fake, now=1000.0 + 60, boot_age=120)
    assert not any(c[:2] == ["git", "clone"] for c in fake.calls)
    assert "retrying" in second["problems"][0]
    fake.calls.clear()
    cr.heal_box(run=fake, now=1000.0 + cr.BOX_HEAL_RETRY_SECONDS, boot_age=99999)
    assert any(c[:2] == ["git", "clone"] for c in fake.calls)


def test_a_stopped_broker_is_restarted_and_a_dead_one_is_named(box):
    cr, tmp = box
    fake = FakeBox(cr, tmp, active=False)
    report = cr.heal_box(run=fake, now=1000.0, boot_age=60)
    assert ["systemctl", "restart", cr.KMS_BROKER_UNIT] in fake.calls
    assert any("restarted" in f for f in report["fixed"])

    class Dead(FakeBox):
        def __call__(self, argv, **kw):
            res = super().__call__(argv, **kw)
            self.active = False
            return res

    (tmp / "box-heal.json").unlink()
    report = cr.heal_box(run=Dead(cr, tmp, active=False), now=1000.0, boot_age=60)
    assert any("not running" in p for p in report["problems"])


def test_a_missing_broker_file_is_installed_from_the_clone(box):
    cr, tmp = box
    (tmp / "kms_broker.py").unlink()
    fake = FakeBox(cr, tmp)
    report = cr.heal_box(run=fake, now=1000.0, boot_age=60)
    assert (tmp / "kms_broker.py").is_file()
    assert "installed kms_broker.py" in report["fixed"]


def test_a_box_without_the_broker_unit_is_left_alone(box):
    cr, tmp = box
    (tmp / "kms_broker.py").unlink()
    fake = FakeBox(cr, tmp, enabled=False, active=False)
    report = cr.heal_box(run=fake, now=1000.0, boot_age=60)
    assert report["problems"] == []
    assert not any(c[:2] == ["systemctl", "restart"] for c in fake.calls)


def test_an_updater_that_never_decides_is_named_but_not_on_a_fresh_boot(box):
    cr, tmp = box
    fake = FakeBox(cr, tmp)
    assert cr.heal_box(run=fake, now=10_000.0, boot_age=600)["problems"] == []
    report = cr.heal_box(run=fake, now=10_000.0, boot_age=cr.UPDATER_SILENT_SECONDS + 1)
    assert any("auto-updater has not decided" in p and "never" in p for p in report["problems"])


def test_the_runner_reports_what_root_found_as_its_box_check(box, monkeypatch):
    cr, tmp = box
    seen = {}
    monkeypatch.setattr(cr, "_set_check", lambda name, status, detail: seen.update({name: (status, detail)}))
    cr._box_check()
    assert "box" not in seen  # root code that predates the repair pass: say nothing
    now = cr.time.time()
    (tmp / "box-heal.json").write_text(json.dumps({"at": now, "problems": ["kms_broker.py is missing"]}))
    cr._box_check()
    assert seen["box"] == ("fail", "kms_broker.py is missing")
    (tmp / "box-heal.json").write_text(json.dumps({"at": now, "problems": [], "fixed": ["re-cloned x"]}))
    cr._box_check()
    assert seen["box"][0] == "ok" and "re-cloned x" in seen["box"][1]
    (tmp / "box-heal.json").write_text(json.dumps({"at": now - 3600, "problems": []}))
    cr._box_check()
    assert seen["box"][0] == "warn"


def test_egress_sync_runs_the_repair_even_when_egress_fails(box, monkeypatch):
    cr, _ = box
    ran = []
    monkeypatch.setattr(cr, "load_runners", lambda: {"runners": [{"id": "r"}]})
    monkeypatch.setattr(cr, "read_env_file", lambda p: {})
    monkeypatch.setattr(cr, "heal_box", lambda **kw: ran.append(1))

    def boom(*a, **kw):
        raise RuntimeError("egress down")

    monkeypatch.setattr(cr, "apply_egress", boom)
    with pytest.raises(RuntimeError):
        cr.egress_sync_main()
    assert ran == [1]
