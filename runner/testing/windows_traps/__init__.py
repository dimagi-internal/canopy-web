"""What Windows refuses, refused on Linux and macOS too, so that a new runner test fails in the run
before its push and not twenty minutes later on GitHub's Windows check.

Each trap here failed that check before. Both suites it runs (canopy_runner, canopy_acp) take them
in through their conftest. A test that is really not about Windows says why, and is skipped there:

    @pytest.mark.not_on_windows("POSIX file modes")
"""
from __future__ import annotations

import ast
import builtins
import errno
import functools
import os
import re
import stat
import sys
import urllib.request
from pathlib import Path

import pytest

__all__ = ["pytest_configure", "pytest_runtest_protocol", "pytest_runtest_setup"]

WINDOWS = sys.platform == "win32"
MARK = "not_on_windows"
SAY = f'On Windows this fails. If the test cannot run there, mark it @pytest.mark.{MARK}("why").'
RUNNER = Path(__file__).resolve().parents[2]
POSIX_ONLY = ("chown", "fork", "getegid", "geteuid", "getgid", "getpgid", "getuid", "killpg", "lchown", "mkfifo",
              "setsid", "statvfs", "uname")
POSIX_MODULES = ("fcntl", "grp", "pwd", "resource", "termios")
PLATFORM = re.compile(r"win32|'nt'|'posix'|'linux'|is_windows|WINDOWS|hasattr")
CREATES = {"os.mkdir": 0, "os.rename": 1, "os.link": 1, "os.symlink": 1}     # which argument is the new name
REFUSED = re.compile(r'[<>:"|?*\\\x00-\x1f]|[. ]$|^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)', re.I)

_item: pytest.Item | None = None


def _marked() -> bool:
    return _item is not None and _item.get_closest_marker(MARK) is not None


@functools.cache
def _is_test(filename: str) -> bool:
    path = Path(filename)
    return path.is_relative_to(RUNNER) and "tests" in path.relative_to(RUNNER).parts


def _leaves(body: list[ast.stmt]) -> bool:
    last = body[-1]
    return isinstance(last, (ast.Return, ast.Raise, ast.Continue)) or "skip(" in ast.unparse(last)


@functools.cache
def _guarded(filename: str) -> frozenset[int]:
    """The lines of a test file that an `if` on the platform, or `importorskip` of a module Windows has not,
    keeps from Windows. On this machine only the branch for this machine runs."""
    lines: set[int] = set()
    for node in ast.walk(ast.parse(Path(filename).read_text(encoding="utf-8"))):
        if isinstance(node, (ast.If, ast.IfExp)) and PLATFORM.search(ast.unparse(node.test)):
            lines.update(range(node.lineno, node.end_lineno + 1))
        for body in (getattr(node, "body", None), getattr(node, "orelse", None)):
            for stmt in body if isinstance(body, list) else ():
                if (isinstance(stmt, ast.If) and PLATFORM.search(ast.unparse(stmt.test)) and _leaves(stmt.body)
                        or isinstance(stmt, (ast.Expr, ast.Assign))
                        and re.search(rf"importorskip\('({'|'.join(POSIX_MODULES)})'", ast.unparse(stmt))):
                    lines.update(range(stmt.lineno, body[-1].end_lineno + 1))
    return frozenset(lines)


def _in_a_test(frame) -> bool:
    return _is_test(frame.f_code.co_filename) and frame.f_lineno not in _guarded(frame.f_code.co_filename)


def _asked_by_a_test() -> bool:
    """Whether the code that called the wrapped function is a test's own, also through pathlib. What the
    runner itself calls is its own affair: it has a branch for Windows."""
    frame = sys._getframe(2)
    while frame and frame.f_globals.get("__name__", "").partition(".")[0] == "pathlib":
        frame = frame.f_back
    return frame is not None and not _marked() and _in_a_test(frame)


def _kept_from_windows() -> bool:
    frame = sys._getframe(2)
    while frame and not _is_test(frame.f_code.co_filename):
        frame = frame.f_back
    return frame is not None and not _in_a_test(frame)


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
    if (part := refused_name(args[CREATES.get(event, 0)])) and not _kept_from_windows():
        raise OSError(errno.EINVAL, f"{part!a} cannot be a file's name. {SAY}")


def _on_exec(event: str, args: tuple) -> None:
    if Path(getattr(args[0], "co_filename", "")).parent == RUNNER / "ec2" and not _kept_from_windows():
        raise ModuleNotFoundError(f"No module named 'fcntl', which the cloud runner's code imports. {SAY}")


def _on_remove(event: str, args: tuple) -> None:
    path, folder = args
    try:
        mode = _real_stat(path, dir_fd=folder if folder != -1 else None, follow_symlinks=False).st_mode
    except OSError:
        return
    if stat.S_ISREG(mode) and not mode & stat.S_IWRITE and not _kept_from_windows():
        raise PermissionError(errno.EACCES, f"it is read-only, as git's objects are. {SAY}", os.fspath(path))


_CHECKS = {"open": _on_new_name, **dict.fromkeys(CREATES, _on_new_name), "os.remove": _on_remove, "exec": _on_exec}
_real_stat, _real_fsdecode = os.stat, os.fsdecode


def _told(got: os.stat_result) -> os.stat_result:
    """A file's mode as Windows tells it: whether it can be written, and nothing else."""
    if not (stat.S_ISREG(got.st_mode) or stat.S_ISDIR(got.st_mode)):
        return got
    bits = 0o777 if stat.S_ISDIR(got.st_mode) else 0o666 if got.st_mode & stat.S_IWRITE else 0o444
    _, (fields, named) = got.__reduce__()
    return os.stat_result((stat.S_IFMT(got.st_mode) | bits, *fields[1:]), named)


def _telling(real):
    @functools.wraps(real)
    def call(*args, **kwargs):
        got = real(*args, **kwargs)
        return _told(got) if _asked_by_a_test() else got
    return call


class _Entry:
    """An `os.DirEntry`, which takes no change itself."""

    __class__ = os.DirEntry

    def __init__(self, entry):
        self._entry = entry

    def __getattr__(self, name):
        return getattr(self._entry, name)

    def __fspath__(self):
        return self._entry.path

    def __repr__(self):
        return repr(self._entry)

    def stat(self, *, follow_symlinks=True):
        got = self._entry.stat(follow_symlinks=follow_symlinks)
        return _told(got) if _asked_by_a_test() else got


class _Entries:
    def __init__(self, found):
        self._found, self.close = found, found.close

    def __iter__(self):
        return self

    def __next__(self):
        return _Entry(next(self._found))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


_real_scandir, _real_import = os.scandir, builtins.__import__


@functools.wraps(_real_scandir)
def _scandir(path="."):
    found = _real_scandir(path)
    return _Entries(found) if _is_test(sys._getframe(1).f_code.co_filename) else found


@functools.wraps(_real_import)
def _import(name, *args, **kwargs):
    if name in POSIX_MODULES and _asked_by_a_test():
        raise ModuleNotFoundError(f"No module named {name!r}. {SAY}", name=name)
    return _real_import(name, *args, **kwargs)


@functools.wraps(_real_fsdecode)
def _fsdecode(filename):
    """A name in bytes that is not UTF-8 is an error on Windows, and a string elsewhere."""
    if isinstance(filename, bytes) and _asked_by_a_test():
        return filename.decode("utf-8", "surrogatepass")
    return _real_fsdecode(filename)


class _Address(str):
    """A file's address as a test gets it. `C:\\x` is `file:///C:/x` on Windows: read back rightly it is the path,
    but what follows "file://" as text never is. Here it is `file:///./x`, which does the same.
    It equals the plain address, which the runner's own code gets."""

    def __new__(cls, plain: str):
        self = super().__new__(cls, plain.replace("file:///", "file:///./", 1))
        self.plain = plain
        return self

    def __eq__(self, other):
        return str.__eq__(self, other) is True or self.plain == (other.plain if isinstance(other, _Address) else other)

    def __ne__(self, other):
        return not self == other

    def __hash__(self):
        return hash(self.plain)


_real_as_uri = Path.as_uri


@functools.wraps(_real_as_uri)
def _as_uri(self):
    uri = _real_as_uri(self)
    return _Address(uri) if _asked_by_a_test() else uri


_real_url2pathname = urllib.request.url2pathname


@functools.wraps(_real_url2pathname)
def _url2pathname(url, *args, **kwargs):
    path = _real_url2pathname(url, *args, **kwargs)
    return path.replace("/./", "/", 1) if path.startswith("/./") and _asked_by_a_test() else path


def _absent(name: str, real):
    @functools.wraps(real)
    def call(*args, **kwargs):
        if _asked_by_a_test():
            raise AttributeError(f"Windows has no os.{name}. {SAY}")
        return real(*args, **kwargs)
    return call


def _set() -> None:
    os.fsdecode, Path.as_uri, urllib.request.url2pathname = _fsdecode, _as_uri, _url2pathname
    for name in ("stat", "lstat", "fstat"):
        real = getattr(os, name)
        setattr(os, name, _telling(real))
        for known in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
            if real in known:
                known.add(getattr(os, name))
    os.supports_fd.add(_scandir)
    os.scandir, builtins.__import__ = _scandir, _import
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
