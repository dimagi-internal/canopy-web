"""The account list moves to tables and columns of its own name (docs/architecture/
runner-credentials.md § A cloud runner's Claude credentials): add and copy here, drop the
old in 0170, which the pipeline holds until after the rollout (docs/architecture/deploy.md).

0168 renamed the model in Django's state only, so the old tables still carry the name
`credential set`. Here the old model goes back to that name in state, the new
`RunnerAccountList` gets its own table, each list is copied under the same id with its
vaults, and the four `credential_set` foreign keys are copied into new `account_list`
ones. The old check constraint goes now: it would refuse an entry the new code writes
with only `account_list` set."""
import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def copy_lists(apps, schema_editor):
    Old = apps.get_model("harness", "RunnerCredentialSet")
    New = apps.get_model("harness", "RunnerAccountList")
    for old in Old.objects.all():
        new = New.objects.create(id=old.id, name=old.name, workspace_id=old.workspace_id,
                                 owner_id=old.owner_id)
        New.objects.filter(pk=new.pk).update(created_at=old.created_at, updated_at=old.updated_at)
        new.vaults.set(old.vaults.all())
    for model in ("Runner", "RunnerLogin", "RunnerFleet", "RunnerFleetTree"):
        apps.get_model("harness", model).objects.filter(credential_set__isnull=False).update(
            account_list_id=models.F("credential_set_id"))


class Migration(migrations.Migration):

    dependencies = [
        ('agents', '0164_vaultsecret_value_set_at'),
        ('harness', '0168_runner_account_list'),
        ('workspaces', '0022_test_person_adopted'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # The old model, by its old name, in state only: its tables already have it.
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.RenameModel('RunnerAccountList', 'RunnerCredentialSet'),
                migrations.RenameModel('RunnerAccountListVault', 'RunnerCredentialSetVault'),
                migrations.AlterField(
                    model_name='runnercredentialset', name='workspace',
                    field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+',
                                            to='workspaces.workspace')),
                migrations.AlterField(
                    model_name='runner', name='credential_set',
                    field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                            related_name='+', to='harness.runnercredentialset')),
                migrations.AlterField(
                    model_name='runnerlogin', name='credential_set',
                    field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                                            related_name='+', to='harness.runnercredentialset')),
                migrations.AlterField(
                    model_name='runnerfleet', name='credential_set',
                    field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+',
                                            to='harness.runnercredentialset')),
                migrations.AlterField(
                    model_name='runnerfleettree', name='credential_set',
                    field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                            related_name='+', to='harness.runnercredentialset')),
            ],
        ),
        migrations.CreateModel(
            name='RunnerAccountList',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=100)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('owner', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+',
                                            to=settings.AUTH_USER_MODEL)),
                ('vaults', models.ManyToManyField(blank=True, related_name='+', to='agents.vault')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                related_name='runner_account_lists', to='workspaces.workspace')),
            ],
        ),
        migrations.AddField(
            model_name='runner', name='account_list',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='runners', to='harness.runneraccountlist')),
        migrations.AddField(
            model_name='runnerlogin', name='account_list',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='entries', to='harness.runneraccountlist')),
        migrations.AddField(
            model_name='runnerfleet', name='account_list',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='fleets', to='harness.runneraccountlist')),
        migrations.AddField(
            model_name='runnerfleettree', name='account_list',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='fleet_trees', to='harness.runneraccountlist')),
        migrations.RemoveConstraint(model_name='runnerlogin', name='runner_login_one_list'),
        migrations.RemoveConstraint(model_name='runnerlogin', name='uniq_credential_set_entry_key'),
        migrations.RunPython(copy_lists, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='runnerfleet', name='account_list',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='fleets',
                                    to='harness.runneraccountlist')),
        migrations.AddConstraint(
            model_name='runnerlogin',
            constraint=models.UniqueConstraint(fields=('account_list', 'key'), name='uniq_account_list_entry_key')),
        migrations.AddConstraint(
            model_name='runnerlogin',
            constraint=models.CheckConstraint(
                condition=models.Q(models.Q(('account_list__isnull', True), ('runner__isnull', False)),
                                   models.Q(('account_list__isnull', False), ('runner__isnull', True)),
                                   _connector='OR'),
                name='runner_login_runner_or_account_list')),
    ]
