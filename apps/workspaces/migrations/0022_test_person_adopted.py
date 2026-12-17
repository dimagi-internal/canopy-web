from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("workspaces", "0021_test_person"),
    ]

    operations = [
        migrations.AddField(
            model_name="testperson",
            name="adopted",
            field=models.BooleanField(default=False),
        ),
    ]
