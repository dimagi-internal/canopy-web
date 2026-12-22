"""Kind: approve the new key of a fleet of machines you already approved.

Filed by canopy itself (`file_due`, on the approvals clock) once the fleet's machines have
vouched for their RSA key with the key the person approved (`apps/harness/fleet_vouches.py`):
one request per fleet and signer, covering every organisation they approved it for. Personal:
only the person whose signature the vouches answer can check or approve them. Their browser
checks each vouch after the passkey touch opens their vault key, signs, and sends the
signatures with the approval (`frontend/src/vault/fleetNewKey.ts`); canopy-web makes none.
"""
from __future__ import annotations

import hashlib
import logging
import uuid

from pydantic import Field, ValidationError

from apps.common.schemas import StrictModel
from apps.events import activity
from apps.harness import fleet_charters, fleet_vouches
from apps.harness.models import FleetCharter

from . import Described, ExecError, Kind, KindError, register

logger = logging.getLogger(__name__)

SLUG = "fleet.new_key"
EXPIRES_HOURS = 30 * 24


class KeyParam(StrictModel):
    charter: uuid.UUID
    rsa_kid: str


class Params(StrictModel):
    keys: list[KeyParam] = Field(min_length=1, max_length=50)


class Signature(StrictModel):
    charter: uuid.UUID
    by_jkt: str = Field(max_length=64)
    sig: str = Field(max_length=128)


class Signatures(StrictModel):
    signatures: list[Signature] = Field(min_length=1, max_length=50)


def _charters(p: Params) -> list[FleetCharter]:
    """The request's charters in its order: one fleet's, one signer's."""
    found = {c.pk: c for c in FleetCharter.objects.filter(pk__in=[k.charter for k in p.keys])
             .select_related("fleet__owner", "fleet_tree__fleet__owner", "signer")}
    rows = [found.get(k.charter) for k in p.keys]
    if None in rows or len(found) != len(rows):
        raise KindError("a fleet approval this names is gone")
    if len({(c.fleet_id, c.signer_id) for c in rows}) != 1:
        raise KindError("one request covers one person's approvals of one fleet")
    return rows


def _still_wanted(c: FleetCharter, rsa_kid: str) -> bool:
    return (fleet_charters.live(FleetCharter.objects.filter(pk=c.pk)).exists()
            and fleet_vouches.key_wanted(c) == rsa_kid and fleet_vouches.can_approve(c))


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


@register
class FleetNewKey(Kind):
    slug = SLUG
    label = "Approve your cloud machines' new key"
    params_model = Params
    needs = "the person who approved these machines, with a passkey confirmation"
    does = ("Adds the machines' new key to the approval the person already gave them, for each organisation "
            "it covers. The machines prove the key is theirs with the key already approved, and the "
            "person's browser checks that before it signs.")
    step_up = True
    steps_up_session = True
    personal = True

    def describe(self, p: Params) -> Described:
        rows = _charters(p)
        fleet, orgs = rows[0].fleet, _and([c.tree_root for c in rows])
        day = min(c.created_at for c in rows)
        since = f"{day:%B} {day.day}"
        return Described(
            workspace=fleet_charters.tree_root_of(fleet),
            title="Your cloud machines have a new key",
            summary=f"The cloud machines you approved on {since} for {orgs} have a new, stronger key.",
            plan=[f"The machines you approved on {since} ({fleet.name}) may use their new key to open the "
                  f"vaults of {orgs}, as they already do with their old one",
                  "Your browser first checks the machines' proof that the key is theirs. If it does not check "
                  "out, nothing is approved",
                  "You are not asked about this key again for any agent",
                  "You still approve each request an agent makes, such as AWS access"],
            scopes=[f"workspace:{c.tree_root}" for c in rows])

    def approvers(self, p: Params, d: Described) -> list:
        rows = _charters(p)
        return [rows[0].signer] if all(fleet_charters.may_sign(c.signer, c.tree_root) for c in rows) else []

    def recipients(self, p: Params, d: Described) -> list:
        return self.approvers(p, d)

    def may_approve(self, user, p: Params, d: Described) -> bool:
        return bool(getattr(user, "is_authenticated", False)) and user.pk in [u.pk for u in self.approvers(p, d)]

    def client_step(self, p: Params) -> dict | None:
        try:
            fleet = _charters(p)[0].fleet_id
        except KindError:
            return None
        return {"name": SLUG, "fleet": str(fleet), "charters": [str(k.charter) for k in p.keys]}

    def lapsed(self, p: Params) -> str | None:
        try:
            rows = _charters(p)
        except KindError as exc:
            return str(exc)
        ok = all(_still_wanted(c, k.rsa_kid) for c, k in zip(rows, p.keys, strict=True))
        return None if ok else "the machines' key, your vault key or your approval of them changed"

    def attachment(self, p: Params, raw: dict | None) -> list[Signature]:
        """One signature per organisation, all of them, each checked before anything is stored."""
        try:
            sigs = {s.charter: s for s in Signatures.model_validate(raw or {}).signatures}
        except ValidationError as exc:
            raise KindError("this is approved with your signatures, made on its page") from exc
        if set(sigs) != {k.charter for k in p.keys}:
            raise KindError("this is approved for every organisation it names, or not at all")
        for c, k in zip(_charters(p), p.keys, strict=True):
            s = sigs[k.charter]
            try:
                found = fleet_charters.check_rsa(fleet_vouches.holder_of(c), c.signer, rsa_kid=k.rsa_kid,
                                                 by_jkt=s.by_jkt, sig=s.sig)
            except fleet_charters.CharterRefused as exc:
                raise KindError(str(exc)) from exc
            if found.pk != c.pk:
                raise KindError("your approval of these machines was replaced since this was asked")
        return [sigs[k.charter] for k in p.keys]

    def execute(self, user, p: Params, request, *, attachment: list[Signature] | None = None) -> dict:
        rows = _charters(p)
        for c, k, s in zip(rows, p.keys, attachment or [], strict=True):
            try:
                fleet_charters.sign_rsa(fleet_vouches.holder_of(c), user, rsa_kid=k.rsa_kid, by_jkt=s.by_jkt, sig=s.sig)
            except fleet_charters.CharterRefused as exc:
                raise ExecError(str(exc)) from exc
            activity.emit(activity.RUNNER_FLEET_CHARTERED, workspace=c.tree_root, actor=user, surface="runner",
                          ref=str(c.pk), meta={"fleet": c.fleet.name, "tree": c.tree_root,
                                               "rsa_fingerprint": fleet_charters.fingerprint(k.rsa_kid)})
        return {"fleet": str(rows[0].fleet_id), "organisations": [c.tree_root for c in rows]}


def file_due(now=None) -> int:
    """File a request for every fleet and signer whose machines have vouched for a key the signer
    has not approved. A key is asked about once: again only when the request ended without the
    signer's answer (it expired, or could not run) and the key is still wanted. One the signer
    approved on the fleet's own page meanwhile is closed as superseded. Returns how many were filed."""
    from .. import services  # noqa: PLC0415 — services imports kinds
    from ..models import ApprovalRequest  # noqa: PLC0415 — as above

    mine = ApprovalRequest.objects.filter(kind=SLUG)
    asked = set()
    for req in mine.filter(status__in=(ApprovalRequest.PENDING, ApprovalRequest.DECLINED, ApprovalRequest.CANCELLED)):
        p = Params.model_validate(req.params)
        if req.status == ApprovalRequest.CANCELLED and (req.result or {}).get("superseded"):
            continue  # approved on the fleet's page: if that approval is replaced, ask about the new one
        if req.status != ApprovalRequest.PENDING:  # their answer was no
            asked |= {(k.charter, k.rsa_kid) for k in p.keys}
            continue
        signed = {c.pk: c.rsa_kid for c in FleetCharter.objects.filter(pk__in=[k.charter for k in p.keys],
                                                                       withdrawn_at__isnull=True)}
        if all(signed.get(k.charter) == k.rsa_kid for k in p.keys):
            services.supersede(req.pk, req.for_user, why="Approved on the fleet's page.")
        else:
            asked |= {(k.charter, k.rsa_kid) for k in p.keys}
    n = 0
    for rows in fleet_vouches.waiting(now):
        keys = [(c.pk, fleet_vouches.key_wanted(c)) for c in rows]
        keys = [k for k in keys if k not in asked]
        if not keys:
            continue
        name = f"{SLUG}:{hashlib.sha256('|'.join(sorted(f'{c}:{kid}' for c, kid in keys)).encode()).hexdigest()}"
        # Counts only ended ones, so two clocks filing at once still name the same request.
        ended = mine.filter(idempotency_key__startswith=name, status__in=(
            ApprovalRequest.EXPIRED, ApprovalRequest.FAILED, ApprovalRequest.CANCELLED)).count()
        try:
            _, created = services.create(
                kind=SLUG, params={"keys": [{"charter": str(c), "rsa_kid": kid} for c, kid in keys]},
                for_email=rows[0].signer.email, expires_in_hours=EXPIRES_HOURS, idempotency_key=f"{name}:{ended}")
        except services.ApprovalError as exc:
            logger.warning("approvals: could not ask about a fleet's new key: %s", exc)
            continue
        n += created
    return n
