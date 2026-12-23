"""What goes wrong in the runner's own code, reported to canopy the way any product reports its errors
(`canopy_sdk.errors`): the kind of error, where in this code, how often, and the build. Never what the error said, a file's
contents, a name, or which machine this is (docs/architecture/product-problems.md).

Both runners use this. The laptop's hands it `Client`; the cloud's its own HTTP call. It travels with the credential the
runner already has. A runner with no errors sends nothing, and one that cannot send goes on as if nothing happened."""
from __future__ import annotations

import http.client
import logging
import subprocess
from collections.abc import Callable, Iterable

logger = logging.getLogger(__name__)

#: The code that is the runner's own; anything else is a library, or not named at all.
PACKAGES = ("canopy_runner", "canopy_acp", "canopy_transcript", "canopy_cron")
#: What a laptop meets every day and nobody can fix here: no network, a file somebody holds, a program that failed.
NOT_OURS = (OSError, http.client.HTTPException, subprocess.SubprocessError)
#: The same on the control socket: it closed, or could not be opened. Every canopy-web deploy closes it, and both
#: runners reconnect. `websocket-client` gives these classes of its own, not `OSError`s. Its protocol and payload
#: errors are not here: those say one side sent something wrong.
SOCKET_DROPS = ("WebSocketConnectionClosedException", "WebSocketTimeoutException", "WebSocketBadStatusException",
                "WebSocketAddressException", "WebSocketProxyException")

#: canopy's name for this part of it (`.canopy/product-areas.yaml`).
AREA = "runners"

#: Sends a report and returns canopy's status (0 when it was not reached) and answer.
Post = Callable[[dict], tuple[int, "dict | None"]]


class _Runner:
    """The one call of `canopy_sdk.products.ProductClient` that a reporter makes, over the runner's own connection."""

    def __init__(self, post: Post):
        self._post = post

    def report_errors(self, report: dict) -> dict:
        from canopy_sdk.products import ProductError

        # The route fills in which product and what kind of process this is.
        status, answer = self._post({k: v for k, v in report.items() if k != "source"})
        if status != 200:
            raise ProductError("refused" if status else "unreachable", f"HTTP {status}", status=status or None)
        return answer or {}


def _socket_drops() -> tuple[type, ...]:
    """`SOCKET_DROPS` as classes; none where `websocket-client` is not installed (such a runner has no socket)."""
    try:
        import websocket
    except ImportError:
        return ()
    return tuple(cls for cls in (getattr(websocket, name, None) for name in SOCKET_DROPS) if cls is not None)


def install(post: Post, *, release: str, root: str = "", ignore: Iterable[type] = ()) -> bool:
    """Start counting this process's errors. False, and nothing else happens, when the SDK is not here."""
    try:
        from canopy_sdk import errors
    except ImportError:
        logger.warning("canopy_sdk is not installed: this runner's own errors are not reported")
        return False
    errors.install(_Runner(post), release=release, root=root, packages=PACKAGES, source=errors.INSTALLED,
                   area=lambda: AREA, ignore=(*NOT_OURS, *_socket_drops(), *ignore))
    return True
