"""What one reader may see of the graph: core Brain's rules, computed once per request and handed to the store.

* A fact resting on a Brain output is read by whoever may read the output (`outputs.visible_to`, with its legs:
  `as_person` for the manager and owners' legs, `acting` for an admin agent in its own turn).
* A fact resting on a project's record by whoever may read the project (`project_read_q`).
* Only facts recorded in `workspaces`: the ones asked for that the reader is a member of.
* A fact resting on a person's own HCP entry only by that person, while the entry is live (`postgres._seen`):
  narrower than HCP's own grants, since the graph joins it to everything else.
* Namespaces: `canopy`, and an agent's own (`agent:<slug>`) for the agent itself and the person who owns it.

The store filters by this and never widens it (`store.Visibility`)."""
from __future__ import annotations

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import project_read_q
from apps.contacts.models import Person
from apps.workspaces import services as wsvc

from .. import outputs, participants
from . import vocabulary as v
from .store import Visibility


def of(user, workspaces: set[str], *, as_person: bool = False, acting=None) -> Visibility:
    mine = wsvc.user_workspace_slugs(user) if getattr(user, "is_authenticated", False) else set()
    scope = frozenset(set(workspaces) & set(mine))
    seen = outputs.visible_to(user, as_person=as_person, acting=acting).filter(workspace_id__in=sorted(scope))
    projects = AgentProject.objects.filter(project_read_q(user)).filter(workspace_id__in=sorted(scope))
    namespaces = {v.CANOPY}
    if scope:
        own = Agent.objects.filter(owner=user).values_list("slug", flat=True)
        namespaces |= {v.agent_namespace(s) for s in own}
        if participants.is_agent_login(user):
            namespaces |= {v.agent_namespace(s) for s in Agent.objects.filter(user=user).values_list("slug", flat=True)}
    me = (Person.objects.filter(user=user).values_list("pk", flat=True).first()
          if scope and not participants.is_agent_login(user) else None)
    return Visibility(workspaces=scope, outputs=seen.values("pk"), projects=projects.values("pk"),
                      namespaces=frozenset(namespaces), person=me)
