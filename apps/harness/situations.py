"""Which canopy tools fit the situation a turn is in — one registry, read two ways.

canopy-web's MCP server publishes every REST route as a tool, over a thousand of them.
Claude Code defers a server's tools behind its tool search once their definitions
outgrow a share of the context, so in a full turn the agent sees only bare names and
never a description unless it thinks to search. A tool that exists FOR a moment — a
person in a Slack channel thread saying "let's take this offline" — is then invisible
exactly when it is needed.

This module names those moments (`SITUATIONS`) and the tools that belong to each
(`TOOLS`, each with a one-line "use when"), and works out which situations a turn is in
from canopy's own record of it (`facts_of_turn`), never from anything the agent says.
Two readers surface the result where the model always sees it:

* the MCP server's `initialize` instructions and its tool listing
  (`apps/mcp/situational.py`), resolved from the connection's own credential;
* the caller envelope's `situational_tools` (`caller_context.build`), which the canopy
  plugin's prompt hook prints beside every prompt a turn delivers — so a session that
  outlives the turn its MCP connection was opened for still hears about the current one.

A tool belongs here only when it fits a SITUATION: it is the right move in that moment
and easy to miss. A tool for a task the agent sets out to do (a board write, a
dispatch) is found by searching; listing it here would only dilute the list.
`apps/mcp/tests/test_situations.py` fails on a name that is not an MCP tool.
"""
from __future__ import annotations

from dataclasses import dataclass

from .session_ownership import MANAGED

# -- situations ----------------------------------------------------------------

AGENT_TURN = "agent_turn"
FULL_PROFILE = "full_profile"
PERSON_PRESENT = "person_present"
SLACK_THREAD = "slack_thread"
SLACK_CHANNEL_THREAD = "slack_channel_thread"
NOT_IN_SLACK = "not_in_slack"
CHILD_SESSION = "child_session"
MANAGING = "managing"
AGENT_TASK = "agent_task"
ON_PAGE = "on_page"

#: Situation → what it means, in one line.
SITUATIONS: dict[str, str] = {
    AGENT_TURN: "an agent's turn (not a person's own repo chat)",
    FULL_PROFILE: "the turn runs in the agent's full profile, not a confined one",
    PERSON_PRESENT: "the person who asked is in the conversation now (a chat, not mail or a schedule)",
    SLACK_THREAD: "the conversation is bound to a Slack thread (a channel or a DM)",
    SLACK_CHANNEL_THREAD: "the conversation is a thread in a Slack channel, not a DM",
    NOT_IN_SLACK: "the conversation is not in Slack",
    CHILD_SESSION: "the conversation was started from another one (dispatched, branched, taken offline, forked)",
    MANAGING: "the conversation is managing open child sessions it dispatched (`ownership: managed`)",
    AGENT_TASK: "the turn holds an agent task a caller waits on for a structured result",
    ON_PAGE: "the person is looking at a canopy page that declared what is on screen",
}


@dataclass(frozen=True)
class SituationalTool:
    name: str
    #: Every one of these must hold for the tool to be surfaced.
    when: tuple[str, ...]
    #: The trigger, one line: the moment, then what the tool does.
    use_when: str
    #: Words a person might use for the moment, for the client's tool search.
    search_hint: str = ""


#: The registry. Order is the order they are listed in.
TOOLS: tuple[SituationalTool, ...] = (
    SituationalTool(
        "take_session_offline", (SLACK_CHANNEL_THREAD, PERSON_PRESENT),
        "the person asks to take the work offline (\"let's do this offline\", \"DM me\"): moves it to "
        "a private thread in their DMs, and the channel thread gets one line",
        "offline private DM move out of channel continue privately"),
    SituationalTool(
        "start_new_slack_thread", (SLACK_CHANNEL_THREAD,),
        "you are asked for a fresh or clean thread in this channel: moves the conversation to a new one",
        "new thread clean thread fresh thread slack channel"),
    SituationalTool(
        "detach_session_from_slack", (SLACK_THREAD,),
        "you are asked to stop posting in this Slack thread: disconnects the conversation from it",
        "disconnect detach stop posting slack thread unbind"),
    SituationalTool(
        "report_back_to_parent", (CHILD_SESSION,),
        "you need a decision, a call was made, the work is finished, or the person says to report back: "
        "sends it to the conversation this one came from, with `kind` blocked, decided, progress or final "
        "(progress with no new request and no news for the person: nothing_new_for_person: true, which writes to nobody)",
        "report back outcome parent conversation channel thread blocked decision"),
    SituationalTool(
        "answer_menu", (MANAGING,),
        "a session you manage is waiting on a decision that is yours to make: answers its dialog with the "
        "option's number (or put the question to the person here first)",
        "answer question dialog child session waiting decision"),
    SituationalTool(
        "close_session", (MANAGING,),
        "a session you manage has finished its work and nothing more is queued: close it",
        "close finished child session done"),
    SituationalTool(
        "share_session_to_slack", (NOT_IN_SLACK, PERSON_PRESENT),
        "you are asked to share or post this work in a Slack channel (a broadcast, or `bind` to carry on "
        "there)",
        "share post slack channel summary bind"),
    SituationalTool(
        "create_act_as_request", (AGENT_TURN, FULL_PROFILE, PERSON_PRESENT),
        "your own login is refused (403/404) on something of the person's and they are here: ask to act as "
        "them for 30 minutes, approved with their passkey",
        "act as you permission passkey 403 private session read as the person"),
    SituationalTool(
        "request_agent_secret", (AGENT_TURN, FULL_PROFILE),
        "the work needs a credential or secret you do not have and only a person knows it: asks for it "
        "into your vault, never through the chat. Say what it is for and what else it opens",
        "missing credential secret api key token password vault ask"),
    SituationalTool(
        "submit_agent_task_result", (AGENT_TASK,),
        "this turn holds an agent task: submit its structured result before you end the turn, "
        "with anything the caller must know that has no field in it as `notes`",
        "agent task result submit structured"),
    SituationalTool(
        "current_page", (ON_PAGE,),
        "\"this\" or \"these\" means what the person has on screen: re-read the page they are looking at",
        "page screen this these selection looking at"),
)

BY_NAME: dict[str, SituationalTool] = {t.name: t for t in TOOLS}


# -- facts and resolution ------------------------------------------------------

#: A turn from one of these is a person talking in the conversation right now.
CHAT_ORIGINS = frozenset({"slack", "canopy_web_chat", "ace_web", "local", "site_message"})


@dataclass(frozen=True)
class Facts:
    """What the situations are read from — canopy's own record of the turn."""

    agent_turn: bool = False
    confined: bool = False
    person_present: bool = False
    in_conversation: bool = False
    #: `apps/slack/location.location_of` for the conversation, or None.
    slack: dict | None = None
    child_session: bool = False
    #: The conversation has open managed children (the caller reads it; this module reads no rows).
    managing: bool = False
    agent_task: bool = False
    on_page: bool = False


def _managed_for(turn):
    """The conversation that manages the work of a turn with no chat session: its session's, else the one it was itself
    dispatched from, since its runner makes the session after the claim."""
    made = turn.home_session or turn
    return made.parent_session_id if made.ownership == MANAGED else None


def facts_of_turn(turn, *, slack: dict | None, managing: bool = False,
                  reports: bool = True) -> Facts:
    """The facts of `turn`. `slack` is its conversation's Slack location (the caller
    reads it with `apps/slack/location.location_of`; the harness does not import Slack
    for it); `managing`, whether it has open managed children
    (`canopy_sessions.child_signals.is_managing`); `reports`, whether the conversation it came
    from still hears of it (not `canopy_sessions.reopened.by_others`). A pure read of loaded rows."""
    from . import initiator as who  # noqa: PLC0415 — keep this module free of model imports at load

    cs = turn.chat_session if getattr(turn, "chat_session_id", None) else None
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    state = (getattr(cs, "page_state", None) or {}) if cs is not None else {}
    return Facts(
        agent_turn=turn.acting_agent is not None,
        confined=bool(turn.capability),
        person_present=(turn.origin in CHAT_ORIGINS and turn.initiator_kind == who.USER
                        and bool(turn.initiator_user_id)),
        in_conversation=cs is not None,
        slack=slack,
        child_session=bool(reports and (cs.parent_session_id if cs is not None else _managed_for(turn))),
        managing=managing,
        agent_task=bool(ref.get("agent_task")),
        on_page=bool(isinstance(state, dict) and state.get("resource")),
    )


def situations(facts: Facts) -> list[str]:
    """The situations `facts` are in, in `SITUATIONS` order."""
    held = set()
    if facts.agent_turn:
        held.add(AGENT_TURN)
        if not facts.confined:
            held.add(FULL_PROFILE)
    if facts.person_present:
        held.add(PERSON_PRESENT)
    if facts.slack is not None:
        held.add(SLACK_THREAD)
        if not facts.slack.get("is_dm"):
            held.add(SLACK_CHANNEL_THREAD)
    elif facts.in_conversation:
        held.add(NOT_IN_SLACK)
    if facts.child_session:
        held.add(CHILD_SESSION)
    if facts.managing:
        held.add(MANAGING)
    if facts.agent_task:
        held.add(AGENT_TASK)
    if facts.on_page:
        held.add(ON_PAGE)
    return [s for s in SITUATIONS if s in held]


def tools_for(held) -> list[SituationalTool]:
    """The registry's tools whose every situation is in `held`, in registry order."""
    held = set(held)
    return [t for t in TOOLS if set(t.when) <= held]


def envelope_block(facts: Facts) -> dict:
    """The caller envelope's `situational_tools` block: {situations, tools: [{name, use_when}]}.
    A confined turn is offered none: its profile names every canopy tool it may call, and
    its MCP listing already holds no other."""
    held = situations(facts)
    tools = [] if facts.confined else tools_for(held)
    return {"situations": held, "tools": [{"name": t.name, "use_when": t.use_when} for t in tools]}
