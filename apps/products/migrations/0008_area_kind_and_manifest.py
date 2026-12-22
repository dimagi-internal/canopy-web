from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("products", "0007_feed_quiet_days")]

    operations = [
        migrations.AddField("productarea", "kind", models.CharField(
            choices=[("feature", "Feature"), ("foundation", "Foundation")], default="feature", max_length=12)),
        migrations.AddField("productarea", "manifest", models.JSONField(blank=True, null=True)),
        migrations.AlterField("productarea", "status", models.CharField(
            choices=[("confirmed", "Confirmed"), ("retired", "Retired")], default="confirmed", max_length=12)),
        migrations.AlterField("areachange", "action", models.CharField(
            choices=[(a, a) for a in ("created", "edited", "retired", "restored", "proposed", "confirmed",
                                      "rejected")], max_length=12)),
    ]
