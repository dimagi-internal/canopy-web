"""A product's area manifest (`.canopy/product-areas.yaml`): read it, check it, and diff it against the
areas canopy holds.

The manifest lives in the product's own repo and is written, by an agent as a rule, from reviewing its code and docs. An
import (`services.import_manifest`) applies what is different (`diff`): areas the manifest names that canopy does not
hold (`new`), ones it now says something else about (`changed`), ones it named and no longer does (`gone`), and ones it
dropped before and names again (`back`). What a person changed or added here stays theirs."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace

import yaml

from . import vocabulary as v

#: The most areas one manifest may name (a product a user would recognise has 5-20).
MOST_AREAS = 60
#: The largest manifest text read, in characters.
MAX_TEXT = 200_000


class ManifestError(ValueError):
    """The manifest is not one canopy can read: the message says where."""


#: What a manifest says of an area, beside its key.
FIELDS = ("name", "description", "kind", "matchers")


@dataclass(frozen=True)
class AreaSpec:
    key: str
    name: str
    description: str = ""
    matchers: dict = field(default_factory=dict)
    kind: str = v.FEATURE

    def said(self) -> dict:
        """Everything but its key, as `ProductArea.manifest` keeps it."""
        return {f: getattr(self, f) for f in FIELDS}


@dataclass(frozen=True)
class Manifest:
    product: str
    #: What the file calls the product, for whoever reads the file: canopy keeps the name its owners gave it.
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


def _line(value, what: str, most: int, *, required: bool = False) -> str:
    try:
        return v.one_line(value, what, most, required=required)
    except ValueError as e:
        raise ManifestError(str(e)) from e


def parse(raw) -> Manifest:
    """`raw` checked: a kebab-case product slug, and areas each with a unique kebab-case key, a name, a description, a
    kind (`vocabulary.AREA_KINDS`, a feature when left out) and matchers of the kinds `vocabulary.MATCHER_KINDS` names.
    ManifestError saying where, otherwise."""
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
        extra = set(row) - {"key", "name", "description", "kind", *v.MATCHER_KINDS}
        if extra:
            raise ManifestError(f"areas[{i}] ({key}) does not take {', '.join(sorted(extra))}")
        kind = row.get("kind", v.FEATURE)
        if kind not in v.AREA_KINDS:
            raise ManifestError(f"areas[{i}] ({key}): kind is {' or '.join(v.AREA_KINDS)}")
        try:
            matchers = v.check_matchers({k: row[k] for k in v.MATCHER_KINDS if k in row})
        except ValueError as e:
            raise ManifestError(f"areas[{i}] ({key}): {e}") from e
        specs.append(AreaSpec(key=key, name=_line(row.get("name"), f"areas[{i}].name", v.NAME_MAX, required=True),
                              description=_line(row.get("description"), f"areas[{i}].description", v.DESCRIPTION_MAX),
                              matchers=matchers, kind=kind))
    return Manifest(product=product, name=_line(data.get("name"), "name", v.NAME_MAX), areas=tuple(specs))


def spec_of(area) -> AreaSpec:
    """What a held `ProductArea` says now, as a spec."""
    return AreaSpec(key=area.key, name=area.name, description=area.description or "", matchers=area.matchers or {},
                    kind=area.kind)


@dataclass
class Diff:
    new: list[AreaSpec] = field(default_factory=list)
    changed: list[tuple[AreaSpec, AreaSpec]] = field(default_factory=list)   # (held, what it becomes)
    gone: list[AreaSpec] = field(default_factory=list)
    back: list[AreaSpec] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    #: Keys the manifest names that a person retired: they stay retired.
    retired: list[str] = field(default_factory=list)
    #: Keys the manifest and the area disagree on, because a person changed the area here: their word stands.
    kept: list[str] = field(default_factory=list)

    def out(self, product_slug: str) -> dict:
        """As the routes answer (`schemas.ManifestImportOut`)."""
        def brief(specs):
            return [{"key": s.key, "name": s.name} for s in specs]

        return {"product": product_slug, "new": brief(self.new), "changed": brief(want for _, want in self.changed),
                "gone": brief(self.gone), "back": brief(self.back), "unchanged": self.unchanged,
                "retired": self.retired, "kept": self.kept}


def merged(area, spec: AreaSpec) -> AreaSpec:
    """What `area` becomes under `spec`: each field takes the manifest's word, unless a person changed that field here
    (it differs from what the manifest last said, `area.manifest`)."""
    held, base = spec_of(area), area.manifest
    if base is None:
        return spec if area.provenance == "manifest" else held
    theirs = {f: getattr(held, f) for f in FIELDS if f in base and getattr(held, f) != base[f]}
    return replace(spec, **theirs)


def diff(held, manifest: Manifest, *, dropped: frozenset[str] = frozenset()) -> Diff:
    """`held` (every area of the product, retired ones included) against the manifest. `dropped`: the retired keys a
    manifest retired, which one may bring back."""
    out = Diff()
    by_key = {a.key: a for a in held if a.status != "retired"}
    retired = {a.key for a in held if a.status == "retired"}
    for spec in manifest.areas:
        area = by_key.pop(spec.key, None)
        if spec.key in dropped:
            out.back.append(spec)
            continue
        if spec.key in retired:
            out.retired.append(spec.key)
            continue
        if area is None:
            out.new.append(spec)
            continue
        want = merged(area, spec)
        if want != spec:
            out.kept.append(spec.key)
        if want != spec_of(area):
            out.changed.append((spec_of(area), want))
        else:
            out.unchanged.append(spec.key)
    # Only what a manifest brought may a manifest take away.
    out.gone = [spec_of(a) for a in by_key.values() if a.manifest is not None or a.provenance == "manifest"]
    return out
