"""How much memory a turn used on its box (`Turn.memory_use`), as its runner measured it.

The runner samples the turn's whole process tree (the CLI, its MCP servers, and whatever the
agent runs) every few seconds and sends the summary with the finish. What is counted is memory
the box cannot take back (anonymous, shared and swapped pages, never the page cache), read the
same way whichever user the turn ran as, so turns are comparable across runners. Megabytes.

Not the agent's MEMORY (what it remembers): that is the knowledge graph.
"""
from __future__ import annotations

from .models import Turn

#: The whole-number facts a runner may report; anything else it sends is dropped.
#: `peak_mb` / `average_mb`: over the samples. `samples`: how many there were.
#: `processes_at_peak`: how many processes the tree had then.
#: `turns_at_peak`: how many turns the box was running then.
#: `box_available_min_mb`: the least memory the box had free during the turn.
#: `unit_peak_mb`: the kernel's own peak for a turn with a systemd unit of its own. It never
#: misses a burst between samples, but counts the page cache, so it is not `peak_mb`.
#: `cpu_seconds`: processor time its processes used. `peak_cores_pct`: the most at one look, 100
#: being one whole processor. With the memory, they say which of the two a machine runs out of.
NUMBERS = ("peak_mb", "average_mb", "samples", "processes_at_peak", "turns_at_peak",
           "box_available_min_mb", "unit_peak_mb", "cpu_seconds", "peak_cores_pct")
#: At most this many programs are kept from the peak sample (`top`: [{"name", "mb"}]).
TOP_MAX = 5
#: `servers`: the plugins' own MCP servers the turn started, each with the most it held and how
#: often the turn called it: [{"plugin", "name", "mb", "calls"}]. [] is a turn that started none;
#: no key at all is a runner that does not say.
SERVERS_MAX = 40
_LIMIT = 10**9


def _whole(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < _LIMIT:
        return None
    return int(value)


def clean(raw) -> dict:
    """The report, bounded to what is known; {} when it names no peak."""
    if not isinstance(raw, dict) or not _whole(raw.get("peak_mb")):
        return {}
    out: dict = {k: n for k in NUMBERS if (n := _whole(raw.get(k))) is not None}
    top = []
    for row in raw["top"][:TOP_MAX] if isinstance(raw.get("top"), list) else []:
        if isinstance(row, dict) and row.get("name") and (mb := _whole(row.get("mb"))) is not None:
            top.append({"name": str(row["name"])[:40], "mb": mb})
    if top:
        out["top"] = top
    if isinstance(raw.get("servers"), list):
        out["servers"] = [
            {"plugin": str(row.get("plugin") or "")[:64], "name": str(row["name"])[:64], "mb": mb,
             "calls": _whole(row.get("calls")) or 0}
            for row in raw["servers"][:SERVERS_MAX]
            if isinstance(row, dict) and row.get("name") and (mb := _whole(row.get("mb"))) is not None]
    return out


def record(turn: Turn, raw) -> None:
    """Keep the report with the highest peak: a finish sent twice changes nothing, and a turn
    queued again after a first attempt keeps its heavier one."""
    new = clean(raw)
    if not new or new["peak_mb"] <= (turn.memory_use or {}).get("peak_mb", 0):
        return
    Turn.objects.filter(pk=turn.pk).update(memory_use=new)
    turn.memory_use = new
