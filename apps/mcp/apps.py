from django.apps import AppConfig


def _is_tool_route(method: str, path: str) -> bool:
    from .api_tools import is_tool_route  # noqa: PLC0415 — api_tools loads fastmcp and the API schema; only a caller-token REST request pays for it

    return is_tool_route(method, path)


def _log_act_as_call(request, grant, status: int) -> None:
    from .audit import log_act_as_rest_call  # noqa: PLC0415 — as _is_tool_route: only an act-as REST request pays for it

    log_act_as_rest_call(request, grant, status)


def _changes_something(tool: str) -> bool:
    from .api_tools import changes_something  # noqa: PLC0415 — as _is_tool_route: only counting canopy's usage pays for it

    return changes_something(tool)


class McpConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.mcp"
    label = "mcp"

    def ready(self):
        # REST takes a caller token only where this server would.
        # Registered rather than imported: `tokens` sits a layer below `mcp`.
        from apps.tokens import middleware  # noqa: PLC0415 — AppConfig.ready() wiring, after the app registry is loaded

        middleware.caller_token_routes = _is_tool_route
        # Every REST request an act-as-you token makes is a call-log row (this app's table).
        middleware.act_as_call_log = _log_act_as_call

        # Canopy's own usage counts the calls that change something; which those are is this server's to say.
        from apps.products import canopy_usage  # noqa: PLC0415 — as above

        canopy_usage.register_changes_something(_changes_something)
