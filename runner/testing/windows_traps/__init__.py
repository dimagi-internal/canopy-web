"""What Windows refuses, refused on Linux and macOS too, so that a new runner test fails in the run
before its push and not twenty minutes later on GitHub's Windows check.

Each trap here failed that check before. Both suites it runs (canopy_runner, canopy_acp) take them
in through their conftest. A refusal of a good test is worse than a trap missed, so they hold only for
what a test does itself, and not for a test that names the platform anywhere (`sys.platform`, `os.name`,
`hasattr(os, ...)`, a `skipif` on them, a helper that does): its author thought of it. One that is
really not about Windows says why, and is skipped there:

    @pytest.mark.not_on_windows("POSIX file modes")
"""
from __future__ import annotations

import ast
import builtins
import errno
import functools
import inspect
import os
import re
import stat
import sys
import sysconfig
from pathlib import Path

import pytest

__all__ = ["address_is_no_path", "pytest_configure", "pytest_runtest_protocol", "pytest_runtest_setup"]

WINDOWS = sys.platform == "win32"
MARK = "not_on_windows"
SAY = f'On Windows this fails. If the test cannot run there, mark it @pytest.mark.{MARK}("why").'
RUNNER = Path(__file__).resolve().parents[2]
STDLIB = (sysconfig.get_path("stdlib") + os.sep, "<frozen ")
POSIX_ONLY = ("chown", "fork", "getegid", "geteuid", "getgid", "getpgid", "getuid", "killpg", "lchown", "mkfifo",
              "setsid", "statvfs", "uname")
POSIX_MODULES = ("fcntl", "grp", "pwd", "resource", "termios")
#: How code asks which platform it is on, as `ast.unparse` writes it.
ASKS = re.compile(
    r"sys\.platform|\bplatform\.(system|platform|uname|startswith)|\bplatform (==|!=|in|not in) |os\.name\b"
    r"|'(win32|nt|posix|Windows)'|(has|get)attr\((os|signal|socket|time)\b|\b(Posix|Windows)Path\b"
    r"|\b_?(IS_|ON_|NOT_)?(WIN|WINDOWS|WIN32|POSIX)\b|\b_?(is|on|not)_(win|windows|posix)\b"
    rf"|importorskip\('({'|'.join(POSIX_MODULES)})'")
CREATES = {"os.mkdir": 0, "os.rename": 1, "os.link": 1, "os.symlink": 1}     # which argument is the new name
REFUSED = re.compile(r'[<>:"|?*\\\x00-\x1f]')

_item: pytest.Item | None = None


@functools.cache
def _is_test(filename: str) -> bool:
    path = Path(filename)
    return path.is_relative_to(RUNNER) and "tests" in path.relative_to(RUNNER).parts


def _code(node: ast.AST) -> str:
    """A statement as text, without its docstrings."""
    for part in ast.walk(node):
        if isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and ast.get_docstring(part) is not None:
            part.body[0] = ast.Pass()
    return ast.unparse(node)


@functools.cache
def _platform_lines(filename: str) -> frozenset[int]:
    """The lines of a test file's functions that ask for the platform, themselves or by a name of the file that
    does, and 0 when its own top level does."""
    tree = ast.parse(Path(filename).read_text(encoding="utf-8"))
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    parts = []      # the names a statement gives, its lines, its text
    for node in tree.body:
        if isinstance(node, ast.ClassDef):      # one method asks for itself, the class's own lines for all
            own = [n for n in node.body if not isinstance(n, defs)]
            shared = " ".join(_code(n) for n in (*node.decorator_list, *own))
            parts += [({node.name}, n, f"{shared} {_code(n)}") for n in node.body if isinstance(n, defs)]
        elif isinstance(node, defs):
            parts.append(({node.name}, node, _code(node)))
        else:
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            parts.append((names, None, _code(node)))
    known: set[str] = set()
    while True:
        asks = [p for p in parts if ASKS.search(p[2]) or known & set(re.findall(r"\w+", p[2]))]
        if (names := set().union(*(p[0] for p in asks))) <= known:
            break
        known |= names
    lines = {0} if any(node is None for _, node, _ in asks) else set()
    for _, node, _ in parts if "pytestmark" in known else asks:
        if node is not None:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            lines.update(range(first, node.end_lineno + 1))
    return frozenset(lines)


def _asks(code, line: int) -> bool:
    return (0 if code.co_name == "<module>" else line) in _platform_lines(code.co_filename)


@functools.lru_cache(maxsize=4)
def _left_alone(item: pytest.Item | None) -> bool:
    if item is None:
        return False
    if item.get_closest_marker(MARK) or any(
            re.search("windows|win32|posix|linux|macos", str(mark.kwargs.get("reason", "")), re.I)
            for mark in item.iter_markers("skipif")):
        return True
    code = getattr(inspect.unwrap(getattr(item, "function", None) or _left_alone), "__code__", None)
    return code is not None and _is_test(code.co_filename) and _asks(code, code.co_firstlineno)


def _by_a_test(through: tuple[str, ...] = STDLIB) -> bool:
    """Whether a test itself does this, by way of the library files named in `through`, and nowhere up
    its calls asks for the platform. What the runner does is its own affair: it has a branch for Windows."""
    if WINDOWS or _left_alone(_item):
        return False
    frame = sys._getframe(1)
    while frame and (frame.f_code.co_filename == __file__ or frame.f_code.co_filename.startswith(through)):
        frame = frame.f_back
    if frame is None or not _is_test(frame.f_code.co_filename):
        return False
    while frame:
        if _is_test(frame.f_code.co_filename) and _asks(frame.f_code, frame.f_lineno):
            return False
        frame = frame.f_back
    return True


_PATHLIB = (STDLIB[0] + "pathlib",)


def refused_name(path) -> str:
    """The part of a path that cannot be a file's name on Windows; "" when all can."""
    if isinstance(path, int):
        return ""
    text = path.decode("utf-8", "surrogateescape") if isinstance(path, bytes) else os.fspath(path)
    return next((part for part in text.split("/") if REFUSED.search(part)), "")


def _hook(event: str, args: tuple) -> None:
    if event in _CHECKS and _item is not None:
        _CHECKS[event](event, args)


def _on_new_name(event: str, args: tuple) -> None:
    if event == "open" and not (args[2] or 0) & os.O_CREAT:
        return
    if (part := refused_name(args[CREATES.get(event, 0)])) and _by_a_test():
        raise OSError(errno.EINVAL, f"{part!a} cannot be a file's name. {SAY}")


def _on_exec(event: str, args: tuple) -> None:
    if Path(getattr(args[0], "co_filename", "")).parent == RUNNER / "ec2" and _by_a_test():
        raise ModuleNotFoundError(f"No module named 'fcntl', which the cloud runner's code imports. {SAY}")


def _on_remove(event: str, args: tuple) -> None:
    path, folder = args
    try:
        mode = _real_stat(path, dir_fd=folder if folder != -1 else None, follow_symlinks=False).st_mode
    except OSError:
        return
    if stat.S_ISREG(mode) and not mode & stat.S_IWRITE and _by_a_test():
        raise PermissionError(errno.EACCES, f"it is read-only, as git's objects are. {SAY}", os.fspath(path))


_CHECKS = {"open": _on_new_name, **dict.fromkeys(CREATES, _on_new_name), "os.remove": _on_remove, "exec": _on_exec}
_real_stat, _real_fsdecode, _real_imode = os.stat, os.fsdecode, stat.S_IMODE
_real_scandir, _real_import = os.scandir, builtins.__import__


class _Mode(int):
    """A file's mode as a test reads it. It is the real one, to be put back or compared with another that was
    read. Only against a number written in the test, or as yes or no, it is what Windows tells: whether the
    file can be written, and nothing else."""

    def __new__(cls, real: int, told: int):
        self = super().__new__(cls, real)
        self.told = told
        return self

    @staticmethod
    def _written(other, code) -> bool:
        """Whether it is a number of the code itself, not an equal one that was worked out."""
        return type(other) is int and any(other is c for c in code.co_consts) and _is_test(code.co_filename)

    def __and__(self, other):
        return _Mode(int(self) & int(other), self.told & int(other))

    __rand__ = __and__

    def __eq__(self, other):
        return self.told == other if self._written(other, sys._getframe(1).f_code) else int(self) == other

    def __ne__(self, other):
        return self.told != other if self._written(other, sys._getframe(1).f_code) else int(self) != other

    def __bool__(self):
        return bool(self.told)

    __hash__ = int.__hash__


def _told(got: os.stat_result) -> os.stat_result:
    if not (stat.S_ISREG(got.st_mode) or stat.S_ISDIR(got.st_mode)):
        return got
    bits = 0o777 if stat.S_ISDIR(got.st_mode) else 0o666 if got.st_mode & stat.S_IWRITE else 0o444
    _, (fields, named) = got.__reduce__()
    return os.stat_result((_Mode(got.st_mode, stat.S_IFMT(got.st_mode) | bits), *fields[1:]), named)


@functools.wraps(_real_imode)
def _imode(mode):
    return mode & 0o7777 if isinstance(mode, _Mode) else _real_imode(mode)


def _telling(real):
    @functools.wraps(real)
    def call(*args, **kwargs):
        got = real(*args, **kwargs)
        return _told(got) if _by_a_test(_PATHLIB) else got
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
        return _told(got) if _by_a_test(_PATHLIB) else got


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


@functools.wraps(_real_scandir)
def _scandir(path="."):
    found = _real_scandir(path)
    return _Entries(found) if _is_test(sys._getframe(1).f_code.co_filename) else found


@functools.wraps(_real_import)
def _import(name, *args, **kwargs):
    if name in POSIX_MODULES and _by_a_test(()):
        raise ModuleNotFoundError(f"No module named {name!r}. {SAY}", name=name)
    return _real_import(name, *args, **kwargs)


@functools.wraps(_real_fsdecode)
def _fsdecode(filename):
    """A name in bytes that is not UTF-8 is an error on Windows, and a string elsewhere."""
    if isinstance(filename, bytes) and _by_a_test(()):
        return filename.decode("utf-8", "surrogatepass")
    return _real_fsdecode(filename)


def _absent(name: str, real):
    @functools.wraps(real)
    def call(*args, **kwargs):
        if _by_a_test(()):
            raise AttributeError(f"Windows has no os.{name}. {SAY}")
        return real(*args, **kwargs)
    return call


def _set() -> None:
    os.fsdecode, stat.S_IMODE = _fsdecode, _imode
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


@pytest.fixture(autouse=True)
def address_is_no_path(monkeypatch):
    """`C:\\x` is `file:///C:/x`, so what the runner reads as the path of an address is never the folder's own path
    (`handoff.normalize_remote`, by which it tells one remote from another). Here it is `/./x`, for an address
    the test made with `as_uri()`, which is the same text as ever. `file://` before a path is one on Windows too."""
    handoff = sys.modules.get("canopy_runner.handoff")
    if WINDOWS or handoff is None or _left_alone(_item):
        return
    made, real_uri, real = [], Path.as_uri, handoff.normalize_remote

    def as_uri(self):
        uri = real_uri(self)
        if _by_a_test(()):
            made.append(uri)
        return uri

    def normalize_remote(url):
        path = real(url)
        return f"/.{path}" if (url or "").strip().startswith(tuple(made)) else path
    monkeypatch.setattr(Path, "as_uri", functools.wraps(real_uri)(as_uri))
    monkeypatch.setattr(handoff, "normalize_remote", normalize_remote)


if not WINDOWS:
    _set()
