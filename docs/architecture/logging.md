# Logs: what is written, and how to read it

canopy-web writes one JSON object per line to stdout; CloudWatch keeps it 30 days
(`/ecs/labs-jj-canopy-web`). Configured in `config/settings/production.py`; locally the same
lines are plain text (`base.py`).

## Reading them

What went wrong since a deploy needs no AWS login: [product-problems.md](product-problems.md) § After a deploy (which
errors and where in the code, never what one said). For the lines themselves:

`scripts/logs.py` has a command per question. It needs AWS credentials that may query the group.
An agent that holds the `labs-read` role runs `canopy aws profile --role labs-read` once per machine (a conversation
that moved is on a new one); the script then finds that profile by itself, also when `--profile` names one this machine lacks.

| Question | Command |
|---|---|
| What broke? | `scripts/logs.py errors` |
| Who is being refused, on which route and field? | `scripts/logs.py refused [--where /heartbeat]` |
| What is slow, and is it the database? | `scripts/logs.py slow` |
| What happened in this one request? | `scripts/logs.py request <X-Request-Id>` |
| Why does this runner misbehave? | `scripts/logs.py runner <name>` |
| What did a machine's root brokers do or refuse? | `scripts/logs.py broker [<runner, agent or turn id>]` |
| Which logger writes the most? | `scripts/logs.py volume` |

A response carries `X-Request-Id`, and a caller may send its own. A request refused for its token has none: it is
answered before the id is made (`BearerTokenAuthMiddleware` runs before `RequestContextMiddleware`). Add `--query` to print the
Logs Insights query and change it by hand. What happened to a *turn* or a *session* is not in
these logs: it is on the turn's page (its ledger) and in `/api/events/`.

**From a turn to its log lines.** A row of the MCP call log (`MCPAuditLog`, `GET /api/events/mcp-calls`) and a sent
mail (`MailMessage`) hold a `turn_id` and a `request_id`; `scripts/logs.py request <request_id>` then prints that
request's lines. The turn is the one the request's credential was issued for (`harness.turn_asker.turn_id_of`), never a
header's claim, and blank for a credential that belongs to no turn. `parent_turn` on a line is what the caller said,
unless its credential names a turn.

## What a machine's runner warned of

A cloud machine is replaced about daily and its journal goes with it, so a runner also sends its
warnings to canopy-web with the call it makes every minute (`POST /runners/{id}/machine-samples`),
and canopy-web writes them here as `canopy.runner`: `runner`, `where` (file and line), `message`,
`error` (the exception's class) and `count` (how often since the last send).

Only the runner's own fixed words are sent, with a plain name or id filled in; what an error said
shows as `{exc}`. The whole text is in the machine's journal while it lives
(`journalctl -u canopy-runner -p warning`). A person's computer and a machine for sensitive data
send nothing. In `runner/ec2/cloud_runner.py`, `_log` takes a line that names a
fault in plain words (`failed`, `could not`, `REFUSED`, `NOT run`: `_WENT_WRONG`) for a warning; pass `level=` for a
fault said any other way, and `level="info"` for one of those words on a line that repeats while nothing is wrong.

A runner's calls that add to a turn (its start, events, transcript and live text) name it, so a warning about one has
its `parent_turn`. Its other calls name none: canopy-web takes the turn a request names as the one that *asked* for
whatever the request creates (`apps/harness/provenance.py`).

## What a machine's root brokers did

`kms_broker.py`, `aws_broker.py`, `turn_broker.py` and `job_broker.py` write one `record {...}` line to the journal for
each thing they did for a caller (`used`), would not do (`refused`) or could not (`failed`). Every minute root reads those
lines and sends them, counted, with the call that fetches its egress settings (`POST …/runners/box-egress`, proved by the
machine's own role), so neither the caller nor its runner has a hand in it. canopy-web writes them as `canopy.broker`:
`used` at INFO, the others at WARNING.

| Field | Whose word |
|---|---|
| `machine` `broker` `outcome` `caller` (a runner, or the machine's user) | canopy-web's, root's and the kernel's |
| `turn` from the AWS broker | the kernel's: the unit the caller runs in. Empty when a turn runs as its runner's own user |
| `turn` and `agent` from the turn and job brokers | the runner's: listed in `claimed` |
| `agent` and `role` from the AWS broker | checked when `used`, else listed in `claimed` |
| `op` `why` `count` `first_at` `last_at` | the broker's. `why` stops before the first quoted value; the whole sentence is in the journal (`journalctl -u canopy-aws-broker`) |

A runner uses its KMS key as itself, for all its turns, so the KMS broker names no turn. Not recorded: a `status`, a read
of a key's public half, and a connection turned away because too many were open. A machine for sensitive data sends none.

## What a line holds

| Field | On | Meaning |
|---|---|---|
| `timestamp` `severity` `logger` `module` `message` | every line | |
| `request_id` | every line written during, or about, a request | the join between lines |
| `user_id` `credential` `client` `mcp_tool` `parent_turn` | WARNING and up, in a request | who called: `credential` is `runner_key:<runner>`, else kind and id; `client` is what the caller calls itself (a claim) |
| `request` `status_code` | refused, failed and slow requests | method and route template |
| `refusal` | refused API requests | the problem type, or the fields that failed and how (`health.checks:too_long`) |
| `ms` `db_queries` `db_ms` `cpu_ms` | `canopy.slow_requests` | how long, and on what (`apps/common/request_timing.py`) |
| `exc_info` | a caught or unhandled exception | the traceback; the middle of a very long one is left out, because CloudWatch cuts a line at 16 KB |

## Which level

- **ERROR**: canopy failed and somebody should look. `logger.exception` inside an `except`.
- **WARNING**: something was refused, dropped, retried or slow; it needs looking at if it repeats.
- **INFO**: a record worth keeping of something that went right (`canopy.provenance`: who created a
  turn), or a measurement (`canopy.db_stats`).
- **DEBUG**: off in production.

Libraries that write a line per call (httpx, dulwich, the MCP server) are held at WARNING. An MCP
tool that said no is a WARNING (`fastmcp`), one that crashed an ERROR.

## Rules for a new line

1. **Never** a client address, a concrete path, a query string, a credential, or anything a person
   wrote. A path is a route template (`log_redact.path_template`).
   `tests/test_logs_carry_no_request_detail.py` pins the first three.
2. Pass values as arguments (`logger.warning("… %s", x)`), never an f-string; put a number somebody
   will sort on in `extra=`.
3. On a path that runs every few seconds, say it once a period: `apps/common/log_every.due`.
4. Do not log what a caller already sees and nobody else needs, or both the raise and the catch.
5. `deploy/aws/post_deploy_watch.py` matches words in these lines to roll back a bad release, and
   `deploy/aws/canopy-web-alarms.cfn.yaml` counts some of them: search both before rewording one.
