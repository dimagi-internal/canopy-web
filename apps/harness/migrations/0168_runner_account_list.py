"""`RunnerCredentialSet` is `RunnerAccountList`: it holds no secrets, so its name should not
say "credential" (docs/architecture/runner-credentials.md § A cloud runner's Claude credentials,
its "Words on screen").

A rename in Django's STATE only: the database keeps every table and column as it was
(`harness_runnercredentialset`, `harness_runnercredentialset_vaults` and its
`runnercredentialset_id`), because migrations run before the rollout and the release still
serving would otherwise read a table that is gone. The foreign keys that point at it
(`credential_set` on Runner, RunnerLogin, RunnerFleet, RunnerFleetTree) keep their names,
because the API exposes them."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('agents', '0164_vaultsecret_value_set_at'),
        ('harness', '0167_turn_handback'),
        ('workspaces', '0022_test_person_adopted'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.RenameModel('RunnerCredentialSet', 'RunnerAccountList'),
                migrations.AlterModelTable('runneraccountlist', 'harness_runnercredentialset'),
                migrations.AlterField(
                    model_name='runneraccountlist',
                    name='workspace',
                    field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                            related_name='runner_account_lists', to='workspaces.workspace'),
                ),
                # The auto-made join table, named for what it already is in the database.
                migrations.RemoveField(model_name='runneraccountlist', name='vaults'),
                migrations.CreateModel(
                    name='RunnerAccountListVault',
                    fields=[
                        ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False,
                                                   verbose_name='ID')),
                        ('account_list', models.ForeignKey(db_column='runnercredentialset_id',
                                                           on_delete=django.db.models.deletion.CASCADE,
                                                           to='harness.runneraccountlist')),
                        ('vault', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                    to='agents.vault')),
                    ],
                    options={'db_table': 'harness_runnercredentialset_vaults',
                             'unique_together': {('account_list', 'vault')}},
                ),
                migrations.AddField(
                    model_name='runneraccountlist',
                    name='vaults',
                    field=models.ManyToManyField(blank=True, related_name='+',
                                                 through='harness.RunnerAccountListVault', to='agents.vault'),
                ),
            ],
        ),
    ]
