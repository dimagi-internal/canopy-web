# Connecting a product

How any product, yours or a partner's, reports to canopy which parts of it people use. canopy's own rules about what it
holds and who may see it are in [products.md](products.md).

A product sends **counts per area per week**: requests, actions, people, sessions, errors. Never who, an id, an address
or a message: a report carrying any other field is refused whole. In return its owners see, in **Pulse › Products**, how
each area is used week by week, and canopy's learning can weigh what people say against what they do.

## 1. Add the product

An owner or admin of the workspace that owns it adds it in **Pulse › Products › Add a product** (`create_product`). Its
slug is fixed and unique across canopy.

## 2. Say who speaks for it

On the product's card, **How it reports**, choose one:

| | When | What canopy holds |
|---|---|---|
| **Host site** (preferred) | the product is, or can be, a site connected to canopy ([Settings › Host sites](host-sites.md)): it publishes a public key | only the public key. Nothing secret is handed over; the product rotates its key itself by publishing the next one |
| **Product key** (`cprk_…`) | anything else: a script, a hosted tool, a product with no site | a hash. The key is shown once; keep it in the product's own secrets, wherever it runs |

An agent can prepare the host site for you. It reads the site's Name and Signing keys URL from the site itself
(`discover_site` with its address; a workspace admin or owner, an agent with that role included), files the approval
`workspace.host_site.connect` (the workspace, those two and the product), and an owner of the workspace reads it and signs with a passkey. That
connects the site and links it to the product in one step.

A host site needs no agent, no page and no OAuth settings to report: its Name and its Signing keys URL (or a
pasted Public key) are enough, and the page asks for no more. The site must be registered in the product's own workspace. Unlinking a site, revoking it or
revoking a key stops it at once. Both credentials open the calls on this page, for that one product, and nothing else.

## 3. Send its areas

An area is a part a user would recognise; most products have 5 to 20. Send them once, and again when they change: canopy
applies the difference at once. `kind: foundation` marks one the others stand on (sign-in, an API), judged by whether it
works; leave it out for a feature. An owner or admin may change an area on the product's card, and their change stays.

```yaml
product: my-product
name: My product
areas:
  - key: reports            # kebab-case, stable: a retired key is never reused
    name: Reports
    description: Build and share a report.
    routes: [/reports/*]    # optional, as are code, docs, mcp_tools, events, agents
```

The lists say what grounds an area. A product whose source is private leaves `code` out.

## 4. Send each week

Once a week is over (weeks start on Monday, UTC), send it. Sending it again replaces ALL of it, so a retry or a backfill is
safe: name every area each time, with its zeros, because one left out loses its numbers for that week (a retired area
keeps them). A count older than the one canopy holds is refused.

In Python, `canopy_sdk.products` does all of it:

```python
from datetime import date, timedelta
from canopy_sdk.products import ProductClient

client = ProductClient("my-product", canopy_url="https://canopy.dimagi.com",
                       site_name="my-site", signing_key=PRIVATE_KEY_PEM, workspace="my-workspace")
# a site that already uses the SDK:   ProductClient.from_host(host_config, "my-product")
# with a product key instead:         ProductClient("my-product", canopy_url=..., key="cprk_...")

monday = date.today() - timedelta(days=date.today().weekday() + 7)   # the last whole week's Monday
client.send_areas(open("product-areas.yaml").read())
client.report_week(
    monday,
    {"reports": {"requests": 120, "actions": 14, "people": 9, "errors": 1,          # the area's totals
                 "by_actor": {"person": {"requests": 80}, "agent": {"requests": 40}}}},
    unmapped_requests=7,
    definitions={"requests": {"version": 1, "means": "Web requests by signed-in people, and agent tool calls."}})
client.areas()          # the areas canopy holds, live and retired
client.usage(weeks=4)   # the numbers as canopy holds them
```

In anything else, HTTPS calls under `https://canopy.dimagi.com/api/product/v1`:

| Call | Body |
|---|---|
| `POST /manifest` | `{"manifest": <the YAML text, or the object>}` |
| `POST /area-usage` | `{"product": "my-product", "week_start": "<Monday, YYYY-MM-DD>", "areas": [{"key": "reports", "metrics": {"requests": 120}}], "unmapped": {"requests": 7}}` |
| `POST /errors` | § 5 |
| `GET /areas` | |
| `GET /area-usage?weeks=4` | |

Four optional things in the `area-usage` body make the numbers worth comparing. Send them all if you can. A fifth, `items`,
is for an area that is a list people pick from (§ Items of an area):

| Field | What it says |
|---|---|
| `areas[].by_actor` | `{"person": {...}, "agent": {...}}`: how much of the area's `metrics` (its totals) was people using the product themselves, and how much was AI agents or other software calling it, one working for a person included. Any of `requests`, `actions`, `people`, `sessions`, `errors`, `views`; never more than the total. Leave out what you cannot tell apart |
| `definitions` | `{"requests": {"version": 1, "means": "..."}}`: what each metric counts in your product, in one line. Raise its `version` when the way you count changes, and canopy will not read that as a change in use |
| `generated_at` | when you counted (now, when left out). A week not over by then is held as partial. `"complete": false` says part of a finished week is missing |
| `areas_version` | which list of areas you counted with: the hex SHA-256 of the manifest's text (`manifest_version` in the SDK) |

`source` lists where you counted from (`["audit_trail"]`).

### Items of an area

When an area is a list people pick from (templates, reports, lessons), `areas[].items` says which of them get used:

```json
{"key": "templates", "metrics": {"requests": 120},
 "items": [{"key": "wide-table", "opened": 14, "stayed": 9, "blocked": 0},
           {"key": "two-page-letter", "opened": 0, "stayed": 0, "blocked": 0}]}
```

| Count | |
|---|---|
| `opened` | times it was opened |
| `stayed` | times someone was still there three minutes after opening it |
| `blocked` | times someone tried something there that is not allowed |

Each is a whole number of times, never of people. **Name every item each week, with its zeros**: an item or a count left out
(or an empty list) is not reported, which canopy never reads as zero, so an unused item shows only if you send its zeros. An
item needs at least one count. Its `key` is its name in your own list: kebab-case, at most 64 characters and 4 digits, never
an id, a person's name or anything someone typed. At most 200 items in an area and 1000 in a report. Any other field
refuses the whole report. In Python: `"templates": {"requests": 120, "items": {"wide-table": {"opened": 14}}}`.

`unknown` in the answer lists area keys canopy holds no area for: send them, then send the week again. The metrics are
`requests`, `actions`, `people`, `sessions`, `errors`, `error_classes` (class names to counts), `p95_ms`, `views` and
`top_share_pct` (the busiest person's share, never who). `requests`, `actions`, `errors` and `views` may be added up across
areas and weeks; `people` and `sessions` may not (the same person is in many), nor `p95_ms` or `top_share_pct`. `GET
/area-usage` says so for each metric (`metrics[].adds_up`), and in `reports` how each week was counted.

**With a product key**, send `Authorization: Bearer cprk_…`.

**Signing**, send `Authorization: Bearer <JWS>`: a compact JWS made for each request with the site's private key (RSA-4096
`PS256`, or `EdDSA` / `ES256`), header `typ` `canopy-product-request+jwt` and `kid`, claims:

| Claim | |
|---|---|
| `iss` | the site's name in canopy |
| `product` | the product's slug |
| `aud` | the URL called, without its query |
| `method` | `GET` or `POST` |
| `query_sha256` | hex SHA-256 of the query string exactly as sent, without its `?`; of nothing when there is none |
| `iat`, `exp` | at most 60 seconds apart |
| `jti` | unique: a request is used once |
| `body_sha256` | hex SHA-256 of the exact body sent; of nothing for a GET |
| `canopy_workspace` | the workspace the site is registered in (needed when two workspaces use one site name) |

## 5. Report its errors

canopy keeps one record per kind of error and gives a new one to the agent responsible for the product
([product-problems.md](product-problems.md)). **Pulse › Products › Problems** shows them. In Python, once as the process
starts, web server and background worker alike:

```python
from canopy_sdk.django import errors          # in your AppConfig.ready()
errors.install("my-product", release=settings.APP_RELEASE)

from canopy_sdk import errors                 # without Django
errors.install(client, release="4f2c1e9", root="/app")
```

It sees every line logged at ERROR or above and every unhandled exception, and sends a summary every five minutes from a
thread of its own. It never raises and never waits on the network in your code. `ignore=(SomeError,)` leaves a class out;
`request_id=` is a callable giving the current request's id. Then prove it: `python manage.py canopy_test_error` (or
`errors.send_test_error()`); the product's page says when it arrived.

In Django it also says whether the process is the web server or a Celery worker, so canopy notices when one stops and the
other does not. Elsewhere pass `source="web"` or `source="worker"`.

**A program people install** (a CLI, a desktop app, an agent on their machines) passes `source="installed"`, and names its
own packages, because it runs from `site-packages` where everything else is a library:

```python
errors.install(client, release=__version__, source="installed", packages=["my_tool"])
```

It then reports only when it has errors, and canopy concludes nothing from its silence: people close their laptops. Do not
ship a product key inside such a program. Give `install` a client of your own with one method, `report_errors(report)`, that
passes the report through your server, which knows the program already and posts it on. canopy's own runners work this way
([product-problems.md](product-problems.md) § canopy's own).

Anything else posts to `/errors` every five minutes, **with an empty `problems` when there were none**: a product that
stops reporting is shown as stopped, not healthy.

```json
{"product": "my-product", "report_id": "<32 hex characters, new each time, the same for a retry>", "release": "4f2c1e9",
 "source": "worker",
 "problems": [{"type": "vendor.AuthenticationError", "file": "reviews/ai.py", "function": "ask", "line": 42, "count": 60,
               "first_at": "2026-12-22T10:00:00Z", "last_at": "2026-12-22T10:04:00Z", "request_id": "req-81f2",
               "frames": [{"file": "reviews/ai.py", "function": "ask", "line": 42}]}]}
```

Any other field refuses the whole report: the message and the data stay with you.

## 6. Send its own mail

A product can send one message to one person, at once: a link to set a password, a confirmation. Not
newsletters, attachments or several people. An owner or admin of its workspace turns it on in canopy, under
**Settings › Email › Product mail** on the workspace's own domain, and names the address it sends from and its daily limit.

```python
client.mail_ready()       # {"ready": true, "code": "", "from_address": "games@example.org", ...}: sends nothing
client.send_mail("pat@example.org", "Set a new password", "Open this link: ...", idempotency_key="reset-81f2c0")
```

Or `POST /mail`, signed like every other call, with exactly these fields and, if you like, `html`; `GET /mail` checks the set-up:

```json
{"to": "pat@example.org", "subject": "Set a new password", "text": "Open this link: ...", "idempotency_key": "reset-81f2c0"}
```

The answer is `{"status": "sent", "duplicate": false, "sent_today": 1, "daily_limit": 50}`. **Use one `idempotency_key` per
message** (8 to 200 characters) and the same one when you retry, with a freshly signed request: it never sends twice for 30
days. The subject is one line of up to 200 characters and holds no link or code; the text is up to 10,000. canopy keeps no
copy of either, nor of the HTML.

**`html` is optional**: the same message for mail programs that show HTML, so a link can be a button. `text` stays required
and goes beside it, for those that do not. Up to 50,000 characters, and canopy sends it as you wrote it or refuses it
(`bad_html`, with the line and the reason):

- Allowed: headings, paragraphs, lists, tables, links, and `style` attributes with plain declarations. A link starts with
  `https://` or `mailto:`.
- Refused: images of any kind, scripts, forms (`<button>` too: a button is a link with a background), `<style>`, `url()`,
  comments, and anything else a mail program would fetch or run.

```html
<p>Choose a new password.</p>
<p><a href="https://games.example.org/reset?token=..." style="background:#1a56db;color:#fff;padding:12px 20px">Set a password</a></p>
```

The `html` is part of the message: the same key with other HTML, or with none, is `key_reused`.

| Code | HTTP | |
|---|---|---|
| `not_enabled` | 409 | no admin has turned it on |
| `suppressed` | 409 | an earlier message to this address bounced or was marked as spam; an admin can allow it again |
| `key_reused` | 409 | this key was used for a different message |
| `in_progress` | 409 | the same message is being sent now |
| `outcome_unknown` | 409, 502 | it may have been sent; this key will not send again |
| `domain_suspended`, `domain_not_verified` | 409 | the domain may not send now |
| `bad_recipient` | 422 | `to` is not an email address |
| `bad_html` | 422 | `html` holds something that may not be sent; the answer says where |
| `daily_limit`, `domain_limit` | 429 | this product's limit, or what the domain gives to products, for 24 hours |
| `provider_refused` | 502 | nothing was sent; retry with the same key |
| `mail_off` | 503 | mail is turned off on this canopy |

## When it is refused

`detail` starts with a code: `not_linked` (link the site on the product's card), `unknown_issuer` (no such site in that
workspace, or revoked), `ambiguous_issuer` (several workspaces use the name: send `canopy_workspace`), `bad_signature` (canopy's keys for the site do not match), `wrong_audience`, `wrong_method`, `wrong_query`, `wrong_body`,
`expired`, `replayed`, `rate_limited`. A 422 names what is wrong in the report or the areas.
