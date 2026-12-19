# Canopy Brain: aggregate learning, and sharing what was learned beyond a workspace

Part of [brain.md](brain.md). Two things: the `aggregate` learning class (built), and the design for sharing what Brain
learned across workspaces and across organisations for collaborations (the commons, designed here, not yet built).

## Why

Brain learns from the sessions of people who agreed, and most people have not: system findings quote sessions, and a
person who would happily help canopy improve may not want their words quoted to admins. So Brain effectively learns from
a handful of people. `aggregate` is a lighter promise people can say yes to: **your sessions only ever count toward
patterns seen across many people; nothing you said is quoted; nobody can tell a pattern came from you.**

## The aggregate class (`apps/brain/aggregate.py`)

- **The class.** `aggregate` is a purpose class beside `individual`, `memory`, `project` and `system`
  (`models.CLASSES`), shared (every human in a session must agree, `models.SHARED`). Agreeing to `system`, which may
  quote, agrees to `aggregate` too (`models.IMPLIED_BY`, read through `models.agrees` wherever a consent's classes are
  read: `eligibility`, `cascade`, `reading`, `state`). What a person is told is `consent.CLASS_COPY`.
- **The learner.** `system-patterns` (`registry.LEARNERS`, registered dark by migration `0038_register_system_patterns`)
  emits one kind, `pattern`, read by the same people as system findings (`registry.CLASS_AUDIENCE`). Its lens is in the
  canopy plugin's `brain-learn` skill.
- **The promises are refusals at emit**, never a prompt's goodwill (`aggregate.check`, called from `emit.emit` for an
  aggregate learner, before anything is written):
  - shape: only `aggregate.ALLOWED_FIELDS`, short strings; any `evidence`, quote, id or link is refused;
  - breadth: at least `aggregate.MIN_SESSIONS` sessions started by at least `aggregate.MIN_PEOPLE` different people
    (who started a session, not who appears in it, so one person's sessions with bystanders never pass as many
    people's);
  - no words carried over: no run of more than `aggregate.MAX_SHARED_WORDS` words of the title or body appears in the
    text the run was served from any cited session;
  - no one named: no first or last name, or email local part, of anyone in the cited sessions.
- **Untraceable to readers.** A pattern keeps its lineage, so taking a session out still reaches it (`cascade`), but no
  surface shows it: the outputs API blanks its sessions, sources and sightings (`api_admin._UNTRACEABLE`) and the
  relations graph draws no edge from it to a session (`graph.brain_reads`).
- **HCP alignment.** HCP 2.0 has no aggregate or minimum-group concept (the spec is per person), so the threshold is
  canopy's own. The use is named as a purpose (`aggregate.HCP_PURPOSE`) and "never quoted" as a directive
  (`aggregate.HCP_NO_QUOTE`), HCP's vocabulary for a use and for what a client may do with what it received.
- **Threats considered.** Aggregation systems can be steered into revealing one person by planted conversations
  (CLIOPATRA, arXiv 2603.09781, 2026). Here an attacker needs `MIN_PEOPLE` member accounts canopy admitted to the
  workspace, every contributor must have agreed, outside content arrives only in sessions a contact is never in
  (eligibility seals a contact's conversation), and a pattern cannot carry words, names or ids. Counts are shown only
  above the threshold. What remains is a judgment risk a person reviews before anything leaves the workspace (below).

## Sharing what was learned: the commons (design)

Collaborations want to learn from each other: Dimagi and a partner organisation both running agents on canopy should
not each rediscover that a delegated token lapses mid-deploy. The commons is how a lesson crosses a workspace or an
organisation boundary without any person's words, identity or sessions crossing with it.

### What crosses, and what never does

- **Only patterns cross.** A lesson in a commons is a copy of an `aggregate` pattern: its words, its type, its fix (a
  public link, if there is one), and a count bucket (5-9, 10-24, 25+ people). Never a finding with evidence, a session,
  an id that resolves in the source organisation, a person, a workspace slug, or a time finer than the month. This is
  HCP's rule for onward sharing (2.0 6.1.5 and 3.12: only in the sharer's own words, no entries or references).
- **Consent decides whether a person's sessions may leave the organisation at all.** The aggregate consent gains one
  choice, "also beyond my organisation", off unless the person sets it. A pattern may be published beyond its
  organisation only if it still passes `aggregate.check` over the sessions of the people who chose it: the threshold is
  re-checked over the permitted subset, never assumed.
- **A person's act publishes**, one lesson at a time: an owner or admin of the source workspace (brain.manage), as
  themselves, never an agent and never a token, reads the lesson as the other side will see it and publishes it. It is
  outbound: it reaches people outside the organisation. Anthropic still reviews every aggregate output by hand before it
  leaves; so do we.

### Shape

- **A commons** is named and owned by one organisation's owner, with members: organisations (their root workspace) or,
  inside one organisation, its workspaces. Joining is the joining organisation owner's act; leaving withdraws nothing
  already read but stops new reads. One organisation may run an internal commons (workspace to workspace, e.g.
  siblings that cannot see each other's findings today) and join several collaborations.
- **A lesson** is a stored copy (so the reader never resolves anything in the source), keeping, visible only to the
  publisher's organisation, the pattern it came from. When that pattern is withdrawn or goes stale (a contributor took a
  session out, `cascade`), the lesson is withdrawn from every commons at once.
- **Who reads.** In each member organisation, its owners and admins by default (a commons may widen to every member);
  its learners may read lessons as context for their own runs. Lessons never enter an agent's working context except
  behind the randomised on/off trial the brain-research project requires of any playbook item.
- **Each person's record.** Every publication a person's sessions contributed to is counted on their disclosure summary
  ("helped a lesson shared with N organisations"), without naming the lesson, as HCP 5.2.8 reports onward sharing.
- **Measured.** A lesson's reach (organisations that marked it useful, fixes linked from them) feeds the Learning lens
  of the brain-research project: sharing is judged by whether it helps, like everything else in Brain.

### Build order

1. Aggregate class and learner (this change), dark until a canopy admin enables it with an operator and a target.
2. The consent choice "also beyond my organisation", and the internal commons (one organisation's workspaces).
3. Cross-organisation commons: membership, publishing as a person, withdrawal on stale, disclosure counts.
4. Instances that are not the same canopy-web (federation): a signed export of lessons, later, if a collaboration needs it.
