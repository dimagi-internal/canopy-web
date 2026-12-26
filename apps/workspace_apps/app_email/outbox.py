"""Writing an action's emails down, and what a person may do to one before it goes.

`write` runs inside the action's own transaction, after its `then` steps: one row per address, in the state
the rules give it now. Nothing here sends (`sender.py`). `recheck` is the same rules asked again at the claim
and at a release.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from uuid import uuid4

from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.db.models.fields.json import KeyTransform
from django.utils import timezone

from ..models import LIVE, AppEmail, AppInstallation, AppRecord
from . import checks, control, words

Reason = checks.Reason

#: Nothing goes sooner than this, so a slip can be undone.
UNDO = dt.timedelta(minutes=2)
MAX_DELAY_HOURS = 14 * 24
MAX_ADDRESSES = 50
#: More records than this in one bulk action are confirmed by the person first...
BULK_CONFIRM = 5
#: ...and so is each further run once one person has set off this many of one message in ten minutes.
REPEAT_CONFIRM = 20
TEN_MINUTES = dt.timedelta(minutes=10)
#: Held, when nobody confirmed them: this many in ten minutes from one app, one text to this many people, and an
#: address list longer than both of these.
BURST, SAME_TEXT, MANY_MIN, MANY_TIMES = 30, 10, 8, 2
#: Reasons that are asked again each time; the rest are about the text and stay as first found.
DYNAMIC = {"paused", "not_approved", "rewritten", "cap", "suppressed", "test_person", "changed", "follow_up"}


class NeedsConfirmation(Exception):  # noqa: N818 — reads as the condition
    """The person has not seen what this would send. Nothing was done: the action's transaction rolls back."""

    def __init__(self, messages: list[dict]):
        super().__init__("confirm this email first")
        self.messages = messages


@dataclass
class Asks:
    """The emails one press writes, gathered so the person is asked once about all of them."""

    confirmed: bool = False
    needed: bool = False
    messages: list[dict] = field(default_factory=list)

    def settle(self, *, records: int = 1) -> None:
        live = [m for m in self.messages if m["state"] != AppEmail.REFUSED]
        if not self.confirmed and live and (self.needed or records > BULK_CONFIRM):
            raise NeedsConfirmation(self.messages)


# --- confirming ----------------------------------------------------------------------------

_SALT = "workspace_apps.app_email.confirm"
CONFIRM_MINUTES = 10


def _asked(inst, action, ids, input, params) -> str:
    return words.sha(inst.pk, inst.live_id, action, ids, input, params or {})


def confirm_token(inst: AppInstallation, user, action: str, ids: list, input: dict, params: dict | None) -> str:
    """Good once, for ten minutes, for this person running exactly this."""
    return signing.dumps({"u": user.pk, "h": _asked(inst, action, ids, input, params), "n": uuid4().hex}, salt=_SALT)


def confirmed(token: str, inst: AppInstallation, user, action: str, ids: list, input: dict, params: dict | None) -> bool:
    if not token:
        return False
    try:
        raw = signing.loads(token, salt=_SALT, max_age=CONFIRM_MINUTES * 60)
    except signing.BadSignature:
        return False
    return (raw.get("u") == getattr(user, "pk", None) and raw.get("h") == _asked(inst, action, ids, input, params)
            and bool(cache.add(f"app-email-confirm:{raw.get('n')}", 1, CONFIRM_MINUTES * 60)))


# --- one email from one record -------------------------------------------------------------


def _addresses(ctx: words.Ctx, effect: dict) -> list[str]:
    path = effect.get("to_field")
    raw = ctx.params.get(effect["to_param"]) if effect.get("to_param") else ctx.raw(path)
    return list(dict.fromkeys(p.strip().lower() for p in re.split(r"[,;\s]+", str(raw or "")) if p.strip()))


def applies(ctx: words.Ctx, when: dict) -> bool:
    """An effect's `when`, whose fields may be one ref away (`application.do_not_email`). A yes/no never set is no."""
    for path, want in (when or {}).items():
        have = ctx.raw(path)
        if have is None and isinstance(want, bool):
            have = False
        if (have not in want) if isinstance(want, list) else (have != want):
            return False
    return True


def written(inst: AppInstallation, m: dict, action: str, index: int, rec: AppRecord, params: dict,
            *, link: str = "") -> tuple[words.Ctx, dict]:
    """The email as it would read: (what rendering found, {subject, body, ics, reasons, custom, outside, to_visitor})."""
    spec = m["actions"][action]
    e = spec["effects"][index]
    ctx = words.Ctx(inst, m, rec, params, link=link)
    outside = spec["role"] in words.OUTSIDE
    text, custom = {}, False
    for part in ("subject", "body"):
        own = params.get(e.get(f"{part}_param") or "") if e.get(f"{part}_param") else None
        base = words.template(m, e, part)
        text[part] = own or base
        # A page may send the approved wording back, filled in or not; anything else is the person's own.
        plain = words.Ctx(inst, m, rec, params, link=link)
        custom |= bool(own) and plain.render(own).split() != plain.render(base).split()
    subject = ctx.render(text["subject"]).strip()
    body = ctx.render(text["body"]).strip()
    to_visitor = ctx.is_visitor_written(e["to_field"]) if e.get("to_field") else False
    reasons = checks.words(subject, body, values=ctx.values, missing=ctx.missing)
    # The invite's place is text too: every rule below sees it.
    ics_spec = e.get("ics") if e.get("ics") and ctx.raw(e["ics"]["date_field"]) else None
    place = ctx._value(ics_spec["location_field"]) if ics_spec and ics_spec.get("location_field") else ""
    if ics_spec and words.encrypted_app(m):
        ctx.private.append(ics_spec["date_field"])
    if len(subject) > words.MAX_SUBJECT or len(body) > words.MAX_BODY:
        reasons.append(Reason("long", "it is longer than an app email may be", hard=True))
    if ctx.private or (custom and words.encrypted_app(m)):
        reasons.append(Reason("private", "an app with encrypted data sends fixed wording only", hard=True))
    reasons += words.visitor_reasons(ctx, outside=outside, to_visitor=to_visitor)
    # canopy's own private link, a link a member typed as one, and those in wording an admin approved.
    settled = " ".join([text["subject"], text["body"], *(str(words.setting(m, p.split(".", 1)[1]) or "")
                        for p, _ in ctx.values if p.startswith("settings."))]) if not custom else ""
    exact = {link, *ctx.links, *checks.links(settled)} - {""}
    reasons += checks.link_reasons(f"{subject}\n{body}\n{place}", hosts=set((m.get("email") or {}).get("hosts") or []),
                                   exact=exact)
    reasons += checks.passes_as_canopy(f"{inst.name} {inst.workspace.display_name}", subject)
    ics = ""
    if ics_spec:
        at = words.slot(ctx, ics_spec)
        cancel = bool(ics_spec.get("cancel"))
        found = checks.invite(start=at.start, zoned=at.zoned, now=timezone.now())
        reasons += [r for r in found if not (cancel and r.code == "past")]
        if at.start is not None:
            ics = words.ics_text(uid=f"app-{inst.pk}-{rec.pk}@canopy", title=subject, at=at, location=place,
                                 description=body, cancel=cancel, sequence=int(timezone.now().timestamp()))
    return ctx, {"subject": subject, "body": body, "ics": ics, "reasons": reasons, "custom": custom or bool(e.get("to_param")),
                 "outside": outside, "to_visitor": to_visitor}


def _guard(ctx: words.Ctx, spec: dict, effect: dict) -> dict:
    """What must still hold when it is due: the email's `when`, and what the action set, as it stands now."""
    keys = [k for k, v in (spec.get("set") or {}).items() if not (isinstance(v, str) and v.startswith("$"))]
    return {**{k: ctx.rec.data.get(k) for k in keys}, **(effect.get("when") or {})}


def _list_reasons(inst, action, index, n: int) -> list[Reason]:
    if n <= MANY_MIN:
        return []
    # The most addresses one run of this message had lately.
    since = timezone.now() - dt.timedelta(days=90)
    runs: dict[tuple, int] = {}
    for key in AppEmail.objects.filter(installation=inst, action=action, effect=index, created_at__gte=since,
                                       state__in=AppEmail.WENT).values_list("record_ref", "text_hash")[:5000]:
        runs[key] = runs.get(key, 0) + 1
    most = max(runs.values(), default=0)
    if n > MANY_TIMES * most:
        return [Reason("many", f"it is to {n} people; the most this message has had is {most}")]
    return []


def _crowd_reasons(row: AppEmail, *, reminder: bool) -> list[Reason]:
    now, live = timezone.now(), (*AppEmail.OPEN, *AppEmail.WENT)
    same = AppEmail.objects.filter(installation=row.installation, text_hash=row.text_hash, state__in=live)
    before = same.filter(to_hash=row.to_hash)
    before = (before.filter(record_ref=row.record_ref, created_at__gte=now - TEN_MINUTES) if reminder
              else before.filter(created_at__gte=now - control.DAY))
    out = [Reason("repeat", "the same email already went, or is waiting to go, to this address")] if before.exists() else []
    if row.confirmed:
        return out
    if same.filter(created_at__gte=now - control.DAY).exclude(to_hash=row.to_hash) \
            .values("to_hash").distinct().count() >= SAME_TEXT:
        out.append(Reason("same_text", f"the same words are going to more than {SAME_TEXT} people"))
    if AppEmail.objects.filter(installation=row.installation, created_at__gte=now - TEN_MINUTES, confirmed=False,
                               kind=AppEmail.APP).count() >= BURST:
        out.append(Reason("burst", f"the app has written more than {BURST} emails in ten minutes"))
    return out


def delay_of(effect: dict, params: dict) -> dt.timedelta:
    if not effect.get("delay_param"):
        return dt.timedelta(0)
    hours = float(params.get(effect["delay_param"]) or 0)
    if not 0 <= hours <= MAX_DELAY_HOURS:
        raise ValueError(f"an email can be held back at most {MAX_DELAY_HOURS // 24} days")
    return dt.timedelta(hours=hours)


def write(inst: AppInstallation, m: dict, action: str, rec: AppRecord, *, space: str, params: dict, user,
          asks: Asks) -> list[dict]:
    """Every email this run of `action` sets off, as rows. Returns what the action's result and history say."""
    spec = m["actions"][action]
    done: list[dict] = []
    actor = user if getattr(user, "is_authenticated", False) else None
    for i, e in enumerate(spec.get("effects") or []):
        ctx = words.Ctx(inst, m, rec, params)
        if (e.get("enabled_setting") and not words.setting(m, e["enabled_setting"])) or not applies(ctx, e.get("when")):
            continue
        name = e.get("name") or spec["label"]
        delay = delay_of(e, params)
        people = _addresses(ctx, e)
        entry = {"type": "email", "name": name, "to": ", ".join(people)}
        if len(people) > MAX_ADDRESSES:
            raise ValueError(f"“{name}” is to {len(people)} addresses: at most {MAX_ADDRESSES} at once")
        if not people:
            done.append({**entry, "state": "refused", "status": "not sent — there is no address to send it to"})
            continue
        from ..services import link_url, mint_link  # noqa: PLC0415 — services writes through this module

        link = link_url(inst, mint_link(inst, e["link"], rec)) if e.get("link") else ""
        if space != LIVE:
            _, out = written(inst, m, action, i, rec, params, link=link)
            done.append({**entry, "subject": out["subject"], "body": out["body"], "invite": bool(out["ics"]),
                         "state": "refused", "status": "test copy — not sent"})
            continue
        no = control.off(inst) or control.action_stopped(inst, action, i)
        if no:
            done.append({**entry, "state": "refused", "status": f"not sent — {no.text}"})
            continue
        ctx, out = written(inst, m, action, i, rec, params, link=link)
        common = out["reasons"] + control.waiting(inst, m, action, i)
        if not asks.confirmed:
            common += _list_reasons(inst, action, i, len(people))
        used = {p: words.sha(v) for p, v in words.used_values(inst, m, rec, ctx.used).items()}
        if e.get("to_field"):
            used["@" + e["to_field"]] = words.sha(ctx.raw(e["to_field"]))
        row_of = dict(
            installation=inst, app=control.app_of(inst), record=rec, record_ref=rec.pk, collection=rec.collection, action=action, effect=i,
            name=name[:120], digest=words.digest(inst, m, action, i), subject=out["subject"][:300],
            body=out["body"][:words.MAX_BODY], ics=out["ics"], ics_cancel=bool(out["ics"]) and bool(e["ics"].get("cancel")),
            why=words.why(m, action, e)[:300], outside=out["outside"], confirmed=asks.confirmed, used=used,
            guard=_guard(ctx, spec, e), actor=actor, send_at=timezone.now() + max(UNDO, delay),
            text_hash=words.sha(out["subject"], out["body"].replace(link, "") if link else out["body"]))
        # A visitor's flood is refused before it fills the screen a person reads.
        flood = out["outside"] and AppEmail.objects.filter(
            installation=inst, outside=True, created_at__gte=timezone.now() - control.HOUR).count() \
            >= control.limits(inst)["outside_app_hour"]
        if flood:
            done.append({**entry, "state": "refused", "status": "not sent — too many forms were sent in this hour"})
            continue
        for person in people:
            row = AppEmail(**row_of, to=person[:320], to_hash=control.to_hash(person))
            _place(row, [*common, *checks.address(person), *_crowd_reasons(row, reminder=bool(e.get("reminder")))])
            row.save()
            done.append(shown(row))
            asks.messages.append({**shown(row), "subject": out["subject"], "body": out["body"]})
            asks.needed |= actor is not None and out["custom"] and row.state != AppEmail.REFUSED
    if done and actor is not None and not asks.confirmed and not asks.needed:
        asks.needed = AppEmail.objects.filter(
            installation=inst, action=action, actor=actor, confirmed=False, state__in=(*AppEmail.OPEN, *AppEmail.WENT),
            created_at__gte=timezone.now() - TEN_MINUTES).count() > REPEAT_CONFIRM
    return done


def _place(row: AppEmail, reasons: list[Reason]) -> None:
    """The state the rules give a row that is not saved yet."""
    never = control.suppressed(row.to, row.to_hash, row.installation)
    cap = control.over_cap(row, waiting_too=True)
    if never or (cap and row.outside) or any(r.code == "relay" for r in reasons):
        first = never or next((r for r in reasons if r.code == "relay"), None) or cap
        row.state, row.ended_at, row.reasons = AppEmail.REFUSED, timezone.now(), [first.out()]
        row.subject = row.body = row.ics = ""
        return
    if cap:
        reasons = [*reasons, cap]
    if reasons:
        row.state = AppEmail.HELD
        row.reasons = [r.out() for r in _once(reasons)]


def _once(reasons: list[Reason]) -> list[Reason]:
    return list({(r.code, r.text): r for r in reasons}.values())


# --- the same rules, later -----------------------------------------------------------------


def recheck(row: AppEmail, m: dict | None = None) -> tuple[str, list[Reason]]:
    """What a waiting row should be now: `queued` (it may go), or `held`, `refused` or `cancelled` and why. The caller
    holds the server row's lock. Its text is what it was; what is asked again is everything around it."""
    inst = row.installation
    if row.kind == AppEmail.PROBE:
        no = control.server_off(probe=True)
        return (AppEmail.CANCELLED, [no]) if no else (AppEmail.QUEUED, [])
    if row.kind == AppEmail.TEST:
        no = control.server_off() or control.workspace_off(inst.workspace_id) \
            or control.suppressed(row.to, row.to_hash, inst) or control.over_cap(row)
        return (AppEmail.REFUSED, [no]) if no else (AppEmail.QUEUED, [])
    no = control.off(inst) or control.action_stopped(inst, row.action, row.effect)
    if no:
        return AppEmail.CANCELLED, [no]
    m = m or inst.manifest
    rec = AppRecord.objects.filter(pk=row.record_id).first() if row.record_id else None
    if rec is None:
        return AppEmail.CANCELLED, [Reason("deleted", "the record was deleted before it was due", hard=True)]
    try:
        effect = m["actions"][row.action]["effects"][row.effect]
        ctx = words.Ctx(inst, m, rec, {})
        still = applies(ctx, row.guard)
        now_is = {p: words.sha(ctx.raw(p.removeprefix("@"))) for p in row.used}
    except (KeyError, IndexError):
        return AppEmail.CANCELLED, [Reason("deleted", "the app no longer has this message", hard=True)]
    if effect.get("enabled_setting") and not words.setting(m, effect["enabled_setting"]):
        return AppEmail.CANCELLED, [Reason("off_setting", "the app's setting for this email was switched off", hard=True)]
    if not still:
        return AppEmail.CANCELLED, [Reason("undone", "the record changed before it was due", hard=True)]
    never = control.suppressed(row.to, row.to_hash, inst)
    if never:
        return AppEmail.REFUSED, [never]
    out = control.waiting(inst, m, row.action, row.effect)
    if not out and row.digest != words.digest(inst, m, row.action, row.effect):
        out.append(Reason("rewritten", "it was written from wording nobody approved, or that has changed since: "
                                       "discard it and send it again", hard=True))
    out += checks.passes_as_canopy(f"{inst.name} {inst.workspace.display_name}", row.subject)
    if row.ics and not row.ics_cancel and "past" not in row.waived:
        at = words.slot(ctx, effect.get("ics") or {}) if effect.get("ics") else None
        out += [r for r in checks.invite(start=at.start, zoned=at.zoned, now=timezone.now()) if r.code == "past"] if at else []
    moved = [p for p, v in row.used.items() if now_is[p] != v]
    if any(p.startswith("@") for p in moved):
        out.append(Reason("address_changed", "the address on the record changed: send it again from the record", hard=True))
    elif moved and "changed" not in row.waived:
        out.append(Reason("changed", "the record changed since this was written ("
                          + ", ".join(p.replace("_", " ") for p in moved[:3]) + ")"))
    if "follow_up" not in row.waived and _follows_nothing(row):
        out.append(Reason("follow_up", "an earlier email about this was never sent, so this one may make no sense"))
    cap = control.over_cap(row)
    if cap:
        if row.outside:
            return AppEmail.REFUSED, [cap]
        out.append(cap)
    return (AppEmail.HELD, _once(out)) if out else (AppEmail.QUEUED, [])


def _follows_nothing(row: AppEmail) -> bool:
    earlier = AppEmail.objects.filter(record_id=row.record_id, to_hash=row.to_hash, pk__lt=row.pk, kind=AppEmail.APP)
    codes = [{r["code"] for r in reasons} for state, reasons in earlier.values_list("state", "reasons")
             if state == AppEmail.CANCELLED]
    return any("undone" in c for c in codes) and not earlier.filter(state__in=AppEmail.WENT).exists()


# --- what a person may do ------------------------------------------------------------------


class NotNow(ValueError):  # noqa: N818 — reads as the condition
    """The message is not in a state where that can be done; the text says why."""


@transaction.atomic
def release(pk: int, inst: AppInstallation, user) -> AppEmail:
    """Let a held message go, past the reasons a person may waive. Recorded with who did it."""
    control.lock_server()
    row = AppEmail.objects.select_for_update().get(pk=pk, installation=inst)
    if row.state != AppEmail.HELD:
        raise NotNow(f"this message is {row.state}, not held")
    stays = [r for r in row.reasons if r["hard"] and r["code"] not in DYNAMIC]
    if stays:
        raise NotNow(f"it cannot be released: {stays[0]['text']}")
    row.waived = sorted({*row.waived, *(r["code"] for r in row.reasons if not r["hard"])})
    state, reasons = recheck(row)
    if state != AppEmail.QUEUED:
        raise NotNow(f"it cannot be released: {reasons[0].text}")
    row.state, row.reasons = AppEmail.QUEUED, []
    row.released_by, row.released_at = user, timezone.now()
    row.send_at = max(row.send_at, timezone.now())
    row.save()
    return row


@transaction.atomic
def discard(pk: int, inst: AppInstallation, user) -> AppEmail:
    """Never send it: a held message, or one still inside its undo window or delay."""
    control.lock_server()
    row = AppEmail.objects.select_for_update().get(pk=pk, installation=inst)
    if row.state not in (AppEmail.HELD, AppEmail.QUEUED):
        raise NotNow("it is too late to stop this one" if row.state in AppEmail.WENT else f"this message is {row.state}")
    row.state, row.ended_at = AppEmail.DISCARDED, timezone.now()
    row.released_by, row.released_at = user, timezone.now()
    row.reasons = []
    row.save()
    return row


def about(inst: AppInstallation, m: dict, recs: list[AppRecord]):
    """The emails about these records: their own, and those of records that point at one (an interview's, for the
    person interviewed)."""
    ids: dict[str, list[int]] = {}
    for r in recs:
        ids.setdefault(r.collection, []).append(r.pk)
    mine = Q(record__in=[r.pk for r in recs])
    for name, spec in m["collections"].items():
        for key, f in spec["fields"].items():
            if f["type"] == "ref" and f.get("collection") in ids:
                points = AppRecord.objects.filter(installation=inst, collection=name).alias(_ref=KeyTransform(key, "data"))
                mine |= Q(record__in=points.filter(_ref__in=ids[f["collection"]]).values("pk"))
    return AppEmail.objects.filter(mine, installation=inst, erased_at__isnull=True)


@transaction.atomic
def forget(rows) -> int:
    """Erase who these were to and what they said; stop the ones still waiting."""
    ids = list(rows.values_list("pk", flat=True))
    if not ids:
        return 0
    control.lock_server()  # as the claim does: a message is either already going, or stopped here
    n = 0
    for row in AppEmail.objects.select_for_update().filter(pk__in=ids):
        if row.state in (AppEmail.QUEUED, AppEmail.HELD):
            row.state, row.ended_at = AppEmail.CANCELLED, timezone.now()
            row.reasons = [Reason("deleted", "the person's data was deleted before it was due", hard=True).out()]
        row.erase()
        row.save()
        n += 1
    return n


# --- how it is told ------------------------------------------------------------------------


def status(row: AppEmail) -> str:
    why = "; ".join(r["text"] for r in row.reasons)
    if row.state == AppEmail.QUEUED:
        return f"queued — goes at {row.send_at:%Y-%m-%d %H:%M} UTC"
    if row.state == AppEmail.SENT:
        return {"delivered": "sent — delivered", "bounced": "sent — it bounced", "complained": "sent — reported as spam",
                "rejected": "not sent — the mail provider refused it"}.get(row.delivery, "sent")
    if row.state == AppEmail.UNKNOWN:
        return "not known — the mail provider never answered, so it is not sent again"
    return {AppEmail.SENDING: "being sent", AppEmail.HELD: f"held — {why}", AppEmail.REFUSED: f"not sent — {why}",
            AppEmail.CANCELLED: f"not sent — {why}", AppEmail.FAILED: f"failed — {why}",
            AppEmail.DISCARDED: "not sent — a person stopped it"}[row.state]


def shown(row: AppEmail) -> dict:
    out = {"type": "email", "id": row.pk, "name": row.name, "to": row.to, "state": row.state, "status": status(row)}
    if row.ics:
        out["invite"] = True
    return out


def told(effects: list[dict]) -> list[dict]:
    """What a bulk run answers: who and what became of it, without each one's words."""
    return [{k: v for k, v in e.items() if k not in ("subject", "body")} for e in effects]


def kept(effects: list[dict]) -> list[dict]:
    """What the record's history stores of `effects`: never the words, nor who it was to (`as_now` reads both from
    the row, so erasing the row erases them)."""
    return [{k: v for k, v in e.items() if k not in ("to", "subject", "body")} for e in effects]


#: What history says for an address that was erased, or never kept.
NOBODY = "an address not kept"


def as_now(effects_of: list[list[dict]]) -> list[list[dict]]:
    """Stored effects with each email's outcome as it is now."""
    ids = {e["id"] for effects in effects_of for e in effects or [] if e.get("type") == "email" and e.get("id")}
    rows = {r.pk: r for r in AppEmail.objects.filter(pk__in=ids)} if ids else {}

    def one(e: dict) -> dict:
        row = rows.get(e.get("id")) if e.get("type") == "email" else None
        if row is None:  # never written (a switch was off), so who it would have gone to was not kept
            return {"to": NOBODY, **e} if e.get("type") == "email" else e
        return {**e, "to": row.to or NOBODY, "state": row.state, "status": status(row), "subject": row.subject}

    return [[one(e) for e in effects or []] for effects in effects_of]
