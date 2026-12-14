"""The account menu's own state. What each entry IS stays with the app that adds it (`local_apps.LocalAppMenuChoice`,
`workspace_apps.AppMenuPin`); this holds only how the person arranged them."""
from __future__ import annotations

from django.conf import settings
from django.db import models


class AccountMenuOrder(models.Model):
    """The order a person keeps their account menu in: entry ids (`services.Entry.id`), first to last. An entry not
    listed (new, or never moved) follows the listed ones in its default place; an id no longer in the menu is
    ignored, and dropped the next time they reorder."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    ids = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
