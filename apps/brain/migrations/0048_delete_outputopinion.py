from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('brain', '0047_brainoutput_status_why'),
    ]

    operations = [
        migrations.DeleteModel(
            name='OutputOpinion',
        ),
    ]
