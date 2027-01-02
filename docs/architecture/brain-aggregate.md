# Canopy Brain: aggregate learning

Part of [brain.md](brain.md): the `aggregate` learning class.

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
  above the threshold.
