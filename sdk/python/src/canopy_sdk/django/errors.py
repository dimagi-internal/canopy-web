"""``canopy_sdk.errors`` for a Django product: call ``install`` from your own ``AppConfig.ready``::

    def ready(self):
        from canopy_sdk.django import errors
        errors.install("my-product", release=settings.APP_RELEASE)

It signs with the host site the project already is (``CANOPY_HOST``), covers web requests, Celery
tasks and management commands, and does nothing while the project is not connected to canopy.
It says whether the process is the web server or the worker, so canopy notices when one of them stops.
``manage.py canopy_test_error`` then proves the connection.
"""
from __future__ import annotations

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
    return errors.install(client or (lambda: _host_client(product)), release=release,
                          root=str(root or getattr(settings, "BASE_DIR", "") or ""), **options)


def _host_client(product: str):
    from ..products import ProductClient
    from .conf import get_host_config, is_configured

    return ProductClient.from_host(get_host_config(), product) if is_configured() else None
