"""A host site's fields have one name each, on the page, in refusals, in the approval, the API and the docs.

A person was once given the values to type under names the screen did not use, in another order: the form, its hints, the
connection test, the docs and the API each had their own words. `apps/embedding/site_fields.py` is the list; these hold
everything else to it.
"""
from __future__ import annotations

import re

import pytest

from apps.approvals.kinds.host_site_connect import Params
from apps.embedding import connection_test, host_sites_api, site_fields
from apps.host_grants import api as host_grants_api
from tests._source import ROOT

pytestmark = pytest.mark.guard

LABELS = site_fields.LABELS
PAGE = ROOT / "frontend/src/pages/hostSites"
GUIDE = ROOT / "docs/architecture/embedding-a-canopy-agent.md"
#: The signed `site.json` calls two of them by shorter names.
WIRE = {"issuer": "host_issuer", "mcp_resource": "host_mcp_resource"}

#: Other names these fields have gone by. Each says which label replaces it.
RETIRED = {
    r"JWKS URLs?": "jwks_url",
    r"signing keys? URL \(JWKS\)": "jwks_url",
    r"keys? URL\b(?<!Signing keys URL)": "jwks_url",
    r"frame origins": "origins",
    r"host issuer": "host_issuer",
    r"host MCP resource|MCP resource URL": "host_mcp_resource",
}


def _docs():
    return [*(ROOT / "docs/architecture").glob("*.md"), *(ROOT / "docs/runbooks").glob("*.md")]


def test_the_page_and_the_server_hold_the_same_labels_in_the_same_order():
    src = (PAGE / "fields.ts").read_text()
    block = re.search(r"SITE_FIELDS = \{\n(.*?)\n\} as const", src, re.S).group(1)
    page = [(k, a or b) for k, a, b in re.findall(r"""^  (\w+): (?:'([^']*)'|"([^"]*)"),$""", block, re.M)]
    assert page == list(LABELS.items())


def test_the_guide_lists_every_field_by_its_label_in_the_pages_order():
    rows = re.findall(r"^\| ([^|]+?) \| `(\w+)` \| [^|]+ \|$", GUIDE.read_text(), re.M)
    assert [(field, label) for label, field in rows if field in LABELS] == list(LABELS.items())


@pytest.mark.parametrize("schema", [host_sites_api.ConnectIn, host_sites_api.UpdateIn, Params, host_grants_api.SiteFactsOut])
def test_the_api_names_each_field_as_the_page_does_in_its_order(schema):
    fields = {WIRE.get(name, name): f for name, f in schema.model_fields.items()}
    ours = [name for name in fields if name in LABELS]
    assert ours == [name for name in LABELS if name in ours]
    for name in ours:
        assert (fields[name].description or "").startswith(f'"{LABELS[name]}" on the Host sites page.'), name


def _retired(text: str) -> list[str]:
    text = " ".join(text.split())        # a name may be broken over two lines
    return [f"say {LABELS[field]!r}, not {m.group(0)!r}: …{text[max(0, m.start() - 40):m.end() + 20]}…"
            for pattern, field in RETIRED.items() for m in re.finditer(pattern, text, re.IGNORECASE)
            if m.group(0) != LABELS[field]]


def test_no_doc_uses_another_name():
    hits = [f"{p.relative_to(ROOT)}: {hit}" for p in _docs() for hit in _retired(p.read_text())]
    assert not hits, "\n".join(hits)


def test_a_doc_that_names_the_api_field_gives_its_label():
    """`name`, `agents` and `origins` are ordinary words; these four mean only a host site's field."""
    hits = [f"{p.relative_to(ROOT)} names `{field}` and never says {LABELS[field]!r}"
            for p in _docs() for field in ("jwks_url", "public_keys", "host_issuer", "host_mcp_resource")
            if f"`{field}`" in p.read_text() and LABELS[field] not in p.read_text()]
    assert not hits, "\n".join(hits)


def test_what_canopy_says_uses_no_other_name():
    """The words a person reads: the page's components, refusals, the connection test and the approval."""
    files = [*PAGE.glob("*.tsx"), ROOT / "frontend/src/pages/HostSitesPage.tsx",
             *(ROOT / "apps/embedding").glob("*.py"), *(ROOT / "apps/approvals/kinds").glob("host_site_*.py"),
             *(ROOT / "apps/host_grants").glob("*.py")]
    said = re.compile(r"""(?<!["'])(?:"(?!"")[^"\n]*"|'(?!'')[^'\n]*'|`[^`\n]*`|>[^<>{}\n]+<)""")
    hits = []
    for p in files:
        # Docstrings and comments are for maintainers, who know the wire's words.
        text = re.sub(r'"""[\s\S]*?"""|^\s*(?:#|//|\*|/\*).*$', "", p.read_text(), flags=re.M)
        hits += [f"{p.relative_to(ROOT)}: {hit}" for s in said.findall(text) for hit in _retired(s)]
    assert not hits, "\n".join(hits)


def test_the_connection_test_names_the_fields_it_checks():
    said = connection_test.LABELS
    assert LABELS["jwks_url"] in said["jwks_reachable"]
    assert LABELS["host_issuer"] in said["as_metadata_reachable"]
    assert LABELS["host_mcp_resource"] in said["prm_reachable"]
