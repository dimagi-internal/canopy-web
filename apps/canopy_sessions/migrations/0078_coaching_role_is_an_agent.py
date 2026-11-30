"""A coaching role is an agent's: the constraints that allowed a person go, and one requires the agent."""
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('agents', '0149_project_files_person_publishes'),
        ('canopy_sessions', '0077_delete_person_coaches'),
        ('workspaces', '0018_guest_members'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='coachingrole',
            name='coaching_role_one_coach',
        ),
        migrations.RemoveConstraint(
            model_name='coachingrole',
            name='coaching_role_one_live_user',
        ),
        migrations.AddConstraint(
            model_name='coachingrole',
            constraint=models.CheckConstraint(condition=models.Q(('agent__isnull', False)), name='coaching_role_is_an_agent'),
        ),
    ]
