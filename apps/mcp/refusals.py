"""A call canopy refused, as opposed to one that failed.

FastMCP logs a `ToolError` at its `log_level`, ERROR by default, and an ERROR line is what canopy reports as a
problem of its own (`apps/products/own_errors.py`). A caller being told "not found" or "not yours" is the product
working, so it is logged as a warning; the caller reads the same words either way."""
from __future__ import annotations

import logging

import httpx2
from fastmcp.exceptions import FastMCPError, ToolError


class Refusal(ToolError):
    """The caller may not, or asked wrongly. Raise a plain `ToolError` for what is canopy's own failure."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args, log_level=logging.WARNING)


def as_tool_error(exc: Exception) -> ToolError:
    """What a route tool raises for `exc`: a 4xx answer is a `Refusal`; a 5xx, a timeout or a bug stays an ERROR."""
    if isinstance(exc, httpx2.HTTPStatusError) and 400 <= exc.response.status_code < 500:
        return Refusal(str(exc))
    level = exc.log_level if isinstance(exc, FastMCPError) else logging.ERROR
    return ToolError(str(exc), log_level=level)
