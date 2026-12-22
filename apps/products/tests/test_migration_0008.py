"""0008 puts what waited for a person into effect. Deleted once it has deployed. Its function runs on the live models,
which still have every column it reads; `tests/test_migrations_apply.py` is what replays the graph."""
from __future__ import annotations

from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model

from apps.products.models import AreaChange, Product, ProductArea
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def test_what_waited_takes_effect_and_is_logged():
    owner = get_user_model().objects.create(username="mig", email="mig@example.com")
    ws = Workspace.objects.create(slug="mig", display_name="Mig", created_by=owner)
    product = Product.objects.create(workspace=ws, slug="shop", name="Shop")

    def add(key, status, pending=None, provenance="manifest"):
        ProductArea.objects.create(product=product, key=key, name=key, status=status, pending=pending,
                                   provenance=provenance)

    add("fresh", "proposed")
    add("renamed", "confirmed", {"name": "Renamed", "description": "new", "matchers": {}, "provenance": "manifest"})
    add("dropped", "confirmed", {"retire": True})
    add("settled", "confirmed")
    add("by-hand", "confirmed", provenance="person")
    add("gone", "retired")

    import_module("apps.products.migrations.0008_apply_waiting_areas").apply_waiting(apps, None)
    now = {a.key: a for a in ProductArea.objects.filter(product=product)}
    log = {c.area_key: (c.action, c.via) for c in AreaChange.objects.filter(product=product)}

    assert {k: a.status for k, a in now.items()} == {
        "fresh": "confirmed", "renamed": "confirmed", "dropped": "retired", "settled": "confirmed",
        "by-hand": "confirmed", "gone": "retired"}
    assert (now["renamed"].name, now["renamed"].description) == ("Renamed", "new")
    assert all(a.pending is None for a in now.values())
    assert now["renamed"].manifest["name"] == "Renamed" and not now["by-hand"].manifest
    assert log == {"fresh": ("created", "import:waiting"), "renamed": ("edited", "import:waiting"),
                   "dropped": ("retired", "import:gone")}
