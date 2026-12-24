from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('brain', '0048_delete_outputopinion'),
    ]

    operations = [
        migrations.AddField(
            model_name='brainoutput',
            name='checked_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
