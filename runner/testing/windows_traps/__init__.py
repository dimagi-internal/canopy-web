"""What Windows refuses, refused on Linux and macOS too, so that a new runner test fails in the run
before its push and not twenty minutes later on GitHub's Windows check.

Each trap here failed that check before. Both suites it runs (canopy_runner, canopy_acp) take them
in through their conftest. A test that is really not about Windows says why, and is skipped there:

    @pytest.mark.not_on_windows("POSIX file modes")
"""
from __future__ import annotations

import errno
import functools
import os
import re
import stat
import sys
from pathlib import Path

import pytest

__all__ = ["pytest_configure", "pytest_runtest_protocol", "pytest_runtest_setup"]

WINDOWS = sys.platform == "win32"
MARK = "not_on_windows"
SAY = f'On Windows this fails. If the test cannot run there, mark it @pytest.mark.{MARK}("why").'
RUNNER = Path(__file__).resolve().parents[2]
POSIX_ONLY = ("chown", "fork", "getegid", "geteuid", "getgid", "getpgid", "getuid", "killpg", "lchown", "mkfifo",
              "setsid", "statvfs", "uname")
CREATES = {"os.mkdir": 0, "os.rename": 1, "os.link": 1, "os.symlink": 1}     # which argument is the new name
REFUSED = re.compile(r'[<>:"|?*\\\x00-\x1f]|[. ]$|^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)', re.I)

_item: pytest.Item | None = None


def _marked() -> bool:
    return _item is not None and _item.get_closest_marker(MARK) is not None


@functools.cache
def _is_test(filename: str) -> bool:
    path = Path(filename)
    return path.is_relative_to(RUNNER) and "tests" in path.relative_to(RUNNER).parts


def _asked_by_a_test() -> bool:
    """Whether the code that called the wrapped function is a test's own, also through pathlib. What the
    runner itself calls is its own affair: it has a branch for Windows."""
    frame = sys._getframe(2)
    while frame and frame.f_globals.get("__name__", "").partition(".")[0] == "pathlib":
        frame = frame.f_back
    return frame is not None and _is_test(frame.f_code.co_filename) and not _marked()


def refused_name(path) -> str:
    """The part of a path that cannot be a file's name on Windows, or that is no Unicode; "" when all can."""
    if isinstance(path, int):
        return ""
    for part in os.fspath(path if not isinstance(path, bytes) else path.decode("utf-8", "surrogateescape")).split("/"):
        if part not in ("", ".", "..") and (REFUSED.search(part) or any("\ud800" <= c <= "\udfff" for c in part)):
            return part
    return ""


def _hook(event: str, args: tuple) -> None:
    if event not in _CHECKS or _item is None or _marked():
        return
    _CHECKS[event](event, args)


def _on_new_name(event: str, args: tuple) -> None:
    if event == "open" and not (args[2] or 0) & os.O_CREAT:
        return
    if part := refused_name(args[CREATES.get(event, 0)]):
        raise OSError(errno.EINVAL, f"{part!a} cannot be a file's name. {SAY}")


def _on_exec(event: str, args: tuple) -> None:
    if Path(getattr(args[0], "co_filename", "")).parent == RUNNER / "ec2":
        raise ModuleNotFoundError(f"No module named 'fcntl', which the cloud runner's code imports. {SAY}")


def _on_remove(event: str, args: tuple) -> None:
    path, folder = args
    try:
        mode = _real_stat(path, dir_fd=folder if folder != -1 else None, follow_symlinks=False).st_mode
    except OSError:
        return
    if stat.S_ISREG(mode) and not mode & stat.S_IWRITE:
        raise PermissionError(errno.EACCES, f"it is read-only, as git's objects are. {SAY}", os.fspath(path))


_CHECKS = {"open": _on_new_name, **dict.fromkeys(CREATES, _on_new_name), "os.remove": _on_remove, "exec": _on_exec}
_real_stat, _real_fsdecode = os.stat, os.fsdecode


@functools.wraps(_real_stat)
def _stat(path, *args, **kwargs):
    """A file's mode as Windows tells it: whether it can be written, and nothing else."""
    got = _real_stat(path, *args, **kwargs)
    if not _asked_by_a_test() or not (stat.S_ISREG(got.st_mode) or stat.S_ISDIR(got.st_mode)):
        return got
    bits = 0o777 if stat.S_ISDIR(got.st_mode) else 0o666 if got.st_mode & stat.S_IWRITE else 0o444
    _, (fields, named) = got.__reduce__()
    return os.stat_result((stat.S_IFMT(got.st_mode) | bits, *fields[1:]), named)


@functools.wraps(_real_fsdecode)
def _fsdecode(filename):
    """A name in bytes that is not UTF-8 is an error on Windows, and a string elsewhere."""
    if isinstance(filename, bytes) and _asked_by_a_test():
        return filename.decode("utf-8", "surrogatepass")
    return _real_fsdecode(filename)


_real_as_uri = Path.as_uri


@functools.wraps(_real_as_uri)
def _as_uri(self):
    """`C:\\x` is `file:///C:/x`: what follows "file://" is never the path itself. Here `/x` is `file:////x`,
    which opens the same file."""
    uri = _real_as_uri(self)
    return uri.replace("file://", "file:///", 1) if _asked_by_a_test() else uri


def _absent(name: str, real):
    @functools.wraps(real)
    def call(*args, **kwargs):
        if _asked_by_a_test():
            raise AttributeError(f"Windows has no os.{name}. {SAY}")
        return real(*args, **kwargs)
    return call


def _set() -> None:
    os.fsdecode, Path.as_uri = _fsdecode, _as_uri
    for known in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
        if _real_stat in known:
            known.add(_stat)
    os.stat = _stat
    for name in POSIX_ONLY:
        if real := getattr(os, name, None):
            setattr(os, name, _absent(name, real))
    sys.addaudithook(_hook)


def pytest_configure(config):
    config.addinivalue_line("markers", f"{MARK}(reason): what it tests is not there on Windows")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    global _item
    _item = item
    try:
        return (yield)
    finally:
        _item = None


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if WINDOWS and (mark := item.get_closest_marker(MARK)):
        pytest.skip(mark.args[0])


if not WINDOWS:
    _set()
