# Claude for host sites (`/api/sites/anthropic`)

A host site that calls Claude itself (a review, a classification, its own streaming assistant)
calls it through canopy instead of holding an Anthropic key. This is Anthropic's API, not one of
canopy's: the site uses Anthropic's SDK, model ids and documentation.

```python
import anthropic
from canopy_sdk import claude

client = anthropic.Anthropic(**claude.client_options(host_config))   # or AsyncAnthropic
client.messages.create(model="claude-sonnet-5-6", max_tokens=1024, messages=[...])
```

The wire for a site that is not in Python is in the docstring of `sdk/python/src/canopy_sdk/claude.py`.
Code: `apps/host_grants/site_claude.py` (the rules are its module docstring).

## Rules

- **Nothing is translated.** Body, query, `anthropic-*` headers, status, error body, rate-limit headers and
  the event stream cross as they are, and canopy does not parse a request. Don't add aliases, defaults or
  validation here: a new model or parameter must work the day Anthropic ships it.
- **The credential is swapped.** The site's signed token stops at canopy; canopy's key
  (`SITE_CLAUDE_API_KEY`) goes upstream and never comes back.
- **Off by default, per site.** `AppCredential.may_call_claude` is set by a canopy superuser
  (`PATCH /api/workspaces/{slug}/host-sites/{id}`), because canopy pays, and is cleared when the site's
  signing keys or key URL change. It is read on every call, so turning it off is immediate.
- **Only calls that keep nothing** (`site_claude.ENDPOINTS`): messages, token counts, models. Files, message
  batches and the rest store objects under the KEY, so sites sharing canopy's key could read each other's.
  Serving one needs per-site ownership first.
- **Logged without content.** One `SiteClaudeCall` row per call that reached Anthropic: site, model, tokens
  (cache reads and writes apart), outcome. Never a prompt or an answer.
- **No limit of canopy's own.** Anthropic's rate limits and the spend limit on the key's Console workspace
  apply to all sites together. Give the key its own workspace there, with a limit.
- **Data terms are the key's.** What Anthropic retains is set on that key's organization; this path does not
  check it, unlike `canopy.ai.complete` ([app-ai.md](app-ai.md)).

## When it fails

canopy's own refusals have Anthropic's error shape, with a message that starts `canopy:`.

| Status | Means |
|---|---|
| 401 | the site's token: missing, expired, wrong key or wrong address |
| 403 | the site is not authorized |
| 404 | an endpoint that is not served |
| 503 | canopy holds no key, or Anthropic refused canopy's key (logged as an error) |
| 502 / 504 | Anthropic could not be reached, or was silent for 10 minutes |

## Setting it up

1. Put an Anthropic key in the `canopy-web/site-claude-api-key` secret and restart the service. The secret is
   born `PLACEHOLDER`, which reads as off. Make the key in one Console workspace: Anthropic answers 400 to a
   key scoped to the whole organization.
2. A superuser sets `may_call_claude` on the site.
3. The site installs `dimagi-canopy` 0.44 or later and builds its client as above, with no `api_key`:
   Anthropic's SDK would send that instead.
