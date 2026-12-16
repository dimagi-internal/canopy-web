"""Copy every person's menu into `AccountMenu`: what was in it, in their order, and the agents they kept under an
item. Before this the menu was spread over three apps: workspace apps pinned (`AppMenuPin`), a local app's item shown
by one of its settings (`shown_when` on its installation), the agents kept under it (`LocalAppMenuChoice`), and the
order and the items taken out (`AccountMenuOrder`). Ids keep their meaning; a local item's "local:" becomes "store:"."""
from __future__ import annotations

from django.db import migrations


def _local_on(inst) -> list[str]:
    manifest = inst.accepted.manifest if inst.accepted_id else {}
    spec = manifest.get("settings") or {}
    out = []
    for item in manifest.get("menu") or []:
        switch = item.get("shown_when") or ""
        if not switch or inst.settings.get(switch, (spec.get(switch) or {}).get("default")) is True:
            out.append(f"store:{inst.template.key}:{item['key']}")
    return out


def copy(apps, schema_editor):
    AccountMenu = apps.get_model("account_menu", "AccountMenu")
    AccountMenuOrder = apps.get_model("account_menu", "AccountMenuOrder")
    AppMenuPin = apps.get_model("workspace_apps", "AppMenuPin")
    LocalAppInstallation = apps.get_model("local_apps", "LocalAppInstallation")
    LocalAppMenuChoice = apps.get_model("local_apps", "LocalAppMenuChoice")

    people: dict[int, list[str]] = {}
    for inst in LocalAppInstallation.objects.select_related("template", "accepted").order_by("template__name", "id"):
        ids = people.setdefault(inst.user_id, [])
        ids += [i for i in _local_on(inst) if i not in ids]
    for pin in AppMenuPin.objects.select_related("installation").order_by("created_at", "id"):
        ids = people.setdefault(pin.user_id, [])
        ids.append(f"workspace:{pin.installation.workspace_id}:{pin.installation.key}")
    layouts = {o.user_id: o for o in AccountMenuOrder.objects.all()}
    choices = {(c.user_id, f"store:{c.app}:{c.item}"): [f"agent:{a['workspace']}/{a['slug']}" for a in c.agents]
               for c in LocalAppMenuChoice.objects.all()}

    def new_id(old: str) -> str:
        return "store:" + old[len("local:"):] if old.startswith("local:") else old

    for user_id, ids in people.items():
        layout = layouts.get(user_id)
        hidden = {new_id(h) for h in (layout.hidden if layout else [])}
        ids = [i for i in ids if i not in hidden]
        rank = {new_id(i): n for n, i in enumerate(layout.ids if layout else [])}
        ids.sort(key=lambda i: (0, rank[i]) if i in rank else (1, 0))
        entries = [{"id": i, "show": choices.get((user_id, i))} for i in ids]
        AccountMenu.objects.update_or_create(user_id=user_id, defaults={"entries": entries})


class Migration(migrations.Migration):
    dependencies = [
        ("account_menu", "0003_account_menu"),
        ("workspace_apps", "0008_app_menu_pins"),
        ("local_apps", "0006_menu_choice"),
    ]
    operations = [migrations.RunPython(copy, migrations.RunPython.noop)]
