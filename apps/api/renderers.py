"""The API's JSON renderer (pydantic-core's writer) + problem+json content-type override."""
from __future__ import annotations

import json

from django.core.serializers.json import DjangoJSONEncoder
from ninja.renderers import BaseRenderer
from pydantic_core import PydanticSerializationError, to_json


def json_bytes(data) -> bytes:
    """`data` as compact JSON: UTC as `Z`, NaN and infinity as `null`. Raises
    `PydanticSerializationError` on what it cannot write: nesting deeper than 254,
    text that is not valid Unicode, or a type it does not know."""
    return to_json(data, inf_nan_mode="null")


class JsonRenderer(BaseRenderer):
    media_type = "application/json"

    def render(self, request, data, *, response_status):
        try:
            return json_bytes(data)
        except PydanticSerializationError:
            # Free-form JSON a caller stored (a jsonb payload) may nest deeper than
            # `json_bytes` writes. The standard encoder writes it; it is slower, so it is
            # only the fallback.
            return json.dumps(data, cls=DjangoJSONEncoder, ensure_ascii=False).encode()


class ProblemJsonRenderer(JsonRenderer):
    """Used by the global error handler — sets `application/problem+json`."""

    media_type = "application/problem+json"
