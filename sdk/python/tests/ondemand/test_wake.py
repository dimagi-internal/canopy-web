"""WakeOnVisit (what programs use) and the waker's template."""
from __future__ import annotations

import io
import json
import subprocess
import sys

import pytest
from canopy_sdk.ondemand import OnDemandError, StartTimeout, WakeOnVisit, wake_on_visit_template
from canopy_sdk.ondemand.assets import asset_path

from .cfn import load, render


class Lambda:
    def __init__(self, *answers, error=False):
        self.answers, self.sent, self.error = list(answers), [], error

    def invoke(self, FunctionName, Payload):
        self.sent.append(json.loads(Payload))
        body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        failed = {"FunctionError": "Unhandled"} if self.error else {}
        return {"Payload": io.BytesIO(json.dumps(body).encode()), **failed}


STARTING = {"server": "demo", "state": "starting", "ready": False}
AWAKE = {"server": "demo", "state": "awake", "ready": True}


def test_held_waits_for_ready_and_always_releases(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fake = Lambda(STARTING, STARTING, AWAKE)
    with pytest.raises(KeyError):
        with WakeOnVisit("demo-waker", "us-east-1", lambda_client=fake).held("deploy-1", minutes=60):
            assert [c["action"] for c in fake.sent] == ["hold", "status", "status"]
            raise KeyError("the deploy broke")
    assert fake.sent[0] == {"action": "hold", "by": "deploy-1", "minutes": 60}
    assert fake.sent[-1] == {"action": "release", "by": "deploy-1"}


def test_waiting_ends():
    with pytest.raises(StartTimeout, match="still starting"):
        WakeOnVisit("demo-waker", "us-east-1", lambda_client=Lambda(STARTING)).wait_until_ready(timeout=0)


def test_a_failing_waker_is_an_error_not_an_answer():
    broken = WakeOnVisit("demo-waker", "us-east-1", lambda_client=Lambda({"errorMessage": "no rule"}, error=True))
    with pytest.raises(OnDemandError, match="no rule"):
        broken.wake("me")


INSTANCE = {"Name": "demo", "InstanceId": "i-1", "ListenerArn": "l", "TargetGroupArn": "t"}
SERVICE = {"Name": "demo", "EcsCluster": "c", "EcsService": "s", "MetricNamespace": "n", "MetricName": "m"}


def _statements(rendered):
    return rendered["Resources"]["Permissions"]["Properties"]["PolicyDocument"]["Statement"]


def test_the_template_carries_the_functions_code_unchanged():
    out = subprocess.run([sys.executable, "-m", "canopy_sdk.ondemand", "wake-on-visit"], capture_output=True, text=True,
                         check=True).stdout
    assert out == wake_on_visit_template()
    code = load(out)["Resources"]["Function"]["Properties"]["Code"]["ZipFile"]
    assert code.strip() == asset_path("waker.py").read_text().strip()
    assert len(out.encode()) < 51_200, "CloudFormation takes a larger template only from S3"


@pytest.mark.parametrize("params", [INSTANCE, SERVICE])
def test_it_may_change_only_its_own_server_and_its_own_rule(params):
    changing = {"Start", "Stop", "Modify", "Update", "Delete", "Put", "Create"}
    for s in _statements(render(load(wake_on_visit_template()), **params)):
        actions = [s["Action"]] if isinstance(s["Action"], str) else s["Action"]
        if any(a.split(":")[1].startswith(tuple(changing)) for a in actions):
            assert s["Resource"] != "*", actions


def test_the_rule_is_installed_dormant():
    rule = render(load(wake_on_visit_template()), **INSTANCE)["Resources"]["Rule"]["Properties"]
    assert "X-Ondemand-Dormant" in json.dumps(rule["Conditions"])


def test_a_server_without_a_load_balancer_gets_no_rule_or_page():
    resources = render(load(wake_on_visit_template()), **SERVICE)["Resources"]
    assert not {"Rule", "Page", "LoadBalancerMayCall"} & set(resources)
