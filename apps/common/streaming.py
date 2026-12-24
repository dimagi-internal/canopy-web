"""Send a sync iterable as a streamed response without reading it all first.

Under ASGI, Django turns a SYNC iterator into a whole list in memory before the first
byte leaves, and warns about it on every response. `chunks` hands it an async iterator
that reads one chunk at a time instead. A WSGI request (the tests' client) keeps the
sync one, which Django would otherwise have to collect the same way.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Iterable

from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIRequest


async def _one_at_a_time(source: Iterable[bytes]) -> AsyncIterator[bytes]:
    # `sync_to_async` keeps to the request's own thread, so a source that reads the
    # database uses the request's connection.
    items = iter(source)
    while (chunk := await sync_to_async(next)(items, None)) is not None:
        yield chunk


def chunks(request, source: Iterable[bytes]) -> Iterable[bytes] | AsyncIterator[bytes]:
    """`source`, in the form this request's server streams without collecting it."""
    return _one_at_a_time(source) if isinstance(request, ASGIRequest) else source
