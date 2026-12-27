"""An app page's code: its own size limit, what the publisher is told before it, and sending the browser only
the page it opens."""
from __future__ import annotations

import copy

import pytest

from apps.dynamic_views import services as dv
from apps.workspace_apps import manifest as mf
from apps.workspace_apps import services
from tests.fixtures.workspace_apps import BASE, J, _client

VIEW = "function View() { return <p>hello</p> }\n"


def _of(size: int) -> str:
    line = "// a page somebody wrote, one readable line at a time\n"
    return (VIEW + line * (size // len(line) + 1))[:size]


def test_an_app_page_may_be_larger_than_a_view_and_a_slot_fill_may_not():
    assert mf.check_page_code("pages[0]", _of(dv.MAX_CODE_BYTES + 1))
    assert mf.check_page_code("pages[0]", _of(mf.MAX_PAGE_CODE_BYTES))
    with pytest.raises(ValueError) as refused:
        mf.check_page_code("pages[0]", _of(mf.MAX_PAGE_CODE_BYTES + 1))
    said = str(refused.value)
    assert "500001 bytes" in said.replace(",", "") and "500000" in said.replace(",", "") and "bundle" in said
    fill = "function Fill(props) { return null }\n"
    with pytest.raises(ValueError, match="200,000 bytes"):
        mf.check_page_code("slots", fill + "//" + "x" * dv.MAX_CODE_BYTES, fill=True)
    with pytest.raises(ValueError):
        dv.validate_code(_of(dv.MAX_CODE_BYTES + 1))


def test_the_limit_counts_bytes_not_characters():
    with pytest.raises(ValueError):
        mf.check_page_code("pages[0]", VIEW + "// " + "é" * (mf.MAX_PAGE_CODE_BYTES // 2))


def test_the_publisher_is_told_of_a_large_page_and_of_shortened_code():
    short = VIEW + "".join(f"const {a}{b} = 1;\n" for a in "abcdefgh" for b in "abcdefgh")
    written = VIEW + "".join(f"const total{a}{b} = 1;\n" for a in "abcdefgh" for b in "abcdefgh") + "let i = 0, x = 1;"
    said = mf.page_warnings({"pages": [
        {"slug": "small", "code": VIEW}, {"slug": "large", "code": _of(mf.WARN_PAGE_CODE_BYTES + 1)},
        {"slug": "short", "code": short}, {"slug": "written", "code": written},
        {"slug": "bundle", "kind": "bundle", "entry": "a.html"}]})
    assert len(said) == 2
    assert "'large'" in said[0] and "250,001" in said[0] and "'short'" in said[1] and "shortened" in said[1]


def test_the_bundled_app_gets_no_warning():
    assert mf.page_warnings(mf.validate(copy.deepcopy(services._read_bundled("hiring")))) == []


@pytest.mark.django_db
def test_one_pages_code_is_sent_when_asked_and_everything_when_not(world, hiring):
    c = _client(world["admin"])
    whole = c.get(f"{BASE}/hiring").json()
    assert whole["manifest"] and all(p["code"] and not p["code_left_out"] for p in whole["pages"])
    last = [p for p in whole["pages"] if p["audience"] == "member"][-1]["slug"]
    one = c.get(f"{BASE}/hiring?code={last}").json()
    assert [p["slug"] for p in one["pages"]] == [p["slug"] for p in whole["pages"]]
    assert [p["slug"] for p in one["pages"] if not p["code_left_out"]] == [last]
    assert all(p["code"] == "" and p["fills"] == {} for p in one["pages"] if p["code_left_out"])
    assert next(p for p in one["pages"] if p["slug"] == last)["code"] == next(p for p in whole["pages"] if p["slug"] == last)["code"]
    assert one["manifest"] is None
    changed = {"pages", "manifest"}
    assert {k: v for k, v in one.items() if k not in changed} == {k: v for k, v in whole.items() if k not in changed}
    # No such page, or none named: the page the app opens at.
    first = next(p["slug"] for p in whole["pages"] if p["audience"] == "member" and p.get("nav", True))
    for asked in ("", "no-such-page"):
        got = c.get(f"{BASE}/hiring?code={asked}").json()
        assert [p["slug"] for p in got["pages"] if not p["code_left_out"]] == [first]


@pytest.mark.django_db
def test_asking_for_a_page_you_may_not_open_does_not_send_it(world, hiring):
    m = copy.deepcopy(hiring.manifest)
    c = _client(world["viewer"])
    mine = {p["slug"] for p in c.get(f"{BASE}/hiring").json()["pages"]}
    others = [p["slug"] for p in m["pages"] if p["slug"] not in mine]
    assert others, "the fixture has a page this person may not open"
    got = c.get(f"{BASE}/hiring?code={others[0]}").json()
    assert {p["slug"] for p in got["pages"]} == mine


@pytest.mark.django_db
def test_the_review_of_a_draft_and_its_release_carry_the_warnings(world, hiring):
    c = _client(world["admin"])
    d = c.post(f"{BASE}/hiring/draft", {}, content_type=J).json()
    assert d["review"]["warnings"] == []
