"""JSON calls through the test client. For bearer credentials see `tests.token_helpers`."""
from __future__ import annotations

import json

from django.test import Client

from tests.fixtures.accounts import logged_in
from tests.token_helpers import bearer_headers


def send_json(c, method: str, path: str, body=None, **extra):
    """`method` on `path` with `body` as JSON (`{}` when there is none)."""
    return getattr(c, method)(path, data=json.dumps({} if body is None else body), content_type="application/json",
                              **extra)


def post_json(c, path: str, body=None, **extra):
    return send_json(c, "post", path, body, **extra)


def put_json(c, path: str, body=None, **extra):
    return send_json(c, "put", path, body, **extra)


def patch_json(c, path: str, body=None, **extra):
    return send_json(c, "patch", path, body, **extra)


def get_as(user, path: str):
    """GET `path` in a browser signed in as `user`."""
    return logged_in(user).get(path)


def with_bearer(token: str, method: str, path: str, **kw):
    """`method` on `path` as the holder of `token`."""
    return getattr(Client(), method)(path, **bearer_headers(token), **kw)


def get_with_bearer(token: str, path: str):
    return with_bearer(token, "get", path)


def error_of(resp) -> str:
    return resp.json().get("error")
