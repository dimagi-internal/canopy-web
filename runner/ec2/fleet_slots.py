#!/usr/bin/env python3
"""Which KMS key slot of a fleet's `-ecdh` stack (`ecdh-kms.cfn.yaml`, Runner1..4) each
of its other workspace trees uses (`fleet.sh up --runners`).

A slot's value names the KMS key a tree's vault copies are wrapped to, so:

* a tree already in a slot stays in it (a move would swap aliases between keys);
* a slot is blanked only for `--remove-tree`, and a list that drops a tree without it
  is refused;
* a slot freed in THIS run is never given to another tree in the same run: the slot's
  resource (`Unit<i>Key`) would stay in the stack, so the new tree would get the
  removed tree's very key, and every copy wrapped to it. A later run creates a new key
  there (the blanked slot's key leaves the stack, retained in KMS). canopy-web refuses
  such a key too (`fleets._keys_ever_used`).

Stdlib only. Usage (fleet.sh): EXISTING="Runner1=a …" WANT="a b" GIVEN=1 REMOVE="c"
python3 fleet_slots.py  →  "Runner1=a Runner2=b Runner3= Runner4=" on stdout.
"""
from __future__ import annotations

import os
import sys

SLOTS = tuple(f"Runner{i}" for i in range(1, 5))


class SlotRefused(SystemExit):
    pass


def pin(existing: dict[str, str], want: list[str], *, given: bool, remove: set[str]) -> dict[str, str]:
    slots = {k: (existing.get(k) or "") for k in SLOTS}
    slots = {k: ("" if v == "None" else v) for k, v in slots.items()}
    if remove & set(want):
        raise SlotRefused(f"!! --remove-tree {sorted(remove & set(want))} is also in --runners")
    if given:
        dropped = [v for v in slots.values() if v and v not in want and v not in remove]
        if dropped:
            raise SlotRefused(f"!! --runners drops tree {dropped}, whose KMS key holds every vault copy to it: "
                              f"name it again, or pass --remove-tree {dropped[0]}")
    freed = set()
    for k, v in slots.items():
        if v and v in remove:
            slots[k] = ""
            freed.add(k)
    for tree in want:
        if tree in slots.values():
            continue
        free = [k for k, v in slots.items() if not v and k not in freed]
        if not free:
            if any(not slots[k] for k in freed):
                raise SlotRefused(f"!! no key slot for tree {tree} in this run: the one --remove-tree frees still "
                                  "holds the removed tree's key until this run has deleted it. Run again for "
                                  f"{tree} afterwards.")
            raise SlotRefused("!! at most four trees besides the fleet's own (ecdh-kms.cfn.yaml has four key slots)")
        slots[free[0]] = tree
    return slots


def main() -> int:
    existing = {}
    for line in os.environ.get("EXISTING", "").split():
        key, _, value = line.partition("=")
        existing[key] = value
    slots = pin(existing, os.environ.get("WANT", "").split(), given=bool(os.environ.get("GIVEN")),
                remove={r for r in os.environ.get("REMOVE", "").split(",") if r})
    print(" ".join(f"{k}={v}" for k, v in slots.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
