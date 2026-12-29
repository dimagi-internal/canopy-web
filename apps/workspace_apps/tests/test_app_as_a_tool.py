"""Reading an installed app as a tool fits one answer; its pages' code is asked for page by page."""
from __future__ import annotations

import json

import pytest
from asgiref.sync import async_to_sync

from apps.mcp import list_answers
from apps.mcp.server import mcp
from tests.fixtures.mcp_calls import as_pat_of

pytestmark = pytest.mark.django_db


def test_an_app_with_much_code_is_told_without_it(world, hiring):
    def read(**more):
        return async_to_sync(mcp.call_tool)(
            "get_workspace_app", {"workspace": "dimagi", "key": "hiring", **more}).structured_content

    with as_pat_of(world["admin"]):
        app = read()
        assert len(json.dumps(app, ensure_ascii=False)) <= list_answers.MAX_LIST_CHARS
        assert app["key"] == "hiring" and "`code`" in app["shortened"]
        slugs = [p["slug"] for p in app["pages"]]
        assert slugs and all(p["code_left_out"] for p in app["pages"] if p["kind"] != "bundle")
        page = next(p for p in read(code=slugs[0])["pages"] if p["slug"] == slugs[0])
        assert page["code"] and not page["code_left_out"]
