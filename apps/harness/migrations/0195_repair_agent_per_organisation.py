import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Each organisation names the agent that looks into its failures, and has its own investigations."""

    dependencies = [
        ("agents", "0180_project_update_superseded"),
        ("workspaces", "0023_team_purpose"),
        ("harness", "0194_project_repos_say_their_owner"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="RepairAgent",
            fields=[
                ("workspace", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                                                   related_name="repair_agent", serialize=False,
                                                   to="workspaces.workspace")),
                ("set_at", models.DateTimeField(auto_now=True)),
                ("agent", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="+",
                                            to="agents.agent")),
                ("set_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                             related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AlterField("failureinvestigation", "fingerprint", models.CharField(max_length=64)),
        migrations.AddConstraint("failureinvestigation", models.UniqueConstraint(
            fields=("workspace", "fingerprint"), name="one_investigation_per_failure")),
    ]
