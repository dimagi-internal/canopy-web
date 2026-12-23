# A product's problems: its errors, on canopy

A product tells canopy which kinds of error it has; canopy keeps one record per problem and gives a new one to the agent
responsible for the product. canopy's own code is the first product to do it. Connecting one:
[connecting-a-product.md](connecting-a-product.md) § 5. Code: `apps/products/problems.py` (the store),
`problem_work.py` (who works on it), `own_errors.py` (canopy itself), `canopy_sdk/errors.py` (the client, and the contract
both sides check).

## What is sent, and what never is

Every five minutes, errors or not: per kind of error its class, the product's own file and function it happened in, how
often, first and last seen, the code path of the latest time (file, function, line), the release, a request id, and a
product area when the product names one; and whether the process serves the site or works in the background (`source`:
`web`, `worker`, or left out). `canopy_sdk.errors.check_report` is the whole contract. Any other field, or a
value that does not look like a class, a path or a name, refuses the report.

**Never:** the exception's message, the log line, local variables, the request, who made it. Code outside the product, its
libraries and Python (rules a customer uploaded, say) is `other`, unnamed.

The client counts every line logged at ERROR or above, in any thread or background job, with the exception being handled
at that moment. So an error that was caught, logged and survived is seen; that is most of what goes unnoticed. Being
refused (404, 403, a bad request) is not a problem; an upstream service refusing the product is.

## One record per problem

`ProductProblem` is keyed on (class, own file, own function). The line and the release are not in the key: a problem does
not become a new one because code above it moved. No occurrence is stored; `days` counts each day of the last 30 weeks
(the page shows 30 days), and `ErrorFeed.quiet_days` names the days the product stopped reporting for part of, whose
counts are not whole.

| Work is started when | |
|---|---|
| **new** | canopy has not seen it |
| **returned** | it was marked fixed and happened again. Marked fixed *in the next release*, the running release only counts |
| **jumped** | it is ignored, and today it happened over 100 times and over 10 times its usual day |

Everything else only counts. A report sent twice (`report_id`) counts once. Times are clamped to canopy's clock.

## Who works on it

`Product.responder`, else the fleet's debugger agent; only an agent of the product's organisation, else nobody, and the
problem waits on the page and in its managers' alerts. Each problem has one `FailureInvestigation`
(`normalized_note` `product-problem:<id>`), kept through every return, and that investigation's `turn_failure` alert. The
agent holds it and nobody is told; it ends it with `resolve_failure_investigation` (naming a `pr` or `fix_commit` means
fixed in the next release) or `hand_off_failure_investigation`, the one time a person hears.

**Brakes** (`problem_work.blocked`): one turn carries everything waiting, up to 20 problems; turns of a product are 30
minutes apart, at most 3 for one release and 4 a day. The rest is `held` and rides in the next turn. They are separate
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
is handed to `problems.ingest` in the process rather than over HTTP, and checked the same. So its page is
marked `built_in` and offers nothing to connect. The runner on each machine and the CLI do not report their errors. An MCP call canopy refuses
(a 4xx, a scope, a rate limit) raises `apps/mcp/refusals.py::Refusal`, logged as a warning, so it is not counted; a plain
`ToolError` is.

## Left out on purpose

Stored individual errors, messages, browser errors, performance tracing, custom alert rules, and importing from another
error tracker.
