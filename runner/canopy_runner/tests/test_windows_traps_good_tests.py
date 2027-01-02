"""Tests that hold on Windows too, or ask for the platform, meet no trap (runner/testing/windows_traps)."""
from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import stat
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from canopy_runner import handoff

WIN = sys.platform.startswith("win")
needs_posix = pytest.mark.skipif(WIN, reason="no such thing there")


def posix_things(folder):
    """What only POSIX has; who calls it asks first."""
    import fcntl
    import pwd
    f = folder / "a:b"
    f.write_text("x")
    f.chmod(0o400)
    assert fcntl.flock and pwd.getpwuid(os.getuid()) and os.stat(f).st_mode & 0o777 == 0o400
    assert os.fsdecode(b"caf\xe9") == "caf\udce9"
    f.unlink()


def unless_windows(folder):
    if platform.system() != "Windows":
        posix_things(folder)


@pytest.fixture
def posix_only():
    if os.name == "nt":
        pytest.skip("POSIX")


def runners(source, **names):
    """Code of the runner's own, as if in its package."""
    exec(compile(source, str(Path(__file__).parents[1] / "canopy_runner" / "x.py"), "exec"), names)
    return names


def test_a_helper_called_for_one_platform(tmp_path):
    if os.name == "posix":
        posix_things(tmp_path)


def test_a_helper_that_asks_itself(tmp_path):
    unless_windows(tmp_path)


def test_a_constant_of_the_file(tmp_path):
    if not WIN:
        posix_things(tmp_path)


def test_a_way_out_first(tmp_path):
    if sys.platform.startswith("win"):
        return
    posix_things(tmp_path)


def test_a_thread(tmp_path):
    failed = []

    def work():
        try:
            posix_things(tmp_path)
        except BaseException as e:
            failed.append(e)
    if sys.platform != "win32":
        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
    assert not failed


@pytest.mark.skipif(os.name == "nt", reason="x")
def test_a_plain_skipif(tmp_path):
    posix_things(tmp_path)


@needs_posix
def test_a_skipif_with_a_name(tmp_path):
    posix_things(tmp_path)


def test_a_fixture_that_skips(posix_only, tmp_path):
    posix_things(tmp_path)


@pytest.mark.usefixtures("posix_only")
class TestAClass:
    def test_all_of_it(self, tmp_path):
        posix_things(tmp_path)


def test_importorskip(tmp_path):
    pytest.importorskip("fcntl")
    posix_things(tmp_path)


def test_a_mode_or_windows(tmp_path):
    f = tmp_path / "key"
    f.write_text("x")
    f.chmod(0o600)
    assert sys.platform == "win32" or stat.S_IMODE(f.stat().st_mode) == 0o600


def test_who_it_runs_as():
    assert getattr(os, "getuid", lambda: 0)() >= 0


def test_who_it_runs_as_if_anybody():
    assert (os.getuid() if hasattr(os, "getuid") else 0) >= 0


def test_what_is_not_there_is_caught():
    with contextlib.suppress(AttributeError):
        os.getuid()
    try:
        import pwd
    except ImportError:
        pwd = None
    assert pwd is None or pwd.getpwall


def test_an_address_used_rightly(tmp_path):
    f = tmp_path / "a b+ü.txt"
    f.write_text("x")
    uri, folder = f.as_uri(), tmp_path.as_uri()
    assert Path(url2pathname(urlparse(uri).path)) == f and url2pathname(urlparse(uri).path) == str(f)
    if hasattr(Path, "from_uri"):
        assert Path.from_uri(uri) == f
    own = runners("uri, folder = f.as_uri(), f.parent.as_uri()", f=f)
    assert own["uri"] == uri and {own["uri"]} == {uri} and json.dumps([own["uri"]]) == json.dumps([uri])
    assert own["folder"] + "/a" == folder + "/a" == (tmp_path / "a").as_uri() and own["uri"].startswith(folder)
    assert tmp_path.as_posix() in uri and uri in f"cloned from {own['uri']}"


def test_a_mode_is_saved_and_put_back(tmp_path):
    f = tmp_path / "key"
    f.write_text("x")
    f.chmod(0o600)
    real = runners("import os\nmode = lambda p: os.stat(p).st_mode")["mode"]
    before = real(f)
    for saved in (f.stat().st_mode, stat.S_IMODE(f.stat().st_mode), os.stat(f).st_mode & 0o777, f.stat().st_mode | 0o200):
        f.chmod(0o444)
        f.chmod(saved)
        assert real(f) == before == f.stat().st_mode
    shutil.copy2(f, tmp_path / "copy")
    shutil.copymode(f, tmp_path / "copy")
    assert real(tmp_path / "copy") == before
    assert real(f) & 0o777 == f.stat().st_mode & 0o777 and stat.S_ISREG(f.stat().st_mode)
    assert f.stat().st_mode & stat.S_IWUSR


def test_what_the_runner_does_itself(tmp_path):
    f = tmp_path / "key"
    f.write_text("x")
    f.chmod(0o444)
    runners("""
import os, sys
windows = sys.platform == "win32"
(d / ("a-b" if windows else "a:b")).write_text("x")
if windows:
    f.chmod(0o666)
f.unlink()
if not windows:
    import fcntl, pwd
    os.getuid(), os.fsdecode(b"caf\\xe9")
""", d=tmp_path, f=f)
    assert not f.exists() and len(list(tmp_path.iterdir())) == 1


def test_read_only_files_deleted_as_windows_wants_it(tmp_path):
    def free(remove, path, _):
        os.chmod(path, 0o700)
        remove(path)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("x")
    (tmp_path / "d" / "f").chmod(0o444)
    shutil.rmtree(tmp_path / "d", onerror=free)
    with tempfile.TemporaryDirectory(dir=tmp_path) as d:
        (Path(d) / "f").write_text("x")
        (Path(d) / "f").chmod(0o444)
    assert not list(tmp_path.iterdir())


def test_file_before_a_path_is_that_path_to_the_runner(tmp_path):
    assert handoff.normalize_remote(f"file://{tmp_path}") == handoff.normalize_remote(str(tmp_path))
