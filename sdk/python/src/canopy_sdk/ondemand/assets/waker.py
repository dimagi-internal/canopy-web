"""The waker: wakes a sleeping server when a person opens its page, and puts it back to sleep.

One Lambda per server, deployed by wake-on-visit.cfn.yaml. Standard library and boto3 only: this
file IS the function's code. It is called three ways:

* by the load balancer, for a request to a sleeping server: answers with the "starting" page;
* by a one-minute timer: `reconcile`, which moves the server towards what is wanted;
* by another program (`canopy_sdk.ondemand.WakeOnVisit`, `aws lambda invoke`): wake, hold, release, status.

`reconcile` looks at the real state each time and does the next step, so a missed or repeated call
does no harm. Any AWS error leaves the server awake and fails the timer's run, which the alarm sees.
"""
import html
import json
import math
import os
import re
import time

import boto3
from botocore.exceptions import ClientError

BOTS = re.compile(r"bot\b|crawl|spider|slurp|externalhit|preview|lighthouse|scanner|monitor|uptime", re.I)
#: On the waker's own rule while the server is awake: no real request carries it, so the rule matches nothing.
DORMANT = {"Field": "http-header",
           "HttpHeaderConfig": {"HttpHeaderName": "X-Ondemand-Dormant", "Values": ["the-server-is-awake"]}}
#: CloudWatch shows a request a few minutes late. Before a stop, the path is taken and this long is
#: waited, so a request made just before is counted and a visitor meanwhile gets the server back at once.
DRAIN_S = 240
#: What anybody on the internet may be told: only what the page reads. Who holds the server, and why it failed, is for
#: the programs allowed to call the function.
PUBLIC = ("state", "ready", "for_s", "usual_s")


class Waker:
    def __init__(self, env, client=boto3.client, now=time.time):
        self.now, self._client, self._clients = now, client, {}
        self.name = env["NAME"]
        self.title = env.get("TITLE") or self.name
        self.instance = env.get("INSTANCE_ID", "")
        self.cluster, self.service = env.get("ECS_CLUSTER", ""), env.get("ECS_SERVICE", "")
        self.listener, self.priority = env.get("LISTENER_ARN", ""), env.get("RULE_PRIORITY", "")
        self.target_group = env.get("TARGET_GROUP_ARN", "")
        self.paths = [p for p in env.get("PATHS", "").split(",") if p]
        self.host = env.get("HOST", "")
        self.metric = {"Namespace": env.get("METRIC_NAMESPACE", ""), "MetricName": env.get("METRIC_NAME", "")}
        if not self.metric["MetricName"]:  # what the load balancer sent the server; health checks are not in it
            self.metric = {"Namespace": "AWS/ApplicationELB", "MetricName": "RequestCount", "Dimensions": [
                {"Name": "LoadBalancer", "Value": self.listener.split(":listener/")[1].rsplit("/", 1)[0]},
                {"Name": "TargetGroup", "Value": self.target_group.rsplit(":", 1)[1]}]}
        self.idle_s = int(env.get("IDLE_MINUTES", "60")) * 60
        self.min_requests = int(env.get("MIN_REQUESTS", "5"))
        self.typical_s = int(env.get("TYPICAL_START_SECONDS", "300"))
        self.start_timeout_s = int(env.get("START_TIMEOUT_MINUTES", "20")) * 60
        self.sleep_enabled = env.get("SLEEP_ENABLED", "true") == "true"
        self.table = env["TABLE"]
        self._cached = (0, None)

    def aws(self, service):
        if service not in self._clients:
            self._clients[service] = self._client(service)
        return self._clients[service]

    # -- what is remembered (DynamoDB: one "state" item, one item per hold) ---------------------

    def load(self):
        items = self.aws("dynamodb").scan(TableName=self.table, ConsistentRead=True)["Items"]
        rows = {i["k"]["S"]: {n: int(v["N"]) for n, v in i.items() if "N" in v} for i in items}
        holds = {k[5:]: v["until"] for k, v in rows.items() if k.startswith("hold#")}
        return rows.get("state", {}), holds

    def save(self, **values):
        self.aws("dynamodb").update_item(
            TableName=self.table, Key={"k": {"S": "state"}},
            UpdateExpression="SET " + ", ".join(f"#{n} = :{n}" for n in values),
            ExpressionAttributeNames={f"#{n}": n for n in values},
            ExpressionAttributeValues={f":{n}": {"N": str(int(v))} for n, v in values.items()})

    # -- what other programs ask for ------------------------------------------------------------

    def wake(self, by):
        """Wanted for one idle window from now. Later requests keep it awake by being counted."""
        until = int(self.now()) + self.idle_s
        try:
            self.aws("dynamodb").update_item(
                TableName=self.table, Key={"k": {"S": "state"}}, UpdateExpression="SET wanted_until = :u",
                ConditionExpression="attribute_not_exists(wanted_until) OR wanted_until < :u",
                ExpressionAttributeValues={":u": {"N": str(until)}})
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        print(json.dumps({"event": "wake", "server": self.name, "by": by}))
        return self.reconcile()

    def hold(self, by, minutes):
        """Awake until `by` releases it, or `minutes` pass (so a crashed holder can't hold it for good)."""
        if not 1 <= minutes <= 24 * 60:
            raise ValueError("minutes must be 1 to 1440")
        until = {"N": str(int(self.now()) + minutes * 60)}
        self.aws("dynamodb").put_item(TableName=self.table, Item={"k": {"S": f"hold#{by}"}, "until": until,
                                                                  "expires": until})
        print(json.dumps({"event": "hold", "server": self.name, "by": by, "minutes": minutes}))
        return self.reconcile()

    def release(self, by):
        self.aws("dynamodb").delete_item(TableName=self.table, Key={"k": {"S": f"hold#{by}"}})
        return self.reconcile()

    # -- the server -----------------------------------------------------------------------------

    def machine(self):
        """("stopped" | "stopping" | "running", healthy). "running" includes one still starting."""
        if self.instance:
            r = self.aws("ec2").describe_instances(InstanceIds=[self.instance])
            state = r["Reservations"][0]["Instances"][0]["State"]["Name"]
            if state in ("terminated", "shutting-down"):
                raise RuntimeError(f"{self.instance} is {state}")
            state = "running" if state == "pending" else state
        else:
            s = self.aws("ecs").describe_services(cluster=self.cluster, services=[self.service])["services"][0]
            state = "running" if s["desiredCount"] else "stopping" if s["runningCount"] else "stopped"
        return state, state == "running" and self.healthy()

    def healthy(self):
        if self.target_group:
            r = self.aws("elbv2").describe_target_health(TargetGroupArn=self.target_group)
            return any(t["TargetHealth"]["State"] == "healthy" for t in r["TargetHealthDescriptions"])
        ecs = self.aws("ecs")
        arns = ecs.list_tasks(cluster=self.cluster, serviceName=self.service, desiredStatus="RUNNING")["taskArns"]
        tasks = ecs.describe_tasks(cluster=self.cluster, tasks=arns)["tasks"] if arns else []
        return any(t["lastStatus"] == "RUNNING" and t.get("healthStatus") == "HEALTHY" for t in tasks)

    def start(self):
        if self.instance:
            self.aws("ec2").start_instances(InstanceIds=[self.instance])
        else:
            self.aws("ecs").update_service(cluster=self.cluster, service=self.service, desiredCount=1)

    def stop(self):
        if self.instance:
            self.aws("ec2").stop_instances(InstanceIds=[self.instance])
        else:
            self.aws("ecs").update_service(cluster=self.cluster, service=self.service, desiredCount=0)

    def route(self, to_waker):
        """Give the path to the waker, or back to the server (whose own rule is never touched)."""
        if not self.listener:
            return
        # Found by priority: the rule names this function, so the function can't be given the rule's ARN.
        # The function's own permissions allow changing that one rule only.
        elb = self.aws("elbv2")
        rules = [r for page in elb.get_paginator("describe_rules").paginate(ListenerArn=self.listener)
                 for r in page["Rules"] if r["Priority"] == self.priority]
        if not rules:
            raise RuntimeError(f"no rule with priority {self.priority} on {self.listener}")
        rule, now = rules[0]["RuleArn"], rules[0]["Conditions"]
        dormant = any(c.get("HttpHeaderConfig", {}).get("HttpHeaderName", "").lower() == "x-ondemand-dormant"
                      for c in now)
        if dormant != to_waker:
            return
        conditions = [{"Field": "path-pattern", "PathPatternConfig": {"Values": self.paths}}]
        if self.host:
            conditions.append({"Field": "host-header", "HostHeaderConfig": {"Values": [self.host]}})
        elb.modify_rule(RuleArn=rule, Conditions=conditions + ([] if to_waker else [DORMANT]))

    def requests(self, seconds):
        end = math.ceil(self.now() / 60) * 60
        period = max(60, math.ceil(seconds / 1000 / 60) * 60)
        r = self.aws("cloudwatch").get_metric_statistics(
            **self.metric, StartTime=end - math.ceil(seconds / 60) * 60 - 60, EndTime=end, Period=period,
            Statistics=["Sum"])
        return sum(p["Sum"] for p in r["Datapoints"])

    # -- the one decision -----------------------------------------------------------------------

    def reconcile(self):
        now = int(self.now())
        st, holds = self.load()
        wanted = max([st.get("wanted_until", 0), *holds.values()]) > now
        machine, healthy = self.machine()
        problem = ""
        if machine != "running":
            self.route(to_waker=True)
            if machine == "stopped" and wanted:
                self.start()
                self.save(started_at=now, ready_at=0, draining_at=0)
                state, st = "starting", {**st, "started_at": now}
            else:
                if st.get("ready_at") or st.get("draining_at") or st.get("started_at"):
                    self.save(started_at=0, ready_at=0, draining_at=0)
                state = "starting" if wanted else "stopping" if machine == "stopping" else "asleep"
        elif not st.get("ready_at"):
            started = st.get("started_at") or now
            if healthy:
                self.route(to_waker=False)
                self.save(started_at=started, ready_at=now, draining_at=0,
                          **({"last_start_s": now - started} if st.get("started_at") else {}))
                print(json.dumps({"event": "ready", "server": self.name, "start_s": now - started}))
                state = "awake"
            else:
                self.route(to_waker=True)
                if not st.get("started_at"):
                    self.save(started_at=now)
                state = "starting"
                if now - started > self.start_timeout_s:
                    problem = f"{self.name} is not healthy {(now - started) // 60} minutes after starting"
        else:
            state = self._awake(now, st, wanted)
        self._cached = (now, {
            "server": self.name, "state": state, "ready": state == "awake",
            "for_s": max(0, now - st["started_at"]) if state == "starting" and st.get("started_at") else 0,
            "usual_s": st.get("last_start_s") or self.typical_s,
            "held_by": sorted(k for k, until in holds.items() if until > now), "problem": problem})
        return self._cached[1]

    def _awake(self, now, st, wanted):
        draining = st.get("draining_at", 0)
        busy = (wanted or now - st["ready_at"] < self.idle_s
                or self.requests(self.idle_s + (now - draining if draining else 0)) >= self.min_requests)
        if busy or not self.sleep_enabled:
            if not busy:
                print(json.dumps({"event": "would_sleep", "server": self.name}))
            self.route(to_waker=False)
            if draining:
                self.save(draining_at=0)
            return "awake"
        self.route(to_waker=True)
        if not draining:
            self.save(draining_at=now)
            return "draining"
        if now - draining < DRAIN_S:
            return "draining"
        self.stop()
        self.save(started_at=0, ready_at=0, draining_at=0)
        print(json.dumps({"event": "sleep", "server": self.name}))
        return "stopping"

    # -- the page -------------------------------------------------------------------------------

    def visit(self, event):
        headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
        method, asked = event.get("httpMethod", "GET"), headers.get("x-ondemand", "")
        if asked == "wake" and method == "POST" and not BOTS.search(headers.get("user-agent") or "bot"):
            return self._status(self.wake("visit"))
        if asked:
            at, last = self._cached  # many open pages ask; one look every few seconds is enough
            return self._status(last if last and self.now() - at < 4 else self.reconcile())
        if "text/html" not in headers.get("accept", ""):
            return self._json(503, {"error": "asleep", "message": f"{self.title} is asleep. Open it in a browser to "
                                                                  "start it, or use its waker."})
        page = PAGE.replace("@TITLE@", html.escape(self.title)).replace("@USUAL@", str(self.typical_s)).replace(
            "@SENT@", "false" if method in ("GET", "HEAD") else "true")
        return self._answer(503, page, "text/html; charset=utf-8", {"Retry-After": "60"})

    def _status(self, status):
        return self._json(200, {k: status[k] for k in PUBLIC})

    def _json(self, status, body):
        return self._answer(status, json.dumps(body), "application/json", {})

    def _answer(self, status, body, kind, more):
        words = {200: "200 OK", 503: "503 Service Unavailable"}[status]
        return {"statusCode": status, "statusDescription": words,
                "isBase64Encoded": False, "body": body,
                "headers": {"Content-Type": kind, "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow",
                            "X-Ondemand": "waker", **more}}

    def invoke(self, event):
        action, by = event.get("action", "tick"), str(event.get("by") or "unnamed")[:80]
        if action == "tick":
            result = self.reconcile()
            if result["problem"]:
                raise RuntimeError(result["problem"])
            return result
        if action == "wake":
            return self.wake(by)
        if action == "hold":
            return self.hold(by, int(event.get("minutes", 60)))
        if action == "release":
            return self.release(by)
        if action == "status":
            return self.reconcile()
        raise ValueError(f"unknown action {action!r}")


# 503, so a crawler or a program never takes this page for the server's own. The wake is a separate POST
# that only a visible page's script sends: fetching the page, as crawlers and link previews do, wakes nothing.
PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow"><title>Starting @TITLE@</title>
<style>
:root{color-scheme:light dark;--bg:#f7f8fa;--ink:#1b2430;--soft:#526070;--line:#d5dbe3;--bar:#3559c7}
@media(prefers-color-scheme:dark){:root{--bg:#12161c;--ink:#edf1f6;--soft:#a8b3c1;--line:#333d4a;--bar:#8ba6ff}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink);
font:17px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{width:min(30rem,100% - 3rem);padding:2rem 0}h1{font-size:1.6rem;line-height:1.25;margin:0 0 .75rem}
p{margin:0 0 1rem}.soft{color:var(--soft)}progress{width:100%;height:.6rem;accent-color:var(--bar);
margin:.25rem 0 .75rem}
button{font:inherit;padding:.6rem 1.1rem;border-radius:.4rem;
border:1px solid var(--ink);background:none;color:inherit;cursor:pointer}
</style></head><body><main>
<h1>@TITLE@ <span id="is">is starting</span></h1>
<p>It sleeps when nobody is using it. <span id="usual"></span></p>
<progress id="bar" max="100" value="0" aria-label="Starting"></progress>
<p id="now" role="status">Waking it up…</p>
<p class="soft" id="keep">Keep this page open. It takes you there when it's ready.</p>
<noscript><p>This page needs JavaScript to start the server.</p></noscript>
</main><script>
(function(){
var usual=@USUAL@,sent=@SENT@,began=Date.now(),before=0,misses=0,$=function(i){return document.getElementById(i)};
function mins(s){var m=Math.max(1,Math.round(s/60));return m===1?"a minute":m+" minutes"}
function say(t){if($("now").textContent!==t)$("now").textContent=t}
function draw(){var s=before+(Date.now()-began)/1000;
$("usual").textContent="Starting usually takes about "+mins(usual)+".";
$("bar").value=Math.min(95,95*s/usual);return s}
function done(){$("bar").value=100;
if(!sent){say("Ready. Opening it now.");location.reload();return}
$("is").textContent="is ready";$("keep").remove();say("What you sent did not go through while it was asleep.");
var b=document.createElement("button");b.textContent="Send it again";b.onclick=function(){location.reload()};
$("now").after(b)}
function ask(what){return fetch(location.href,{method:what==="wake"?"POST":"GET",cache:"no-store",redirect:"manual",
headers:{"X-Ondemand":what}}).then(function(r){
if(r.headers.get("X-Ondemand")!=="waker")return r.status>=500?null:"server";return r.json()})}
function step(what){ask(what).then(function(a){misses=0;
if(a==="server")return done();
if(a){usual=a.usual_s||usual;if(a.for_s){before=a.for_s;began=Date.now()}
var s=draw();say(a.ready?"Almost there.":s>usual*1.5?"This is taking longer than usual. It is still starting."
:"Starting. "+(s<60?"Less than a minute":mins(s))+" so far.");
if(a.state==="asleep"||a.state==="draining")return setTimeout(step,3000,"wake")}
setTimeout(step,5000,"status")},function(){
if(++misses>2)say("Can't reach the server from here. Check your connection; this page keeps trying.");
setTimeout(step,5000,"status")})}
function go(){if(document.visibilityState==="visible"){
document.removeEventListener("visibilitychange",go);step("wake")}}
draw();document.addEventListener("visibilitychange",go);go();
})();
</script></body></html>"""

_waker = None


def handler(event, context):
    global _waker
    _waker = _waker or Waker(os.environ)
    if "elb" in (event.get("requestContext") or {}):
        return _waker.visit(event)
    return _waker.invoke(event)
