"""Give a team an owner when nobody in it can: `manage.py team_owner <team> <email>`.

For an operator, and only for a team whose last person has left or been deactivated. The person must
already be in the team's organisation; a team that still has an active owner is refused."""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.workspaces import services
from apps.workspaces.models import Workspace, WorkspaceMembership


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser) -> None:
        parser.add_argument("team")
        parser.add_argument("email")

    def handle(self, *args, **opts) -> None:
        team = Workspace.objects.filter(slug=opts["team"], kind=Workspace.TEAM).first()
        user = get_user_model().objects.filter(email__iexact=opts["email"], is_active=True).first()
        if team is None or user is None:
            raise CommandError("no such team, or no active account at that email")
        if WorkspaceMembership.objects.filter(  # authz-exempt: an operator's question about the team, not a gate
                workspace=team, role=WorkspaceMembership.OWNER, user__is_active=True).exists():
            raise CommandError("this team has an owner; they add people")
        root = services.tree_roots({team.slug})[team.slug]
        if root not in services.tree_roots(services.user_workspace_slugs(user)).values():
            raise CommandError("that person is not in the team's organisation")
        services._grant(team, user, WorkspaceMembership.OWNER)
        self.stdout.write(f"{user.email} owns {team.slug}")
