# Products and their areas

A **product** is something canopy's people build and use (canopy itself, connect-labs, ace-web), owned by one
workspace. It is divided into **areas**: the parts of it a user would recognise (5-20 of them, not one per module),
each grounded in the code that implements it. Each area carries its weekly numbers (requests, actions, people,
errors, ...), so Brain can learn from how an area is used together with what people say in their sessions, and Pulse
can show which areas are busy. Code: `apps/products/`. Routes: `apps/products/api.py`. Tests: `apps/products/tests/`.

## Model

* `Product`: a slug, a name, its owning workspace, its repos. The data migration
  `apps/products/migrations/0002_seed_products.py` seeds `canopy` (repos canopy and canopy-web, workspace `strategy`),
  `connect-labs` and `ace-web` (workspace `connect`), where those workspaces exist.
* `ProductArea`: a kebab-case key (stable; a retired key is never reused), a name and description, a status
  (`proposed`, `confirmed`, `retired`), matchers (`code`, `docs`, `routes`, `mcp_tools`, `events`, `agents`), where it
  came from (`manifest`, `usage`, `person`), evidence (references such as `code:<path>`, never words), who proposed and
  who decided it, and a change proposed for it and not yet decided (`pending`).
* `AreaChange`: the append-only log of every change: who, the agent that acted and the person it acted for, before
  and after. `save` refuses an update and `delete` refuses always.
* `AreaWeek`: one number of one area for one week (its Monday, UTC): a metric from the closed list
  `vocabulary.METRICS`, a non-negative int, and its source (`canopy` counting itself, or the `product` reporting).
  Only `error_class` carries a word, its class name, which must look like one (`vocabulary.is_error_class`). Every
  writer and `AreaWeek.save` ask `models.check_week`, so an id, an email or a sentence cannot be stored.

## Who may

The one rule for who may change a product's areas is Brain's (`brain.actor`): a person as themselves (their browser
session or a PAT they minted), or an admin agent in its own turn a person answers for, where both may manage learning
(`brain.manage`) in the product's workspace, an owner or admin above it included. Never a learning run's own turn, a
caller token, an OAuth client or an MCP call by a person. Reading a product, its areas, its change log and its numbers
is any member of its workspace's.

## The manifest, and imports as proposals

A product describes its areas in its own repo, `.canopy/product-areas.yaml` (`manifest.parse`): `product`, `name` and
`areas`, each with a `key`, a `name`, a `description` and its matchers, and at least one `code` glob. An import
(`services.import_manifest`) never changes an area: it proposes the difference (`manifest.diff`). A new area is held
as `proposed`; a change to a confirmed area, or an area the manifest no longer names, waits in its `pending`; a retired
key the manifest names again is refused. An owner confirms or rejects each (`services.decide`): rejecting a proposed
area removes it (the log keeps it). The manifest's sha is kept on the product, so the same manifest is not proposed
twice.

Canopy's own manifest is `.canopy/product-areas.yaml` in this repo; a `code` glob prefixed `canopy:` is in the canopy
plugin repo. `apps/products/tests/test_canopy.py` fails when a canopy-web glob matches no file or a page route is not
one of the SPA's pages. The tick `products.own_manifest` (`apps/products/scheduler.py`) imports it as proposals when
the image's copy differs from the last import, so a deploy that changes it puts the change in front of the owners.

## Weekly numbers

A product reports a week with `POST /api/products/<slug>/area-usage` (operation `post_area_usage`), the payload its
own `GET /api/analytics/area-usage` returns: counts per area and `unmapped.requests`. The schema forbids every field
it does not name, so a report carrying an identifying field is refused whole; an unknown metric, a value that is not
a non-negative int or an error class that is not a class name is refused (`usage.check_report`). `unmapped`'s
prefixes are checked and never stored. Posting a week again replaces it (`usage.store`). An area canopy holds no live
area for is returned as `unknown`, not stored. Ada's weekly pull posts each product's last complete week.

Canopy's own numbers are counted inside canopy-web (`canopy_usage.count_week`) from the analytics fact log, across
every workspace (a product's analytics are product-wide; counts only): MCP calls to the area's `mcp_tools` (requests;
the ones that change something are actions; errors), runs of its `agents`, facts of its `events` kinds, page views of
its `routes`, and the chat sessions begun that week whose footprint (`Session.activity`) called its tools through a
canopy MCP server. `top_share_pct` is the share of the area's use from its busiest person: the power-user signal,
never who. A metric an area has no matcher for is not stored. The tick `products.canopy_usage` refreshes the week the
clock is in and the one before it every hour, and the first time the last twelve.

### Page views

The SPA batches the pages a person opens and posts them to `POST /api/me/page-views` (`record_page_views`): each a
page's route PATTERN (`/w/:workspace/brain`), the workspace it was shown in and a count. The server keeps only a
pattern that is one of the SPA's pages (`page_routes.PAGES`, a copy of `frontend/src/guide/surfaces.ts` that a test
holds equal) and a workspace the person is in, and records a `page.view` fact (`activity.PAGE_VIEW`): the person as
its actor, the pattern and the count. Never the URL, an id or a query. Only a browser session posts it, and it is not
an MCP tool.

## Pulse

`GET /api/workspaces/<slug>/pulse/products` (`workspace_pulse_products`, any member) lists the products owned by the
workspaces of the tree the viewer is a member of, each area with its status, description, evidence and any proposal,
and its weeks: requests, actions or views (the first it has), people, errors, `top_share_pct` and error classes, flagged
by the busy-areas rule (`apps/pulse/areas.py`, `pulse.md` § Busy areas). Flagged areas also join the Busy areas card,
as kind `area` (`apps/pulse/products.py`).

## Brain

* An area is a knowledge-graph entity, `area:<product>/<key>`; a learner may state a finding is `about` one
  (`project.check_stated` checks it exists and is not retired). `brain-knowledge-graph.md`.
* A finding may name an area number as its outcome signal, `area_metric:<product>/<key>:<metric>`
  (`brain.outcomes`): compared per whole week before and after the fix, in the direction that is better for the
  metric (`vocabulary.BETTER`: errors and slowness down, use up).
* A learning run reads the numbers of the products its workspace or one above it owns with `GET
  /api/brain/run/area-usage` (`brain_run_area_usage`, the run's caller token only): counts only.
