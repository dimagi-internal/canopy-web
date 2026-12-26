"""Canopy Vault Phase 1b, server half: the EC2 AWS IAM
identity proof (enrollment + resolve), read-anomaly alerts, and automatic
canopy-pat rotation.

The `X-Canopy-Aws-Proof` contract pinned here is the one canopy's CLI/runner
half builds against. STS is never called for real: every test patches the one
HTTP call (`aws_iam_proof._call_sts`'s `requests.post`) and signs its proofs
with botocore and throwaway credentials.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import importlib.util
import json
import time
from pathlib import Path

import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import pat_rotation
from apps.agents.models import (
    Agent,
    AgentAdmin,
    AgentCredential,
    AgentCredentialAlert,
    AgentCredentialRead,
    AgentPatRotation,
)
from apps.harness import aws_iam_proof
from apps.harness.models import Runner, RunnerAssignment, RunnerDeviceKey
from apps.passkeys.testing import give_vault_key, grant_step_up
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.device_proof import accept_device_proof
from tests.fixtures.vault_mint import a_machine
from tests.fixtures.aws_proof import ASSUMED, BODY, ENROLL, ENROLL_HTU, HTU, RESOLVE, ROLE, _active_role, _enroll, _proof

pytestmark = [pytest.mark.django_db]


# ---- a fake STS -----------------------------------------------------------------------


# ---- the fleet ---------------------------------------------------------------------

def _ref():
    path = Path(__file__).resolve().parents[1] / "docs" / "vault" / "zk-v1" / "zk_v1_reference.py"
    spec = importlib.util.spec_from_file_location("zk_v1_reference", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def proven_box(fleet, monkeypatch):
    """Every resolve carries the box's device proof (stubbed): the read-classification and
    alert rules under test start from a read that was let through. The proof itself is
    pinned below (`_proof`, `sts`) and in tests/test_canopy_vault_zk.py."""
    accept_device_proof(monkeypatch)


@built_once
def fleet(fleet):
    """The shared fleet, its CANOPY_WEB_PAT re-sealed to a vault key this module holds
    the private half of, so a test can open what was stored."""
    from apps.agents import services
    from apps.passkeys.models import UserVaultKeyset

    # The shared fixture's keyset has no private key we hold: replace it with one we do.
    UserVaultKeyset.objects.filter(user=fleet["user"]).delete()
    fleet["vault_priv"] = give_vault_key(fleet["user"])
    services.set_agent_credentials(fleet["agent"], {"CANOPY_WEB_PAT": "pat-value"}, user=fleet["user"])
    fleet["agent"].refresh_from_db()
    mail.outbox.clear()
    return fleet


def _resolve(fleet, proof=None, turn="turn-1", path=RESOLVE):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {fleet['pat']}"}
    if proof:
        headers["HTTP_X_CANOPY_AWS_PROOF"] = proof
    if turn:
        headers["HTTP_X_CANOPY_TURN_ID"] = turn
    return Client().get(path, **headers)


# ---- ARN normalization ------------------------------------------------------------------

@pytest.mark.parametrize("arn,want", [
    (ASSUMED, ROLE),
    (ROLE, ROLE),
    ("arn:aws:iam::123456789012:role/service-role/runners/canopy-runner", ROLE),
])
def test_role_arns_normalize_to_the_path_free_role(arn, want):
    assert aws_iam_proof.canonical_role_arn(arn) == want


@pytest.mark.parametrize("arn", [
    "arn:aws:iam::123456789012:user/jj",
    "arn:aws-cn:sts::123456789012:assumed-role/r/s",
    "arn:aws:sts::123456789012:federated-user/jj",
    "arn:aws:sts::12345:assumed-role/r/s",
    "",
])
def test_non_role_arns_are_refused(arn):
    with pytest.raises(aws_iam_proof.AwsProofError):
        aws_iam_proof.canonical_role_arn(arn)


# ---- enrollment -----------------------------------------------------------------------

def test_enroll_verifies_the_proof_and_lands_pending(fleet, sts):
    res = _enroll(fleet, role_arn="arn:aws:iam::123456789012:role/svc/canopy-runner")
    assert res.status_code == 201, res.content
    body = res.json()
    assert set(body) == {"id", "jkt", "status", "approve_url", "ecdh_jkt", "rsa_kid"} and body["status"] == "pending"
    key = RunnerDeviceKey.objects.get()
    assert key.kind == "aws-iam" and key.role_arn == ROLE and key.public_jwk == {}
    assert body["jkt"] == key.jkt == hashlib.sha256(ROLE.encode()).hexdigest()
    # STS was called at the pinned endpoint, with the signed request intact.
    assert [c["url"] for c in sts.calls] == ["https://sts.amazonaws.com/"]
    assert sts.calls[0]["headers"]["authorization"].startswith("AWS4-HMAC-SHA256 ")
    assert sts.calls[0]["data"] == BODY.encode()
    # Listing shows the role.
    rows = Client().get(f"{ENROLL}?runner={fleet['runner'].pk}",
                        HTTP_AUTHORIZATION=f"Bearer {fleet['pat']}").json()
    assert rows[0]["kind"] == "aws-iam" and rows[0]["role_arn"] == ROLE


def test_enroll_is_idempotent(fleet, sts):
    first = _enroll(fleet).json()
    # A fresh proof (a byte-identical one would be a replay).
    again = _enroll(fleet, proof=_proof(ENROLL_HTU, iat=time.time() - 1))
    assert again.status_code == 200 and again.json()["id"] == first["id"]


def test_enroll_refuses_a_proof_signed_by_another_role(fleet, sts):
    sts.arn = "arn:aws:sts::123456789012:assumed-role/someone-else/i-1"
    res = _enroll(fleet)
    assert res.status_code == 422 and "someone-else" in res.json()["detail"]
    assert not RunnerDeviceKey.objects.exists()


def test_enroll_refuses_a_proof_for_the_resolve_url(fleet, sts):
    assert _enroll(fleet, proof=_proof(HTU)).status_code == 422
    assert sts.calls == []


def test_enroll_needs_a_proof_and_a_role(fleet, sts):
    assert _enroll(fleet, proof="").status_code == 422
    assert _enroll(fleet, role_arn="arn:aws:iam::123456789012:user/jj").status_code == 422


def test_an_aws_iam_key_is_approved_with_step_up_like_any_other(fleet, sts):
    body = _enroll(fleet).json()
    grant_step_up(fleet["client"], seconds=-1)
    res = fleet["client"].post(f"/api/runner-device-keys/{body['id']}/approve")
    assert res.status_code == 403 and res.json()["error"] == "step_up_required"
    grant_step_up(fleet["client"])
    assert fleet["client"].post(f"/api/runner-device-keys/{body['id']}/approve").json()["status"] == "active"


# ---- the proof on resolve -------------------------------------------------------------

def test_a_valid_aws_proof_resolves_and_names_the_runner(fleet, sts):
    _active_role(fleet, sts)
    res = _resolve(fleet, _proof())
    assert res.status_code == 200, res.content
    assert res.json()["values"]["CANOPY_WEB_PAT"].startswith("zks1:")
    assert AgentCredentialRead.objects.get(name="CANOPY_WEB_PAT").runner_id == fleet["runner"].pk
    assert RunnerDeviceKey.objects.get().last_used_at is not None
    assert all(c["url"] == "https://sts.amazonaws.com/" for c in sts.calls)


def test_the_runner_halfs_exact_shape_is_accepted(fleet, sts):
    """The runner half (runner/ec2/cloud_runner.py::aws_proof) sends an explicit
    `Host` header, single-string values, compact JSON, standard base64."""
    _active_role(fleet, sts)
    headers = {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
               "Host": "sts.amazonaws.com", "X-Canopy-Proof-Htu": HTU,
               "X-Canopy-Proof-Iat": str(int(time.time()) - 2)}
    req = AWSRequest(method="POST", url="https://sts.amazonaws.com/", data=BODY, headers=headers)
    SigV4Auth(Credentials("AKIAFAKE", "fake-secret", "tok"), "sts", "us-east-1").add_auth(req)
    signed = dict(req.headers.items())
    assert "host;" in signed["Authorization"] and "x-canopy-proof-htu" in signed["Authorization"]
    raw = {"method": "POST", "url": "https://sts.amazonaws.com/", "headers": signed, "body": BODY}
    proof = base64.b64encode(json.dumps(raw, separators=(",", ":")).encode()).decode("ascii")
    assert _resolve(fleet, proof).status_code == 200


def test_the_htu_may_carry_the_refs_query(fleet, sts):
    _active_role(fleet, sts)
    res = _resolve(fleet, _proof(HTU + "?refs=CANOPY_WEB_PAT"), path=RESOLVE + "?refs=CANOPY_WEB_PAT")
    assert res.status_code == 200


def test_a_client_chosen_sts_url_is_refused_and_never_called(fleet, sts):
    _active_role(fleet, sts)
    n = len(sts.calls)
    assert _resolve(fleet, _proof(url="https://evil.example/")).status_code == 401
    assert _resolve(fleet, _proof(url="https://sts.us-west-2.amazonaws.com/")).status_code == 401
    assert len(sts.calls) == n


def test_a_replayed_aws_proof_is_refused(fleet, sts):
    _active_role(fleet, sts)
    proof = _proof()
    assert _resolve(fleet, proof).status_code == 200
    n = len(sts.calls)
    assert _resolve(fleet, proof).status_code == 401
    assert len(sts.calls) == n  # consumed before any STS round trip


def test_a_stale_aws_proof_is_refused_and_120s_is_allowed(fleet, sts):
    _active_role(fleet, sts)
    assert _resolve(fleet, _proof(iat=time.time() - 200)).status_code == 401
    assert _resolve(fleet, _proof(iat=time.time() - 100)).status_code == 200


def test_htu_and_iat_must_be_inside_the_signature(fleet, sts):
    _active_role(fleet, sts)
    assert _resolve(fleet, _proof(signed_extra=False)).status_code == 401


@pytest.mark.parametrize("htu", [
    "http://testserver/api/agents/other/credentials/resolve",
    "http://evil.example/api/agents/eva/credentials/resolve",
])
def test_an_aws_proof_for_another_url_is_refused(fleet, sts, htu):
    _active_role(fleet, sts)
    assert _resolve(fleet, _proof(htu)).status_code == 401


def test_an_aws_proof_for_another_action_is_refused(fleet, sts):
    _active_role(fleet, sts)

    def other_action(obj):
        obj["body"] = "Action=AssumeRole&Version=2011-06-15&RoleArn=x"

    assert _resolve(fleet, _proof(mutate=other_action)).status_code == 401


def test_sts_refusing_the_signature_is_a_401(fleet, sts):
    _active_role(fleet, sts)
    sts.status = 403
    assert _resolve(fleet, _proof()).status_code == 401


def test_a_role_that_is_not_an_active_key_for_this_agent_is_refused(fleet, sts):
    _enroll(fleet)  # pending only
    assert _resolve(fleet, _proof()).status_code == 401
    sts.arn = "arn:aws:sts::123456789012:assumed-role/other-role/i-9"
    n = len(sts.calls)
    assert _resolve(fleet, _proof(iat=time.time() - 1)).status_code == 401
    assert len(sts.calls) == n + 1  # refused for the role, not as a replay


def test_an_aws_key_on_a_runner_the_agent_does_not_route_to_is_refused(fleet, sts):
    _active_role(fleet, sts)
    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    RunnerDeviceKey.objects.update(runner=Runner.objects.create(
        name="theirs", kind=Runner.CLOUD, owner=other, status=Runner.ONLINE, capabilities={}))
    assert _resolve(fleet, _proof()).status_code == 401


# ---- read-anomaly alerts ------------------------------------------------------------------

def _alerts(kind=None):
    qs = AgentCredentialAlert.objects.all()
    return list(qs.filter(kind=kind) if kind else qs)


def _unified(kind):
    """The `vault_read_anomaly` alert for eva's `kind` — what tells its owner now."""
    from apps.agents import alerts_vault_read
    from apps.attention.models import Alert

    return Alert.objects.filter(kind=alerts_vault_read.KIND).filter(
        subject_key__endswith=f":{kind}").first()


def test_a_refused_device_proof_alerts_the_owner_once_an_hour(fleet, sts):
    assert _resolve(fleet).status_code == 401
    [alert] = _alerts("device-proof")
    assert alert.occurrences == 1 and alert.notified == {"unified": "vault_read_anomaly"}
    assert mail.outbox == []  # no vault email: the unified alert tells the owner
    told = _unified("device-proof")
    assert told.handler_user_id == fleet["user"].pk and "Eva" in told.title
    assert told.url == "/w/connect/agents/eva/settings/security#cred-device-keys"
    assert _resolve(fleet).status_code == 401
    alert.refresh_from_db()
    assert alert.occurrences == 2
    # An hour on, a new row — on the same alert.
    AgentCredentialAlert.objects.update(created_at=timezone.now() - dt.timedelta(hours=1, minutes=1))
    _resolve(fleet)
    assert len(_alerts("device-proof")) == 2
    from apps.attention.models import Alert
    assert Alert.objects.filter(kind="vault_read_anomaly").count() == 1


def test_one_runner_fault_is_one_row_per_agent_and_runner(fleet):
    """The same box fault reaches every agent the box runs: each agent's row is
    recorded on its own list, and a second box inside the hour is its own row."""
    from apps.agents.credentials import vault_alerts

    eva = fleet["agent"]
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=fleet["ws"], owner=fleet["user"])
    box = fleet["runner"]
    other_box = Runner.objects.create(name="other-box", kind=Runner.CLOUD, owner=fleet["user"],
                                      workspace=fleet["ws"], status=Runner.ONLINE,
                                      last_heartbeat_at=timezone.now(), capabilities={})
    assert vault_alerts.raise_alert(eva, "device-proof", detail="eva refused", runner=box) is not None
    assert vault_alerts.raise_alert(ada, "device-proof", detail="ada refused", runner=box) is not None
    assert vault_alerts.raise_alert(ada, "device-proof", detail="again", runner=box) is None  # debounced
    assert vault_alerts.raise_alert(ada, "device-proof", detail="ada refused", runner=other_box) is not None
    [listed, _] = vault_alerts.alerts_for(ada)
    assert listed["notified"] is True
    assert mail.outbox == []


def _resolve_as_box(fleet, turn=""):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {fleet['pat']}",
               "HTTP_X_CANOPY_RUNNER": str(fleet["runner"].pk)}
    if turn:
        headers["HTTP_X_CANOPY_TURN_ID"] = turn
    return Client().get(RESOLVE, **headers)


def test_a_refused_device_proof_names_the_box_the_request_names(fleet, sts):
    assert _resolve_as_box(fleet, turn="turn-1").status_code == 401
    [alert] = _alerts("device-proof")
    assert alert.runner_id == fleet["runner"].pk
    assert f"login on {fleet['runner'].name} asked for eva\u2019s secrets" in alert.detail
    assert f"login on {fleet['runner'].name} asked for eva\u2019s secrets" in _unified("device-proof").details
    assert "resolve by" not in alert.detail


def _resolve_described(fleet, turn, **extra):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {fleet['pat']}",
               "HTTP_X_CANOPY_RUNNER": str(fleet["runner"].pk),
               "HTTP_X_CANOPY_TURN_ID": turn,
               "HTTP_USER_AGENT": "canopy-cli/0.2.820 (agent op-token)",
               "HTTP_X_CANOPY_CLAUDE_SESSION": "claude-123",
               "HTTP_X_CANOPY_PROOF_MISSING": "no device key enrolled for user cu-dimagi",
               **extra}
    return Client().get(RESOLVE, **headers)


def test_a_refused_device_proof_says_who_asked_and_what_the_turn_is(fleet, sts):
    """An admin must be able to name the process from the alert alone: the turn's
    agent, origin and who started it, the client, and why no proof came."""
    from apps.harness.models import Turn

    turn = Turn.objects.create(agent=fleet["agent"], origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                               prompt="/eva:turn", initiator_user=fleet["user"])
    assert _resolve_described(fleet, str(turn.pk)).status_code == 401
    [alert] = _alerts("device-proof")
    ctx = alert.context
    assert ctx["turn"]["found"] and ctx["turn"]["agent"] == "eva"
    assert ctx["turn"]["origin"] == Turn.ORIGIN_CANOPY_SCHEDULER
    assert ctx["turn"]["started_by"] == fleet["user"].email
    assert ctx["proof_missing"] == "no device key enrolled for user cu-dimagi"
    assert ctx["user_agent"].startswith("canopy-cli/") and ctx["claude_session"] == "claude-123"
    assert "/eva:turn" not in str(ctx)  # never the prompt
    body = _unified("device-proof").details
    assert f"When: during eva\u2019s scheduled turn, started by {fleet['user'].email}" in body
    assert f"(turn {turn.pk})" in body
    assert "Why the caller sent no proof: no device key enrolled for user cu-dimagi" in body
    assert "Client: canopy-cli/0.2.820 (agent op-token)" in body


def test_a_refusal_on_a_runners_own_token_says_the_runner_asked_not_its_owner(fleet, sts):
    """A runner token signs in as the runner's owner. The alert must not read as
    something the owner did ("resolve by jj@…" reads as "resolved by"), and must link the conversation and the full alert log."""
    from apps.canopy_sessions.models import Session
    from apps.harness.models import RunnerAccessToken, RunnerDeviceKey, Turn

    box = fleet["runner"]
    key = RunnerDeviceKey.objects.create(runner=box, kind=RunnerDeviceKey.SOFTWARE,
                                         jkt=f"jkt-{box.pk}", status=RunnerDeviceKey.ACTIVE)
    raw, _ = RunnerAccessToken.mint(key)
    chat = Session.objects.create(workspace=fleet["agent"].workspace, agent=fleet["agent"])
    turn = Turn.objects.create(origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                               initiator_user=fleet["user"], chat_session=chat)
    res = Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {raw}",
                       HTTP_X_CANOPY_TURN_ID=str(turn.pk))
    assert res.status_code == 401
    [alert] = _alerts("device-proof")
    assert alert.context["via"] == "runner-token"
    assert alert.context["turn"]["agent"] == "eva"  # the conversation's agent
    assert alert.detail.startswith(f"The runner {box.name} asked for eva\u2019s secrets")
    assert "not something jj@dimagi.com did" in alert.detail
    told = _unified("device-proof")
    assert told.title == "Canopy blocked a request for Eva's saved logins"
    assert told.body.startswith("Nothing was given out, and you did nothing wrong.")
    assert "When: during eva\u2019s Canopy chat turn" in told.details
    assert f"/sessions/{chat.pk}" in told.details
    assert told.url.endswith("#cred-device-keys")


def _own_turn(fleet, **fields):
    """eva, with her own canopy login, and a turn of hers the box is running now."""
    from apps.harness.models import Turn
    from tests.fixtures.accounts import user_named

    login = user_named("eva-login")
    WorkspaceMembership.objects.create(workspace=fleet["agent"].workspace, user=login,
                                       role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=fleet["agent"].pk).update(user=login)
    fleet["agent"].refresh_from_db()
    AgentAdmin.objects.get_or_create(agent=fleet["agent"], user=login)
    raw, _ = PersonalToken.create_for_user(user=login, label="eva")
    turn = Turn.objects.create(**{"agent": fleet["agent"], "origin": Turn.ORIGIN_API, "prompt": "x",
                                  "status": Turn.RUNNING, "claimed_by": fleet["runner"], **fields})
    return raw, turn


def _ask(raw, turn, **extra):
    return Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {raw}", HTTP_X_CANOPY_TURN_ID=str(turn.pk),
                        HTTP_X_CANOPY_COMMAND="canopy cred exec", **extra)


def _turn_login(turn, runner):
    """The login canopy-web hands the machine running `turn`."""
    from apps.harness import turn_agent_tokens

    return turn_agent_tokens.issue(turn, runner)["token"]


def test_an_agents_own_running_turn_being_refused_is_an_event_not_an_alert(fleet, sts):
    """A turn is kept apart from its machine's key, so its own ask is refused by design. The
    owner was mailed about it with nothing they could do."""
    from apps.events.models import Event

    _, turn = _own_turn(fleet)
    assert _ask(_turn_login(turn, fleet["runner"]), turn).status_code == 401  # still refused
    assert _alerts("device-proof") == [] and _unified("device-proof") is None and mail.outbox == []
    ev = Event.objects.get(kind="agent.credentials.refused")
    assert ev.payload["reason"] == "own_turn" and ev.payload["command"] == "canopy cred exec"
    assert ev.payload["turn"] == str(turn.pk)


def test_the_stored_login_naming_a_running_turn_still_alerts_and_says_the_machine_is_unproven(fleet, sts):
    """The turn id is the caller's own word: a copied stored login that names a real running
    turn must not be refused silently."""
    stored, turn = _own_turn(fleet)
    assert _ask(stored, turn).status_code == 401
    (alert,) = _alerts("device-proof")
    assert alert.context["login"] == {"kind": "stored"}
    assert "Which machine: not proven." in _unified("device-proof").details


def test_a_turns_own_login_with_a_bad_proof_alerts_and_names_the_machine(fleet, sts):
    _, turn = _own_turn(fleet)
    assert _ask(_turn_login(turn, fleet["runner"]), turn, HTTP_DPOP="junk").status_code == 401
    (alert,) = _alerts("device-proof")
    assert alert.context["login"] == {"kind": "turn", "turn": str(turn.pk), "runner": fleet["runner"].name}
    assert f"Which machine: {fleet['runner'].name}." in _unified("device-proof").details


def test_a_persons_login_or_another_agents_turn_still_alerts(fleet, sts):
    """Quiet only for the exact harmless case."""
    from apps.harness.models import Turn

    _, turn = _own_turn(fleet)
    login = _turn_login(turn, fleet["runner"])
    assert _ask(fleet["pat"], turn).status_code == 401
    (alert,) = _alerts("device-proof")
    assert "login" not in alert.context  # a person's token: nothing to say about a machine
    AgentCredentialAlert.objects.all().delete()
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=fleet["ws"], owner=fleet["user"])
    Turn.objects.filter(pk=turn.pk).update(agent=hal)
    assert _ask(login, turn).status_code == 401 and len(_alerts("device-proof")) == 1


@pytest.mark.parametrize("refusal,says", [
    ("", "Did you, or someone you know, just try something new"),
    ("unknown-key", "Did you just set up a new computer for Eva?"),
    ("bad-proof", "Someone using jj@dimagi.com's login"),
])
def test_the_alert_opens_with_what_to_do(fleet, refusal, says):
    from django.test import RequestFactory

    from apps.agents.credentials import vault_alerts

    request = RequestFactory().get("/", HTTP_X_CANOPY_COMMAND="canopy cred exec")
    request.user = fleet["user"]
    if refusal:
        setattr(request, vault_alerts.REFUSAL_ATTR, refusal)
    vault_alerts.device_proof_refused(fleet["agent"], request, reason="refused")
    told = _unified("device-proof")
    assert told.body.startswith("Nothing was given out.") and says in told.body
    assert "The command that asked: canopy cred exec" in told.details and "canopy cred exec" not in told.body


def test_an_alert_names_the_boxs_software_and_says_when_it_is_stale(fleet, settings):
    """A box on old code is the likeliest cause of a refusal, so the alert carries what
    the box runs and what Canopy expects."""
    from apps.agents.credentials import vault_alerts

    box = fleet["runner"]
    box.code_version, box.code_sha = "0.9.1", "b30ccc1" + "0" * 33
    box.save(update_fields=["code_version", "code_sha"])
    settings.RUNNER_CLOUD_CODE_SHA = settings.RUNNER_CODE_SHA = "12b4818" + "0" * 33
    alert = vault_alerts.raise_alert(fleet["agent"], "device-proof", detail="refused", runner=box)
    sw = alert.context["software"]
    assert sw["reported"]["runner code"] == "0.9.1 (b30ccc100000)"
    assert sw["expected"]["runner code"] == "12b481800000" and sw["stale"] == ["runner code"]
    body = _unified("device-proof").details
    assert "Software on the box: runner code 0.9.1 (b30ccc100000)" in body
    assert "Canopy expects: runner code 12b481800000" in body
    assert "NOT on the code Canopy expects" in body

    # Current box: versions shown, no stale line.
    AgentCredentialAlert.objects.all().delete()
    box.code_sha = settings.RUNNER_CODE_SHA
    box.save(update_fields=["code_sha"])
    alert = vault_alerts.raise_alert(fleet["agent"], "burst", detail="burst", runner=box)
    assert alert.context["software"]["stale"] == []
    assert "NOT on the code" not in _unified("burst").details


def test_a_debounced_repeat_keeps_who_asked(fleet, sts):
    first, second = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    _resolve_described(fleet, first)
    _resolve_described(fleet, second, HTTP_X_CANOPY_PROOF_MISSING="device key status: pending")
    [alert] = _alerts("device-proof")
    assert alert.occurrences == 2 and mail.outbox == []
    assert alert.context["turn"] == {"id": first, "found": False}
    [repeat] = alert.repeats
    assert repeat["turn"] == {"id": second, "found": False}
    assert repeat["proof_missing"] == "device key status: pending" and repeat["at"]


def test_a_turn_id_that_names_no_turn_is_said_plainly(fleet, sts):
    _resolve_described(fleet, "not-a-uuid")
    [alert] = _alerts("device-proof")
    assert alert.context["turn"] == {"id": "not-a-uuid", "found": False}
    assert "Turn not-a-uuid: no such turn on canopy-web" in _unified("device-proof").details


def test_the_alert_list_returns_the_context(fleet, sts):
    from apps.agents.credentials import vault_alerts

    _resolve_described(fleet, "not-a-uuid")
    _resolve_described(fleet, "not-a-uuid")
    [row] = vault_alerts.alerts_for(fleet["agent"])
    assert row["context"]["proof_missing"] and len(row["repeats"]) == 1


def test_other_alerts_link_to_the_alert_list_on_the_security_tab(proven_box, fleet):
    assert _resolve_as_box(fleet).status_code == 200  # a no-turn alert
    assert _unified("no-turn").url == "/w/connect/agents/eva/settings/security#cred-alerts"


def test_a_box_read_without_a_turn_id_alerts(proven_box, fleet):
    assert _resolve_as_box(fleet).status_code == 200
    [alert] = _alerts("no-turn")
    assert alert.refs == ["CANOPY_WEB_PAT"] and alert.runner_id == fleet["runner"].pk
    assert _alerts() == [alert]
    told = _unified("no-turn")
    assert "stolen or misused runner token" in told.details and "remove its access" in told.body


def test_a_proven_box_read_without_a_turn_id_alerts(fleet, sts):
    _active_role(fleet, sts)
    assert _resolve(fleet, proof=_proof(), turn="").status_code == 200
    assert len(_alerts("no-turn")) == 1


def test_a_boxs_own_credential_refresh_is_expected(proven_box, fleet):
    """A cloud box's runner-update timer refreshes every agent's
    credentials every 30 min, outside any turn, and says so."""
    res = Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {fleet['pat']}",
                       HTTP_X_CANOPY_RUNNER=str(fleet["runner"].pk),
                       HTTP_X_CANOPY_READ_PURPOSE="runner-refresh")
    assert res.status_code == 200
    assert _alerts("no-turn") == [] and mail.outbox == []
    assert AgentCredentialRead.objects.filter(agent=fleet["agent"]).exists()  # still logged


def test_a_verification_check_still_alerts_but_says_it_is_one(proven_box, fleet):
    """`canopy agent prepare --check` labels its reads. The label is self-reported
    (a stolen token could send it), so the read still alerts — worded as the check."""
    res = Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {fleet['pat']}",
                       HTTP_X_CANOPY_RUNNER=str(fleet["runner"].pk),
                       HTTP_X_CANOPY_READ_PURPOSE="check: vault laptop check (by hal@box)")
    assert res.status_code == 200
    assert _alerts("no-turn") == []
    [alert] = _alerts("no-turn-check")
    assert "labelled as a verification check: vault laptop check (by hal@box)" in alert.detail
    told = _unified("no-turn-check")
    assert "only a check" in told.body and "not proof" in told.details and "remove its access" in told.body


def test_a_labelled_check_does_not_use_up_the_hours_real_alert(proven_box, fleet):
    """Its own kind: a check first must not debounce an unlabelled read after it."""
    Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {fleet['pat']}",
                 HTTP_X_CANOPY_RUNNER=str(fleet["runner"].pk),
                 HTTP_X_CANOPY_READ_PURPOSE="check: anything")
    assert _resolve_as_box(fleet).status_code == 200
    assert len(_alerts("no-turn-check")) == 1 and len(_alerts("no-turn")) == 1
    assert _unified("no-turn-check") is not None and _unified("no-turn") is not None


def test_a_refresh_purpose_without_a_named_box_is_not_an_exemption(proven_box, fleet):
    """The purpose only explains a box's read; it never turns an unnamed read into one."""
    res = Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {fleet['pat']}",
                       HTTP_X_CANOPY_READ_PURPOSE="runner-refresh")
    assert res.status_code == 200
    assert AgentCredentialRead.objects.filter(agent=fleet["agent"]).latest("pk").via == "admin"


def test_an_owner_who_pairs_a_box_resolving_by_hand_is_expected(proven_box, fleet):
    """The owner pairs a runner the agent routes to, but this
    request names no box (no device proof, no X-Canopy-Runner) — it is their
    own session, so it is an admin read and raises no no-turn alert."""
    assert _resolve(fleet, turn="").status_code == 200
    assert _alerts("no-turn") == [] and mail.outbox == []
    assert AgentCredentialRead.objects.filter(agent=fleet["agent"]).latest("pk").via == "admin"


def test_a_read_inside_a_turn_raises_nothing(proven_box, fleet):
    assert _resolve(fleet, turn="t-1").status_code == 200
    assert _alerts() == [] and mail.outbox == []


def test_an_admin_resolving_by_hand_without_a_turn_is_expected(proven_box, fleet):
    """`via == "admin"`: an owner/admin who does not pair a box this agent
    routes to — a person resolving for their own Claude Code session."""
    RunnerAssignment.objects.all().delete()
    assert _resolve(fleet, turn="").status_code == 200
    assert _alerts("no-turn") == []


def test_reading_a_stored_ref_the_agent_does_not_declare_raises_no_alert(proven_box, fleet):
    """Declaration is no gate on a read (`undeclared-ref` is retired). A name stored by a writer
    that never declares it (the Google mint's `gog-token`, a delegated token) is read like any
    other, scoped or not, without an alert."""
    AgentCredential.objects.create(agent=fleet["agent"], name="old-secret", value_zk="zks1:x", kv=0)
    scoped = _resolve(fleet, path=RESOLVE + "?refs=old-secret,not-stored")
    assert scoped.status_code == 200 and "old-secret" in scoped.json()["values"]
    assert _resolve(fleet).status_code == 200
    assert _alerts("undeclared-ref") == []


def test_a_burst_of_reads_alerts_once(proven_box, fleet, settings, monkeypatch):
    from types import SimpleNamespace

    from apps.agents.credentials import vault_alerts

    # The count is per 5-minute window on the wall clock: six reads that straddle a
    # window boundary would restart it. One instant for the alert code alone.
    frozen = timezone.now()
    monkeypatch.setattr(vault_alerts, "timezone", SimpleNamespace(now=lambda: frozen))
    settings.CANOPY_VAULT_READ_BURST_LIMIT = 3
    for _ in range(6):
        assert _resolve(fleet).status_code == 200
    [alert] = _alerts("burst")
    assert alert.occurrences == 3  # reads 4, 5, 6


def test_alerts_are_listed_for_admins_only(proven_box, fleet):
    _resolve_as_box(fleet)
    rows = fleet["client"].get("/api/agents/eva/credential-alerts").json()
    assert [r["kind"] for r in rows] == ["no-turn"] and rows[0]["notified"] is True
    viewer = get_user_model().objects.create_user(username="v", email="v@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet["ws"], user=viewer,
                                       role=WorkspaceMembership.VIEWER)
    c = Client()
    c.force_login(viewer)
    assert c.get("/api/agents/eva/credential-alerts").status_code == 403


def test_an_alert_failure_never_denies_a_runner(proven_box, fleet, monkeypatch):
    from apps.agents.credentials import vault_alerts

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(vault_alerts, "raise_alert", boom)
    assert _resolve(fleet, turn="").status_code == 200


# ---- canopy-pat rotation --------------------------------------------------------------

@built_once
def agent_login(fleet):
    """Eva's own canopy login, holding a live PAT that is her stored canopy-pat."""
    login = get_user_model().objects.create_user(username="eva@dimagi-ai.com",
                                                 email="eva@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=fleet["ws"], user=login,
                                       role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=fleet["agent"].pk).update(user=login)
    raw, token = PersonalToken.create_for_user(user=login, label="eva agent", ttl_days=0)
    fleet["client"].put("/api/agents/eva/credentials", data={"values": {"CANOPY_WEB_PAT": raw}},
                        content_type="application/json")
    fleet["agent"].refresh_from_db()
    return {"login": login, "raw": raw, "token": token}


def _approve_waiting(fleet):
    """Approve the login request waiting for the agent, as its owner on the approval's page."""
    from apps.agents.models import AgentCredentialChange
    from tests.fixtures.passkey_confirm import approve_approval

    change = AgentCredentialChange.objects.get(agent=fleet["agent"], status="pending")
    res = approve_approval(fleet["user"], change.approval_id)
    assert res.status_code == 200 and res.json()["status"] == "done", res.content
    return change


def _stored_pat(fleet) -> str:
    """Open the stored (sealed) canopy-pat as its owner would, with their vault key."""
    row = AgentCredential.objects.get(agent=fleet["agent"], name="CANOPY_WEB_PAT")
    return _ref().open_sealed_value(row.value_zk, str(row.agent_id), row.name, "member",
                                    str(fleet["user"].pk), fleet["vault_priv"])


def test_turning_rotation_on_is_an_audited_admin_setting(fleet, agent_login):
    res = fleet["client"].patch("/api/agents/eva/pat-rotation",
                                data={"enabled": True, "period_days": 14},
                                content_type="application/json")
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["enabled"] is True and body["period_days"] == 14
    assert body["enabled_by_email"] == "jj@dimagi.com" and body["next_due_at"]
    from apps.events.models import SettingChange

    assert SettingChange.objects.filter(operation="set_pat_rotation").exists()
    assert fleet["client"].get("/api/agents/eva/pat-rotation").json()["enabled"] is True


def test_rotation_needs_the_agents_own_login_and_a_stored_pat(fleet):
    res = fleet["client"].patch("/api/agents/eva/pat-rotation", data={"enabled": True},
                                content_type="application/json")
    assert res.status_code == 422 and "canopy login" in res.json()["detail"]


def test_a_login_that_signed_in_needs_a_workspace_owner(fleet, agent_login):
    get_user_model().objects.filter(pk=agent_login["login"].pk).update(last_login=timezone.now())
    admin = get_user_model().objects.create_user(username="a", email="a@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet["ws"], user=admin,
                                       role=WorkspaceMembership.EDITOR)
    from apps.agents.models import AgentAdmin

    AgentAdmin.objects.create(agent=fleet["agent"], user=admin)
    c = Client()
    c.force_login(admin)
    res = c.patch("/api/agents/eva/pat-rotation", data={"enabled": True},
                  content_type="application/json")
    assert res.status_code == 403
    # The workspace owner may.
    assert fleet["client"].patch("/api/agents/eva/pat-rotation", data={"enabled": True},
                                 content_type="application/json").status_code == 200


def test_a_due_rotation_mints_writes_overlaps_then_revokes(fleet, agent_login):
    def due():
        Agent.objects.filter(pk=fleet["agent"].pk).update(
            pat_rotation_enabled=True, pat_rotation_days=30, pat_rotation_enabled_by=fleet["user"],
            pat_rotated_at=timezone.now() - dt.timedelta(days=31))

    due()
    assert pat_rotation.tick() == {"requested": 1, "failed": 0, "revoked": 0}
    # Nothing changes until it is approved: the stored login is the old one, and no second is filed.
    assert _stored_pat(fleet) == agent_login["raw"]
    assert AgentPatRotation.objects.get().status == "pending"
    assert pat_rotation.tick()["requested"] == 0
    _approve_waiting(fleet)
    agent = Agent.objects.get(pk=fleet["agent"].pk)
    first_raw = _stored_pat(fleet)
    assert first_raw != agent_login["raw"]
    first = PersonalToken.lookup(first_raw)
    assert first is not None and first.user_id == agent_login["login"].pk and first.expires_at is not None
    # The first token, which the job did not mint, still ends with the overlap: it is
    # the one most likely to have been copied about.
    stray = PersonalToken.objects.get(pk=agent_login["token"].pk)
    assert dt.timedelta(hours=23) < stray.expires_at - timezone.now() <= dt.timedelta(hours=24)
    assert AgentPatRotation.objects.get().old_token_id is None and agent.pat_rotated_at is not None
    assert "1 other long-lived token" in AgentPatRotation.objects.get().detail
    # Not due again yet.
    assert pat_rotation.tick()["requested"] == 0

    # The next rotation retires the one it minted last: it works only for the overlap.
    due()
    assert pat_rotation.tick()["requested"] == 1
    _approve_waiting(fleet)
    second_raw = _stored_pat(fleet)
    old = PersonalToken.objects.get(pk=first.pk)
    assert PersonalToken.lookup(first_raw) is not None and old.expires_at is not None
    assert dt.timedelta(hours=23) < old.expires_at - timezone.now() <= dt.timedelta(hours=24)
    row = AgentPatRotation.objects.latest("created_at")
    assert row.status == "rotated" and row.old_token_id == old.pk
    # 24 h on: revoked.
    later = timezone.now() + dt.timedelta(hours=25)
    assert pat_rotation.tick(now=later)["revoked"] == 1
    assert PersonalToken.objects.get(pk=old.pk).revoked_at is not None
    # The new token authenticates.
    assert Client().get("/api/agents/eva/credentials/access",
                        HTTP_AUTHORIZATION=f"Bearer {second_raw}").status_code == 200


def test_rotation_never_revokes_a_token_that_is_not_the_agents(fleet, agent_login):
    """The stored canopy-pat is a PERSON's token: replace it, leave theirs alone."""
    fleet["client"].put("/api/agents/eva/credentials", data={"values": {"CANOPY_WEB_PAT": fleet["pat"]}},
                        content_type="application/json")
    row = pat_rotation.rotate(fleet["agent"], trigger="manual", actor=fleet["user"])
    _approve_waiting(fleet)
    row.refresh_from_db()
    assert row.status == "rotated" and row.old_token_id is None and row.revoke_after is None
    assert PersonalToken.lookup(fleet["pat"]) is not None
    assert PersonalToken.lookup(fleet["pat"]).expires_at != timezone.now() + pat_rotation.OVERLAP


def test_rotation_leaves_turn_tokens_and_other_peoples_tokens(fleet, agent_login):
    import uuid

    from apps.canopy_sessions.models import Session
    from apps.harness.models import Turn, TurnAgentToken

    login = agent_login["login"]
    chat = Session.objects.create(workspace=fleet["ws"], agent=fleet["agent"], created_by=fleet["user"])
    turn = Turn.objects.create(chat_session=chat, prompt="q", initiator_user=fleet["user"],
                               initiator_kind="user", idempotency_key=uuid.uuid4().hex)
    runner = Runner.objects.create(name="box", workspace=fleet["ws"], owner=fleet["user"])
    _, turn_tok = PersonalToken.create_for_user(user=login, label="turn x (turn-scoped)",
                                                ttl=dt.timedelta(hours=2))
    turn_end = turn_tok.expires_at
    TurnAgentToken.objects.create(turn=turn, runner=runner, token=turn_tok)
    _, long_tok = PersonalToken.create_for_user(user=login, label="cloud-ec2-1", ttl_days=0)
    pat_rotation.rotate(fleet["agent"], trigger="manual", actor=fleet["user"])
    _approve_waiting(fleet)
    assert PersonalToken.objects.get(pk=turn_tok.pk).expires_at == turn_end
    assert PersonalToken.objects.get(pk=long_tok.pk).expires_at is not None
    assert PersonalToken.lookup(fleet["pat"]).expires_at is None or \
        PersonalToken.lookup(fleet["pat"]).expires_at > timezone.now() + dt.timedelta(days=2)


def test_a_refused_rotation_is_recorded_and_backs_off(fleet, agent_login):
    Agent.objects.filter(pk=fleet["agent"].pk).update(
        pat_rotation_enabled=True, pat_rotation_enabled_by=fleet["user"],
        pat_rotated_at=timezone.now() - dt.timedelta(days=31))
    AgentCredential.objects.filter(name="CANOPY_WEB_PAT").delete()
    assert pat_rotation.tick()["failed"] == 1
    assert AgentPatRotation.objects.get().status == "failed"
    assert pat_rotation.tick()["failed"] == 0  # not retried every tick


def test_disabled_agents_are_never_rotated(fleet, agent_login):
    Agent.objects.filter(pk=fleet["agent"].pk).update(
        pat_rotated_at=timezone.now() - dt.timedelta(days=400))
    assert pat_rotation.tick()["requested"] == 0


def test_rotate_now_needs_a_step_up_from_a_browser(fleet, agent_login):
    grant_step_up(fleet["client"], seconds=-1)
    res = fleet["client"].post("/api/agents/eva/pat-rotation/rotate")
    assert res.status_code == 403 and res.json()["error"] == "step_up_required"
    grant_step_up(fleet["client"])
    res = fleet["client"].post("/api/agents/eva/pat-rotation/rotate")
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["history"][0]["status"] == "pending"
    # Whoever clicked and may approve is sent to the approval's page.
    assert body["waiting"]["purpose"] == "pat_rotation" and body["waiting"]["may_approve"] is True
    assert body["waiting"]["approval_path"].endswith(f"/approvals/{body['waiting']['approval_id']}")
    # Asking again returns the one waiting.
    again = fleet["client"].post("/api/agents/eva/pat-rotation/rotate").json()
    assert again["waiting"]["approval_id"] == body["waiting"]["approval_id"]
    assert _stored_pat(fleet) == agent_login["raw"]
    _approve_waiting(fleet)
    assert _stored_pat(fleet) != agent_login["raw"]
    assert fleet["client"].get("/api/agents/eva/pat-rotation").json()["waiting"] is None


def test_the_management_command_runs_a_tick(fleet, agent_login):
    from io import StringIO

    from django.core.management import call_command

    Agent.objects.filter(pk=fleet["agent"].pk).update(
        pat_rotation_enabled=True, pat_rotation_enabled_by=fleet["user"],
        pat_rotated_at=timezone.now() - dt.timedelta(days=31))
    out = StringIO()
    call_command("rotate_canopy_pats", "--dry-run", stdout=out)
    assert "due: eva" in out.getvalue()
    call_command("rotate_canopy_pats", stdout=out)
    assert "requested 1" in out.getvalue()


def test_a_declined_rotation_revokes_the_new_token_and_keeps_the_old(fleet, agent_login):
    from apps.agents.models import AgentCredentialChange
    from apps.approvals import services as approvals

    row = pat_rotation.rotate(fleet["agent"], trigger="manual", actor=fleet["user"])
    change = AgentCredentialChange.objects.get(agent=fleet["agent"], status="pending")
    assert change.purpose == "pat_rotation" and change.minted_token_id == row.new_token_id
    assert PersonalToken.objects.get(pk=row.new_token_id).revoked_at is None
    approvals.decide(change.approval_id, fleet["user"], "decline")
    row.refresh_from_db()
    assert row.status == "closed" and "declined" in row.detail
    assert PersonalToken.objects.get(pk=row.new_token_id).revoked_at is not None
    # The old login works, and is still the stored one.
    assert PersonalToken.lookup(agent_login["raw"]) is not None
    assert _stored_pat(fleet) == agent_login["raw"]


def test_after_a_closed_request_the_schedule_waits_before_asking_again(fleet, agent_login):
    from apps.agents.models import AgentCredentialChange
    from apps.approvals import services as approvals

    Agent.objects.filter(pk=fleet["agent"].pk).update(
        pat_rotation_enabled=True, pat_rotation_enabled_by=fleet["user"],
        pat_rotated_at=timezone.now() - dt.timedelta(days=31))
    assert pat_rotation.tick()["requested"] == 1
    change = AgentCredentialChange.objects.get(agent=fleet["agent"], status="pending")
    approvals.decide(change.approval_id, fleet["user"], "decline")
    assert pat_rotation.tick()["requested"] == 0
    # A person's "no" holds for a week, not a day...
    assert pat_rotation.due_agents(timezone.now() + pat_rotation.RETRY_AFTER + dt.timedelta(minutes=1)) == []
    later = timezone.now() + pat_rotation.DECLINED_RETRY_AFTER + dt.timedelta(minutes=1)
    assert [a.slug for a in pat_rotation.due_agents(later)] == ["eva"]
    # ...and never long enough for the current login to expire unasked.
    assert pat_rotation.DECLINED_RETRY_AFTER < dt.timedelta(days=pat_rotation.EXPIRY_MARGIN_DAYS)


@pytest.mark.parametrize("switched, due", [(["eva"], []), (["*"], []), (["hal"], ["eva"])])
def test_a_login_that_needs_a_machine_is_not_renewed_on_the_schedule(
        fleet, agent_login, settings, switched, due):
    settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE = switched
    agent = fleet["agent"]
    Agent.objects.filter(pk=agent.pk).update(
        pat_rotation_enabled=True, pat_rotated_at=timezone.now() - dt.timedelta(days=60))
    assert [a.slug for a in pat_rotation.due_agents()] == due
    agent.refresh_from_db()
    assert (pat_rotation.status(agent)["next_due_at"] is None) == (due == [])


def test_after_an_unanswered_request_the_schedule_asks_again_a_day_later(fleet, agent_login):
    from apps.agents.models import AgentCredentialChange
    from apps.approvals import services as approvals
    from apps.approvals.models import ApprovalRequest

    Agent.objects.filter(pk=fleet["agent"].pk).update(
        pat_rotation_enabled=True, pat_rotation_enabled_by=fleet["user"],
        pat_rotated_at=timezone.now() - dt.timedelta(days=31))
    assert pat_rotation.tick()["requested"] == 1
    change = AgentCredentialChange.objects.get(agent=fleet["agent"], status="pending")
    ApprovalRequest.objects.filter(pk=change.approval_id).update(expires_at=timezone.now() - dt.timedelta(minutes=1))
    approvals.expire_due()
    assert pat_rotation.tick()["requested"] == 0
    later = timezone.now() + pat_rotation.RETRY_AFTER + dt.timedelta(minutes=1)
    assert [a.slug for a in pat_rotation.due_agents(later)] == ["eva"]


def test_a_scheduled_renewals_card_says_what_it_is_and_why(fleet, agent_login):
    from apps.agents.models import AgentCredentialChange

    Agent.objects.filter(pk=fleet["agent"].pk).update(
        pat_rotation_enabled=True, pat_rotation_enabled_by=fleet["user"],
        pat_rotated_at=timezone.now() - dt.timedelta(days=31))
    assert pat_rotation.tick()["requested"] == 1
    req = AgentCredentialChange.objects.get(agent=fleet["agent"], status="pending").approval
    assert req.title.startswith("Renew ") and req.title.endswith("canopy login")
    assert "CANOPY_WEB_PAT" not in req.title + req.summary
    assert "leaked copy stops working" in req.summary
    assert "scheduled renewal" in req.plan[0]
    assert "keeps its current one" in req.if_declined and "7 days" in req.if_declined
    # canopy-web wrote the reason, so the card must not present it as the agent's own words.
    assert req.reason == ""


def test_an_expired_rotation_request_revokes_its_token(fleet, agent_login):
    from apps.agents.models import AgentCredentialChange
    from apps.approvals import services as approvals
    from apps.approvals.models import ApprovalRequest

    row = pat_rotation.rotate(fleet["agent"], trigger="manual", actor=fleet["user"])
    change = AgentCredentialChange.objects.get(agent=fleet["agent"], status="pending")
    ApprovalRequest.objects.filter(pk=change.approval_id).update(expires_at=timezone.now() - dt.timedelta(minutes=1))
    approvals.expire_due()
    row.refresh_from_db()
    assert row.status == "closed"
    assert PersonalToken.objects.get(pk=row.new_token_id).revoked_at is not None


# ---- an agent rotating its own token (it leaked it) ------------------------------------
# The new token is locked to the agent's machine, which stores it (credentials/agent_mints.py);
# what a mint record allows and refuses is pinned in tests/test_agent_vault_mints.py.

@pytest.fixture
def machine(fleet, agent_login, monkeypatch):
    return a_machine(fleet["agent"], fleet["user"], monkeypatch)


def _rotate_own(raw, reason="sent to a third-party CDN by a link checker"):
    return Client().post("/api/agents/eva/pat-rotation/own", data={"reason": reason},
                         content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {raw}")


def _rotate_and_store(machine, raw):
    res = _rotate_own(raw)
    assert res.status_code == 200, res.content
    mint = res.json()["mint"]
    stored = machine.store(Client(HTTP_AUTHORIZATION=f"Bearer {raw}"), mint)
    assert stored.status_code == 200, stored.content
    # The agent learns from the store whether the leaked token is dying.
    assert stored.json()["detail"].startswith("rotated: the old token stops working at")
    return res, mint


def test_an_agent_rotates_its_own_token_at_once(fleet, agent_login, machine):
    res, mint = _rotate_and_store(machine, agent_login["raw"])
    assert mint["name"] == "CANOPY_WEB_PAT" and mint["replaces"] is True
    row = AgentCredential.objects.get(agent=fleet["agent"], name="CANOPY_WEB_PAT")
    assert row.value_zk.startswith("zk1:")  # under the vault key, written by the agent's machine
    new_raw = machine.read(row.value_zk, row.name)
    assert new_raw != agent_login["raw"] and PersonalToken.lookup(new_raw).user_id == agent_login["login"].pk
    assert new_raw not in res.content.decode()
    # The leaked token keeps working only for the overlap, so the agent's other boxes catch up.
    old = PersonalToken.objects.get(pk=agent_login["token"].pk)
    assert old.expires_at is not None and old.expires_at - timezone.now() <= pat_rotation.OVERLAP
    row = AgentPatRotation.objects.get()
    assert (row.trigger, row.actor_id, row.status) == ("self", agent_login["login"].pk, "rotated")
    assert "Self-requested: sent to a third-party CDN" in row.detail
    from apps.events.models import SettingChange

    assert SettingChange.objects.filter(operation="rotate_own_pat").exists()
    assert SettingChange.objects.filter(operation="store_agent_vault_mint").exists()


def test_without_its_machine_nothing_rotates(fleet, agent_login, machine):
    """The MCP tool path: no device proof, so nothing is made and the leaked token is untouched."""
    machine.proving = False
    res = _rotate_own(agent_login["raw"])
    assert res.status_code == 409 and res.json()["error"] == "cli_required"
    assert "canopy agent rotate-own-login" in res.json()["detail"]
    assert PersonalToken.objects.filter(user=agent_login["login"]).count() == 1
    assert PersonalToken.objects.get(pk=agent_login["token"].pk).expires_at is None
    assert not AgentPatRotation.objects.exists()


def test_a_login_that_once_signed_in_may_still_rotate_its_own(fleet, agent_login, machine):
    # The workspace-owner guard is against minting for someone else's account.
    get_user_model().objects.filter(pk=agent_login["login"].pk).update(last_login=timezone.now())
    assert _rotate_own(agent_login["raw"]).status_code == 200


def test_nobody_else_may_use_the_own_rotation(fleet, agent_login):
    # Not the owner (they have /pat-rotation/rotate), not another member.
    res = fleet["client"].post("/api/agents/eva/pat-rotation/own", data={"reason": "x" * 20},
                               content_type="application/json")
    assert res.status_code == 403
    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet["ws"], user=other, role=WorkspaceMembership.EDITOR)
    raw, _ = PersonalToken.create_for_user(user=other, label="o", ttl_days=0)
    assert _rotate_own(raw).status_code in (403, 404)
    assert not AgentPatRotation.objects.exists()


def test_the_own_rotation_needs_a_reason(fleet, agent_login):
    assert _rotate_own(agent_login["raw"], reason="oops").status_code == 422


def test_self_rotation_retires_the_token_it_was_called_with_when_none_is_known(fleet, agent_login, machine):
    """A zero-knowledge vault that never rotated has nothing naming its current token;
    a self-rotation must not mint a new one and leave the LEAKED one live. The token the agent called with is the leaked one: retire it."""
    fleet["client"].put("/api/agents/eva/credentials", data={"values": {"CANOPY_WEB_PAT": "unreadable-sealed-value"}},
                        content_type="application/json")
    _rotate_and_store(machine, agent_login["raw"])
    old = PersonalToken.objects.get(pk=agent_login["token"].pk)
    assert old.expires_at is not None and old.expires_at - timezone.now() <= pat_rotation.OVERLAP
    assert AgentPatRotation.objects.get().old_token_id == old.pk
    # And the overlap's end revokes it like any rotation.
    assert pat_rotation.tick(now=timezone.now() + dt.timedelta(hours=25))["revoked"] == 1
    assert PersonalToken.objects.get(pk=old.pk).revoked_at is not None
