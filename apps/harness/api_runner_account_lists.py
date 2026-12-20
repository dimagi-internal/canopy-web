"""Account lists — the routes (`apps/harness/account_lists.py` is the mechanism).

* `GET /api/harness/runner-account-lists/` — your lists, who reads each, and each
  workspace tree's vault with the entries it has no value for yet.
* `POST /api/harness/runner-account-lists/` — share a cloud runner's own list as a
  new set (its entries and vault move with it).
* `PUT /api/harness/runner-account-lists/runners/{runner_id}` — which set a runner
  reads: join one, or `null` to read its own list again.

Only a list's owner sees or changes it, and only the owner of a runner puts it on one:
every runner on a shared list is its owner's, as an isolation boundary is one person's.
"""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.agents.credentials.zk import ZkError
from apps.agents.route_refusals import zk_problem
from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.events import audit as events_audit
from apps.passkeys import stepup

from . import account_lists
from . import runners as harness_runners
from .api import runner_admin_or_404
from .models import Runner, RunnerAccountList
from .schemas import (
    RunnerAccountListChoiceIn,
    RunnerAccountListIn,
    RunnerAccountListOut,
    RunnerCredentialStatusOut,
)

router = Router(auth=session_auth, tags=["harness"])


def _own_runner(request: HttpRequest, runner_id: uuid.UUID) -> Runner:
    runner = runner_admin_or_404(request, runner_id)
    if runner.owner_id != request.user.pk:
        # An administrator sets its credentials; only its owner decides whose list it reads.
        raise HttpError(403, "only the runner's owner puts it on an account list")
    return runner


def _refused(exc: account_lists.AccountListError) -> HttpError:
    return HttpError(exc.status, str(exc))


@router.get("/", response=list[RunnerAccountListOut], summary="Your runner account lists")
@gate("self")  # the lists the caller owns
def list_runner_account_lists(request: HttpRequest):
    """Every account list you own: the runners reading it, and the vault each
    workspace tree's runners read its values from, with the entries that vault has no
    value for yet."""
    return [account_lists.summary(s, request.user) for s in account_lists.owned_by(request.user)]


@router.post("/", response={201: RunnerAccountListOut},
             summary="Share a runner's credential list as a shared list other runners can read")
# the runner's owner; its vault becomes the list's for its tree
@gate("runner-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def create_runner_account_list(request: HttpRequest, payload: RunnerAccountListIn):
    """The runner's own tokens and API keys become a shared list named `name`, in the same
    order, and its vault the list's vault for its workspace tree — nothing it reads
    changes. Your other cloud runners then read the same list (`PUT …/runners/{id}`);
    one in another workspace tree gets that tree's own vault, whose values someone
    seals there. 409 while the list holds a full login, which cannot be shared."""
    runner = _own_runner(request, payload.runner)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    try:
        alist = account_lists.share(runner, name=payload.name, by=request.user)
    except account_lists.AccountListError as exc:
        raise _refused(exc) from exc
    except ZkError as exc:
        raise zk_problem(exc) from exc
    events_audit.note_change(scope=f"runner:{runner.name}:account-list", before={"account_list": None},
                             after={"account_list": alist.name}, workspace=runner.workspace)
    return Status(201, account_lists.summary(alist, request.user))


@router.put("/runners/{runner_id}", response=RunnerCredentialStatusOut,
            summary="Choose which account list a runner reads")
# the runner's owner, and the list's; attaching a vault — the same act as making a runner's own
@gate("runner-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def set_runner_account_list(request: HttpRequest, runner_id: uuid.UUID, payload: RunnerAccountListChoiceIn):
    """`account_list`: one of your lists — the runner reads its list, and its values
    from the list's vault for the runner's workspace tree (made now if it is the list's
    first runner there: make its key and seal the values on this runner's Credentials
    tab). `null`: the runner reads its own list again, and the list's vault stops
    serving it. 409 for a fleet member, or a runner with credentials of its own;
    422 `vault_crosses_isolation` when the tree's vault serves runners of another
    isolation boundary."""
    runner = _own_runner(request, runner_id)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    before = runner.account_list.name if runner.account_list_id else None
    try:
        if payload.account_list is None:
            account_lists.leave(runner, by=request.user)
        else:
            alist = RunnerAccountList.objects.filter(pk=payload.account_list, owner=request.user).first()
            if alist is None:  # someone else's is "not found"
                raise HttpError(404, "account list not found")
            account_lists.join(runner, alist, by=request.user)
    except account_lists.AccountListError as exc:
        raise _refused(exc) from exc
    except ZkError as exc:
        raise zk_problem(exc) from exc
    runner.refresh_from_db()
    after = runner.account_list.name if runner.account_list_id else None
    events_audit.note_change(scope=f"runner:{runner.name}:account-list", before={"account_list": before},
                             after={"account_list": after}, workspace=runner.workspace)
    return harness_runners.runner_credential_status(runner, request.user)
