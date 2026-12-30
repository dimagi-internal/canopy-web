"""MCP audit log.

One row per MCP tool invocation: who called it, which tool, a short
summary of the args, when, and whether it succeeded. Written by the
tool wrapper in `apps.mcp.audit` on every call (best-effort — an audit
write failure must never mask the tool result).
"""
from __future__ import annotations

from django.conf import settings
from django.db import models


class MCPAuditLog(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_audit_logs",
    )
    tool = models.CharField(max_length=200, db_index=True)
    # The tenant the call acted in: the `workspace` the tool was given, else
    # the caller's sole workspace, else blank (a flat call by someone in several
    # workspaces reads across all of them, and is attributed to none). A slug,
    # not an FK, because the log must outlive what it describes. It is what lets
    # a workspace ADMIN read the calls made in their workspace (`LOGS_READ`);
    # a blank row is read only by its caller.
    workspace_slug = models.CharField(max_length=64, blank=True, default="")
    args_summary = models.CharField(max_length=500, blank=True, default="")
    ok = models.BooleanField(default=True)
    error = models.CharField(max_length=500, blank=True, default="")
    # A call made with an act-as-you token (`apps/harness/act_as.py`): `user` is the
    # PERSON it acted as, and these name the agent that acted and the grant it held —
    # "<agent> as <person>". Blank for every other call.
    acting_agent = models.CharField(max_length=64, blank=True, default="")
    act_as_grant = models.CharField(max_length=36, blank=True, default="")
    # The turn the call was made in, from the credential it came with (`harness.turn_asker.turn_id_of`),
    # and the request that carried it, which joins the row to the log lines (docs/architecture/logging.md).
    # Blank when the call was made in no turn, or by a tool that is no REST route (no request of its own).
    turn_id = models.CharField(max_length=36, blank=True, default="", db_default="")
    request_id = models.CharField(max_length=128, blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "mcp_audit_log"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            # `tool` has its own index; a (tool, -created_at) one was never used.
            models.Index(fields=["workspace_slug", "-created_at"]),
        ]

    def __str__(self):
        status = "ok" if self.ok else "ERR"
        return f"[{status}] {self.tool} by {self.user_id} @ {self.created_at:%Y-%m-%d %H:%M}"
