"""The waker, run against a small imitation of the AWS it drives (time included)."""
# ruff: noqa: N803 — boto3's argument names
from __future__ import annotations

import importlib.util
import json

import pytest
from canopy_sdk.ondemand.assets import asset_path

_spec = importlib.util.spec_from_file_location("waker", asset_path("waker.py"))
waker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(waker)

LISTENER = "arn:aws:elasticloadbalancing:us-east-1:1:listener/app/lb/abc/def"
TARGETS = "arn:aws:elasticloadbalancing:us-east-1:1:targetgroup/demo/123"
MIN = 60


class World:
    """An EC2 instance or an ECS service, a load balancer rule, a request counter and a clock."""

    def __init__(self, boot_s=300, **env):
        self.now, self.boot_s = 1_000_000, boot_s
        self.state, self.since, self.items = "stopped", 0, {}
        self.dormant, self.hits, self.calls, self.broken = True, [], [], set()
        self.queries = []
        base = {"NAME": "demo", "TITLE": "The <demo>", "TABLE": "t", "METRIC_NAME": "", "METRIC_NAMESPACE": ""}
        alb = {"INSTANCE_ID": "i-1", "LISTENER_ARN": LISTENER, "RULE_PRIORITY": "24", "TARGET_GROUP_ARN": TARGETS,
               "PATHS": "/demo,/demo/*"}
        self.waker = waker.Waker({**base, **({} if "ECS_SERVICE" in env else alb), **env},
                                 client=lambda name: self, now=lambda: self.now)

    def healthy(self):
        return self.state == "running" and self.now - self.since >= self.boot_s

    def minutes(self, n, hits=0):
        """Let time pass, one tick a minute, with this many requests in each minute."""
        for _ in range(n):
            self.now += MIN
            self.hits += [self.now] * hits
            last = self.waker.invoke({"action": "tick"})
        return last

    def open_page(self, ask="", method="GET", agent="Mozilla/5.0 Firefox/140", accept="text/html"):
        headers = {"user-agent": agent, "accept": accept, **({"x-ondemand": ask} if ask else {})}
        return self.waker.visit({"httpMethod": method, "headers": headers})

    def _do(self, name, state=None):
        if name in self.broken:
            raise RuntimeError(f"AWS says no to {name}")
        self.calls.append(name)
        if state:
            self.state, self.since = state, self.now

    # -- ec2 / ecs
    def describe_instances(self, InstanceIds):
        return {"Reservations": [{"Instances": [{"State": {"Name": self.state}}]}]}

    def start_instances(self, InstanceIds):
        assert self.state == "stopped", "EC2 refuses to start an instance that is not stopped"
        self._do("start", "running")

    def stop_instances(self, InstanceIds):
        self._do("stop", "stopping")

    def describe_services(self, cluster, services):
        return {"services": [{"desiredCount": int(self.state == "running"),
                              "runningCount": int(self.state != "stopped")}]}

    def update_service(self, cluster, service, desiredCount):
        self._do("start" if desiredCount else "stop", "running" if desiredCount else "stopping")

    def list_tasks(self, cluster, serviceName, desiredStatus):
        return {"taskArns": ["t"] if self.state == "running" else []}

    def describe_tasks(self, cluster, tasks):
        return {"tasks": [{"lastStatus": "RUNNING", "healthStatus": "HEALTHY" if self.healthy() else "UNKNOWN"}]}

    # -- elbv2
    def describe_target_health(self, TargetGroupArn):
        return {"TargetHealthDescriptions": [{"TargetHealth": {"State": "healthy" if self.healthy() else "unused"}}]}

    def get_paginator(self, name):
        return self

    def paginate(self, ListenerArn):
        mine = [{"Field": "http-header", "HttpHeaderConfig": {"HttpHeaderName": "X-Ondemand-Dormant"}}]
        return [{"Rules": [{"Priority": "25", "RuleArn": "theirs", "Conditions": []},
                           {"Priority": "24", "RuleArn": "mine", "Conditions": mine if self.dormant else []}]}]

    def modify_rule(self, RuleArn, Conditions):
        assert RuleArn == "mine"
        assert Conditions[0]["PathPatternConfig"]["Values"] == ["/demo", "/demo/*"]
        self._do("route")
        self.dormant = any(c["Field"] == "http-header" for c in Conditions)

    # -- cloudwatch
    def get_metric_statistics(self, StartTime, EndTime, **query):
        self.queries.append(query)
        if "metric" in self.broken:
            raise RuntimeError("AWS says no to metric")
        return {"Datapoints": [{"Sum": float(sum(StartTime <= h < EndTime for h in self.hits))}]}

    # -- dynamodb
    def scan(self, TableName, ConsistentRead):
        return {"Items": [{"k": {"S": k}, **v} for k, v in self.items.items()]}

    def put_item(self, TableName, Item):
        self.items[Item["k"]["S"]] = {k: v for k, v in Item.items() if k != "k"}

    def delete_item(self, TableName, Key):
        self.items.pop(Key["k"]["S"], None)

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues, ExpressionAttributeNames=None,
                    ConditionExpression=None):
        row = self.items.setdefault(Key["k"]["S"], {})
        if ConditionExpression and int(row.get("wanted_until", {"N": 0})["N"]) >= int(
                ExpressionAttributeValues[":u"]["N"]):
            raise waker.ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        names = ExpressionAttributeNames or {"#u": "wanted_until"}
        row.update({name: ExpressionAttributeValues[":" + (name if ExpressionAttributeNames else "u")]
                    for name in names.values()})


def awake(**env):
    w = World(**env)
    w.waker.wake("test")
    w.minutes(6, hits=1)
    assert w.dormant
    return w


def test_a_visit_starts_it_and_the_path_goes_over_when_it_is_healthy():
    w = World()
    assert w.minutes(1)["state"] == "asleep" and not w.dormant
    answer = json.loads(w.open_page("wake", "POST")["body"])
    assert answer["state"] == "starting" and w.calls.count("start") == 1
    assert w.minutes(4)["state"] == "starting" and not w.dormant
    status = w.minutes(1)
    assert status["ready"] and w.dormant
    assert status["usual_s"] == 300 and w.minutes(1)["usual_s"] == 300


@pytest.mark.parametrize("ask, method", [("wake", "POST"), ("status", "GET")])
def test_the_internet_is_told_only_what_the_page_reads(ask, method):
    w = World()
    w.waker.invoke({"action": "hold", "by": "ssh-build-host-42", "minutes": 60})
    for _ in range(2):  # the second is answered from what was just looked up
        assert set(json.loads(w.open_page(ask, method)["body"])) == {"state", "ready", "for_s", "usual_s"}
    told = w.waker.invoke({"action": "status"})
    assert told["held_by"] == ["ssh-build-host-42"] and told["problem"] == ""


@pytest.mark.parametrize("visit", [
    {},  # the page itself: what a crawler, a link preview and a prefetch fetch
    {"method": "HEAD"},
    {"method": "POST"},
    {"accept": "*/*"},
    {"ask": "status"},
    {"ask": "wake"},  # a wake is a POST
    {"ask": "wake", "method": "POST", "agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
    {"ask": "wake", "method": "POST", "agent": ""},
])
def test_what_does_not_wake_it(visit):
    w = World()
    for _ in range(3):
        w.open_page(**visit)
        w.minutes(1)
    assert "start" not in w.calls


def test_the_page_is_never_taken_for_the_servers_own():
    page = World().open_page()
    assert page["statusCode"] == 503 and page["headers"]["X-Ondemand"] == "waker"
    assert "noindex" in page["headers"]["X-Robots-Tag"] and page["headers"]["Cache-Control"] == "no-store"
    assert "<h1>The &lt;demo&gt; " in page["body"] and "@" not in page["body"].split("@media")[0]


def test_a_program_gets_json_rather_than_a_page():
    answer = World().open_page(accept="application/json")
    assert answer["statusCode"] == 503 and json.loads(answer["body"])["error"] == "asleep"


def test_it_sleeps_after_an_idle_hour_and_not_before():
    w = awake()
    w.minutes(30, hits=1)
    w.minutes(50)
    assert w.state == "running" and w.dormant
    w.minutes(20)
    assert w.state == "stopping" and not w.dormant and w.calls.count("stop") == 1


def test_steady_use_keeps_it_awake():
    w = awake()
    w.minutes(300, hits=1)
    assert "stop" not in w.calls and w.dormant


def test_a_stray_request_now_and_then_does_not_keep_it_awake():
    w = awake()
    for _ in range(6):
        w.minutes(19)
        w.minutes(1, hits=1)
    assert "stop" in w.calls


def test_someone_coming_back_just_before_the_stop_keeps_it_awake():
    w = awake()
    while w.dormant:
        w.minutes(1)
    assert w.state == "running"
    assert json.loads(w.open_page("wake", "POST")["body"])["ready"] and w.dormant
    w.minutes(30)
    assert "stop" not in w.calls


def test_requests_counted_late_still_prevent_the_stop():
    w = awake()
    while w.dormant:
        w.minutes(1)
    w.hits += [w.now - 30] * 5  # CloudWatch shows them only now
    w.minutes(5)
    assert "stop" not in w.calls and w.dormant


def test_a_hold_keeps_it_awake_until_released_or_over():
    w = World()
    w.waker.invoke({"action": "hold", "by": "deploy", "minutes": 180})
    w.waker.invoke({"action": "hold", "by": "check", "minutes": 600})
    assert w.minutes(170)["held_by"] == ["check", "deploy"] and "stop" not in w.calls
    w.minutes(100)
    assert w.waker.invoke({"action": "status"})["held_by"] == ["check"] and "stop" not in w.calls
    w.waker.invoke({"action": "release", "by": "check"})
    w.minutes(6)
    assert "stop" in w.calls


@pytest.mark.parametrize("minutes", [0, -5, 24 * 60 + 1])
def test_a_hold_has_an_end(minutes):
    with pytest.raises(ValueError):
        World().waker.invoke({"action": "hold", "by": "x", "minutes": minutes})


def test_a_visit_while_it_is_stopping_starts_it_as_soon_as_it_has_stopped():
    w = World()
    w.state = "stopping"
    assert json.loads(w.open_page("wake", "POST")["body"])["state"] == "starting"
    assert "start" not in w.calls
    w.state = "stopped"
    w.minutes(1)
    assert w.calls.count("start") == 1


def test_a_server_started_or_stopped_by_hand_is_followed():
    w = World()
    w.state, w.since = "running", w.now
    assert w.minutes(6)["ready"] and w.dormant
    w.state = "stopped"
    assert w.minutes(1)["state"] == "asleep" and not w.dormant


def test_installed_beside_a_server_in_use_it_never_takes_the_path():
    w = World(boot_s=0)
    w.state = "running"
    w.minutes(30, hits=2)
    assert "route" not in w.calls and "stop" not in w.calls


def test_unhealthy_for_a_moment_is_not_asleep():
    w = awake()
    w.since = w.now  # e.g. a deploy restarts the web process
    w.minutes(3, hits=1)
    assert w.dormant and "stop" not in w.calls


def test_a_server_that_does_not_start_fails_the_tick_so_the_alarm_fires():
    w = World(boot_s=10**9)
    w.waker.wake("test")
    w.minutes(20)
    with pytest.raises(RuntimeError, match="not healthy"):
        w.minutes(1)


@pytest.mark.parametrize("broken", ["metric", "route"])
def test_when_aws_fails_it_is_not_stopped(broken):
    w = awake()
    w.broken = {broken}
    for _ in range(90):
        try:
            w.minutes(1)
        except RuntimeError:
            pass
    assert "stop" not in w.calls and w.state == "running"


def test_observing_never_stops_or_takes_the_path(capsys):
    w = awake(SLEEP_ENABLED="false")
    w.minutes(120)
    assert "stop" not in w.calls and w.dormant and "would_sleep" in capsys.readouterr().out


def test_many_open_pages_cost_one_look():
    w = World()
    w.waker.wake("test")
    w.scan = None  # any further look would fail
    assert json.loads(w.open_page("status")["body"])["state"] == "starting"


def test_the_load_balancers_own_count_is_the_meter():
    w = awake()
    w.minutes(70)
    assert w.queries[0]["Namespace"] == "AWS/ApplicationELB" and w.queries[0]["Dimensions"] == [
        {"Name": "LoadBalancer", "Value": "app/lb/abc"}, {"Name": "TargetGroup", "Value": "targetgroup/demo/123"}]


def test_an_ecs_service_without_a_load_balancer():
    w = World(boot_s=60, ECS_CLUSTER="c", ECS_SERVICE="s", METRIC_NAMESPACE="Labs", METRIC_NAME="Requests")
    assert w.waker.wake("labs")["state"] == "starting"
    assert w.minutes(1)["ready"]
    w.minutes(70)
    assert w.calls == ["start", "stop"] and w.queries[0]["MetricName"] == "Requests"
    assert w.minutes(1)["state"] == "stopping"


def test_the_handler_tells_the_load_balancer_from_a_program(monkeypatch):
    w = World()
    monkeypatch.setattr(waker, "_waker", w.waker)
    assert waker.handler({"requestContext": {"elb": {}}, "headers": {}, "httpMethod": "GET"}, None)["statusCode"] == 503
    assert waker.handler({"action": "status"}, None)["state"] == "asleep"
    with pytest.raises(ValueError):
        waker.handler({"action": "stop"}, None)
