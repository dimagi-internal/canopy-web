"""What Windows refuses is refused here too (runner/testing/windows_traps). Nothing here is marked, so
the Windows check runs the same lines on the real thing: a trap that is not true of Windows fails there."""
from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path, PurePosixPath

import pytest
from windows_traps import refused_name

from canopy_runner import handoff

EC2 = Path(__file__).resolve().parents[2] / "ec2" / "cloud_runner.py"


@pytest.mark.parametrize("name", ["what?.txt", "a<b", 'say "hi"', "a|b", "line\nbreak"])
def test_a_name_windows_cannot_make(tmp_path, name):
    for make in (lambda p: p.write_text("x"), Path.mkdir, lambda p: os.close(os.open(p, os.O_CREAT | os.O_WRONLY))):
        with pytest.raises(OSError):
            make(tmp_path / name)
    (tmp_path / "fine").write_text("x")
    with pytest.raises(OSError):
        (tmp_path / "fine").rename(tmp_path / name)
    assert not (tmp_path / name).exists()           # to look is no error
    assert [p.name for p in tmp_path.iterdir()] == ["fine"]


def test_a_name_in_bytes_that_is_not_utf8():
    with pytest.raises(UnicodeDecodeError):
        os.fsdecode(b"caf\xe9.txt")
    assert os.fsdecode("naïve ✅.txt".encode()) == "naïve ✅.txt"


def test_a_folders_address_is_not_its_path(tmp_path):
    """To the runner, which tells one remote from another by it."""
    uri = tmp_path.as_uri()
    assert handoff.normalize_remote(uri) != handoff.normalize_remote(str(tmp_path))
    assert handoff.normalize_remote(uri) == handoff.normalize_remote(f"{uri}.git/")


def test_what_only_posix_has():
    with pytest.raises(AttributeError):
        os.getuid()
    with pytest.raises(AttributeError):
        os.uname()


def test_the_cloud_runners_code_does_not_load():
    spec = importlib.util.spec_from_file_location("cloud_runner_trap", EC2)
    with pytest.raises(ModuleNotFoundError, match="fcntl"):
        spec.loader.exec_module(importlib.util.module_from_spec(spec))


def test_a_read_only_file_is_not_deleted(tmp_path):
    """As git's own objects are."""
    (tmp_path / "objects").mkdir()
    f = tmp_path / "objects" / "16db13"
    f.write_text("x")
    f.chmod(0o444)
    with pytest.raises(PermissionError):
        f.unlink()
    with pytest.raises(PermissionError):
        shutil.rmtree(tmp_path / "objects")
    f.chmod(0o644)
    shutil.rmtree(tmp_path / "objects")


def test_a_file_keeps_only_whether_it_can_be_written(tmp_path):
    f = tmp_path / "run.sh"
    f.write_text("x")
    f.chmod(0o750)
    assert f.stat().st_mode & 0o777 == os.stat(f).st_mode & 0o777 == 0o666
    f.chmod(0o440)
    assert f.stat().st_mode & 0o777 == 0o444 and f.stat().st_size == 1 and f.stat().st_mtime_ns
    f.chmod(0o640)


@pytest.mark.not_on_windows("it shows that a test marked so meets no trap")
def test_a_marked_test_meets_none(tmp_path):
    f = tmp_path / "what?.txt"
    f.write_text("x")
    f.chmod(0o440)
    assert f.stat().st_mode & 0o777 == 0o440 and os.getuid() == f.stat().st_uid
    assert os.fsdecode(b"caf\xe9") == "caf\udce9" and tmp_path.as_uri() == f"file://{tmp_path}"
    f.unlink()


@pytest.mark.parametrize("path, bad", [
    ("/tmp/a/b.txt", ""), ("../a/./b", ""), (b"/tmp/ok", ""), (3, ""), ("/dev/null", ""), ("/x/console.log", ""),
    ("/tmp/a:b/c", "a:b"), ("/tmp/a\\b", "a\\b"), ("/tmp/end.", ""), (b"caf\xe9", ""),
    (PurePosixPath("x/a|b"), "a|b")])
def test_which_names_are_refused(path, bad):
    """For `a:b` Windows makes a file `a`, without an error."""
    assert refused_name(path) == bad


def test_modules_only_posix_has():
    with pytest.raises(ModuleNotFoundError):
        import fcntl  # noqa: F401
    with pytest.raises(ImportError):
        from pwd import getpwuid  # noqa: F401
    for name in ("grp", "resource", "termios"):
        with pytest.raises(ModuleNotFoundError):
            exec(compile(f"import {name}", __file__, "exec"), {})


def test_the_mode_by_every_way_to_ask(tmp_path):
    f = tmp_path / "key"
    f.write_text("x")
    f.chmod(0o600)
    with open(f) as fh, os.scandir(tmp_path) as found:
        [entry] = found
        asked = [os.lstat(f), f.lstat(), os.fstat(fh.fileno()), entry.stat(), entry.stat(follow_symlinks=False)]
        assert [s.st_mode & 0o777 for s in asked] == [0o666] * 5 and {s.st_size for s in asked} == {1}
    assert entry.name == "key" and entry.is_file() and os.fspath(entry) == str(f) and isinstance(entry, os.DirEntry)
