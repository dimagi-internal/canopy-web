"""/api/crypto — rotation campaigns (`credentials/rotation_campaigns.py`) and the downgrade
guard's health check. A campaign covers vaults across every workspace, so starting,
reading and stopping one is a superuser's; a holder's client reports on the one item it was
told to rotate.
"""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError
from apps.api.route_gates import gate
from apps.canopy_sessions import conversation_keys
from apps.passkeys import stepup

from .credentials import rotation_campaigns, vault_members
from .models import AgentVaultWrap, RotationCampaign, RotationItem, Vault, VaultKeyWrap
from .schemas.rotation import (
    DowngradeReadinessOut,
    RotationCampaignIn,
    RotationCampaignOut,
    RotationReportIn,
)

router = Router(auth=session_auth, tags=["crypto"])


def _superuser(request: HttpRequest) -> None:
    if not request.user.is_superuser:
        raise HttpError(403, "rotation campaigns span every workspace: a superuser runs them")


def _problem(exc: rotation_campaigns.CampaignError) -> ProblemError:
    kind = {404: TYPE_NOT_FOUND, 409: TYPE_CONFLICT}.get(exc.status, TYPE_VALIDATION)
    return ProblemError(exc.status, "Rotation campaign", type_=kind, detail=str(exc), members={"error": exc.code})


def _campaign(campaign_id: uuid.UUID) -> RotationCampaign:
    c = RotationCampaign.objects.select_related("created_by").filter(pk=campaign_id).first()
    if c is None:
        raise HttpError(404, "no such rotation campaign")
    return c


@router.get("/rotation-campaigns", response=list[RotationCampaignOut],
            summary="List rotation campaigns, newest first (superuser only)")
@gate("superuser")
def list_rotation_campaigns(request: HttpRequest, status: str = "") -> list[dict]:
    """Every campaign with its progress; `?status=active|finished|cancelled` narrows it."""
    _superuser(request)
    qs = RotationCampaign.objects.select_related("created_by")
    if status:
        qs = qs.filter(status=status)
    return [rotation_campaigns.campaign_out(c) for c in qs[:200]]


@router.post("/rotation-campaigns", response={201: RotationCampaignOut},
             summary="Start a rotation campaign over vaults and conversations (superuser only)")
@gate("superuser", setting=True, step_up=True)  # browser: + step-up; token allowed
def start_rotation_campaign(request: HttpRequest, payload: RotationCampaignIn):
    """Give every vault in `scope` (and, optionally, sensitive conversations) a fresh key.

    `mode: when_ready` rotates each as soon as every current holder has a key of an algorithm
    `target_policy` allows (a keeper on its next pass, or the next holder to open it in a
    browser); `deadline` turns what is left `immediate`. `mode: immediate` requires every one
    now: no new value or copy is accepted under the old key, holders with no allowed key are
    left out of the new one (each recorded, with the way back), and its owners and admins are
    told. After each rotation: the agent's PAT is rotated and every other secret gets a task to
    be reissued. 409 `rotation_campaign_overlap` when something in scope is already in an
    active campaign."""
    _superuser(request)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    try:
        c = rotation_campaigns.start(reason=payload.reason, mode=payload.mode, scope=payload.scope.model_dump(),
                                     target_policy=payload.target_policy, deadline=payload.deadline,
                                     by=request.user)
    except rotation_campaigns.CampaignError as exc:
        raise _problem(exc) from exc
    return 201, rotation_campaigns.campaign_out(c)


@router.get("/rotation-campaigns/{campaign_id}", response=RotationCampaignOut,
            summary="One rotation campaign: its progress and every vault and conversation in it (superuser only)")
@gate("superuser")
def get_rotation_campaign(request: HttpRequest, campaign_id: uuid.UUID, state: str = "",
                          entries: bool = True) -> dict:
    """Where each vault and conversation stands (`waiting` lists who lacks an allowed key and
    why; `done` lists whom it dropped and what to reissue). `?state=` narrows the entries;
    `?entries=false` leaves them out. As last checked: `POST …/check` re-reads them now."""
    _superuser(request)
    return rotation_campaigns.campaign_out(_campaign(campaign_id), items=entries, state=state)


@router.post("/rotation-campaigns/{campaign_id}/check", response=RotationCampaignOut,
             summary="Re-check every vault and conversation of a rotation campaign now (superuser only)")
@gate("superuser", kind="action")
def check_rotation_campaign(request: HttpRequest, campaign_id: uuid.UUID) -> dict:
    """What the campaign's clock does every couple of minutes, now: every item re-read, the
    deadline applied, post-rotation steps retried, the campaign finished when nothing is left."""
    _superuser(request)
    return rotation_campaigns.campaign_out(rotation_campaigns.check(_campaign(campaign_id)), items=True)


@router.post("/rotation-campaigns/{campaign_id}/cancel", response=RotationCampaignOut,
             summary="Stop a rotation campaign (superuser only)")
@gate("superuser", setting=True, step_up=True)  # browser: + step-up; token allowed
def cancel_rotation_campaign(request: HttpRequest, campaign_id: uuid.UUID) -> dict:
    """Nothing it required stays required (writes and sends are taken again); what it already
    rotated stays rotated, and each rotated vault keeps its floor."""
    _superuser(request)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    return rotation_campaigns.campaign_out(rotation_campaigns.cancel(_campaign(campaign_id)))


@router.get("/downgrade-readiness", response=DowngradeReadinessOut,
            summary="Whether every active runner writes the RSA copies the downgrade guard requires (superuser only)")
@gate("superuser")
def get_downgrade_readiness(request: HttpRequest) -> dict:
    """Every active runner (reported in within two weeks) and whether its canopy CLI writes
    RSA-4096 (0.2.989 or later). With `CRYPTO_REFUSE_DOWNGRADE` on (`on`), the guard refuses a
    new P-256 copy to anyone with an RSA key, so a keeper that cannot write RSA has its grants
    refused until its owner (named on each row) runs `canopy update` on it. A box with no canopy
    CLI keeps no vault keys: it is listed in `no_cli`, not `behind`. `ready` when none is behind."""
    _superuser(request)
    return rotation_campaigns.downgrade_readiness()


def _holds_it(item: RotationItem, user) -> bool:
    """The caller holds a copy of the item's current key: a member wrap of the vault at its
    current kv, or a copy of the conversation's key."""
    if item.kind == RotationItem.CONVERSATION:
        return conversation_keys.has_current_wrap(item.session, user)
    vault = Vault.objects.select_related("agent").get(pk=item.vault_id)
    if vault.kind == Vault.AGENT:
        return AgentVaultWrap.objects.filter(agent=vault.agent, kv=vault.agent.zk_kv, kind="member",
                                             user=user).exists()
    return VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind="member", user=user).exists()


@router.post("/rotation-entries/{entry_id}/report", response={204: None},
             summary="A holder's client says it is rotating a campaign's vault or conversation, or could not")
@gate("authenticated", kind="action")
def report_rotation_entry(request: HttpRequest, entry_id: uuid.UUID, payload: RotationReportIn):
    """`{outcome: started|failed, detail}` from the client a campaign asked to rotate one item
    (`ZkStateOut.rotation.entry`): shown on the campaign as `rotating` / `failed`. Only someone
    who holds a copy of its current key (403 otherwise); the rotation itself is the success."""
    item = RotationItem.objects.filter(pk=entry_id).select_related("session").first()
    if item is None or vault_members.not_a_person([request.user.pk]) or not _holds_it(item, request.user):
        raise HttpError(403, "only someone holding a copy of its current key reports on its rotation")
    who = f"{'browser' if stepup.is_browser(request) else 'client'}:{request.user.email}"
    if payload.outcome == "started":
        rotation_campaigns.claim(item.pk, who)
    else:
        rotation_campaigns.report_failure(item.pk, who, payload.detail or "no reason given")
    return 204, None
