# Brain's knowledge graph

What canopy knows, as typed facts with provenance, shared by every level Brain learns at (system, workspace, project,
agent, app/repo, person, team) and read by one API that answers "what does canopy know about X that I may see".
Code: `apps/brain/knowledge/`. Routes: `apps/brain/api_knowledge.py`. Tests: `tests/test_brain_knowledge.py`.

## Why

Without it, Brain's learning lands in separate stores that cannot be joined: findings and proposals (`BrainOutput`),
session-to-project links (`SourceLink`), the per-viewer graph computed on each request (`graph.py`), facts about people
(`PersonFact`, HCP), project knowledge bases, and each agent's own repo memory. A question that crosses levels ("which
problems affect the agents working on Kangaroo Care, and which were fixed, by what") needed all of them. The graph is
the layer they meet in.

## Three layers

1. **Evidence** (exists): sources, consent, eligibility, reading, grounding, lineage, the removal cascade. Unchanged.
2. **Knowledge** (this): entities and facts derived from evidence and canopy's records. Holds no words from a session.
3. **Use**: the read API (and its MCP tools) for people and agents; agents' own lessons in their own namespace.

Core Brain (canopy-web) owns layers 1 and 2 for every agent alike. Agent Brain (each agent's skills, lenses, turn
procedure) reads and writes layer 3 through the API and never reaches past it.

## Model

* **Entity** (`KnowledgeEntity`): one per (namespace, type, key), across workspaces. Types are closed
  (`vocabulary.ENTITY_TYPES`): person, agent, project, group, workspace, repo, change, area (a product's area,
  `area:<product>/<key>`, `products.md`), and the derived problem,
  practice, pattern, risk. A derived entity stores no name: its words are its output's and are shown through the
  output's rule. `merged_into` is entity resolution (two keys, one thing).
* **Fact** (`KnowledgeAssertion`): subject, predicate, object or a small literal value. Predicates are closed
  (`vocabulary.PREDICATES`) with the subject and object types each takes. Bitemporal: `valid_from`/`valid_to` are when
  it was true in the world, `recorded_at`/`superseded_at` when canopy believed it. A change in the world closes
  `valid_to`; a correction supersedes. Nothing is overwritten: `as_of` answers what was true then (as canopy believes now), `known_at` what
  canopy itself believed then.
  `confidence` comes from the finding's judgment; `verification` from people's
  decisions (accepted or done: confirmed; dismissed: refuted). `basis` is HCP's `declarationType`: `inferred` (a
  learner concluded it), `attested` (a decided status, a fix, a project's record), `declared` (an agent's own lesson,
  a person's own HCP entry). Every fact is cited as `fact:<id>` (`cite`), so an answer built on the graph names what
  it rests on and a reader can check each claim.
* **Evidence** (`KnowledgeEvidence`): exactly one of a Brain output, a project's record, a workspace's record, or one
  version of a person's HCP entry.
* **Proposal** (`KnowledgeProposal`): something the consolidation pass asks a person to decide (below).

## Who reads a fact

The union of its evidence's own rules, computed by core Brain once per request (`knowledge.visibility.of`) and
handed to the store, which filters by it in the same query and never widens it:

* resting on an output: whoever may read the output (`outputs.visible_to`, with its person and admin-agent legs);
* resting on a project's record: whoever may read the project (`project_read_q`);
* resting on an HCP entry: only the entry's own person, and only while that version is live and served (not
  superseded, retracted, deleted or under a contradiction). Narrower than HCP's own grants, because the graph joins
  the entry to everything else;
* only facts recorded in the workspaces asked for that the reader is a member of; namespaces `canopy` and the
  agent namespaces of agents the reader owns (or is).

A learning run's own turn may not read the graph: a learner learns from the sessions its run is given, never from
what other runs concluded (that would launder one person's consent into another's run).

Names are given at read: a derived thing by its output's title, a project only to its readers, a person as "you" or
by name. So the graph adds no new way to see anything.

## Removal

A fact's visibility follows its evidence live: the moment an output is withdrawn or stale, `outputs.visible_to` stops
returning it and every fact resting only on it disappears from every read. The next sync marks those facts
`withdrawn`/`stale` too. Because facts carry no words, there is nothing in the graph to scrub.

## HCP and the graph

HCP stays the system of record about a person: its entries keep their words, versions, grants and contradictions.
The graph takes one thing from it: a live `project` entry naming a workspace project becomes `person works_on
project` (origin `hcp:<entry_id>`, the entry's basis), so "who works on this, by their own account" joins the rest.
Nothing of the entry's statement is copied; an entry about a personal project, or of a person who is no canopy user,
is not joined. Withdrawal is at read (above); the next sync drops the fact. A contradiction the graph finds about a
person would be proposed to that person through HCP, never written into their entry.

## Consolidation

`consolidate.run` in `apps/brain/knowledge/consolidate.py` (after each sync tick) proposes, and never acts:

* **merge**: two open findings of one learner, workspace and subject, affecting the same agent or repo, with the same
  issue type and titles sharing most of their words (token Jaccard at least 0.5). Accepting one folds the newer into
  the older exactly as `merge_outputs`.
* **contradiction**: a problem marked done that recurred in a session begun more than a day after the fix
  (`fix_did_not_hold`), or a lesson an agent took up whose problem recurred so after it (`lesson_did_not_hold`).
  Session time, not when the recurrence was recorded: a run reads sessions days old, and a fix reaches agents through
  deploys and plugin updates. An undecided contradiction whose ground is gone is withdrawn. Accepting a fix that did not hold
  sets the finding back to accepted, so it is worked again.

Reasons are closed words, ids and scores, never a title, so a proposal is repeatable. A rejected one is never proposed
again. A proposal is shown only to someone who may read every output it names and decided only by someone who may set
each one's status. If a model judge is ever added, it is logged the same way (model, prompt version, verdict) and the
losing fact is kept: a merge folds, it never deletes.

## Health

`GET /api/w/<ws>/brain/knowledge/health` (MCP `knowledge_health`), over what the reader may see: facts by basis, by
verification (and the unverified share), by origin, how many findings state what they touch, and proposals open and
decided. What a learner states about its finding is checked by that finding's blind audit: a wrong finding refutes
every fact resting on it.

## Keeping it in step

Each origin (an output `output:<pk>`, a project `project:<pk>`, an HCP entry `hcp:<entry_id>`) states its facts whole
(`project.output_facts`, `project.project_facts`, `project.hcp_facts`). `project.sync` compares each origin's facts with what is stored, by signature, and
reconciles only those that differ: a pass over everything is a few queries when nothing changed. It runs on emit, on a
status change, a merge, a restatement and new fix references (after commit), and every 15 minutes as a tick
(`brain.knowledge`). `manage.py knowledge_sync` is the first fill.

Status history: a finding was `open` from when it was raised until its first decision (the `brain.finding.decided`
fact), then has its status from `status_at`; a change seen live closes the old status at the new one's start.

## Storage, and switching it later

Postgres, beside the sources it rests on, so consent, removal and permissions stay in one transaction and one
database. Everything above the store speaks `knowledge.store` types (`Ref`, `Desired`, `Entity`, `Fact`,
`Visibility`) and the `GraphStore` protocol: `reconcile`, `signatures`, `merge`, `resolve`, `aliases`, `entities`,
`facts`, `counts`. `postgres.PostgresGraphStore` is the implementation in use (`project.STORE`). A graph database would
be a second implementation; the one hard requirement is that it evaluate a `Visibility` (lists of output, project and
workspace ids) inside its own query and refuse rather than return more.

Reads are a breadth-first walk, one store query per hop (at most 3), on partial indexes over current facts by subject
and by object; visibility is an `EXISTS` over evidence in the same query. Move to a graph database when walks deeper
than 3 hops or graph algorithms (centrality, communities over people and agents) become a real need, not before.

## Reading it

* `GET /api/w/<ws>/brain/knowledge/about?entity=type:key&depth=&as_of=&known_at=&predicate=` (MCP `knowledge_about`)
* `GET /api/w/<ws>/brain/knowledge/search?q=&type=` (MCP `knowledge_search`)
* `GET /api/w/<ws>/brain/knowledge/counts` (MCP `knowledge_counts`)
* `GET /api/w/<ws>/brain/knowledge/health` (MCP `knowledge_health`)
* `GET /api/w/<ws>/brain/knowledge/proposals?state=` and `POST .../proposals/<id> {decision}` (MCP
  `knowledge_proposals`, `decide_knowledge_proposal`)

The graph serves dedicated Brain runs and questions someone asks; it is not put into ordinary sessions.

## Writing it beyond projection

* **Learners state what a finding touches** in `body.facts` (`[{predicate, object}]`, at most 10): `about`, `affects`
  or `belongs_to` an agent, repo, project, learning group, product area or a specialty's skill, checked at emit
  (`project.check_stated`): the agent must exist, the project be in the run's workspaces, the skill be one a cited session
  loaded, and never a person (what is learned about a person is an output about
  them, under their own class). An aggregate pattern states none.
* **Where the fix belongs** is a finding's `fix_in` ([brain-findings.md](brain-findings.md)), stated as `belongs_to` its
  area, repo, project or agent (never a skill, which stays out of the graph): inferred when a run said it, attested when
  a person did. In `body.facts`, `belongs_to` takes a repo only.
* **Agents record what they took up**: `POST /api/w/<ws>/brain/knowledge/learned {output, taken}` (MCP
  `knowledge_learned`), from an agent's own login in its own turn, for an output it may read: `agent:<slug> learned
  <problem|practice|pattern|risk>` in the agent's namespace, read by the agent and its owner while they may read the
  output. Which lessons reached which agents, and whether the problem came back after, is then a query.
* **Audits do not verify**: a random audit's label is an agent's; it measures learning and confirms no fact.

## What comes next

1. **Calibration per predicate** from audits, and a per-fact audit of what learners state, once finding-level audits
   have enough labels to show where stated facts go wrong.
2. **More origins.** Session-to-project links, task and PR records, meetings, as each gets a rule for who reads it.
