"""Reading a collection a page at a time: an answer says when it was cut, the next page starts where this one
ended whatever changed meanwhile, and a filter is applied whole or refused."""
from __future__ import annotations

import json

import pytest

from apps.workspace_apps import paging, services
from apps.workspace_apps.models import LIVE, AppInstallation, AppRecord
from tests.fixtures.workspace_apps import BASE, J, _client

pytestmark = pytest.mark.django_db

APP = {
    "key": "stock", "name": "Stock", "version": "1",
    "collections": {"item": {"read": "member", "public": {"fields": ["name", "size"], "where": {"shown": True}}, "fields": {
        "name": {"type": "text"}, "size": {"type": "number"}, "due": {"type": "date"}, "shown": {"type": "bool"},
        "blob": {"type": "json"}}}},
    "actions": {"add": {"role": "member", "op": "create", "collection": "item", "input": ["name", "size", "due"]}},
    "pages": [{"slug": "home", "title": "Home", "audience": "member", "code": "function View() { return <div/>; }"}],
}
URL = f"{BASE}/stock/query"


@pytest.fixture()
def stock(world):
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": APP}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="stock")


def _fill(inst, rows):
    return [AppRecord.objects.create(installation=inst, space=LIVE, collection="item", data=d) for d in rows]


def _get(client, **q):
    if "where" in q:
        q["where"] = json.dumps(q["where"])
    return client.get(URL, {"collection": "item", **q})


def _walk(client, meanwhile=lambda n: None, **q):
    names, after, n = [], "", 0
    while True:
        r = _get(client, **q, **({"after": after} if after else {}))
        assert r.status_code == 200, r.content
        names += [row["name"] for row in r.json()]
        n += 1
        if r[paging.MORE] == "false":
            assert paging.NEXT not in r
            return names
        after = r[paging.NEXT]
        meanwhile(n)


def test_an_answer_says_whether_more_match(stock, world):
    _fill(stock, [{"name": str(i)} for i in range(5)])
    c = _client(world["viewer"])
    cut, whole = _get(c, limit=4), _get(c, limit=5, count=True)
    assert (len(cut.json()), cut[paging.MORE], paging.COUNT in cut) == (4, "true", False)
    assert (len(whole.json()), whole[paging.MORE], whole[paging.COUNT]) == (5, "false", "5")


def test_pages_neither_repeat_nor_skip_while_records_come_and_go(stock, world):
    recs = _fill(stock, [{"name": str(i)} for i in range(9)])

    def meanwhile(n):
        AppRecord.objects.create(installation=stock, space=LIVE, collection="item", data={"name": f"new{n}"})
        recs[9 - n].delete()  # one already read: an offset would now skip a record

    assert _walk(_client(world["viewer"]), meanwhile, limit=2) == [str(i) for i in range(8, -1, -1)]


@pytest.mark.parametrize("order, want", [("size", ["d", "b", "a", "e", "c"]), ("-size", ["e", "c", "b", "a", "d"])])
def test_pages_by_a_field_with_ties_and_records_without_it(stock, world, order, want):
    # Equal sizes go newest first either way; no size sorts above every size, as PostgreSQL has it.
    _fill(stock, [{"name": "a", "size": 3}, {"name": "b", "size": 3}, {"name": "c"}, {"name": "d", "size": 1.5}, {"name": "e"}])
    c = _client(world["viewer"])
    for limit in (1, 2, 3, 5):
        assert _walk(c, order=order, limit=limit) == want


def test_ranges_and_lists(stock, world):
    _fill(stock, [{"name": "a", "size": 3, "due": "2026-01-31"}, {"name": "b", "size": 10, "due": "2026-02-01"}, {"name": "c"}])
    c = _client(world["viewer"])

    def names(where):
        r = _get(c, where=where, order="name")
        assert r.status_code == 200, r.content
        return "".join(row["name"] for row in r.json())

    assert names({"size": {"gte": 3, "lt": 10}}) == "a"
    assert names({"size": {"gt": 3}}) == "b"
    assert names({"due": {"gte": "2026-01-01", "lt": "2026-02-01"}}) == "a"
    assert names({"created_at": {"gte": "2020-01-01"}}) == "abc"
    assert names({"created_at": {"lt": "2020-01-01T00:00:00Z"}}) == ""
    assert names({"size": [3, None]}) == "ac"
    assert names({"name": ["a", *map(str, range(199))]}) == "a"


@pytest.mark.parametrize("field", ["id", "name", "size"])
def test_an_empty_list_matches_nothing_wherever_records_are_read(stock, world, field):
    from apps.workspace_apps.agent_host import Host

    _fill(stock, [{"name": "a", "size": 1, "shown": True}, {"name": "b", "shown": True}])
    where = {field: []}
    page = _get(_client(world["viewer"]), where=where, count=True, limit=1)
    assert (page.json(), page[paging.COUNT], page[paging.MORE]) == ([], "0", "false")
    after = _get(_client(world["viewer"]), limit=1)[paging.NEXT]
    assert _get(_client(world["viewer"]), where=where, limit=1, after=after).json() == []
    seen = services.read_page(stock, roles={"public"}, collection="item", public=True, where=where, count=True)
    assert (seen.rows, seen.count) == ([], 0)
    told = Host().query("dimagi", "stock", world["viewer"], collection="item", where=where, order="", limit=5, count=True)
    assert (told["records"], told["count"], told["more"]) == ([], 0, False)


def test_a_pages_source_may_not_be_published_with_an_empty_list(world):
    page = {**APP["pages"][0], "sources": [{"alias": "none", "collection": "item", "where": {"name": []}}]}
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": {**APP, "pages": [page]}}, content_type=J)
    assert r.status_code == 422 and "sources[0].where.name" in r.json()["detail"], r.content


@pytest.mark.parametrize("q, why", [
    ({"where": {"name": [str(i) for i in range(201)]}}, "at most 200"),
    ({"where": {"name": {"gt": "a"}}}, "not a number or a date"),
    ({"where": {"size": {"gt": "3"}}}, "must be a number"),
    ({"where": {"size": {"above": 3}}}, "takes gt"),
    ({"where": {"due": {"gt": "soon"}}}, "must be a date"),
    ({"where": {"created_at": "2026-01-01"}}, "not a field"),
    ({"after": "nonsense"}, "unchanged"),
])
def test_what_a_read_refuses(stock, world, q, why):
    r = _get(_client(world["viewer"]), **q)
    assert r.status_code == 422 and why in r.json()["detail"], r.content


def test_a_cursor_is_for_the_order_it_came_from_and_opens_nothing(stock, world):
    _fill(stock, [{"name": "a"}, {"name": "b"}])
    after = _get(_client(world["viewer"]), limit=1)[paging.NEXT]
    assert "keep the same order" in _get(_client(world["viewer"]), after=after, order="name").json()["detail"]
    assert _get(_client(world["outsider"]), after=after).status_code in (403, 404)


def test_a_visitor_pages_within_the_public_projection(stock, world):
    _fill(stock, [{"name": "a", "shown": True, "due": "2026-01-01"}, {"name": "b", "shown": False}, {"name": "c", "shown": True}])
    one = services.read_page(stock, roles={"public"}, collection="item", public=True, limit=1, count=True)
    assert ([r["name"] for r in one.rows], one.more, one.count) == (["c"], True, 2)
    two = services.read_page(stock, roles={"public"}, collection="item", public=True, limit=1, after=one.next)
    assert ([r["name"] for r in two.rows], two.more, "due" in two.rows[0]) == (["a"], False, False)
    with pytest.raises(ValueError, match="may read"):
        services.read_page(stock, roles={"public"}, collection="item", public=True, where={"due": {"gt": "2020-01-01"}})


def test_an_agents_read_says_so_too(stock, world):
    from apps.workspace_apps.agent_host import Host

    _fill(stock, [{"name": "a"}, {"name": "b"}])
    ask = lambda **q: Host().query("dimagi", "stock", world["viewer"], collection="item", where=None, order="", **q)  # noqa: E731
    first = ask(limit=1, count=True)
    assert (first["more"], first["count"], [r["name"] for r in first["records"]]) == (True, 2, ["b"])
    last = ask(limit=1, after=first["next"])
    assert (last["more"], "next" in last, [r["name"] for r in last["records"]]) == (False, False, ["a"])


def test_a_tools_answer_says_so_beside_the_rows(stock, world):
    from asgiref.sync import async_to_sync

    from apps.mcp.server import mcp
    from tests.fixtures.mcp_calls import as_claims

    _fill(stock, [{"name": "a"}, {"name": "b"}])
    user = world["viewer"]
    args = {"workspace": "dimagi", "key": "stock", "collection": "item", "limit": 1, "count": True}
    with as_claims(sub=str(user.pk), user_id=user.pk, auth_method="pat"):
        first = async_to_sync(mcp.call_tool)("query_workspace_app", args).structured_content
        last = async_to_sync(mcp.call_tool)("query_workspace_app", {**args, "after": first["next"]}).structured_content
    assert (first["more"], first["count"], [r["name"] for r in first["result"]]) == (True, 2, ["b"])
    assert (last["more"], "next" in last, [r["name"] for r in last["result"]]) == (False, False, ["a"])


@pytest.mark.parametrize("cursor", ["x", "", None, "W10", paging._pack("-created_at", float("inf"), 1)])
def test_a_made_up_place_is_refused(cursor):
    with pytest.raises(ValueError, match="unchanged"):
        paging._unpack(cursor, "-created_at")
