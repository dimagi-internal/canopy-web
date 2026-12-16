from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("harness", "0162_runner_behind_since"),
    ]

    operations = [
        migrations.AddField(
            model_name="runnerfleettree",
            name="display_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=40),
        ),
    ]
