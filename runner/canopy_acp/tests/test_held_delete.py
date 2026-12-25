"""A delete Claude Code holds back goes to the agent first, then to a person; with
nobody there it is refused, never allowed. The real Claude Code and adapter are in
test_adapter_contract.py."""
import json

import pytest
from canopy_acp import allow_first_option, menu_from_permission_request
from canopy_acp import held_delete_hook as hook
from canopy_acp.client import HOLD_SECONDS, HOOK_TIMEOUT_SECONDS, with_held_delete_hook
from tests.test_client import _readline, wired  # noqa: F401 — the pipe pair both suites use

OPTIONS = [{"optionId": "allow-once", "kind": "allow_once", "name": "Yes"},
           {"optionId": "reject", "kind": "reject_once", "name": "No"}]


def prompt(command, tool="Bash"):
    return {"sessionId": "s", "options": OPTIONS,
            "toolCall": {"toolCallId": "t", "name": tool, "kind": "execute", "title": command,
                         "rawInput": {"command": command, "description": "Clear old results"}}}


def event(command="cd a; rm -f ../b/*", **over):
    return {"session_id": "abc", "permission_mode": "bypassPermissions", "tool_name": "Bash",
            "tool_input": {"command": command}, **over}


@pytest.mark.parametrize("command,deletes", [
    ("cd a; rm -f ../b/*", True), ("/bin/rm x", True), ("rmdir x", True),
    ("find . -name x -delete", True), ("echo form", False), ("docker run --rm x", False),
    ("ls farm-rm", False)])
def test_what_counts_as_a_delete(command, deletes):
    assert hook.is_delete("Bash", command) is deletes
    assert hook.is_delete("Write", command) is False


def test_the_first_goes_back_the_rewrite_reaches_the_person_and_the_next_goes_back(tmp_path):
    at = lambda now: hook.answer(event(), "attended", str(tmp_path), now)  # noqa: E731
    said = at(1000)["hookSpecificOutput"]["decision"]
    assert said["behavior"] == "deny" and "full literal path" in said["message"]
    assert at(1001) is not None, "two sent together are both a first try"
    assert at(1010) is None, "the rewrite, held again, is the person's call"
    assert at(1020) is not None, "a new delete starts over"
    assert at(1020 + hook.REWRITE_SECONDS) is not None, "too late to be the rewrite"


def test_unattended_never_lets_one_through(tmp_path):
    for now in (1000, 1010, 1020):
        assert hook.answer(event(), "unattended", str(tmp_path), now)


@pytest.mark.parametrize("other", [event(permission_mode="default"), event("npm publish"),
                                   event(tool_name="Write")])
def test_every_other_prompt_is_left_alone(tmp_path, other):
    assert hook.answer(other, "unattended", str(tmp_path), 1000) is None


def test_nobody_there_refuses_a_held_delete_and_allows_the_rest():
    assert allow_first_option(prompt("rm -rf .")).option_id == "reject"
    assert allow_first_option(prompt("npm publish")).option_id == "allow-once"


def test_a_delete_the_hook_answered_never_reaches_the_person(wired):  # noqa: F811
    conn, agent = wired
    asked = []
    conn.ask_human = lambda method, params: asked.append(params)
    agent.request(7, "session/request_permission", prompt("rm -rf ."))
    agent.notify("$/cancel_request", {"requestId": 7})
    reply = json.loads(_readline(agent.to_agent_r, 2))
    assert reply["result"]["outcome"] == {"outcome": "cancelled"} and asked == []


def test_a_delete_the_hook_let_through_reaches_the_person(wired):  # noqa: F811
    conn, agent = wired
    conn.hold_seconds = 0.05
    conn.ask_human = lambda method, params: {"outcome": {"outcome": "selected", "optionId": "allow-once"}}
    agent.request(8, "session/request_permission", prompt("rm -rf ."))
    assert json.loads(_readline(agent.to_agent_r, 2))["result"]["outcome"]["optionId"] == "allow-once"


def test_the_hook_joins_a_session_s_own_settings_and_cannot_outlast_the_hold():
    meta = {"claudeCode": {"options": {"tools": ["Read"], "settings": {"enabledPlugins": {"a": False}}}}}
    options = with_held_delete_hook(meta, attended=True)["claudeCode"]["options"]
    assert options["tools"] == ["Read"] and options["settings"]["enabledPlugins"] == {"a": False}
    assert options["settings"]["hooks"]["PermissionRequest"][0]["matcher"] == "Bash|PowerShell"
    assert "hooks" not in meta["claudeCode"]["options"]["settings"], "the caller's dict was changed"
    assert HOOK_TIMEOUT_SECONDS < HOLD_SECONDS


def test_the_card_says_what_goes_and_why_it_asks():
    question = menu_from_permission_request(prompt("cd a\nmkdir -p b; rm -f ../b/*"))["question"]
    assert "Clear old results" in question and "rm -f ../b/*" in question and "mkdir" not in question
    assert menu_from_permission_request(prompt("npm publish"))["question"] == "Do you want to proceed?"
