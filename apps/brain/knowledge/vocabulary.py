"""The knowledge graph's closed vocabulary: the types of thing it holds and the facts it may state about them.

Closed on purpose. A new type or predicate is a change here with its rule for who reads it, never a string a learner
makes up; that is what lets one read API answer "what does canopy know about X that I may see" for every level."""
from __future__ import annotations

PERSON, AGENT, PROJECT, GROUP, WORKSPACE, REPO, CHANGE = (
    "person", "agent", "project", "group", "workspace", "repo", "change")
PROBLEM, PRACTICE, PATTERN, RISK = "problem", "practice", "pattern", "risk"

#: What Brain derived: its words are its output's, never stored on the entity (`KnowledgeEntity`).
DERIVED = frozenset({PROBLEM, PRACTICE, PATTERN, RISK})
#: Things a person or an agent works as, at the levels Brain reports (`levels`).
ACTORS = frozenset({PERSON, AGENT})
ENTITY_TYPES = frozenset({PERSON, AGENT, PROJECT, GROUP, WORKSPACE, REPO, CHANGE}) | DERIVED

#: The output kinds the graph holds, and the type each becomes. Proposals (a task, a draft, an idea) are work, not
#: knowledge: they stay on the board.
OUTPUT_TYPES = {"finding": PROBLEM, "practice": PRACTICE, "pattern": PATTERN, "risk": RISK}

#: predicate -> (subject types, object types or None for a literal `value`).
PREDICATES: dict[str, tuple[frozenset, frozenset | None]] = {
    "observed_in": (DERIVED, frozenset({WORKSPACE})),
    "about": (DERIVED, frozenset({PERSON, AGENT, PROJECT, GROUP})),
    "affects": (DERIVED, frozenset({AGENT})),
    "belongs_to": (DERIVED, frozenset({REPO})),
    "recurs_of": (DERIVED, frozenset({PROBLEM})),
    "fixed_by": (DERIVED, frozenset({CHANGE})),
    "status": (DERIVED, None),
    "issue_type": (DERIVED, None),
    "works_on": (ACTORS, frozenset({PROJECT})),
    "part_of": (frozenset({PROJECT}), frozenset({WORKSPACE})),
    # An agent's own lesson about a thing it works with (`namespace` agent:<slug>).
    "learned": (frozenset({AGENT}), frozenset({PROBLEM, PRACTICE, REPO, PROJECT, AGENT, WORKSPACE})),
}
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
