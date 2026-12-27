"""Every chat send path sends through `apps/canopy_sessions/send_paths.py::send_from`.

The preamble a send path owes a send (the site's runner requirements, the capped
client nonce, a refusal as a 422, the dev stub inline) lives there once; a send path
calling `services.send_message` directly would quietly skip part of it.
"""

import ast

import pytest

from tests._source import iter_app_sources

ALLOWED = {
    "apps/canopy_sessions/services.py",  # defines it
    "apps/canopy_sessions/send_paths.py",     # the one caller
}


def _calls(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")) == name:
                yield node


@pytest.mark.guard
def test_only_send_paths_call_send_message():
    offenders = [f"{src.rel}:{call.lineno}"
                 for src in iter_app_sources(("apps", "config"), exclude=ALLOWED, mentioning=("send_message",))
                 for call in _calls(src.tree, "send_message")]
    assert not offenders, (
        "send through apps.canopy_sessions.send_paths.send_from, not services.send_message: "
        + ", ".join(offenders))


@pytest.mark.guard
def test_every_send_path_is_declared():
    from apps.canopy_sessions import send_paths

    used = {call.args[0].value
            for src in iter_app_sources(("apps", "config"), mentioning=("send_from",))
            for call in _calls(src.tree, "send_from")
            if call.args and isinstance(call.args[0], ast.Constant)}
    assert used, "no send path sends through send_from"
    assert used <= set(send_paths.SEND_PATHS), used - set(send_paths.SEND_PATHS)
