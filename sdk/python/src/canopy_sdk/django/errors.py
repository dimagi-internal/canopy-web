"""``canopy_sdk.errors`` for a Django product: call ``install`` from your own ``AppConfig.ready``::

    def ready(self):
        from canopy_sdk.django import errors
        errors.install("my-product", release=settings.APP_RELEASE)

It signs with the host site the project already is (``CANOPY_HOST``), covers web requests, Celery
tasks and management commands, and does nothing while the project is not connected to canopy.
It says whether the process is the web server or the worker, so canopy notices when one of them stops.
A 5xx a view returned without raising is counted at that view, with ``request.request_id`` when your
middleware sets one.
``manage.py canopy_test_error`` then proves the connection.
"""
from __future__ import annotations

import inspect
import logging
import os
import sys

from .. import errors


def keeps_running() -> bool:
    """Is this a process that stays up (a web server, a worker), rather than one management command? Only those
    say they are alive; a command still reports the errors it has."""
    command = _command()
    if command in _COMMANDS and len(sys.argv) > 1:
        return sys.argv[1] in ("runserver", "celery")
    return True


_COMMANDS = ("manage.py", "django-admin", "django")
_SERVERS = ("uvicorn", "gunicorn", "daphne", "hypercorn", "granian")


def _command() -> str:
    """The program this process is; ``python -m uvicorn`` is ``uvicorn``."""
    path = sys.argv[0] if sys.argv else ""
    name = os.path.basename(path)
    return os.path.basename(os.path.dirname(path)) if name == "__main__.py" else name


def source() -> str:
    """What this process is, from how it was started: ``"web"`` for a web server, ``"worker"`` for a Celery worker, ""
    for anything else (a command, ``celery beat``). Pass ``install(source=...)`` where this cannot tell."""
    command, rest = _command(), sys.argv[1:]
    if command in _COMMANDS:
        command, rest = (rest or [""])[0], rest[1:]
    if command in _SERVERS or command == "runserver":
        return errors.WEB
    return errors.WORKER if command == "celery" and "worker" in rest else ""


def install(product: str, *, client=None, release: str = "", root: str = "", **options) -> errors.Reporter:
    """``client``: a ``ProductClient`` or a callable returning one or None (default: from ``CANOPY_HOST``).
    ``root``: the project's code (default ``BASE_DIR``). The rest is ``canopy_sdk.errors.Reporter``'s."""
    from django.conf import settings

    options.setdefault("heartbeat", keeps_running())
    options.setdefault("source", source())
    reporter = errors.install(client or (lambda: _host_client(product)), release=release,
                              root=str(root or getattr(settings, "BASE_DIR", "") or ""), **options)
    requests = logging.getLogger(REQUESTS)
    if not any(isinstance(f, _ReturnedErrors) for f in requests.filters):
        requests.addFilter(_ReturnedErrors())
    reporter.counted_elsewhere = frozenset({REQUESTS})
    return reporter


#: Where Django logs every answer of 400 and above.
REQUESTS = "django.request"
errors._PLUMBING.add(os.path.normcase(__file__))   # the filter below is never where an error came from


class _ReturnedErrors(logging.Filter):
    """Counts the 5xx answers Django logs with no exception, and lets every line through. A filter, because the request
    is put on a record only after the record factory, and because Django logs from its own code (on ASGI, from another
    thread), where neither the stack nor the current context says which view it was."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            status, reporter = getattr(record, "status_code", None), errors._installed
            if reporter is not None and isinstance(status, int) and status >= 500 and record.levelno >= logging.ERROR \
                    and not record.exc_info and sys.exc_info()[1] is None:
                request = getattr(record, "request", None)
                reporter.server_error(status, _view(request), str(getattr(request, "request_id", "") or ""))
        except Exception:  # noqa: BLE001 - counting an error must never be one
            pass
        return True


def _view(request):
    """The function of the product's that answered ``request``, or None: middleware did, or it cannot be told."""
    view = getattr(getattr(request, "resolver_match", None), "func", None)
    if view is None:
        return None
    for cell in getattr(view, "__closure__", None) or ():   # django-ninja: one wrapper per path, a function per method
        find = getattr(_content(cell), "_find_operation", None)
        if callable(find):
            view = getattr(find(request), "view_func", view)
            break
    cls = getattr(view, "view_class", None) or getattr(view, "cls", None)   # Django's class views, REST framework's
    if cls is not None:
        view = getattr(cls, (request.method or "").lower(), None) or getattr(cls, "dispatch", None)
    return inspect.unwrap(view) if callable(view) else None


def _content(cell):
    try:
        return cell.cell_contents
    except ValueError:   # not filled in yet
        return None


def _host_client(product: str):
    from ..products import ProductClient
    from .conf import get_host_config, is_configured

    return ProductClient.from_host(get_host_config(), product) if is_configured() else None
