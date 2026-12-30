# Claude for host sites (`/api/sites/anthropic`)

A host site that calls Claude itself (a review, a classification, its own streaming assistant)
calls it through canopy, on the Claude subscriptions canopy's runners are signed in with. This is
Anthropic's Messages API, not one of canopy's: the site uses Anthropic's SDK, model ids and
documentation. It names no agent and needs no page, tools or conversation.

```python
import anthropic
from canopy_sdk import claude

client = anthropic.Anthropic(**claude.client_options(host_config))   # or AsyncAnthropic
client.messages.create(model="claude-sonnet-5-6", max_tokens=1024, messages=[...])
```

The wire for a site that is not in Python is in the docstring of `sdk/python/src/canopy_sdk/claude.py`.

## How a call is answered

1. `apps/host_grants/site_claude.py` checks the site's signed token and that the site is authorized.
2. `apps/harness/model_calls.py` offers the call to the online cloud runners in the runner order of the
   site's workspace (its nearest ancestor's, when it has none), over their control channel. The frame carries an id only. The first with room takes it.
   A full runner lets the offer go by, so a waiting call is offered again every `OFFER_AGAIN_SECONDS`.
3. The runner (`cloud_runner._serve_site_call`) has Claude Code make the call
   (`runner/canopy_acp/canopy_acp/model_call.py`): signed in as for any turn, with no agent, tool, plugin
   or saved session.
4. Anthropic's own events come back in numbered parts and go to the site as they arrive, or as one message.

To answer calls some other way, replace `model_calls.answer`; nothing before it knows about runners.

## Rules

- **The request is a body, never a prompt.** It reaches Claude Code as `CLAUDE_CODE_EXTRA_BODY`. As a
  prompt, `@/path` in a site's text would be replaced by that file off the runner, and sent.
- **Claude Code makes the call.** canopy never reads a login's token to call Anthropic itself.
- **Never an API key.** `_site_call_logins` leaves out every API key on a runner. A capped login hands over
  to the runner's next one; with none left the site gets a 429.
- **Nothing is translated or defaulted.** A new parameter must work the day Claude Code's API does. A field
  that could not be honoured is refused with a 400 (`site_claude.REFUSED`), never dropped.
- **Off by default, per site.** `AppCredential.may_call_claude` is set by a canopy superuser
  (`PATCH /api/workspaces/{slug}/host-sites/{id}`), because the calls spend the usage agents run on. It is
  cleared when the site's signing keys or Signing keys URL change, and read on every call.
- **A runner that restarts finishes its calls first** (`_drain_site_calls`), for `HANDOFF_FINISH_WAIT_SECONDS`
  on an update or refresh. One still running then is told to ask again.
- **Agents come first.** A runner answers at most `SITE_CALLS_MAX` of these at once (0 turns it off there),
  beside its turns. The plan's usage itself is shared: nothing holds a part of it back for agents.
- **Counted as usage.** Each answered call also writes a `UsageRecord` for the site ([analytics.md](analytics.md) § Usage
  and metering).
- **Logged without content.** One `SiteClaudeCall` row per call offered to a runner: site, model, tokens,
  outcome. The request waits in the cache for `OFFER_SECONDS` at most, and on the runner in a private
  temporary folder until the call ends.
- **canopy does not check what a site sends.** Nothing in the API stops a site sending personal data or
  real photos. The people who build the site must know this and keep them out: these calls run on
  subscription logins, under the subscription's data terms, not an API key's. A sensitive-data runner is
  never asked, since those run on an API key.

## Not mirrored

| | |
|---|---|
| Endpoints | only `POST /v1/messages`. Token counts, models, files and batches are a 404 |
| `system` | follows two lines Claude Code always sends (its version, and that Claude is an agent on its SDK). Blocks are joined into one text, and their `cache_control` is Claude Code's |
| `metadata` | Claude Code's own is sent |
| `speed`, `service_tier`, `container`, `thread` | refused |
| Size | 2 MB, JSON escaping included, against Anthropic's 32 MB. Shrink large photos first |
| `anthropic-version` | Claude Code's |
| Response headers | `request-id` is canopy's; there are no rate-limit headers |
| Effort | Claude Code's default for the model, when the site sets none |

## When it fails

Every error has Anthropic's shape, so its SDK raises its own exceptions and retries what it would.

| Status | Means |
|---|---|
| 400, 404 | the request, in Anthropic's words, or a field or endpoint not served here |
| 401 / 403 | the site's token is missing, expired, wrong key or wrong address / the site is not authorized |
| 413 | over the size above |
| 429 | every subscription login on the runner that took it is at its limit |
| 503 | no runner in the workspace's order is online, or its logins need a person |
| 529 | no runner had room within `OFFER_SECONDS`, the runner restarted before a long answer ended, or Anthropic is overloaded |
| 502 / 504 | the runner stopped reporting / no answer in 10 minutes |

A long answer should stream: a load balancer may close a request that is silent for a minute.

## Setting it up

1. The site's workspace, or one above it, has cloud runners in its runner order, on a release that has this.
2. A superuser turns on **Direct Claude calls** on the site in Settings → Host sites (`may_call_claude`).
3. The site installs `dimagi-canopy` 0.44 or later and builds its client as above, with no `api_key`:
   Anthropic's SDK would send that instead.
