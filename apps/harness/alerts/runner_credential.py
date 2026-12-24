"""Alert source `runner_credential`: a cloud runner's Claude credential no longer works.

A box proves each credential it holds with one short prompt and reports the
answer as a health check, `claude.probe.<slot>` (`runner/ec2/cloud_runner.py`
`_record_probe`). A credential that needs a person to sign it in again is
reported `status="fail"` with the detail
`"not signed in — someone has to sign it in again · probed <ISO>"`. Until
someone does, every turn on that credential fails — so this is `blocking`.

The title names the credential the way a PERSON named it — the token's name on
the runner's credential list (`claude_token_label` in the status view), a
login's account — never the box's slot name (not "subscription-1").

Two actions, the only two that fix it: `replace` links to the runner's credentials, and the alert
closes when the box re-probes the new value; `remove` drops the entry here.
`remove` is offered only where removing is allowed — never the runner's last
token or API key (`runners.LAST_FALLBACK_REFUSAL`) — so the alert never shows a
button that would be refused. No dismiss: a broken credential is either fixed
or gone. Resolves when the probe stops failing; `remove` also drops the box's
stale check for that slot, so the alert can't reopen before the box re-probes.

This replaces the once-a-day `claude_auth_required` / `claude_credit_exhausted` mail
in `credential_notify`: the alert's own blocking notice reaches the same people (the
runner's owner and admins, who hold `replace`).

**Where no probe check says so — the box's own report.** A box also POSTS those two
to `/api/events/` (`runner.credential`), and some boxes are never covered by a probe
check: a laptop that posts none (an older runner, or one whose login simply lapsed
— it marks itself signed out, `Runner.signed_out`), a cloud box whose probe was
inconclusive, and a runner with no workspace (whose probe checks the loop above does
not read). For those `credential_notify` records the report on the runner
(`record_report`, `Runner.meta["credential_reports"]`) and this source raises it:

* a laptop's sign-out is the same subject as its probe would make (`…:cred:local`),
  true while the box is marked signed out (`SIGNED_OUT_GRACE` covers the moments
  before its next beat brings the mark);
* anything else is `…:cred:reported:<kind>`, true while the box keeps reporting it
  (`REPORT_RECENT`: it reposts once a UTC day while still broken). Its fix is on the
  runner's page (`replace`); there is no entry to `remove`.

Only reports recorded since this source took them (the `credential_reports` key is
written by nothing else) are told, so a box mailed before is not told again on deploy.

A runner with no workspace has its alert in a workspace its owner belongs to
(`home.workspace_of`); who sees it is still who may act on it.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from apps.attention.alerts import Action, Raise

from ..models import Runner, RunnerLogin
from ..routing import agents_routed_to
from ..runners import (
    CredentialRefused,
    _entries,
    _first_values,
    _would_leave_no_fallback,
    can_administer_runner,
    remove_runner_credential,
)
from .home import workspace_of

KIND = "runner_credential"
SEVERITY = "blocking"
HANDLER = "people"
CONFIRM_WITHIN = timedelta(hours=2)
CLOSING_ACTION_IDS = ("replace", "remove")

PROBE_PREFIX = "claude.probe."

#: Lower-case phrases that mean "a person has to sign this credential in again".
#: The first is the box's own health-check wording (`_record_probe`, status
#: `dead`); the others are the Claude CLI's sentences (`_AUTH_REQUIRED_MARKERS`
#: in cloud_runner.py), which is how the box's journal printed the outcome on
#: cloud-ec2-2: `subscription-1 dead (Not logged in · Please run /login)`.
SIGNED_OUT_MARKERS = ("not signed in", "not logged in", "please run /login")
#: The box's wording for a credential whose account is out of credit (`_record_probe`,
#: status `no_credit`). It never resets on its own either, so it raises the same alert.
OUT_OF_CREDIT_MARKERS = ("out of credit",)

#: The volatile tail the box appends to every probe detail: when it asked.
_PROBED_AT = re.compile(r"\s*·\s*probed\s+\S+\s*$", re.IGNORECASE)

_BOX_LOGIN = "box-login"
#: A laptop runner's own Claude login (`claude.probe.local`, published by
#: `runner/canopy_runner/canopy_runner/login_probe.py` while the box is marked
#: signed out). Not an entry on any credential list: whoever uses the machine
#: signs it in there with `claude /login`, and the box re-probes on its own.
LOCAL = "local"


#: The box's own reports (`runner.credential` events) this source tells where no probe
#: check does, and the runner meta key they are kept under (`record_report`).
AUTH_REQUIRED, CREDIT_EXHAUSTED = "claude_auth_required", "claude_credit_exhausted"
REPORT_KINDS = (AUTH_REQUIRED, CREDIT_EXHAUSTED)
REPORTS = "credential_reports"
REPORTED = "reported"
#: How long a report holds with nothing newer: a box reposts at most once a UTC day
#: while the credential is still broken (`events.after_record.first_today`).
REPORT_RECENT = timedelta(hours=26)
#: A laptop posts its report, then its next beat carries its signed-out mark.
SIGNED_OUT_GRACE = timedelta(minutes=10)


def runner_path(runner) -> str:
    """The runner's own page, app-relative: `/w/<its workspace>/runners/<id>` — one
    address for the box, wherever a link to it comes from (alerts, mail, the
    runner tables). A runner with no workspace has no page; it opens on
    /supervisor, which is not a tenant page."""
    if runner.workspace_id:
        return f"/w/{runner.workspace_id}/runners/{runner.pk}"
    return f"/supervisor?tab=runners&runner={runner.pk}"


def watches(runner) -> bool:
    """Is `runner` one this source reconciles? The same filter as `_runners()`:
    not retired, and in a workspace (an alert needs one to live in).
    `credential_notify.alert_covers` asks this, so a box the source skips still
    gets its mail."""
    return runner.status != Runner.RETIRED and runner.workspace_id is not None


def _runners():
    return Runner.objects.exclude(status=Runner.RETIRED).filter(workspace_id__isnull=False)


def _probe_checks(runner, matches) -> list[dict]:
    return [c for c in ((runner.health or {}).get("checks") or [])
            if isinstance(c, dict) and str(c.get("name", "")).startswith(PROBE_PREFIX) and matches(c)]


def signed_out_checks(runner) -> list[dict]:
    """The runner's `claude.probe.*` health checks that say it is signed out."""
    return _probe_checks(runner, is_signed_out)


def out_of_credit_checks(runner) -> list[dict]:
    """The runner's `claude.probe.*` health checks that say its account is out of credit."""
    return _probe_checks(runner, is_out_of_credit)


def is_signed_out(check: dict) -> bool:
    detail = str(check.get("detail") or "").lower()
    return check.get("status") == "fail" and any(m in detail for m in SIGNED_OUT_MARKERS)


def is_out_of_credit(check: dict) -> bool:
    detail = str(check.get("detail") or "").lower()
    return check.get("status") == "fail" and any(m in detail for m in OUT_OF_CREDIT_MARKERS)


def _stable(detail: str) -> str:
    return _PROBED_AT.sub("", detail or "").strip()


def entry_for(runner, slot: str):
    """The credential-list entry a slot names, or None when it is no longer on
    the list.

    Slots are the box's cascade labels: `subscription-1`/`subscription-2` (the
    first two tokens on the list, from an older bundle), `token:<key>` /
    `api-key:<key>` (a list entry), `box-login[:<key>]` (a login held on the
    box), `api-key` (an older bundle's API key). The tokens are found the way
    the status view finds them (`runners._first_values`).
    """
    if slot == LOCAL:
        return None
    if slot in ("subscription-1", "subscription-2"):
        return _first_values(runner)["claude_token" if slot == "subscription-1" else "claude_token_secondary"]
    if is_login(slot):
        key = slot.partition(":")[2] or RunnerLogin.DEFAULT
        return RunnerLogin.objects.filter(runner=runner, kind=RunnerLogin.LOGIN, key=key).first()
    if slot == "api-key":
        return _first_values(runner)["claude_api_key"]
    for prefix, kind in (("token:", RunnerLogin.TOKEN), ("api-key:", RunnerLogin.API_KEY)):
        if slot.startswith(prefix):
            return _entries(runner).filter(kind=kind, key=slot[len(prefix):]).first()
    return None


def _noun(slot: str) -> str:
    if slot.startswith(REPORTED + ":"):
        return "credential"
    if is_login(slot):
        return "login"
    return "API key" if slot == "api-key" or slot.startswith("api-key:") else "token"


_UNNAMED = {"subscription-1": "primary token", "subscription-2": "secondary token", "api-key": "API key"}


def label_for(runner, slot: str) -> str:
    """The name a person knows this credential by: a token's name, a login's
    account. A known kind with no name gets a friendly default, never the slot
    string."""
    known = slot in _UNNAMED or slot.startswith(("token:", "api-key:")) or is_login(slot)
    if not known:
        return slot
    entry = entry_for(runner, slot)
    name = ((entry.account if is_login(slot) else entry.name) if entry is not None else "") or ""
    return name.strip() or _UNNAMED.get(slot) or f"an unnamed {_noun(slot)}"


def _removable(runner, slot: str) -> bool:
    entry = entry_for(runner, slot)
    return entry is not None and not _would_leave_no_fallback(runner, {entry.key})


def is_login(slot: str) -> bool:
    return slot in (_BOX_LOGIN, LOCAL) or slot.startswith(_BOX_LOGIN + ":")


def title_for(runner, slot: str, *, no_credit: bool = False) -> str:
    """`The "<label>" token|login|API key on <runner> no longer works` (or `is out
    of credit`) — never the slot."""
    if slot == LOCAL and not no_credit:
        return f"Sign in to Claude on {runner.name}"
    state = "is out of credit" if no_credit else "no longer works"
    return f'The "{label_for(runner, slot)}" {_noun(slot)} on {runner.name} {state}'


def body_for(runner, slot: str, *, no_credit: bool = False) -> str:
    """One plain sentence: what is wrong and what fixes it."""
    noun = _noun(slot)
    if slot == LOCAL and not no_credit:
        return ("Claude is signed out there, so agents cannot work on it. On that computer, open Claude Code, "
                "type /login and sign in. It starts working again within about 2 minutes.")
    if no_credit:
        what = ("Its Claude account has no credit left. This computer uses its next Claude account, or "
                "stops working if it has no other.")
        fix = f"Add credit to its account, or replace it with a new {noun}"
    elif is_login(slot):
        what = "Its sign-in has lapsed."
        fix = "Sign it in again"
    else:
        what = "Claude no longer accepts it."
        fix = f"Replace it with a new {noun}"
    if _removable(runner, slot):
        return f"{what} {fix}, or remove it."
    if entry_for(runner, slot) is not None and not is_login(slot):
        return f"{what} It is this computer's only {noun}, so it can't be removed. {fix}."
    return f"{what} {fix}."


def _routed_slugs(runner) -> list[str]:
    return list(agents_routed_to(runner).values_list("slug", flat=True))


def covered(runner, kind: str) -> bool:
    """Does a probe check already raise this report's alert — a runner the loop in
    `reconcile` reads (`watches`) with a check that says so?"""
    if not watches(runner):
        return False
    return bool(signed_out_checks(runner) if kind == AUTH_REQUIRED else out_of_credit_checks(runner))


def record_report(runner, kind: str, summary: str, now=None) -> None:
    """Keep the box's report of `kind` on the runner, for `residue_raise`. A targeted
    update of `meta` under a row lock, never a save of the whole row."""
    now = now or timezone.now()
    with transaction.atomic():
        meta = (Runner.objects.select_for_update().filter(pk=runner.pk)
                .values_list("meta", flat=True).first()) or {}
        reports = dict(meta.get(REPORTS) or {})
        reports[kind] = {"at": now.isoformat(), "summary": (summary or "").strip()[:500]}
        meta = {**meta, REPORTS: reports}
        Runner.objects.filter(pk=runner.pk).update(meta=meta)
    runner.meta = meta


def _report(runner, kind: str):
    """`(when, summary)` of the box's last report of `kind`, or None."""
    rep = ((runner.meta or {}).get(REPORTS) or {}).get(kind)
    if not isinstance(rep, dict):
        return None
    try:
        return datetime.fromisoformat(str(rep.get("at"))), str(rep.get("summary") or "")
    except ValueError:
        return None


def residue_raise(runner, kind: str, now) -> Raise | None:
    """The alert the box's own report of `kind` needs, where no probe check raises one."""
    rep = _report(runner, kind)
    workspace = workspace_of(runner)
    if rep is None or workspace is None or runner.status == Runner.RETIRED or covered(runner, kind):
        return None
    at, summary = rep
    if kind == AUTH_REQUIRED and runner.kind != Runner.CLOUD:
        # A laptop: its own signed-out mark is the state, cleared when Claude answers.
        if not (runner.signed_out or now - at < SIGNED_OUT_GRACE):
            return None
        slot, title, body, details = LOCAL, title_for(runner, LOCAL), body_for(runner, LOCAL), summary
    else:
        if now - at >= REPORT_RECENT:
            return None
        slot = f"{REPORTED}:{kind}"
        if kind == AUTH_REQUIRED:
            title = f"Sign in to Claude again on {runner.name}"
            body = "One of its Claude accounts is signed out. Sign it in again, or replace it, on this computer's page."
        else:
            title = f"A Claude account on {runner.name} is out of credit"
            body = "Add credit to that account, or replace it on this computer's page."
        details = summary
    return Raise(
        subject_key=f"runner:{runner.pk}:cred:{slot}",
        workspace=workspace,
        title=title,
        url=runner_path(runner),
        scopes=(f"runner:{runner.pk}", f"workspace:{workspace}",
                *[f"agent:{s}" for s in _routed_slugs(runner)]),
        body=body,
        details=details,
        # A daily repeat of the same report is not news; which report it is, is.
        fingerprint=f"{slot}\nreported",
    )


def reconcile(now) -> list[Raise]:
    out: list[Raise] = []
    for runner in _runners():
        dead, broke = signed_out_checks(runner), out_of_credit_checks(runner)
        if not dead and not broke:
            continue
        scopes = (f"runner:{runner.pk}", f"workspace:{runner.workspace_id}",
                  *[f"agent:{s}" for s in _routed_slugs(runner)])
        for check in dead + broke:
            slot = str(check["name"])[len(PROBE_PREFIX):]
            detail = str(check.get("detail") or "")
            no_credit = check in broke
            out.append(Raise(
                subject_key=f"runner:{runner.pk}:cred:{slot}",
                workspace=runner.workspace_id,
                title=title_for(runner, slot, no_credit=no_credit),
                url=runner_path(runner),
                scopes=scopes,
                body=body_for(runner, slot, no_credit=no_credit),
                details=f"{slot}: {detail}",
                fingerprint=f"{slot}\n{_stable(detail)}",
            ))
    seen = {r.subject_key for r in out}
    for runner in Runner.objects.exclude(status=Runner.RETIRED).filter(meta__has_key=REPORTS):
        for kind in REPORT_KINDS:
            r = residue_raise(runner, kind, now)
            if r is not None and r.subject_key not in seen:
                seen.add(r.subject_key)
                out.append(r)
    return out


def _runner_of(alert):
    parts = alert.subject_key.split(":")
    if len(parts) < 4 or parts[0] != "runner" or parts[2] != "cred":
        return None, ""
    try:
        pk = uuid.UUID(parts[1])
    except ValueError:
        return None, ""
    return Runner.objects.filter(pk=pk).select_related("owner").first(), ":".join(parts[3:])


def _name(user) -> str:
    return (user.get_full_name() or "").strip() or user.email or user.username


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    runner, slot = _runner_of(alert)
    if runner is None:
        return []
    if can_administer_runner(user, runner):
        noun = _noun(slot)
        replace = "Sign in again" if is_login(slot) else f"Replace {noun}"
        out = [Action("replace", replace, True, href=runner_path(runner))]
        if _removable(runner, slot):
            out.append(Action("remove", f"Remove {noun}", True))
        return out
    # An owner of an agent this box runs (named on the alert, and still routed
    # here) cannot fix the box, but can tell the person who can.
    slugs = [s.removeprefix("agent:") for s in alert.scopes or [] if s.startswith("agent:")]
    if (runner.owner_id and runner.owner_id != user.pk and slugs
            and agents_routed_to(runner).filter(slug__in=slugs, owner=user).exists()):
        return [Action("ask_owner", f"Ask {_name(runner.owner)} to fix it", False,
                       notify=(runner.owner_id,))]
    return []


def perform(alert, user, action_id) -> None:
    """`remove` drops the entry from the runner's list. `replace` is a link and
    `ask_owner` a notify, so neither reaches here."""
    if action_id != "remove":
        raise ValueError(f"runner_credential has no handler for {action_id!r}")
    runner, slot = _runner_of(alert)
    entry = entry_for(runner, slot) if runner is not None else None
    if entry is None:
        raise ValueError("That credential is no longer on this runner.")
    try:
        if not remove_runner_credential(runner, entry.key, by=user):
            raise ValueError("That credential is no longer on this runner.")
    except CredentialRefused as exc:
        raise ValueError(str(exc)) from exc
    # The box's failing check was about the entry just removed. Under an older
    # box's slot names (`subscription-1`) the next token moves into that slot, so
    # the stale check would reopen this alert against a token nobody has tested.
    # Drop it; the box reports that slot afresh on its next probe.
    checks = (runner.health or {}).get("checks") or []
    kept = [c for c in checks if c.get("name") != PROBE_PREFIX + slot]
    if len(kept) != len(checks):
        Runner.objects.filter(pk=runner.pk).update(health={**(runner.health or {}), "checks": kept})
