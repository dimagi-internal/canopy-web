"""The knowledge graph's closed vocabulary: the types of thing it holds and the facts it may state about them.

Closed on purpose. A new type or predicate is a change here with its rule for who reads it, never a string a learner
makes up; that is what lets one read API answer "what does canopy know about X that I may see" for every level."""
from __future__ import annotations

PERSON, AGENT, PROJECT, GROUP, WORKSPACE, REPO, CHANGE = (
    "person", "agent", "project", "group", "workspace", "repo", "change")
PROBLEM, PRACTICE, PATTERN, RISK = "problem", "practice", "pattern", "risk"
#: A product's area (`apps/products`), keyed `<product>/<area key>`: what a finding says it is about.
AREA = "area"
#: A skill of a specialty, keyed `<specialty's project id>/<skill>`: a method some session used (`concerns`).
SKILL = "skill"

#: What Brain derived: its words are its output's, never stored on the entity (`KnowledgeEntity`).
DERIVED = frozenset({PROBLEM, PRACTICE, PATTERN, RISK})
#: Things a person or an agent works as, at the levels Brain reports (`levels`).
ACTORS = frozenset({PERSON, AGENT})
ENTITY_TYPES = frozenset({PERSON, AGENT, PROJECT, GROUP, WORKSPACE, REPO, CHANGE, AREA, SKILL}) | DERIVED

#: What can be changed to fix something: where a fix may belong (`apps/brain/places.py`).
CHANGEABLE = frozenset({AREA, REPO, PROJECT, AGENT, SKILL})

#: The output kinds the graph holds, and the type each becomes. Proposals (a task, a draft, an idea) are work, not
#: knowledge: they stay on the board.
OUTPUT_TYPES = {"finding": PROBLEM, "practice": PRACTICE, "pattern": PATTERN, "risk": RISK}

#: predicate -> (subject types, object types or None for a literal `value`).
PREDICATES: dict[str, tuple[frozenset, frozenset | None]] = {
    "observed_in": (DERIVED, frozenset({WORKSPACE})),
    "about": (DERIVED, frozenset({PERSON, AGENT, PROJECT, GROUP, AREA, SKILL})),
    "affects": (DERIVED, frozenset({AGENT})),
    # Where its fix belongs. Never a skill: its name is for those who read the specialty, which the graph does not ask.
    "belongs_to": (DERIVED, CHANGEABLE - {SKILL}),
    "recurs_of": (DERIVED, frozenset({PROBLEM})),
    "fixed_by": (DERIVED, frozenset({CHANGE})),
    "status": (DERIVED, None),
    "issue_type": (DERIVED, None),
    "works_on": (ACTORS, frozenset({PROJECT})),
    "part_of": (frozenset({PROJECT}), frozenset({WORKSPACE})),
    # An agent took up what Brain found (a problem it now guards against, a practice it now follows), in its own
    # namespace (agent:<slug>): which lessons reached which agents, and whether they held, is then a query.
    "learned": (frozenset({AGENT}), DERIVED),
}
#: What a learner may state about its own output in `body.facts` (`emit`): what the finding touches. Never a person:
#: what is learned about a person is an output about them, under their own class.
LEARNER_STATED = frozenset({"about", "affects", "belongs_to"})
MAX_STATED = 10
#: A thing has one of these at a time: a new one closes the old one's `valid_to` (a change in the world).
FUNCTIONAL = frozenset({"status"})

CANOPY = "canopy"


def agent_namespace(slug: str) -> str:
    return f"agent:{slug}"


def check(predicate: str, subject_type: str, object_type: str | None) -> None:
    """Raise ValueError unless `subject_type predicate object_type` is a fact the graph may state."""
    if predicate not in PREDICATES:
        raise ValueError(f"unknown predicate {predicate!r}")
    subjects, objects = PREDICATES[predicate]
    if subject_type not in subjects:
        raise ValueError(f"{predicate} takes a subject of {sorted(subjects)}, not {subject_type!r}")
    if objects is None and object_type is not None:
        raise ValueError(f"{predicate} takes a value, not an object")
    if objects is not None and object_type not in objects:
        raise ValueError(f"{predicate} takes an object of {sorted(objects)}, not {object_type!r}")


def normal_repo(text: str) -> str:
    """`dimagi-internal/canopy-web.git`, `Canopy-Web` -> `canopy-web`: one repo, one key."""
    name = (text or "").strip().lower().removesuffix(".git").rstrip("/")
    return name.rsplit("/", 1)[-1].split()[0] if name else ""


def parse(text: str) -> tuple[str, str]:
    """`agent:hal` -> ("agent", "hal"); a repo's key normalised. ValueError if it is not `type:key`."""
    typ, _, key = (text or "").strip().partition(":")
    if typ not in ENTITY_TYPES or not key.strip():
        raise ValueError(f"name a thing as type:key, not {text!r}")
    return typ, normal_repo(key) if typ == REPO else key.strip()
