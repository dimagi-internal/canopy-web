"""A product's area manifest (`.canopy/product-areas.yaml`, CONTRACT §1): read it, check it, and diff it against the
areas canopy holds.

The manifest lives in the product's own repo and is written from reviewing its code and docs; canopy never takes it
as the truth on its own. An import is a DIFF of proposals (`diff`): areas the manifest names that canopy does not hold
(`new`), ones whose name, description or matchers differ (`changed`), and ones canopy holds that the manifest no longer
names (`gone`). An owner confirms or rejects each (`services.decide`)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import yaml

from . import vocabulary as v

#: The most areas one manifest may name (a product a user would recognise has 5-20).
MOST_AREAS = 60
#: The largest manifest text read, in characters.
MAX_TEXT = 200_000
NAME_MAX = 100
DESCRIPTION_MAX = 500


class ManifestError(ValueError):
    """The manifest is not one canopy can read: the message says where."""


@dataclass(frozen=True)
class AreaSpec:
    key: str
    name: str
    description: str = ""
    matchers: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "description": self.description, "matchers": self.matchers}


@dataclass(frozen=True)
class Manifest:
    product: str
    name: str
    areas: tuple[AreaSpec, ...]


def load(raw) -> dict:
    """The manifest as a dict, from YAML or JSON text or an object already parsed."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise ManifestError("the manifest is YAML or JSON text, or an object")
    if len(raw) > MAX_TEXT:
        raise ManifestError(f"the manifest is at most {MAX_TEXT} characters")
    try:
        got = json.loads(raw) if raw.lstrip().startswith("{") else yaml.safe_load(raw)
    except (ValueError, yaml.YAMLError) as e:
        raise ManifestError(f"the manifest does not parse: {str(e)[:200]}") from e
    if not isinstance(got, dict):
        raise ManifestError("the manifest is an object with product, name and areas")
    return got


def _text(value, what: str, most: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ManifestError(f"{what} is text")
    value = " ".join(value.split())
    if required and not value:
        raise ManifestError(f"{what} is required")
    if len(value) > most:
        raise ManifestError(f"{what} is at most {most} characters")
    return value


def parse(raw) -> Manifest:
    """`raw` checked: a kebab-case product slug, and areas each with a unique kebab-case key, a name, a description and
    matchers of the kinds `vocabulary.MATCHER_KINDS` names. ManifestError saying where, otherwise."""
    data = load(raw)
    extra = set(data) - {"product", "name", "areas", "description"}
    if extra:
        raise ManifestError(f"the manifest names product, name and areas, not {', '.join(sorted(extra))}")
    product = data.get("product")
    if not v.is_key(product or ""):
        raise ManifestError("product is the product's kebab-case slug")
    areas = data.get("areas")
    if not isinstance(areas, list) or not areas or len(areas) > MOST_AREAS:
        raise ManifestError(f"areas is a list of 1 to {MOST_AREAS}")
    seen: set[str] = set()
    specs = []
    for i, row in enumerate(areas):
        if not isinstance(row, dict):
            raise ManifestError(f"areas[{i}] is an object")
        key = row.get("key")
        if not v.is_key(key or "") or key == v.UNMAPPED:
            raise ManifestError(f"areas[{i}].key is kebab-case")
        if key in seen:
            raise ManifestError(f"areas[{i}].key {key!r} is named twice")
        seen.add(key)
        extra = set(row) - {"key", "name", "description", *v.MATCHER_KINDS}
        if extra:
            raise ManifestError(f"areas[{i}] ({key}) does not take {', '.join(sorted(extra))}")
        try:
            matchers = v.check_matchers({k: row[k] for k in v.MATCHER_KINDS if k in row})
        except ValueError as e:
            raise ManifestError(f"areas[{i}] ({key}): {e}") from e
        if not matchers.get("code"):
            raise ManifestError(f"areas[{i}] ({key}): name the code that implements it (code)")
        specs.append(AreaSpec(key=key, name=_text(row.get("name"), f"areas[{i}].name", NAME_MAX, required=True),
                              description=_text(row.get("description"), f"areas[{i}].description", DESCRIPTION_MAX),
                              matchers=matchers))
    return Manifest(product=product, name=_text(data.get("name"), "name", NAME_MAX) or product, areas=tuple(specs))


def spec_of(area) -> AreaSpec:
    """What a held `ProductArea` says now, as a spec (its pending change not applied)."""
    return AreaSpec(key=area.key, name=area.name, description=area.description or "", matchers=area.matchers or {})


@dataclass
class Diff:
    new: list[AreaSpec] = field(default_factory=list)
    changed: list[tuple[AreaSpec, AreaSpec]] = field(default_factory=list)   # (held, manifest)
    gone: list[AreaSpec] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    #: Keys the manifest names that were retired: a retired key is never reused, so these are refused.
    retired: list[str] = field(default_factory=list)


def diff(held, manifest: Manifest) -> Diff:
    """`held` (every area of the product, retired ones included) against the manifest."""
    out = Diff()
    by_key = {a.key: a for a in held if a.status != "retired"}
    retired = {a.key for a in held if a.status == "retired"}
    for spec in manifest.areas:
        area = by_key.pop(spec.key, None)
        if spec.key in retired:
            out.retired.append(spec.key)
        elif area is None:
            out.new.append(spec)
        elif spec_of(area) != spec:
            out.changed.append((spec_of(area), spec))
        else:
            out.unchanged.append(spec.key)
    out.gone = [spec_of(a) for a in by_key.values()]
    return out
