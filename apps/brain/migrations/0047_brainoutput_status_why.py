from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('brain', '0046_opinions'),
    ]

    operations = [
        migrations.AddField(
            model_name='brainoutput',
            name='status_why',
            field=models.CharField(blank=True, db_default='', default='', max_length=2000),
        ),
    ]
