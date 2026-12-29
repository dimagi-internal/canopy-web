"""scripts/guards.py finds every guard: a file it missed would pass locally by not running."""
from __future__ import annotations

import os
import threading

import pytest

from scripts import guards


def test_it_picks_the_files_that_mark_a_guard_wherever_they_live(tmp_path):
    for path, text in {"tests/test_a.py": "pytestmark = pytest.mark.guard\n",
                       "apps/x/tests/test_b.py": "@pytest.mark.guard\ndef test_b(): ...\n",
                       "tests/test_c.py": "pytestmark = pytest.mark.slow_guard\n",
                       "tests/helpers.py": "pytest.mark.guard\n"}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    assert guards.guard_files(tmp_path) == ["apps/x/tests/test_b.py", "tests/test_a.py"]


def test_the_run_is_only_guards_with_each_file_on_one_worker():
    cmd = guards.command(["-x"], 4)
    assert cmd[cmd.index("-m", 3) + 1] == "guard" and cmd[cmd.index("--dist") + 1] == "loadfile"
    assert set(guards.guard_files()) < set(cmd) and cmd[-1] == "-x"


def test_the_parts_together_run_every_guard_file_once():
    files = [f"tests/test_{i}.py" for i in range(10)]
    parts = [guards.part_of(files, f"{n}/4") for n in range(1, 5)]
    assert sorted(f for p in parts for f in p) == sorted(files)
    assert max(map(len, parts)) - min(map(len, parts)) <= 1


@pytest.mark.parametrize("bad", ["0/4", "5/4", "1", "a/b", "1/0"])
def test_a_part_that_does_not_exist_is_refused_not_run_as_nothing(bad):
    with pytest.raises(SystemExit):
        guards.part_of(["tests/test_a.py"], bad)


def test_part_is_ours_and_the_rest_goes_to_pytest():
    assert guards.split_args(["--part", "2/4", "-k", "tenancy"]) == ("2/4", ["-k", "tenancy"])
    assert guards.split_args(["-x"]) == ("1/1", ["-x"])


def test_two_runs_at_once_take_turns_instead_of_sharing_the_cores(tmp_path):
    """Four parts started together were 16 workers on 4 cores, and none finished."""
    lock, order, waiting = tmp_path / "lock", [], threading.Event()

    def second():
        with guards.one_at_a_time(lock, say=lambda _: waiting.set()):
            order.append("second")

    with guards.one_at_a_time(lock, say=lambda _: pytest.fail("nothing to wait for")):
        t = threading.Thread(target=second)
        t.start()
        assert waiting.wait(10), "the second run did not say it is waiting"
        order.append("first")
    t.join(10)
    assert order == ["first", "second"]


def test_a_waiting_run_says_what_it_waits_behind_and_keeps_saying_it(tmp_path):
    """One line at the start was missed: a part cut off by its caller's time limit looked like slow tests."""
    lock, said, enough = tmp_path / "lock", [], threading.Event()

    def say(text):
        said.append(text)
        if len(said) == 3:
            enough.set()

    def second():
        with guards.one_at_a_time(lock, "guards.py --part 2/4", say=say, every=0.1):
            pass

    with guards.one_at_a_time(lock, "ci_local.py 3 (Guard tests)"):
        t = threading.Thread(target=second)
        t.start()
        assert enough.wait(10), said
    t.join(10)
    assert "nothing has run yet: guards.py --part 2/4 waits its turn behind ci_local.py 3 (Guard tests)" in said[0]
    assert f"process {os.getpid()}" in said[1]
    assert said[-1].endswith("guards.py --part 2/4 starts now.")


def test_runs_of_other_checkouts_take_turns_too_and_the_wait_ends(tmp_path):
    """Several agents' runs at once, each in its own checkout, starved each other until none finished in its time."""
    lock, said, order = tmp_path / "lock", [], []
    with guards.machine_turn("the first", say=said.append, lock=lock):
        assert not said and lock.stat().st_mode & 0o777 == 0o666  # any user of the machine may take it
        waiter = threading.Thread(target=lambda: order.append(_turn(lock, said, most=10)))
        waiter.start()
        while not said:
            waiter.join(0.01)
        assert "WAITING" in said[0] and not order
        # Somebody who never lets go holds nobody up for good.
        _turn(lock, late := [], most=0.3)
        assert "beside it" in late[-1]
        order.append("first")
    waiter.join(10)
    assert order == ["first", "ran"]


def _turn(lock, said, most):
    with guards.machine_turn("the second", say=said.append, lock=lock, most=most):
        return "ran"


def test_a_lock_that_cannot_be_opened_stops_nobody(tmp_path):
    assert _turn(tmp_path / "missing" / "lock", said := [], most=1) == "ran" and not said


def test_the_lock_is_in_the_folder_users_share_when_there_is_one(tmp_path):
    assert guards.machine_lock(tmp_path).parent == tmp_path
    assert guards.machine_lock(tmp_path / "none").parent != tmp_path / "none"
