"""What Windows refuses is refused here too (runner/testing/windows_traps). Nothing here is marked, so
the Windows check runs the same lines on the real thing: a trap that is not true of Windows fails there."""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
from urllib.request import url2pathname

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
    uri = tmp_path.as_uri()
    assert uri.startswith("file:///") and uri.removeprefix("file://") != tmp_path.as_posix()
    assert handoff.normalize_remote(uri) != handoff.normalize_remote(str(tmp_path))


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
    ("/tmp/a:b/c", "a:b"), ("/tmp/a\\b", "a\\b"), ("/tmp/end.", "end."), ("/tmp/end ", "end "), ("/tmp/NUL", "NUL"),
    ("aux.txt", "aux.txt"), (b"caf\xe9", "caf\udce9"), (PurePosixPath("x/caf\udce9"), "caf\udce9")])
def test_which_names_are_refused(path, bad):
    """Windows itself makes some of these without an error, under another name."""
    assert refused_name(path) == bad


def test_the_runners_own_code_is_left_alone(tmp_path):
    """It has a branch of its own for Windows, which a test on Linux does not run."""
    if sys.platform != "win32":
        code = compile("import os\nhere = (os.getuid(), os.stat(p).st_mode & 0o777)", "/opt/canopy_runner/x.py", "exec")
        f = tmp_path / "key"
        f.write_text("x")
        f.chmod(0o600)
        exec(code, got := {"p": f})
        assert got["here"][1] == 0o600


def test_an_address_read_back_rightly_is_the_path(tmp_path):
    """Only its text is not. The runner's own `as_uri` is the plain one, and equal to a test's."""
    f = tmp_path / "a b+ü.txt"
    f.write_text("x")
    uri = f.as_uri()
    assert Path(url2pathname(urlparse(uri).path)) == f and url2pathname(urlparse(uri).path) == str(f)
    assert tmp_path.as_posix() in uri and uri.endswith("/a%20b%2B%C3%BC.txt")
    if hasattr(Path, "from_uri"):
        assert Path.from_uri(uri) == f
    exec(compile("uri = p.as_uri()", "/opt/canopy_runner/x.py", "exec"), got := {"p": f})
    assert got["uri"] == uri and uri == got["uri"] and {uri: 1}[got["uri"]] == 1 and not uri != got["uri"]
    assert type(got["uri"]) is str and uri != (tmp_path / "other").as_uri()
    for text in (uri.removeprefix("file://"), uri[7:], uri.split("://")[1], urlparse(uri).path):
        assert text != f.as_posix()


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


def test_what_is_guarded_by_the_platform_meets_no_trap(tmp_path):
    f = tmp_path / "key"
    f.write_text("x")
    f.chmod(0o600)
    if sys.platform != "win32":
        import pwd
        assert pwd.getpwuid(os.getuid()) and os.stat(f).st_mode & 0o777 == 0o600
        (tmp_path / "a:b").write_text("x")
    if os.name == "nt":
        assert not hasattr(os, "getuid")
    else:
        assert os.getuid() >= 0
    assert (os.getuid() if hasattr(os, "getuid") else 0) >= 0
    with pytest.raises(AttributeError):
        os.getuid()
    if sys.platform == "win32":
        return
    assert os.getuid() >= 0


def test_importorskip_guards_what_follows():
    pytest.importorskip("fcntl")
    import fcntl
    assert fcntl.flock and os.getuid() >= 0
