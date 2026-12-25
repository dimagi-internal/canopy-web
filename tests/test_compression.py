"""What is sent gzipped, and what must not be (apps/common/compression.py)."""
import gzip
import json

import pytest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import RequestFactory, override_settings
from whitenoise.compress import main as compress_files

from apps.common.compression import JsonGzipMiddleware
from config.static_middleware import CanopyWhiteNoiseMiddleware

ROWS = {"rows": [{"id": i, "title": "a session"} for i in range(200)]}


def _answer(response, method="get", **headers):
    headers = {"Accept-Encoding": "gzip, br", **{k.replace("_", "-"): v for k, v in headers.items()}}
    request = getattr(RequestFactory(), method)("/api/x/", headers=headers)
    return JsonGzipMiddleware(lambda r: response)(request)


@pytest.mark.parametrize("site", [{}, {"Sec_Fetch_Site": "same-origin"}, {"Sec_Fetch_Site": "none"}])
def test_a_json_answer_is_gzipped_and_unchanged_inside(site):
    r = _answer(JsonResponse(ROWS), **site)
    assert r["Content-Encoding"] == "gzip" and "Accept-Encoding" in r["Vary"]
    assert int(r["Content-Length"]) == len(r.content) < len(json.dumps(ROWS)) / 4
    assert json.loads(gzip.decompress(r.content)) == ROWS


@pytest.mark.parametrize("site", ["cross-site", "same-site", "anything-new"])
def test_another_sites_page_is_never_answered_compressed(site):
    assert not _answer(JsonResponse(ROWS), Sec_Fetch_Site=site).has_header("Content-Encoding")


def test_a_client_that_does_not_take_gzip_gets_plain_json():
    r = _answer(JsonResponse(ROWS), Accept_Encoding="identity")
    assert not r.has_header("Content-Encoding") and json.loads(r.content) == ROWS


def test_an_etag_is_left_exactly_as_it_was():
    r = _answer(JsonResponse(ROWS, headers={"ETag": '"v7"'}))
    assert r["ETag"] == '"v7"' and not r.has_header("Content-Encoding")


def test_a_stream_a_write_a_small_answer_and_html_are_left_alone():
    stream = StreamingHttpResponse(iter([b"data: 1\n\n"] * 500), content_type="text/event-stream")
    json_stream = StreamingHttpResponse(iter([b"[1]" * 1000]), content_type="application/json")
    for r in (_answer(stream), _answer(json_stream), _answer(JsonResponse(ROWS), method="post"),
              _answer(JsonResponse({"ok": True})), _answer(HttpResponse("<p>x</p>" * 1000))):
        assert not r.has_header("Content-Encoding")


@pytest.mark.django_db
def test_the_live_stack_gzips_a_large_api_answer(client):
    """Wired in, outside whatever builds the answer."""
    r = client.get("/api/openapi.json", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r["Content-Encoding"] == "gzip" and json.loads(gzip.decompress(r.content))["paths"]


def test_a_built_file_is_served_from_the_copy_made_at_build(tmp_path):
    """The Dockerfile's step and the static middleware agree on what the copy is called."""
    (tmp_path / "assets").mkdir()
    code = b"export const answer = 42;\n" * 500
    (tmp_path / "assets" / "index-D2OGee1N.js").write_bytes(code)
    compress_files(["--quiet", str(tmp_path)])
    with override_settings(WHITENOISE_ROOT=str(tmp_path), WHITENOISE_AUTOREFRESH=False, WHITENOISE_USE_FINDERS=False):
        serve = CanopyWhiteNoiseMiddleware(lambda r: HttpResponse(status=404))

        def get(accept):
            return serve(RequestFactory().get("/assets/index-D2OGee1N.js", headers={"Accept-Encoding": accept}))

        small, plain = get("gzip, deflate, br"), get("identity")
        body = b"".join(small.streaming_content)
        assert small["Content-Encoding"] == "gzip" and len(body) == int(small["Content-Length"]) < len(code) / 4
        assert gzip.decompress(body) == code and "Accept-Encoding" in small["Vary"]
        assert not plain.has_header("Content-Encoding") and b"".join(plain.streaming_content) == code
