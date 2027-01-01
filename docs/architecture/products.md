# Products and their areas

A **product** is something canopy's people build and use (canopy itself, connect-labs, ace-web), owned by one
workspace. It is divided into **areas**: the parts of it a user would recognise (5-20 of them, not one per module),
each grounded in the code that implements it. Each area carries its weekly numbers (requests, actions, people,
errors, ...), so Brain can learn from how an area is used together with what people say in their sessions, and Pulse
can show which areas are busy. Code: `apps/products/`. Routes: `apps/products/api.py`. Tests: `apps/products/tests/`.

## Model

* `Product`: a slug, a name, its owning workspace, its repos, the host site it reports as (`site`). An owner or
  admin adds one (`create_product`) and changes it (`update_product`). The data migration
  `apps/products/migrations/0002_seed_products.py` seeds `canopy` (repos canopy and canopy-web, workspace `strategy`),
  `connect-labs` and `ace-web` (workspace `connect`), where those workspaces exist. One product may be `built_in`:
  canopy itself, whose usage and errors canopy counts in the process (`Product.own`).
  What Brain finds has to change in it is on its Learning page, by area ([brain-findings.md](brain-findings.md),
  `apps/brain/places.py`). Its `owner`, a member of its workspace, is asked the questions of those; with none, nobody is.
* `ProductArea`: a kebab-case key (stable; a retired key is never reused), a name and description, a `kind`
  (a `feature` people choose to use, or a `foundation` the features stand on, such as sign-in or agent access), a status
  (`confirmed`, which is live, or `retired`), matchers (`code`, `docs`, `routes`, `mcp_tools`, `events`, `agents`), where it
  came from (`manifest`, `usage`, `person`), evidence (references such as `code:<path>`, never words), who added and
  who last changed it, and what the product's manifest last said of it (`manifest`).
* `AreaChange`: the append-only log of every change: who, the agent that acted and the person it acted for, before
  and after. `save` refuses an update and `delete` refuses always.
* `AreaWeek`: one number of one area for one week (its Monday, UTC): a metric from the closed list
  `vocabulary.METRICS`, a non-negative int, and its source (`canopy` counting itself, or the `product` reporting).
  Only two kinds of row carry a word (`dim`): `error_class` its class name, which must look like one
  (`vocabulary.is_error_class`), and an item's counts (`vocabulary.ITEM_METRICS`) the item's key, kebab-case with too few
  digits to be an id (`vocabulary.is_item_key`). Every
  writer and `AreaWeek.save` ask `models.check_week`, so an id, an email or a sentence cannot be stored. A row's
  `actor` is "" for the area's total, or `person` / `agent` for the part of it that is theirs: people using the product
  themselves, or AI agents and other software calling it (one working for a person included).
* `AreaReport`: the record of a week being counted: when, how the product proved itself, whether the week was whole,
  where it was counted from, what each metric counts (`definitions`: a version and one line) and which list of areas
  it used. The newest of a (product, week, source) describes the numbers held. A finished week keeps every different
  report; an unfinished one is provisional and gives way to the next.

## Who may

The one rule for who may change a product's areas is Brain's (`brain.actor`): a person as themselves (their browser
session or a PAT they minted), or an admin agent in its own turn a person answers for, where both may manage learning
(`brain.manage`) in the product's workspace, an owner or admin above it included. Never a learning run's own turn, a
caller token, an OAuth client or an MCP call by a person. Reading a product, its areas, its change log and its numbers
is any member of its workspace's.

## The manifest

A product describes its areas in its own repo, `.canopy/product-areas.yaml` (`manifest.parse`): `product`, `name` and
`areas`, each with a `key`, a `name`, a `description`, a `kind` (a feature when left out) and its matchers, any of which
may be left out (a product whose source is not canopy's to see names no `code`). It is kept from the product's code, by
an agent as a rule, so nobody confirms it (the product's own name is its owners' to change, on canopy): an import (`services.import_manifest`) applies the difference
(`manifest.diff`) at once. A new area is added, a changed one changed, one it no longer names retired, and one it
dropped and names again brought back.

**A person's word stands.** A field they changed (it differs from what the manifest last said) is not overwritten, an
area they added is not retired, and one they retired stays retired; the answer lists these (`kept`, `retired`). Saying
the same as the manifest again hands the field back to it. Every change is in `AreaChange`, shown on the product's card.

**Features and foundations.** A foundation is judged by whether it works. Pulse shows its errors and errors per use, and
flags only a week it failed more (`pulse.areas.judge_failing`: five errors or more, at twice its earlier share); how
much it is used is never news, and a Brain run is told the same (`brain_run_area_usage`).

Canopy's own manifest is `.canopy/product-areas.yaml` in this repo; a `code` glob prefixed `canopy:` is in the canopy
plugin repo. `apps/products/tests/test_canopy.py` fails when a canopy-web glob matches no file or a page route is not
one of the SPA's pages. The tick `products.own_manifest` (`apps/products/scheduler.py`) imports it when the image's copy
differs from the last import.

## Weekly numbers

A product reports a week with `POST /api/products/<slug>/area-usage` (operation `post_area_usage`), the payload its
own `GET /api/analytics/area-usage` returns: counts per area and `unmapped.requests`. The schema forbids every field
it does not name, so a report carrying an identifying field is refused whole; an unknown metric, a value that is not a
non-negative int or an error class that is not a class name is refused (`usage.check_week_report`). `unmapped`'s prefixes
are checked and never stored. Posting a week again replaces the whole week, except a retired area's numbers
(`usage.store`); a count older than the one held is refused. An area canopy holds no live area for is returned as
`unknown`, not stored. Each product sends its own last complete week through the product API (below).

What keeps a number honest when it is read:

* **People and agents.** `metrics` is the total; `by_actor` the parts, never more than it. Pulse shows the agents' share of the two
  sides, each its largest of requests, actions and views (`pulse.products._side`).
* **Items.** An area that is a list people pick from may report each item's `opened`, `stayed` (still there three minutes
  later) and `blocked` (tried something not allowed): times, never people. An item or count left out is not reported, never
  zero, and nothing fills it in. They are stored as given, like every area number (no small count is hidden), and are
  no outcome signal and raise no flag. Pulse lists them under the area for the week shown.
* **What may be added up.** `vocabulary.KIND`: only a `sum` (requests, actions, errors, views). Different people or
  sessions, a percentile and a share may not be, across areas or weeks (`metrics[].adds_up`).
* **How it was counted.** A metric's definition carries a version. Weeks either side of a new version are never compared:
  Pulse raises no flag across it, and an outcome uses only the weeks counted like the newest one.
* **How whole the week is.** `reports[].state` is `complete`, `partial` or `none`. A week nobody reported is not a
  week of no use, and a partial one is not compared.

Canopy's own numbers are counted inside canopy-web (`canopy_usage.count_week`) from the analytics fact log, across
every workspace (a product's analytics are product-wide; counts only): MCP calls to the area's `mcp_tools` (requests;
the ones that change something are actions; errors), runs of its `agents`, facts of its `events` kinds, page views of
its `routes`, and the chat sessions begun that week whose footprint (`Session.activity`) called its tools through a
canopy MCP server. A call over MCP is an agent's use whoever it works for; a page view, or a run a person asked for,
is a person's; what an agent, a schedule or canopy starts is an agent's (`canopy_usage._side`). `top_share_pct` is the
share of the area's use from its busiest person: the power-user signal, never who. A metric an area has no matcher for
is not stored. The tick `products.canopy_usage` refreshes the week the clock is in and the one before it every hour,
and the first time the last twelve.

### Page views

The SPA batches the pages a person opens and posts them to `POST /api/me/page-views` (`record_page_views`): each a
page's route PATTERN (`/w/:workspace/brain`), the workspace it was shown in and a count. The server keeps only a
pattern that is one of the SPA's pages (`page_routes.PAGES`, a copy of `frontend/src/guide/surfaces.ts` that a test
holds equal) and a workspace the person is in, and records a `page.view` fact (`activity.PAGE_VIEW`): the person as
its actor, the pattern and the count. Never the URL, an id or a query. Only a browser session posts it, and it is not
an MCP tool.

## The product API: one in/out contract for every product

A product talks to canopy as itself, never with a person's or an agent's login. Any product may, in or outside the suite:
the steps for its side are [connecting-a-product.md](connecting-a-product.md). It proves which product it is one of two
ways (`apps/products/product_auth.py`, whose docstring is the rule):

* **as a host site** (preferred): each request is signed with the site's own key, the one canopy already checks its
  visitor assertions with ([host-sites.md](host-sites.md)), and the site is linked to the product (`Product.site`). canopy
  holds no secret for it. Only a site of the product's own workspace can be linked.
* **with a product key** (`ProductKey`, prefix `cprk_`), for a product that is not a host site.

Either speaks for one `Product`, which belongs to one workspace, so what it may do follows from that and nothing else.

| | Route (`apps/products/product_api.py`) | What |
|---|---|---|
| in | `POST /api/product/v1/area-usage` | one week of its area numbers, checked as `post_area_usage` checks them |
| in | `POST /api/product/v1/manifest` | its `.canopy/product-areas.yaml`, applied at once (`via=product:*`) |
| in | `POST /api/product/v1/errors` | the kinds of error it had since its last report, or none ([product-problems.md](product-problems.md)) |
| in | `POST /api/product/v1/mail` | one automatic message to one person, once an admin allows it ([mail.md](mail.md) § A product's own mail) |
| out | `GET /api/product/v1/mail` | whether it could send now |
| out | `GET /api/product/v1/areas` | its areas as canopy holds them |
| out | `GET /api/product/v1/area-usage` | its numbers as canopy holds them |

* **What either reaches.** `/api/product/v1/` only, for its own product. The bearer middleware refuses a key anywhere
  else (`apps/tokens/middleware.py`); a signed request is bound to its method, URL, query and body, lives 60 seconds
  and is used once. Neither is a canopy user or an MCP tool, and a report or manifest naming another product is
  refused. Its manifest changes only its own list of areas, and never over what the owning workspace's owners and
  admins changed there.
* **Who makes keys.** The owning workspace's owners and admins (`mint_product_key`, `list_product_keys`,
  `revoke_product_key`), from a browser session or a personal access token. The value is returned once and goes
  straight into the product's own secrets; only its hash is kept. Minting is not an MCP tool, so a key never passes
  through a model's transcript.
* **The product's side.** It sends its week after the week closes (and its manifest when it changes), from its own
  scheduler, with `canopy_sdk.products` or plain HTTPS. canopy keeps when it last reported and how
  (`get_product_connection`), shown on its card. Each product keeps its own staff-only endpoint for people who read it
  directly; canopy never needs to call into a product to learn its numbers.
* **Growing the contract.** New fields are optional and mean what they meant before when left out. A new metric, a new
  kind of report or a new thing a product may read back is added here once, for every product: closed vocabularies
  (`vocabulary.METRICS`), strict schemas, counts only.

### Going deeper is a separate, time-boxed grant

The product API is the standing, narrow channel: enough to see which areas are used, by how many, how often they fail.
When an agent works one specific suggestion and needs more (a product's logs, its data, its admin tools), it asks for
that access for that piece of work through the paths that already govern it (its own product credentials under the
product's rules, or `canopy act-as` with the person's passkey), and the grant ends with the work. Nothing about the
deeper look widens the product key or what canopy holds.

## Pulse

`GET /api/workspaces/<slug>/pulse/products` (`workspace_pulse_products`, any member) lists the products owned by the
workspaces of the tree the viewer is a member of, each area with its kind, description and evidence,
and its weeks: requests, actions or views (the first it has) with the agents' part, people, errors, `top_share_pct`
and error classes, flagged by the busy-areas rule (`apps/pulse/areas.py`, `pulse.md` § Busy areas). Flagged areas also
join the Busy areas card, as kind `area` (`apps/pulse/products.py`).

## Brain

* An area is a knowledge-graph entity, `area:<product>/<key>`; a learner may state a finding is `about` one
  (`project.check_stated` checks it exists and is not retired). `brain-knowledge-graph.md`.
* A finding may name an area number as its outcome signal, `area_metric:<product>/<key>:<metric>` (`brain.outcomes`):
  compared per whole week, counted the same way, before and after the fix, in the direction that is better for the
  metric (`vocabulary.BETTER`: errors and slowness down, use up).
* A learning run reads the numbers of the products its workspace or one above it owns with `GET
  /api/brain/run/area-usage` (`brain_run_area_usage`, the run's caller token only): counts only, an area's items included.
