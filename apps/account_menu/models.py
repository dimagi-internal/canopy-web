"""The account menu's own state. What each entry IS stays with the app that adds it (`local_apps.LocalAppMenuChoice`,
`workspace_apps.AppMenuPin`); this holds only how the person arranged them."""
from __future__ import annotations

from django.conf import settings
from django.db import models


class AccountMenuOrder(models.Model):
    """How a person arranged their account menu. `ids`: the order, entry ids (`services.Entry.id`) first to last; an
    entry not listed (new, or never moved) follows the listed ones in its default place, and an id no longer in the
    menu is ignored and dropped the next time they reorder. `hidden`: local-app items they took out whose app has no
    on/off setting for them (an item with one is switched off in the app instead, `local_apps.set_menu_item`)."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    ids = models.JSONField(default=list, blank=True)
    hidden = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
