"""Wake a sleeping server from a program, and hold it awake while work runs.

People who open the server's page need none of this: its waker (assets/wake-on-visit.cfn.yaml) answers them.
"""
from __future__ import annotations

import contextlib
import json
import textwrap
import time

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .assets import asset_path
from .errors import OnDemandError, StartTimeout


class WakeOnVisit:
    """One server's waker. Every answer is a dict: ``state`` (asleep, starting, awake, draining, stopping),
    ``ready``, ``for_s`` (how long it has been starting), ``usual_s`` (how long that usually takes)."""

    def __init__(self, function_name, region, *, lambda_client=None, timeout=10):
        self.function_name = function_name
        self._lambda = lambda_client or boto3.client("lambda", region_name=region, config=Config(
            connect_timeout=3, read_timeout=timeout, retries={"max_attempts": 1}))

    def _call(self, **event) -> dict:
        try:
            r = self._lambda.invoke(FunctionName=self.function_name, Payload=json.dumps(event).encode())
            body = json.loads(r["Payload"].read())
        except (BotoCoreError, ClientError, ValueError) as e:
            raise OnDemandError(f"{self.function_name} could not be asked to {event['action']}: {e}") from e
        if r.get("FunctionError"):
            raise OnDemandError(f"{self.function_name} failed to {event['action']}: {body.get('errorMessage')}")
        return body

    def wake(self, by: str) -> dict:
        """Start it if it sleeps, and return at once. It then stays awake for at least one idle time."""
        return self._call(action="wake", by=by)

    def status(self) -> dict:
        """What it is doing. Asking does not wake it."""
        return self._call(action="status")

    def hold(self, by: str, minutes: int) -> dict:
        """Wake it and keep it awake until ``release(by)``, at most ``minutes``. Again with the same ``by`` renews."""
        return self._call(action="hold", by=by, minutes=minutes)

    def release(self, by: str) -> dict:
        return self._call(action="release", by=by)

    def wait_until_ready(self, timeout: float, poll: float = 5) -> dict:
        deadline = time.monotonic() + timeout
        while not (status := self.status())["ready"]:
            if time.monotonic() >= deadline:
                raise StartTimeout(f"{status['server']} is still {status['state']} after {timeout:.0f} s")
            time.sleep(poll)
        return status

    @contextlib.contextmanager
    def held(self, by: str, minutes: int, timeout: float = 1200):
        """``with waker.held("deploy-123", minutes=60):`` runs the block with the server ready and awake."""
        self.hold(by, minutes)
        try:
            yield self.wait_until_ready(timeout)
        finally:
            self.release(by)


def wake_on_visit_template() -> str:
    """The CloudFormation template of a waker, with the function's code inside it."""
    code = textwrap.indent(asset_path("waker.py").read_text(), " " * 10, lambda line: bool(line.strip()))
    return asset_path("wake-on-visit.cfn.yaml").read_text().replace('"@waker.py@"', "|\n" + code.rstrip("\n"))
