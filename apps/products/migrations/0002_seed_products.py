"""Seed the products canopy's Brain learns about and the workspaces that own them: `canopy` (the canopy plugin and
canopy-web) owned by `strategy`, `connect-labs` and `ace-web` owned by `connect`. A product whose workspace does not
exist here (a fresh or test database) is not created. Areas come from each product's manifest, imported as proposals."""
from django.db import migrations

PRODUCTS = [
    ("canopy", "Canopy", "strategy", ["canopy", "canopy-web"],
     "The agent platform: the canopy plugin and CLI, and canopy-web (agents, sessions, the board, Brain, Pulse)."),
    ("connect-labs", "Connect Labs", "connect", ["connect-labs"],
     "Connect's labs: data, workflows and tools built on CommCare Connect."),
    ("ace-web", "ACE web", "connect", ["ace-web"], "ACE's web app for running opportunities end to end."),
]


def seed(apps, schema_editor):
    Workspace = apps.get_model("workspaces", "Workspace")
    Product = apps.get_model("products", "Product")
    for slug, name, ws, repos, description in PRODUCTS:
        if Workspace.objects.filter(slug=ws).exists():
            Product.objects.get_or_create(slug=slug, defaults={"name": name, "workspace_id": ws, "repos": repos,
                                                               "description": description})


class Migration(migrations.Migration):
    dependencies = [("products", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
