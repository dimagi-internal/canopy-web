# A product's problems: its errors, on canopy

A product tells canopy which kinds of error it has; canopy keeps one record per problem and gives a new one to the agent
responsible for the product. canopy's own code is the first product to do it. Connecting one:
[connecting-a-product.md](connecting-a-product.md) § 5. Code: `apps/products/problem_work.py` (the way
in: a report, a decision, the timer, and who works on it), `problems.py` (the store; it imports nothing above it),
`problem_prompt.py` (what the agent is told), `own_errors.py` (canopy's server) and `runner_errors.py` (canopy's runners),
`canopy_sdk/errors.py` (the client, and the contract both sides check).

## What is sent, and what never is

Every five minutes, errors or not: per kind of error its class, the product's own file and function it happened in, how
often, first and last seen, the code path of the latest time (file, function, line), the release, a request id, and a
product area when the product names one; and what the process is (`source`: `web` serves the site, `worker` works in the
background, `installed` is a copy on somebody's own machine, or left out). `canopy_sdk.errors.check_report` is the whole
contract. Any other field, or a value that does not look like a class, a path or a name, refuses the report.

**Never:** the exception's message, the log line, local variables, the request, who made it. Code outside the product, its
libraries and Python (rules a customer uploaded, say) is `other`, unnamed.

The client counts every line logged at ERROR or above, in any thread or background job, with the exception being handled
at that moment. So an error that was caught, logged and survived is seen; that is most of what goes unnoticed. Being
refused (404, 403, a bad request) is not a problem; an upstream service refusing the product is.

In Django, a 5xx a view returned without raising is `HTTP503` (its status) at that view, with the request's id. A 500 that
a caught exception became is only that exception, matched by request id.

## One record per problem

`ProductProblem` is keyed on (class, own file, own function). The line and the release are not in the key: a problem does
not become a new one because code above it moved. No occurrence is stored; `days` counts each day of the last 30 weeks
(the API gives 30 days, the page draws the last 14), and `ErrorFeed.quiet_days` names the days the product stopped reporting for part of, whose
counts are not whole.

| Work is started when | |
|---|---|
| **new** | canopy has not seen it |
| **returned** | it was marked fixed and happened again. Marked fixed *in the next release*, the running release only counts |
| **jumped** | it is ignored, and today it happened over 100 times and over 10 times its usual day |

An error seen **once** in a background worker or an installed copy, where nobody waits on a request, is recorded and held
by its agent but starts no turn of its own (`problem_work.SEEN_ONCE`). A second time does, in the same release or a later
one, within the five minutes of the timer; so does anything else of the product's that needs a turn, and it rides along.
Otherwise it is in the agent's next batched turn on its waiting alerts (`apps/harness/alert_work.py`: after 2 hours, at
most every 12). An error on the website, or from a product that does not say where it happened, starts a turn at once.

Everything else only counts. A report sent twice (`report_id`) counts once. Times are clamped to canopy's clock. Reports
of one product are counted one at a time (its `ErrorFeed` row is locked), so none is lost and none undoes a decision.

**Fixed in the next release.** Two releases run at once while one replaces the other, so the release a problem comes back
in proves nothing by being a different one. `ErrorFeed.releases` holds when each was first heard from: only one first
heard from after the fix was made can have it. A fix that is not out after 7 days (`problems.RELEASE_WAIT`) is no longer
waited for, and the problem is open again.

**Room.** A product has at most 2,000 problems (`problems.MOST_PROBLEMS`). A new one past that takes the place of the
fixed one that last happened longest ago; when none is fixed it is not kept, and the answer to the report (`not_kept`) and the page (`full`) say
so.

## After a deploy

`GET /api/products/{slug}/problems?since_release=<commit>` answers "what is wrong since this release": every problem that
happened since it was first heard from, of any status, with `new_since_release` for those it or a later release brought
(`problems.is_new_since`): an error of the release before that arrives late is not new. A release canopy has not heard from is 409 `release_not_heard`, never an empty list, and
`since.running` says whether it is what the site runs now. A commit that was never a release itself but went out inside one
is answered since the first release heard from that holds it, with `since.for_commit` the commit asked with and
`since.running` whether what runs now holds it (`apps/products/release_commits.py`: GitHub's public list of the live
release's last 200 commits, for canopy itself or a product whose `repos` names one as `owner/name`). Where that cannot be
known it is the same 409, which names the live release. Same readers and same fields as the list without it.

## Who works on it

`Product.responder`, else the agent its organisation named for failures (`harness.RepairAgent`); only an agent of the product's organisation, else nobody, and the
problem waits on the page and in its managers' alerts. Each problem has one `FailureInvestigation`
(`normalized_note` `product-problem:<id>`), kept through every return, and that investigation's `turn_failure` alert. The
agent holds it and nobody is told; it ends it with `resolve_failure_investigation` (naming a `pr` or `fix_commit` means
fixed in the next release) or `hand_off_failure_investigation`, the one time a person hears. With neither it says in
`could_repeat` what could set the error off again (its own check of the product, say), and only "" is taken: what can
repeat needs a change in the product, or to be ignored (`problem_work.quieting`). The alert's "It is fixed" and
the page's `fixed` do not ask, so an agent is refused both and sent to this one.

The prompt also names what that agent already has running on the product's repositories, with the pull requests canopy
saw it open, so one fault is not fixed twice (`apps/canopy_sessions/work_under_way.py`; a failed turn's prompt has the
same). Only the agent's own work, and only ids, times and pull request numbers: never a title, a branch or a word.

**Brakes** (`problem_work.blocked`): one turn carries everything waiting, up to 20 problems; turns of a product are 30
minutes apart, and at most 4 a day; a product that stopped reporting does not wait for tomorrow behind them. The rest is `held` and rides in the next turn. They are separate
from the failed-turn caps, so a bad release cannot stop failed turns being looked at. After two looks a problem that
returns goes to a person, as does one whose turn ended a day ago with nothing said.

## Silence

`problems.state_of`: `never` (no report yet), `reporting`, or `stopped` (none for 30 minutes). `stopped` is a problem of
its own, given to the agent like any other and closed by the next report. canopy judges nobody until it has itself been
up for 30 minutes. A test error (`canopy_test_error`) sets `last_test_at` only: it neither makes a problem nor counts as
the product being alive.

A part can stop alone. `ErrorFeed.parts` holds when each `source` last reported, and one that has been quiet as long while
the product still reports is a problem of its own ("its background worker stopped reporting"), closed by that part's next
report (`problems.parts_of`). When everything is quiet, only the product is. After that ends, each part has 30 minutes to be
heard from (`resumed_at`). A part taken away on purpose is ignored on the page once.

Not seen: a worker process that is up but whose jobs hang, one of several workers dying, and a separate scheduler
(`celery beat`), which sends no `source`.

## canopy's own

On in production (`CANOPY_REPORT_ERRORS`), release `CANOPY_RELEASE` (the commit, set when the image is built). The report
is handed to `problem_work.ingest` in the process rather than over HTTP, and checked the same. Which product is canopy's own is
`Product.built_in`, never its name; its page offers nothing to connect. An MCP call canopy refuses
(a 4xx, a scope, a rate limit) raises `apps/mcp/refusals.py::Refusal`, logged as a warning, so it is not counted; a plain
`ToolError` is. A site tool's refusal (no permission from the person, off the page) is one too; the codes in
`apps/mcp/tools/site.py::FAULTS` (the site did not answer, canopy has no key) are counted.

**Its runners** report through the same client (`canopy_runner/error_report.py`, `runner/ec2/cloud_runner.py`), each with the
runner identity it already has: `POST /api/harness/runners/{id}/errors` (`apps/products/runner_errors.py`). The release is
the commit the runner was built from. They are `installed` copies: many, on people's own machines, switched off at night. So
their errors count and get an agent like any other, and their silence means nothing (canopy shows a runner that is away on
its own page). A runner that is behind the release canopy expects of it is `outdated`: a fixed problem in it only counts,
because the fix has not reached that machine. canopy does not record which runner an error came from. A Claude login that
is out of usage or signed out (`canopy_acp.CredentialRefused`) is not counted: the runner moves to its next login, and the
runner's page shows the refused one. The CLI does not report.

## Left out on purpose

Stored individual errors, messages, browser errors, performance tracing, custom alert rules, and importing from another
error tracker.
