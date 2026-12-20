"""`RunnerCredentialSet` is `RunnerAccountList`: it holds no secrets, so its name should not
say "credential" (docs/architecture/runner-credentials.md § Words on screen). A rename, not
a new table: every list, its entries and its vaults carry over. The foreign keys that point
at it (`credential_set` on Runner, RunnerLogin, RunnerFleet, RunnerFleetTree) keep their
names, because the API exposes them."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('harness', '0167_turn_handback'),
        ('workspaces', '0022_test_person_adopted'),
    ]

    operations = [
        migrations.RenameModel('RunnerCredentialSet', 'RunnerAccountList'),
        migrations.AlterField(
            model_name='runneraccountlist',
            name='workspace',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                    related_name='runner_account_lists', to='workspaces.workspace'),
        ),
    ]
