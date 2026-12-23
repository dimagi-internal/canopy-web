"""A managed child asked for by an agent holds a READ-ONLY caller token on canopy's MCP, and
may still report back to its parent: the one tool canopy tells it to call when it finishes
(apps/mcp/turn_scope.py, apps/harness/caller_tokens.py)."""
from __future__ import annotations

import contextlib

import pytest
from asgiref.sync import async_to_sync
from fastmcp.exceptions import ToolError
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.canopy_sessions.models import Session
from apps.harness import caller_tokens
from apps.harness.models import Turn
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.server import mcp

from .fixtures.session_ownership import _managed_child, w  # noqa: F401 — the fixture
from .test_managed_reports_back import _dispatched_turn, _reports_in_parent

pytestmark = pytest.mark.django_db
_WORLD = w
REPORT = "report_back_to_parent"


@contextlib.contextmanager
def _as(turn):
    access = async_to_sync(CanopyPATVerifier().verify_token)(caller_tokens.mint(turn, scoped=True))
    assert access is not None, "the token did not verify"
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield
    finally:
        auth_context_var.reset(tok)


def _tools(turn):
    with _as(turn):
        return {t.name for t in async_to_sync(mcp.list_tools)()}


def _call(turn, name, **args):
    with _as(turn):
        return async_to_sync(mcp.call_tool)(name, args).structured_content


@pytest.fixture
def child_turn(w):  # noqa: F811
    turn = _dispatched_turn(_managed_child(w), w, initiator_assurance="token")
    assert caller_tokens.is_caller_scoped(turn)  # asked by the managing agent, not Hal's owner
    return turn


def test_a_managed_child_may_report_back(w, child_turn):  # noqa: F811
    assert REPORT in _tools(child_turn)
    _call(child_turn, REPORT, turn_id=str(child_turn.pk), summary="Built: https://x/pr/1")
    assert "https://x/pr/1" in _reports_in_parent(w).get().prompt


def test_it_is_the_only_write_it_gains(w, child_turn):  # noqa: F811
    assert not {"close_session", "create_session", "create_task"} & _tools(child_turn)
    with pytest.raises(ToolError, match="act-as-you"):
        _call(child_turn, "close_session", session_id=str(child_turn.canopy_session_id))


def test_it_reports_for_its_own_conversation_only(w, child_turn):  # noqa: F811
    """The tool runs as the managing agent, which could report for every child it manages."""
    sibling = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="sibling", ownership="managed",
                                     parent_session=w["parent"], parent_turn=w["turn"], owner_agent=w["ada"])
    other = _dispatched_turn(sibling, w)
    for args in ({"turn_id": str(other.pk)}, {"session_id": str(sibling.pk)}, {},
                 {"turn_id": str(child_turn.pk), "session_id": str(sibling.pk)}):
        with pytest.raises(ToolError, match="turn_id"):
            _call(child_turn, REPORT, summary="x", **args)
    assert not _reports_in_parent(w).exists()


@pytest.mark.parametrize("change", ["handoff", "person"])
def test_other_read_only_turns_do_not_gain_it(w, child_turn, change):  # noqa: F811
    """A child handed to a person, and a person's own turn in a managed child, whose name
    the report would go out in."""
    if change == "handoff":
        Session.objects.filter(pk=child_turn.canopy_session_id).update(
            ownership="handoff", handoff_to=w["jj"], handoff_reason="jj's")
    else:
        Turn.objects.filter(pk=child_turn.pk).update(initiator_user=w["mate"])
    turn = Turn.objects.get(pk=child_turn.pk)
    assert REPORT not in _tools(turn)
