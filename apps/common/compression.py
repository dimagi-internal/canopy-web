"""JSON answers are sent gzipped: a session list or a board is 4 to 6 times smaller on the wire.

Django's `GZipMiddleware`, narrowed to where it is safe and pays:

- **a whole JSON answer to a GET, never a stream.** Files and server-sent events are streamed
  (built files are compressed at image build instead: `Dockerfile`, `whitenoise.compress`);
- **never an answer with an `ETag`.** Gzip must weaken the tag (`W/`), and the runner's `/sync` and
  the A2A card compare theirs exactly, so a weakened one would never match again;
- **never to another site's page.** The size of a compressed answer can leak what is in it to
  someone who can make a victim's browser ask for it (BREACH). A browser says who asked in
  `Sec-Fetch-Site`, so only canopy's own pages, a typed address and non-browsers are answered
  compressed. Django's random padding is on as well.
"""
from __future__ import annotations

from django.middleware.gzip import GZipMiddleware

#: Below this an answer fits in a packet or two either way.
MIN_BYTES = 1400
#: `Sec-Fetch-Site` values that are not another site's page; "" is a client that is no browser.
OWN_PAGE = frozenset({"", "same-origin", "none"})


class JsonGzipMiddleware(GZipMiddleware):
    def process_response(self, request, response):
        if (
            request.method != "GET"
            or response.streaming
            or response.get("Content-Type", "").partition(";")[0].strip() != "application/json"
            or response.has_header("ETag")
            or request.headers.get("Sec-Fetch-Site", "") not in OWN_PAGE
            or len(response.content) < MIN_BYTES
        ):
            return response
        return super().process_response(request, response)
