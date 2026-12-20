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
  (`vocabulary.ENTITY_TYPES`): person, agent, project, group, workspace, repo, change, and the derived problem,
  practice, pattern, risk. A derived entity stores no name: its words are its output's and are shown through the
  output's rule. `merged_into` is entity resolution (two keys, one thing).
* **Fact** (`KnowledgeAssertion`): subject, predicate, object or a small literal value. Predicates are closed
  (`vocabulary.PREDICATES`) with the subject and object types each takes. Bitemporal: `valid_from`/`valid_to` are when
  it was true in the world, `recorded_at`/`superseded_at` when canopy believed it. A change in the world closes
  `valid_to`; a correction supersedes. Nothing is overwritten: `as_of` answers what was true then (as canopy believes now), `known_at` what
  canopy itself believed then.
  `confidence` comes from the finding's judgment; `verification` from people's decisions (accepted or done:
  confirmed; dismissed: refuted) and, next, from audit labels.
* **Evidence** (`KnowledgeEvidence`): exactly one of a Brain output, a project's record, or a workspace's record.

## Who reads a fact

The union of its evidence's own rules, computed by core Brain once per request (`knowledge.visibility.of`) and
handed to the store, which filters by it in the same query and never widens it:

* resting on an output: whoever may read the output (`outputs.visible_to`, with its person and admin-agent legs);
* resting on a project's record: whoever may read the project (`project_read_q`);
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

## Keeping it in step

Each origin (an output `output:<pk>`, a project `project:<pk>`) states its facts whole (`project.output_facts`,
`project.project_facts`). `project.sync` compares each origin's facts with what is stored, by signature, and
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

## Writing it beyond projection

* **Learners state what a finding touches** in `body.facts` (`[{predicate, object}]`, at most 10): `about`, `affects`
  or `belongs_to` an agent, repo, project or learning group, checked at emit (`project.check_stated`): the agent must
  exist, the project be in the run's workspaces, and never a person (what is learned about a person is an output about
  them, under their own class). An aggregate pattern states none.
* **Agents record what they took up**: `POST /api/w/<ws>/brain/knowledge/learned {output, taken}` (MCP
  `knowledge_learned`), from an agent's own login in its own turn, for an output it may read: `agent:<slug> learned
  <problem|practice|pattern|risk>` in the agent's namespace, read by the agent and its owner while they may read the
  output. Which lessons reached which agents, and whether the problem came back after, is then a query.
* **Audits verify**: a blind random audit's label (right/wrong) outranks a person's decision as a fact's verification.

## What comes next

1. **Agents read it in turns**, behind the same randomised on/off gate as playbook delivery: measured before it is
   injected by default.
2. **Consolidation.** A periodic pass proposes merges (entity resolution) and flags contradictions (a problem fixed
   that recurs; two facts that cannot both hold); a person confirms a merge. Calibration per predicate from audits.
3. **More origins.** Session-to-project links, task and PR records, meetings, as each gets a rule for who reads it.
