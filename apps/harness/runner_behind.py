"""Is a runner behind what shipped, how far, and since when.

A box runs two programs that move separately: its runner CODE (a canopy-web deploy
moves `Runner.expected_code_sha`) and the canopy plugin + CLI (`canopy_release`).
Either can fall behind: a fleet spare that slept through nine days of deploys, a
laptop whose canopy CLI stayed on an old release for weeks. `signal` is the one
account of it the runners page, the runner page and the `runner_behind` alert read.

How far: runner code in DAYS between the two commits (`code_committed_at` against
`expected_code_committed_at`; the box knows no commit count), the canopy CLI in
RELEASES (canopy ships one per merge, so the patch gap counts them). Since when: the
beat that first showed it (`Runner.code_behind_since` / `canopy_behind_since`,
written by `stamp`).

Empty on either side is UNKNOWN, never behind, and a box AHEAD of what shipped (a
developer's install) is not behind.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from . import canopy_release

CODE = "runner code"
CANOPY = "canopy CLI"


def code_behind(runner) -> bool:
    """The box reports a sha other than the one shipped for its kind and is not
    newer than it. With no commit time to order the two it counts as behind: a
    box too old to report one is the one most likely to be."""
    expected = runner.expected_code_sha()
    if not (runner.code_sha and expected) or runner.code_sha == expected:
        return False
    mine, shipped = runner.code_committed_at or 0, runner.expected_code_committed_at()
    return not (mine and shipped and mine > shipped)


def canopy_behind(runner) -> bool | None:
    """The CLI it reports is strictly older than the release; None when either is unknown."""
    have = canopy_release.reported(runner.health)
    if not canopy_release.parse(have):
        return None
    want = runner.expected_canopy_version()
    if not canopy_release.parse(want):
        return None
    return canopy_release.behind(have, want)


def releases_between(have: str, want: str) -> int | None:
    """Releases from `have` to `want` when only the patch moved; None otherwise."""
    h, w = canopy_release.parse(have), canopy_release.parse(want)
    if not (h and w) or h[:2] != w[:2] or w[2] <= h[2]:
        return None
    return w[2] - h[2]


@dataclass
class Part:
    #: `runner code` or `canopy CLI`.
    name: str
    have: str
    want: str
    #: The beat that first showed it; None for a box not stamped yet.
    since: datetime | None = None
    #: Runner code: days between the commit it runs and the one shipped.
    days: float | None = None
    #: canopy CLI: releases between the two.
    releases: int | None = None

    def how_far(self) -> str:
        if self.days is not None:
            return "under a day" if self.days < 1 else f"{round(self.days)} day{'s' if round(self.days) != 1 else ''}"
        if self.releases is not None:
            return f"{self.releases} release{'s' if self.releases != 1 else ''}"
        return ""

    def line(self) -> str:
        far = self.how_far()
        return f"{self.name} {self.have} → {self.want}" + (f" ({far} behind)" if far else "")


@dataclass
class Behind:
    parts: list[Part] = field(default_factory=list)

    @property
    def since(self) -> datetime | None:
        known = [p.since for p in self.parts if p.since]
        return min(known) if known else None

    def summary(self) -> str:
        return "; ".join(p.line() for p in self.parts)


def signal(runner) -> Behind | None:
    """What this box is behind on, or None when it is current (or unknown)."""
    parts: list[Part] = []
    if code_behind(runner):
        mine, shipped = runner.code_committed_at or 0, runner.expected_code_committed_at()
        days = (shipped - mine) / 86400 if mine and shipped and shipped > mine else None
        parts.append(Part(CODE, runner.code_sha[:9], runner.expected_code_sha()[:9],
                          since=runner.code_behind_since, days=days))
    if canopy_behind(runner):
        have, want = canopy_release.reported(runner.health), runner.expected_canopy_version()
        parts.append(Part(CANOPY, have, want, since=runner.canopy_behind_since,
                          releases=releases_between(have, want)))
    return Behind(parts) if parts else None


def stamp(runner, now) -> list[str]:
    """Called by the heartbeat: start each `*_behind_since` the beat a part falls
    behind, clear it the beat it catches up. An UNKNOWN side leaves the stamp alone
    (a failed release read must not reset how long a box has been behind). Returns
    the fields it changed."""
    changed: list[str] = []
    for attr, behind in (("code_behind_since", code_behind(runner)
                          if runner.code_sha and runner.expected_code_sha() else None),
                         ("canopy_behind_since", canopy_behind(runner))):
        if behind is None:
            continue
        current = getattr(runner, attr)
        if behind and current is None:
            setattr(runner, attr, now)
            changed.append(attr)
        elif not behind and current is not None:
            setattr(runner, attr, None)
            changed.append(attr)
    return changed
