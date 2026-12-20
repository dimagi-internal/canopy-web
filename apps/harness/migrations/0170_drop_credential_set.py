"""The old credential-set tables and columns, copied into the account list's own by 0169.
Pure drops in a migration of their own, last in the app: the pipeline applies them after
the rollout (docs/architecture/deploy.md), so the release still serving keeps them until then."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('harness', '0169_account_list_tables'),
    ]

    operations = [
        migrations.RemoveField(model_name='runner', name='credential_set'),
        migrations.RemoveField(model_name='runnerlogin', name='credential_set'),
        migrations.RemoveField(model_name='runnerfleet', name='credential_set'),
        migrations.RemoveField(model_name='runnerfleettree', name='credential_set'),
        migrations.RemoveField(model_name='runnercredentialset', name='vaults'),
        migrations.DeleteModel(name='RunnerCredentialSetVault'),
        migrations.DeleteModel(name='RunnerCredentialSet'),
    ]
