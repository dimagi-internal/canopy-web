"""scripts/guards.py finds every guard: a file it missed would pass locally by not running."""
from __future__ import annotations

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
