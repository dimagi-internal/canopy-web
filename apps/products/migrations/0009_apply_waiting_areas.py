"""Nothing waits for a person any more: an area still proposed goes live, and a change waiting on one takes effect, each
in the area's log like any other change."""
from django.db import migrations

FIELDS = ("name", "description", "matchers", "provenance")


def _state(a):
    return {"name": a.name, "description": a.description, "kind": a.kind, "status": a.status, "matchers": a.matchers,
            "provenance": a.provenance, "evidence": a.evidence}


def apply_waiting(apps, _schema_editor):
    Area = apps.get_model("products", "ProductArea")
    Change = apps.get_model("products", "AreaChange")
    for a in Area.objects.exclude(status="retired"):
        before, action = _state(a), ""
        if a.status == "proposed":
            a.status, action = "confirmed", "created"
        waiting, a.pending = a.pending, None
        if waiting and waiting.get("retire"):
            a.status, action = "retired", "retired"
        elif waiting:
            for f in FIELDS:
                setattr(a, f, waiting.get(f, getattr(a, f)))
            action = action or "edited"
        # What it says now came from the manifest: later imports are compared with it.
        if a.provenance == "manifest":
            a.manifest = {"name": a.name, "description": a.description, "kind": a.kind, "matchers": a.matchers}
        a.save()
        if action:
            # `:gone`, so a manifest that names a retired one again brings it back.
            Change.objects.create(product_id=a.product_id, area_key=a.key, action=action, before=before,
                                  after=_state(a), via="import:gone" if action == "retired" else "import:waiting")


class Migration(migrations.Migration):
    dependencies = [("products", "0008_area_kind_and_manifest")]

    operations = [migrations.RunPython(apply_waiting, migrations.RunPython.noop)]
