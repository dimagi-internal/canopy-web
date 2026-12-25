"""`@built_once` for this suite: the SDK's (`canopy_sdk/testing/built_once.py`, which says how to
write one), set up to forget what the process remembers before each world is built."""
import contextlib

from canopy_sdk.testing import built_once as machinery
from canopy_sdk.testing.built_once import browser, built_once
from tests.fixtures.process_state import forget_process_state

__all__ = ["browser", "built_once"]


@contextlib.contextmanager
def _forgotten():
    forget_process_state()
    yield


machinery.configure(around_build=_forgotten)
