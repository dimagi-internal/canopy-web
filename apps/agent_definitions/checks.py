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
`root_sha256` they passed on, which is their word and is recorded as that. Going without is
asked for (`skip_checks`) or is a person's approval of the draft, and is recorded too.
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
from apps.harness.models import ActAsGrant, Turn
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
    Refused `no_checker` when no runner that takes this agent's work can run it."""
    from .services import Refused  # noqa: PLC0415 — services imports this module

    rev = AgentDefinitionRevision.objects.select_for_update(of=("self",)).get(pk=rev.pk)
    before = rev.publish_check or {}
    asked = {"by": getattr(by, "pk", None), "act_as": str(act_as.pk) if act_as is not None else None,
             "admin_agent": admin_agent.pk if admin_agent is not None else None, "by_approval": by_approval,
             "own_turn": str(own_turn.pk) if own_turn is not None else None}
    if (before.get("status") == RUNNING and before.get("content") == content
            and Turn.objects.filter(pk=before.get("turn")).exclude(status__in=Turn.TERMINAL).exists()):
        rev.publish_check = {**before, **asked}
        rev.save(update_fields=["publish_check"])
        return rev
    via = "definition-check"
    once = f"{via}:{rev.pk}:{uuid.uuid4()}"
    turn, _ = harness.enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_API, idempotency_key=once,
        job=JOB, job_repo=f"{DEFINITION_JOB_PREFIX}{rev.pk}",
        origin_ref={"definition_check": {"revision": rev.number, "branch": rev.branch}},
        initiator=(who.for_agent(admin_agent.slug, via=via) if admin_agent is not None
                   else who.for_user(by, via=via, assurance=who.INTERNAL)),
        enqueued_by=by, ownership=own(agent))
    if not turn_reach(turn).runners:
        # The transaction is undone, and the turn with it.
        raise Refused(f"no runner can run {agent.slug}'s tests: publish with `canopy agent definition publish`, "
                      "which runs them where you are, or without them from its page",
                      409, code="no_checker")
    rev.publish_check = {"status": RUNNING, "content": content, "commit": commit, "turn": str(turn.pk), "note": "",
                         **asked}
    rev.save(update_fields=["publish_check"])
    return rev


def untested(by, admin_agent: Agent | None, *, ran: bool, asked: bool) -> dict:
    """The record of a publish whose tests no runner ran: the publisher `ran` them (their word),
    or `asked` to go without, or approved the draft knowing they had not run."""
    name = f"{admin_agent.slug} (agent)" if admin_agent is not None else getattr(by, "email", "") or ""
    if ran:
        return {"status": PASSED, "note": f"Run by the publisher ({name}) before publishing, not by a runner."}
    if asked:
        return {"status": SKIPPED, "note": f"Published without running its tests, by {name}."}
    return {"status": SKIPPED, "note": f"Approved by {name}; no runner here could run its tests."}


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
            note = "" if ok else (turn.result_note or f"The check ended {turn.status}.")[-_NOTE_CHARS:]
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
