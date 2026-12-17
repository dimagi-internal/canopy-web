"""The access list: who has which role on an agent.

One list per agent says `(who, what)` — see
`apps/agents/roles.py` for roles and permissions. `who` is a person, everyone in a workspace (optionally "at least editor"
there, optionally also every workspace below it), anyone whose address is at a domain, or everyone who holds one
app role in one app of the agent's own workspace (`app_role`, which opens only the agent's entry for that app and
is read fresh from the app every time, so the APP's access decides who reaches it). `what`
is ONE role (`roles.py`) or, rarely, ONE named host site. A person's permissions are the union
of the lines that name them; this module is the only thing that reads the lines.

The agent's own lines are joined by the lines of its workspace and the workspaces above
it (a workspace-wide or Dimagi-wide default, set once), unless the agent opts out
(`Agent.inherit_workspace_defaults`). The agent's owner and its admins (`Agent.is_admin`)
are not lines here yet: `turn_context.resolve_turn_context` asks them first.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from django.contrib.auth import get_user_model
from django.db.models import Q

from apps.contacts.domain_proof import proof
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, ancestor_chains

from . import app_entries, rolecatalog, roles
from .models import AgentGrant, AgentRole

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Identity:
    """What the resolver needs to know about whoever is asking. Not a database row: the
    caller supplies it, so the rule is the same for a signed-in person, an email sender
    and a Slack member."""

    user: object | None = None          # a canopy User, or None for someone only known by address
    email: str = ""                     # the address they arrive from, any case
    verified: bool = False              # THIS message proves `email` (a signed-in request always does)
    contact: bool = False               # canopy knows them as a contact (not a member): an emailer, a visitor
    #: Their effective workspace roles by slug, when the caller read them in bulk
    #: (`wsvc.member_roles_of`). None = read them here, one workspace at a time.
    workspace_roles: Mapping[str, str] | None = field(default=None, compare=False)
    #: {workspace: every workspace strictly below it}, when the caller read them in bulk
    #: (`access.Standings`). None = read them here, once per workspace asked.
    descendants: Mapping[str, frozenset[str]] | None = field(default=None, compare=False)
    _memo: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def domain(self) -> str:
        return self.email.rsplit("@", 1)[-1].strip().lower() if "@" in self.email else ""

    def role_in(self, slug: str) -> str | None:
        if self.workspace_roles is not None:
            return self.workspace_roles.get(slug)
        return wsvc.member_role(self.user, slug) if getattr(self.user, "is_authenticated", False) else None

    def below(self, slug: str) -> frozenset[str]:
        """Every workspace strictly below `slug` in its own tree (never another organisation's)."""
        if self.descendants is not None and slug in self.descendants:
            return self.descendants[slug]
        if slug not in self._memo:
            self._memo[slug] = frozenset(wsvc.descendant_map({slug}).get(slug, ()))
        return self._memo[slug]


@dataclass(frozen=True)
class Resolution:
    """The answer for one asker on one agent."""

    role: str | None                     # the strongest ROLE line's role; None = no role line names them
    manual_only: bool = False            # every line that gives `write` demands approval (one without it frees them)
    lines: tuple[AgentGrant, ...] = ()   # every line that matched, strongest first (role lines, then host-site lines)
    #: The union of what every matching line grants, closed under the dependency rule.
    permissions: frozenset[str] = frozenset()

    @property
    def basis(self) -> str:
        return f"grant:{self.lines[0].subject_key}" if self.lines else "none"

    def line_for(self, permission: str) -> AgentGrant | None:
        """The strongest matching line that holds `permission`."""
        return next((ln for ln in self.lines if roles.holds(ln.permissions, permission)), None)

    def line_opening(self, name: str) -> AgentGrant | None:
        """The strongest matching line that opens the profile `name`."""
        return next((ln for ln in self.lines if roles.can_use(ln.permissions, name)), None)


def lines_for(agent) -> list[AgentGrant]:
    """The agent's own lines plus the default lines of its workspace and the ones above (a team's
    agents take only the team's own: nothing is inherited into a team)."""
    scope = Q(agent=agent)
    if agent.inherit_workspace_defaults and agent.workspace_id:
        chain = [agent.workspace_id, *agent.workspace.role_ancestor_slugs()]
        scope |= Q(agent__isnull=True, workspace_id__in=chain)
    return list(AgentGrant.objects.filter(scope).select_related("user", "granted_by", "role_def"))


def lines_for_many(agents) -> dict[int, list[AgentGrant]]:
    """`lines_for` for many agents at once: {agent_id: lines}, in a fixed number of queries
    however many agents — for a view that judges many (person, agent) pairs."""
    agents = list(agents)
    out: dict[int, list[AgentGrant]] = {a.pk: [] for a in agents}
    if not agents:
        return out
    for line in AgentGrant.objects.filter(agent__in=agents).select_related("user", "role_def"):
        out[line.agent_id].append(line)
    inheriting = [a for a in agents if a.inherit_workspace_defaults and a.workspace_id]
    if not inheriting:
        return out
    homes = {a.workspace_id for a in inheriting}
    chains = ancestor_chains(dict(Workspace.objects.filter(slug__in=homes).exclude(kind=Workspace.TEAM)
                                  .values_list("slug", "parent_id")))
    defaults: dict[str, list[AgentGrant]] = {}
    scope = homes | {slug for chain in chains.values() for slug in chain}
    defaults_qs = AgentGrant.objects.filter(agent__isnull=True, workspace_id__in=scope)
    for line in defaults_qs.select_related("user", "role_def"):
        defaults.setdefault(line.workspace_id, []).append(line)
    for a in inheriting:
        for slug in (a.workspace_id, *chains.get(a.workspace_id, [])):
            out[a.pk].extend(defaults.get(slug, []))
    return out


def matches(line: AgentGrant, asker: Identity) -> bool:
    if line.kind == AgentGrant.PERSON:
        return asker.user is not None and getattr(asker.user, "pk", None) == line.user_id
    if line.kind == AgentGrant.WORKSPACE:
        if line.domain and asker.domain != line.domain:
            return False
        if perms.role_meets(asker.role_in(line.subject_workspace_id), line.at_least):
            return True
        # "...or any workspace below it": the subject's own subtree, at the same floor.
        return line.include_below and any(perms.role_meets(asker.role_in(s), line.at_least)
                                          for s in asker.below(line.subject_workspace_id))
    if line.kind == AgentGrant.DOMAIN:
        if line.verified and not asker.verified:
            return False
        return bool(asker.domain) and (not line.domain or asker.domain == line.domain)
    if line.kind == AgentGrant.CONTACT:
        if not asker.contact or (line.verified and not asker.verified):
            return False
        return not line.domain or asker.domain == line.domain
    if line.kind == AgentGrant.APP_ROLE:
        # A proven canopy user holding the app role in that app NOW (a member or an app member):
        # never cached, so taking the role or the app membership away cuts the line off at once.
        return (asker.user is not None and asker.verified
                and app_entries.holds_role(asker.user, line.subject_workspace_id, line.app, line.app_role))
    return False


def resolve(agent, asker: Identity, lines: list[AgentGrant] | None = None) -> Resolution:
    """What the access list gives `asker` on `agent`: the union of their lines' permissions.

    `lines` is `lines_for(agent)` when the caller already read it (a roster resolving
    many people)."""
    found = [ln for ln in (lines_for(agent) if lines is None else lines) if matches(ln, asker)]
    if not found or (agent.workspace_id and agent.workspace.is_team and asker.role_in(agent.workspace_id) is None):
        return Resolution(None)  # nobody outside a team reaches its agents, whatever a line says
    # Role lines first, strongest first; then the host-site lines by name.
    # The strongest role is the one that allows the most (permissions after closure), ties by key; it
    # is for display and the envelope. `permissions` carries the decision.
    found.sort(key=lambda ln: (bool(ln.capability), -len(ln.permissions), ln.role, ln.capability))
    role = next((ln.role for ln in found if ln.role), None)
    writers = [ln for ln in found if roles.holds(ln.permissions, roles.WRITE)]
    return Resolution(role, manual_only=bool(writers) and all(ln.manual_only for ln in writers),
                      lines=tuple(found),
                      permissions=roles.ROLES.close(set().union(*(ln.permissions for ln in found))))


# --- editing the list -----------------------------------------------------------------

class LineError(ValueError):
    """A line the list refuses, with a message fit to show next to the form."""


_DOMAIN = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$")
_SITE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
# The roles a line can give are the catalog's (`rolecatalog`): the built-ins and whatever a workspace
# defined, visible down its chain. `admin` and `owner` are never among them: `Agent.is_admin` and
# `Agent.owner`, not lines.
#: Kinds whose members are identified only by an address a message can claim. They can give
#: `read_only` or open a named host site; they can never give a role that contains `write`
#: (that takes a named person or a workspace's people), whatever that role is called.
#: (Rules published before the list are carried over as they were.)
ADDRESS_ONLY = (AgentGrant.DOMAIN, AgentGrant.CONTACT)


def grants_write(role) -> bool:
    """Does the role (its row) let its holder drive the whole agent (or change it, which implies
    it)? The permission the rails are about, whatever the role is called."""
    return role is not None and roles.drives(roles.ROLES.close(role.permissions))


def _person(actor, user_id, email, *, guest_home: str = ""):
    """The person a line names: someone in a workspace the actor can see. `guest_home`, for a line that opens
    one entry (never a role) on an agent of that workspace, also accepts a GUEST of it (docs/architecture/access.md
    § App members): a guest is outside every workspace line, so a line naming them is the only way they reach an agent,
    and it can open no more than that one entry."""
    User = get_user_model()
    user = (User.objects.filter(pk=user_id).first() if user_id
            else User.objects.filter(email__iexact=(email or "").strip(), is_active=True).first())
    reach = wsvc.member_scope(actor)
    if user is not None and (wsvc.user_workspace_slugs(user) & reach):
        return user
    if (user is not None and guest_home and guest_home in reach
            and wsvc.is_member(user, guest_home, include_guests=True)):
        return user
    raise LineError("no such person among the workspaces you can see — they need a canopy account "
                    "in one of them (or use an 'anyone at a domain' line)")


def check_role(kind, role: str | None, home: str):
    """The rails on WHICH role a kind of line may give; returns the role's row. `home` is the
    workspace the line lives under (the agent's, or the workspace a default is on): the role must be
    visible from it. Raises LineError."""
    row = rolecatalog.role_for(home, role) if role else None
    if row is None:
        raise LineError(f"no role called {role!r} is available here (see the roles of this workspace); "
                        "to make someone an admin of the agent, add them as an admin")
    if kind in ADDRESS_ONLY and grants_write(row):
        raise LineError("a line that names people only by their address can give a role that only reads "
                        f"or opens a host site, not {role} (it lets them drive the whole agent, "
                        "or change it): name the person, or everyone in a workspace")
    return row


def lock_role_for(line) -> None:
    """Call inside the transaction that saves `line`. Holds its role's row and asks the rail again, so a
    role edit (`roleadmin.update`, which takes the same lock) cannot slip between the check and the save."""
    if line.role_def_id is None:
        return
    row = AgentRole.objects.select_for_update().get(pk=line.role_def_id)
    if line.kind in ADDRESS_ONLY and grants_write(row):
        raise LineError(f"the role {row.key!r} just changed: it now lets people drive the agent, so a line "
                        "that names people only by their address cannot hold it")


def check_line(actor, *, home, kind, role=None, capability=None, user_id=None, email=None, workspace="",
               at_least="", domain="", verified=True, include_below=False, scope_is_workspace=False,
               app="", app_role=""):
    """Validate one line a person is adding; returns the normalised field dict.

    A line grants ONE role or, rarely, ONE host site (stored in `capability`)."""
    capability = (capability or "").strip()
    if bool(role) == bool(capability):
        raise LineError("a line gives either a role or one host site, not both and not neither")
    if capability:
        if not _SITE_NAME.match(capability):
            raise LineError(f"{capability!r} is not the name of a host site")
        role = ""
    else:
        role_def = check_role(kind, role, home)
    domain = (domain or "").strip().lower().lstrip("@")
    if include_below and kind != AgentGrant.WORKSPACE:
        raise LineError("'or any workspace below it' only applies to a line naming a workspace")
    fields: dict = {"kind": kind, "role": role, "role_def": None if capability else role_def,
                    "capability": capability, "domain": "", "at_least": "", "verified": True,
                    "include_below": False}
    if kind == AgentGrant.PERSON:
        fields["user"] = _person(actor, user_id, email,
                                 guest_home=home if capability and not scope_is_workspace else "")
    elif kind == AgentGrant.WORKSPACE:
        if workspace not in wsvc.member_scope(actor):
            raise LineError(f"you are not in a workspace called {workspace!r}")
        if at_least and not perms.is_role(at_least):
            raise LineError(f"at_least must be a workspace role, not {at_least!r}")
        if domain and not _DOMAIN.match(domain):
            raise LineError(f"{domain!r} is not a domain")
        fields.update(subject_workspace_id=workspace, at_least=at_least, domain=domain, verified=False,
                      include_below=bool(include_below))
    elif kind == AgentGrant.APP_ROLE:
        # The app's access decides WHO; the line still says WHAT, and only ever one app entry: never a role.
        if scope_is_workspace:
            raise LineError("an app-role line is set on one agent, for its entry for that app, not as a workspace default")
        if not capability:
            raise LineError("an app-role line opens the agent's entry for that app (`host_site`), never a role")
        app, app_role = (app or "").strip(), (app_role or "").strip()
        allowed = app_entries.line_roles(home, app) if app else []
        if not app or not app_entries.installed(home, app):
            raise LineError(f"no app {app!r} is installed in {home!r}")
        if app_role not in allowed:
            raise LineError(f"the app {app!r} has no role {app_role!r} a line can name "
                            f"(it declares: {', '.join(allowed) or 'none'})")
        fields.update(subject_workspace_id=home, app=app, app_role=app_role, verified=True)
    elif kind in ADDRESS_ONLY:
        if domain and not _DOMAIN.match(domain):
            raise LineError(f"{domain!r} is not a domain")
        if kind == AgentGrant.DOMAIN and not domain:
            raise LineError("'anyone at a domain' needs the domain")
        if not domain and not verified and kind == AgentGrant.DOMAIN:
            raise LineError("an unverified line for any address would admit anyone")
        fields.update(domain=domain, verified=bool(verified))
    else:
        raise LineError(f"unknown kind {kind!r}")
    return fields


def describe(line: AgentGrant) -> str:
    """The line's `who`, in words."""
    d = f" at @{line.domain}" if line.domain else ""
    proof = " (verified)" if line.verified else ""
    if line.kind == AgentGrant.PERSON:
        return getattr(line.user, "email", "") or f"user {line.user_id}"
    if line.kind == AgentGrant.WORKSPACE:
        floor = f", {line.at_least} or above" if line.at_least else ""
        below = " or any workspace below it" if line.include_below else ""
        why = " (the agent accepts members from across its workspace tree)" if line.managed else ""
        # The tree read once per request, not the line's workspace row per line per person.
        from apps.workspaces.tree import current as current_tree  # noqa: PLC0415 — workspaces imports agents

        where = "this team" if current_tree().is_team(line.subject_workspace_id) else line.subject_workspace_id
        return f"Everyone in {where}{below}{floor}{d}{why}"
    if line.kind == AgentGrant.DOMAIN:
        return f"Anyone{d}{proof}"
    if line.kind == AgentGrant.APP_ROLE:
        return f"Everyone with the app role {line.app_role!r} in the {line.app!r} app"
    return f"A known visitor or sender{d}{proof}"


def domain_warning(line: AgentGrant, workspace_id) -> str:
    """Advice, never a refusal, about a line that names a domain it can never match: a line
    that needs a VERIFIED address at a domain whose mail cannot prove its senders (no DMARC
    record, and no mail DKIM-signed by the domain itself has been seen) admits
    nobody by email. "" when there is nothing to say, including when DNS could not be asked —
    a warning raised by a resolver hiccup would teach people to ignore the real one."""
    if line.kind not in (AgentGrant.DOMAIN, AgentGrant.CONTACT) or not line.verified or not line.domain:
        return ""
    try:
        if proof(line.domain, workspace_id).can_prove is not False:
            return ""
    except Exception:  # informational — a bug here must not fail adding a line
        logger.exception("domain warning failed")
        return ""
    return (f"Mail from {line.domain} can never prove who sent it: {line.domain} publishes no DMARC "
            f"record and no mail DKIM-signed by {line.domain} itself has been seen. This line admits "
            f"nobody by email until it does. Fix it at {line.domain}: sign its mail with DKIM using "
            f"its own key, or publish a DMARC record at _dmarc.{line.domain}.")
