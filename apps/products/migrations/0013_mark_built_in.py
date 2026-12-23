"""canopy-web's own product, seeded by `0002_seed_products`, is the built-in one."""
from django.db import migrations


def mark(apps, schema_editor):
    apps.get_model("products", "Product").objects.filter(slug="canopy", workspace_id="strategy").update(built_in=True)


class Migration(migrations.Migration):
    dependencies = [("products", "0012_built_in_and_releases")]
    operations = [migrations.RunPython(mark, migrations.RunPython.noop)]
