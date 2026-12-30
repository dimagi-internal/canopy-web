"""The tests a draft must pass before it goes live.

A repository's pull request is tested before it merges; a stored agent's draft is tested
before it is published. A definition that brings tests (`needed`) is checked when someone
who may publish it asks to: its files, as they would go live, run on a cloud runner as a
plain job (`harness` `Turn.job`), in the runner's job sandbox, which holds no credential of
the agent or of the runner. The publish waits as a draft with `publish_check.status`
`running`, and the end of that job (`turn_closed`) either publishes it with the authority of
the person or agent that asked, checked again then, or leaves it a draft marked `failed`.

What was tested is named by `content`: the root of the files the agent holds (not the ones
canopy writes, which change with the revision number). A publish goes through only for the
content that passed, so a live revision that moved meanwhile, or a new draft, is tested again.

Where no runner can (`no_checker`), the publisher runs them: `tested` names the draft's
`root_sha256` they passed on, which is their word and is recorded as that. A person's approval
of a draft is not such a word: its check waits in the queue (`WAITS`) until a runner can take
it, and the draft goes live when it passes. Going without is only ever asked for
(`skip_checks`), and is recorded too.
"""
from __future__ import annotations

import logging
import re
import uuid

import yaml
from django.contrib.auth import get_user_model
from django.db import transaction
from django.dispatch import receiver

from apps.agents import definition_store as store
from apps.agents.models import Agent, AgentDefinitionRevision
from apps.harness import acting_person
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.claim_reach import turn_reach
from apps.harness.models import ActAsGrant, Turn, TurnEvent
from apps.harness.routing_orders import DEFINITION_JOB_PREFIX
from apps.harness.session_ownership import own
from apps.harness.signals import turn_closed

logger = logging.getLogger(__name__)

RUNNING, PASSED, FAILED, SKIPPED = "running", "passed", "failed", "skipped"
#: The job a definition may name in `.canopy/jobs.yaml` as its check; without one, the
#: runner runs pytest over `tests/`.
JOB = "check"
JOBS_FILE = ".canopy/jobs.yaml"
_TEST = re.compile(r"tests/(?:.+/)?(?:test_[^/]+|[^/]+_test)\.py")
_NOTE_CHARS = 2000
#: What a refused connection prints: Python's, Node's, Go's and curl's (from 8 on, the last).
_REFUSED = re.compile(r"ConnectionRefusedError|ECONNREFUSED|[Cc]onnection refused|(?:Couldn't|Could not) connect to server")
#: The box refuses these on purpose (docs/architecture/runner-jobs.md, Network). Said, because the same test passes for its author.
NO_LOCAL = ("A connection was refused. The machine that runs these tests lets them reach the internet, but nothing on itself "
            "(localhost) or on a private network, so a test cannot start a server and connect to it there. Test without "
            "the connection: call the handler, or fake the client.")
#: The first error a run shows: pytest's own line for it, else the last line of a traceback.
_ERROR = (re.compile(r"^E {2,}(\S.*)$", re.M), re.compile(r"^((?:\w+\.)*\w*(?:Error|Exception)\b.*)$", re.M))
_ERROR_CHARS = 300
#: An approved draft's check that no runner can take yet.
WAITS = ("No machine could run its tests when it was approved. One runs them as soon as it can, and it goes live if they pass. "
         "To publish it now, run them yourself with `canopy agent definition publish`, or publish it without them.")


def needed(files: dict[str, tuple[bytes, bool]]) -> bool:
    """Does this definition bring a check: a `check` job, or pytest files under `tests/`?
    A jobs file that cannot be read counts, so that the check says what is wrong with it."""
    if any(_TEST.fullmatch(path) for path in files):
        return True
    raw = files.get(JOBS_FILE)
    if raw is None:
        return False
    try:
        doc = yaml.safe_load(raw[0])
    except (yaml.YAMLError, UnicodeDecodeError, ValueError):
        return True
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    return isinstance(jobs, dict) and JOB in jobs


def content_of(files: dict[str, tuple[bytes, bool]]) -> str:
    return store.root_of(store.tree_of(files))


def passed(rev: AgentDefinitionRevision, content: str) -> bool:
    check = rev.publish_check or {}
    return check.get("status") == PASSED and check.get("content") == content


def start(agent: Agent, rev: AgentDefinitionRevision, *, content: str, commit: str, by, act_as=None,
          admin_agent: Agent | None = None, by_approval: bool = False, own_turn: Turn | None = None,
          ) -> AgentDefinitionRevision:
    """Test `commit` (the draft as it would go live) and publish it if it passes. The same
    content already being tested is not tested twice. The caller holds the agent's lock.
    Where no runner that takes this agent's work can run it, an approval (`by_approval`) leaves
    the check queued until one can; anyone else is refused `no_checker` and may run them."""
    from .services import Refused  # noqa: PLC0415 — services imports this module

    rev = AgentDefinitionRevision.objects.select_for_update(of=("self",)).get(pk=rev.pk)
    before = rev.publish_check or {}
    asked = {"by": getattr(by, "pk", None), "act_as": str(act_as.pk) if act_as is not None else None,
             "admin_agent": admin_agent.pk if admin_agent is not None else None, "by_approval": by_approval,
             "own_turn": str(own_turn.pk) if own_turn is not None else None}
    refused = Refused(f"no runner can run {agent.slug}'s tests: publish with `canopy agent definition publish`, "
                      "which runs them where you are, or without them from its page",
                      409, code="no_checker")
    turn = _open_check(rev)
    if turn is not None and before.get("content") == content:
        waits = turn.status == Turn.QUEUED and not turn_reach(turn).runners
        if waits and not by_approval:
            raise refused
        rev.publish_check = {**before, "note": WAITS if waits else "", **asked}
        rev.save(update_fields=["publish_check"])
        return rev
    stop(rev)
    via = "definition-check"
    once = f"{via}:{rev.pk}:{uuid.uuid4()}"
    turn, _ = harness.enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_API, idempotency_key=once,
        job=JOB, job_repo=f"{DEFINITION_JOB_PREFIX}{rev.pk}",
        origin_ref={"definition_check": {"revision": rev.number, "branch": rev.branch}},
        initiator=(who.for_agent(admin_agent.slug, via=via) if admin_agent is not None
                   else who.for_user(by, via=via, assurance=who.INTERNAL)),
        enqueued_by=by, ownership=own(agent))
    waits = not turn_reach(turn).runners
    if waits and not by_approval:
        raise refused       # the transaction is undone, and the turn with it
    rev.publish_check = {"status": RUNNING, "content": content, "commit": commit, "turn": str(turn.pk),
                         "note": WAITS if waits else "", **asked}
    rev.save(update_fields=["publish_check"])
    return rev


def _open_check(rev: AgentDefinitionRevision) -> Turn | None:
    """The turn testing `rev`, while it waits or runs."""
    check = rev.publish_check or {}
    if check.get("status") != RUNNING:
        return None
    return Turn.objects.filter(pk=check.get("turn")).exclude(status__in=Turn.TERMINAL).first()


def stop(rev: AgentDefinitionRevision) -> None:
    """Nothing waits any more for `rev`'s check: take it out of the queue. One that runs is left to end."""
    turn = _open_check(rev)
    if turn is not None and turn.status == Turn.QUEUED:
        harness.cancel_turn(turn)


def untested(by, admin_agent: Agent | None, *, ran: bool) -> dict:
    """The record of a publish whose tests no runner ran: the publisher `ran` them (their word),
    or asked to go without."""
    name = f"{admin_agent.slug} (agent)" if admin_agent is not None else getattr(by, "email", "") or ""
    if ran:
        return {"status": PASSED, "note": f"Run by the publisher ({name}) before publishing, not by a runner."}
    return {"status": SKIPPED, "note": f"Published without running its tests, by {name}."}


def revision_checked_by(turn: Turn) -> AgentDefinitionRevision | None:
    """The draft whose check `turn` is, while it still is one."""
    if not turn.job_repo.startswith(DEFINITION_JOB_PREFIX):
        return None
    rev = (AgentDefinitionRevision.objects.select_related("agent")
           .filter(pk=turn.job_repo.removeprefix(DEFINITION_JOB_PREFIX), agent_id=turn.agent_id,
                   status=AgentDefinitionRevision.DRAFT).first())
    return rev if rev is not None and (rev.publish_check or {}).get("turn") == str(turn.pk) else None


def archive(rev: AgentDefinitionRevision) -> bytes:
    """The files being tested: the draft as it would go live."""
    return store.archive(AgentDefinitionRevision(agent_id=rev.agent_id, commit=rev.publish_check["commit"]))


@receiver(turn_closed, dispatch_uid="definition_check_ends_with_its_turn")
def _ended(sender, turn, **kwargs):
    if turn.job and turn.job_repo.startswith(DEFINITION_JOB_PREFIX):
        transaction.on_commit(lambda: _settle(turn.pk))


def _why(turn: Turn) -> str:
    """What the person or agent that asked reads when the tests did not pass: how the job ended and its last lines, as
    the runner said, and first what those can miss, from the whole output it sent."""
    said = turn.result_note or f"The check ended {turn.status}."
    sent = TurnEvent.objects.filter(turn=turn, kind="status", payload__source="job").order_by("seq")
    output = "".join(str(text or "") for text in sent.values_list("payload__text", flat=True))
    first = []
    if _REFUSED.search(output) or _REFUSED.search(said):
        first.append(NO_LOCAL)
    error = next((found[1].strip()[:_ERROR_CHARS] for shape in _ERROR if (found := shape.search(output))), "")
    if error and error not in said:
        first.append(f"First error: {error}")
    head = "".join(f"{line}\n" for line in first)
    return head + said[-(_NOTE_CHARS - len(head)):]


def _settle(turn_pk) -> None:
    """The check's turn is over: publish, or say why not. Never raises into the close."""
    try:
        turn = Turn.objects.get(pk=turn_pk)
        with transaction.atomic():
            rev = revision_checked_by(turn)
            if rev is None:
                return
            Agent.objects.select_for_update().get(pk=rev.agent_id)
            rev = AgentDefinitionRevision.objects.select_for_update(of=("self",)).get(pk=rev.pk)
            if revision_checked_by(turn) is None:
                return
            ok = turn.status == Turn.DONE
            note = "" if ok else _why(turn)
            check = rev.publish_check = {**rev.publish_check, "status": PASSED if ok else FAILED, "note": note}
            rev.save(update_fields=["publish_check"])
        if ok:
            _publish(rev, check)
    except Exception:  # noqa: BLE001 — a publish that failed must not undo the turn's end
        logger.exception("definition check %s could not be settled", turn_pk)


def _still_may(agent: Agent, by, check: dict) -> bool:
    """An admin of the agent still, or the agent itself on a turn whose asker may still change it."""
    if not agent.is_own_login(by):
        return agent.is_admin(by)
    turn = Turn.objects.filter(pk=check["own_turn"], agent=agent).first() if check.get("own_turn") else None
    return turn is not None and acting_person.may_publish_itself(turn, agent)


def _publish(rev: AgentDefinitionRevision, check: dict) -> None:
    """Publish as whoever asked, if they still may."""
    from . import services  # noqa: PLC0415 — services imports this module

    agent = Agent.objects.get(pk=rev.agent_id)
    by = get_user_model().objects.filter(pk=check.get("by"), is_active=True).first()
    grant = ActAsGrant.objects.filter(pk=check["act_as"]).first() if check.get("act_as") else None
    admin_agent = Agent.objects.filter(pk=check["admin_agent"]).first() if check.get("admin_agent") else None
    if by is None or not _still_may(agent, by, check) or (check.get("act_as") and grant is None) or (
            check.get("admin_agent") and admin_agent is None):
        why = "Its tests passed, but whoever asked to publish it may no longer do so. Publish it again."
    else:
        try:
            services.publish(agent, rev.number, by=by, act_as=grant, admin_agent=admin_agent,
                             by_approval=bool(check.get("by_approval")))
            return
        except services.Refused as exc:
            why = f"Its tests passed, but it could not be published: {exc}."
    AgentDefinitionRevision.objects.filter(pk=rev.pk, status=AgentDefinitionRevision.DRAFT).update(
        publish_check={**check, "note": why[:_NOTE_CHARS]})
