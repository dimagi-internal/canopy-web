"""The account menu's one record per person (docs/architecture/account-menu.md)."""
from __future__ import annotations

from django.conf import settings
from django.db import models

class AccountMenu(models.Model):
    """A person's menu: `entries`, first to last, each `{"id": <offer id>, "show": [child ids] | null}`. `show` is
    which items they keep under it, in order; null is every item the entry offers. The menu is the one place that
    says what is in it: an app only offers (`providers`), and an entry whose offer is gone (an app they can no longer
    open, an app withdrawn from the store) is not shown, and comes back if the offer does."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    entries = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
