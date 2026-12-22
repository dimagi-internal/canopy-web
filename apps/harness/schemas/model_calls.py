"""What a runner and canopy exchange about one plain model call (`apps/harness/model_calls.py`)."""
from __future__ import annotations

from typing import Any

from ninja import Field, Schema


class ModelCallOut(Schema):
    #: The body as the site sent it, for Anthropic's `POST /v1/messages`.
    body: dict[str, Any]
    #: The site's own `anthropic-beta` values.
    betas: str = ""


class ModelCallError(Schema):
    status: int = Field(ge=400, le=599)
    type: str = Field(max_length=60)
    message: str = Field(max_length=2000)


class ModelCallPartIn(Schema):
    seq: int = Field(ge=0)
    events: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    done: bool = False
    error: ModelCallError | None = None


class ModelCallPartOut(Schema):
    #: False: the site hung up or the call is over, so stop.
    listening: bool
