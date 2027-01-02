"""This suite has the traps too; canopy_runner's tests/test_windows_traps.py tests each."""
import os

import pytest


def test_the_traps_are_set_here():
    with pytest.raises(AttributeError):
        os.getuid()
