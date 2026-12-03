"""The view behind every API route, for tests that read the routes' code."""
from __future__ import annotations

from apps.api.api import api


def route_views() -> dict:
    """operationId -> its view function."""
    api.get_openapi_schema()  # binds the routers
    out = {}
    for bound in api._get_bound_routers():
        for path_view in bound.path_operations.values():
            for op in path_view.operations:
                out[op.operation_id or api.get_openapi_operation_id(op)] = op.view_func
    return out
