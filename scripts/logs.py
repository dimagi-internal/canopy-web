#!/usr/bin/env python3
"""Read canopy-web's production logs: one command per question. What is logged and why:
docs/architecture/logging.md.

    scripts/logs.py errors                    what broke, grouped, most often first
    scripts/logs.py refused [--where TEXT]    refused requests: route, status, who, which field
    scripts/logs.py slow [--where TEXT]       slow routes by total time, with their queries
    scripts/logs.py request <request id>      every line of one request
    scripts/logs.py runner <name>             warnings a runner sent, and its refused requests
    scripts/logs.py broker [<name>]           what machines' root brokers did and refused; the name of
                                              a runner, an agent or a turn's id
    scripts/logs.py volume                    which logger writes how much

`--hours 24` sets how far back, `--where` keeps lines holding a text, `--query` prints the
Logs Insights query instead of running it. Reads only; needs AWS credentials that may query
the log group (`--profile`, or the usual AWS variables); with none, or a profile this machine
lacks, it uses the `labs-read` profile and says so. A query over a day takes seconds and
costs well under a cent."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time

LOG_GROUP = "/ecs/labs-jj-canopy-web"
REGION = "us-east-1"
WAIT_SECONDS = 90
#: The read-only profile `canopy aws profile` writes, tried when the one asked for is not here.
READ_PROFILE = "labs-read"
_NO_KEYS = re.compile(r"config profile .* could not be found|Unable to locate credentials")
#: What may be put inside a query: enough for an id, a route, a runner's name, never a quote.
_SAFE = re.compile(r"^[\w .:/<>@{}-]{1,200}$")


def queries(what: str, name: str = "", where: str = "") -> list[tuple[str, str]]:
    """(heading, Logs Insights query) for a question."""
    for text in (name, where):
        if text and not _SAFE.match(text):
            raise SystemExit(f"cannot search for {text!r}: letters, digits and . : / < > @ {{ }} - only")
    also = f' and @message like "{where}"' if where else ""
    runner_key = f"runner_key:{name}"
    return {
        "errors": [("errors, most often first",
            f'filter severity in ["ERROR", "CRITICAL"]{also} | stats count(*) as n, max(@timestamp) as last, '
            "latest(message) as said, latest(request_id) as a_request by logger, module | sort n desc | limit 30")],
        "refused": [("refused requests",
            f'filter logger = "django.request" and severity = "WARNING"{also} | stats count(*) as n, '
            "max(@timestamp) as last, latest(request_id) as a_request "
            "by request, status_code, refusal, credential, user_id, client | sort n desc | limit 40")],
        "slow": [("slow requests, by total time",
            f'filter logger = "canopy.slow_requests" and ispresent(ms){also} | stats count(*) as n, sum(ms) as total_ms, '
            "avg(ms) as avg_ms, pct(ms, 95) as p95_ms, avg(db_queries) as queries, avg(db_ms) as in_db_ms, "
            "avg(cpu_ms) as on_cpu_ms by request | sort total_ms desc | limit 30")],
        "request": [(f"request {name}",
            f'filter request_id = "{name}" | fields @timestamp, severity, logger, message, exc_info '
            "| sort @timestamp asc | limit 200")],
        "runner": [(f"what {name} warned of",
            f'filter logger = "canopy.runner" and runner = "{name}"{also} | stats sum(count) as n, max(@timestamp) as last '
            "by where, message, error | sort last desc | limit 50"),
            (f"what canopy refused {name}",
            f'filter logger = "django.request" and credential = "{runner_key}"{also} | stats count(*) as n, '
            "max(@timestamp) as last by request, status_code, refusal | sort n desc | limit 30")],
        "broker": [("what the root brokers did and refused",
            'filter logger = "canopy.broker"'
            + (f' and (caller = "{name}" or agent = "{name}" or turn = "{name}")' if name else "")
            + f"{also} | stats sum(count) as n, max(@timestamp) as last "
            "by broker, outcome, caller, op, role, agent, turn, claimed, why | sort last desc | limit 100")],
        "volume": [("lines and characters per logger",
            f'filter ispresent(@message){also} | stats count(*) as n, sum(strlen(@message)) as chars by logger, severity '
            "| sort chars desc | limit 40")],
    }[what]


class NoKeys(Exception):
    """This machine lacks the AWS profile asked for, or has no AWS credentials at all."""


def _aws(profile: str, *args: str) -> dict:
    cmd = ["aws", "logs", *args, "--region", REGION, "--output", "json", *(["--profile", profile] if profile else [])]
    done = subprocess.run(cmd, capture_output=True, text=True)
    if done.returncode and _NO_KEYS.search(done.stderr):
        raise NoKeys(done.stderr.strip()[-400:])
    if done.returncode:
        raise SystemExit(f"AWS said no: {done.stderr.strip()[-400:]}")
    return json.loads(done.stdout or "{}")


def ask(query: str, hours: float, profile: str) -> list[dict]:
    now = int(time.time())
    qid = _aws(profile, "start-query", "--log-group-name", LOG_GROUP, "--start-time", str(int(now - hours * 3600)),
               "--end-time", str(now), "--query-string", query)["queryId"]
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        answer = _aws(profile, "get-query-results", "--query-id", qid)
        if answer["status"] == "Complete":
            return [{f["field"]: f["value"] for f in row if f["field"] != "@ptr"} for row in answer["results"]]
        if answer["status"] not in ("Scheduled", "Running"):
            raise SystemExit(f"the query ended as {answer['status']}")
        time.sleep(1)
    raise SystemExit(f"no answer in {WAIT_SECONDS}s; ask for fewer hours")


def ask_with_fallback(query: str, hours: float, profile: str) -> tuple[list[dict], str]:
    """(rows, the profile that read them). A machine a conversation moved to lacks profiles made by hand."""
    try:
        return ask(query, hours, profile), profile
    except NoKeys as exc:
        missing = f"no AWS profile {profile!r} on this machine" if profile else "no AWS credentials here"
        if profile != READ_PROFILE:
            try:
                rows = ask(query, hours, READ_PROFILE)
            except NoKeys:
                pass
            else:
                print(f"{missing}; read with {READ_PROFILE!r} instead", file=sys.stderr)
                return rows, READ_PROFILE
        raise SystemExit(f"{missing}. If you may read the logs, run `canopy aws profile --role {READ_PROFILE}` "
                         "once, then this again") from exc


def show(rows: list[dict]) -> str:
    """One `field=value` line per row: every column named, and nothing cut without a sign."""
    out = []
    for row in rows:
        cells = []
        for field, value in row.items():
            value = value.strip()
            if re.fullmatch(r"\d+\.\d+", value):
                value = f"{float(value):.0f}"
            limit = 4000 if field == "exc_info" else 300
            cells.append(f"{field.lstrip('@')}={value[:limit]}{'…' if len(value) > limit else ''}")
        out.append("  ".join(cells))
    return "\n".join(out) or "(nothing)"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["errors", "refused", "slow", "request", "runner", "broker", "volume"])
    p.add_argument("name", nargs="?", default="", help="the request id, or the runner's name; for broker, see above")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--where", default="")
    p.add_argument("--profile", default="")
    p.add_argument("--query", action="store_true", help="print the query, run nothing")
    a = p.parse_args(argv)
    if a.what in ("request", "runner") and not a.name:
        p.error(f"{a.what} needs a name")
    profile = a.profile
    for heading, query in queries(a.what, a.name, a.where):
        print(f"== {heading}, last {a.hours:g}h")
        if a.query:
            print(query)
            continue
        rows, profile = ask_with_fallback(query, a.hours, profile)
        print(show(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
