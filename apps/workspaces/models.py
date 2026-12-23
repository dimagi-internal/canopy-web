"""Workspace tenancy models — the unit of multi-tenancy.

Ported from ace-web `apps/workspaces`, made domain-agnostic: the ace-specific
`drive_root_folder_id` is dropped (a generic workspace owns no Drive folder). A
Workspace owns members (roles) and pending email invites; agents + runs are
scoped to exactly one workspace (a later increment adds that FK).

FRAMEWORK tier: may FK to the auth User + framework models; must not import any
product app. See ARCHITECTURE.md.
"""
from __future__ import annotations

import secrets

from django.conf import settings
from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

#: The charset a workspace slug may use. Identical to ace-web's `SLUG_RE`, so
#: the two sibling deployments agree on what a tenant may be called.
#:
#: This is a TENANCY invariant, not a cosmetic one. A slug is an addressing
#: token: it appears in URLs, in Channels group names, and inside the presence
#: page key `<app>:<workspace>:<resource>`, which is parsed with a bounded
#: `split(":", 2)`. The resource segment legitimately contains colons
#: (`opp:bednet/run-001`, `session:<id>`), so a slug containing one is
#: irreducibly ambiguous with a shorter workspace plus a colon-bearing
#: resource — `canopy:acme:eu:activity` reads equally well as workspace
#: `acme:eu` and as workspace `acme` + resource `eu:activity`. Nothing in the
#: presence layer can disambiguate that after the fact, so such a slug must
#: never come into existence. See apps/realtime/presence_keys.py.
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]*$"

validate_slug = RegexValidator(
    # `\Z`, not `$` (and not `SLUG_PATTERN` verbatim): Python's `re` special-
    # cases `$` to also match immediately before a single trailing `\n`, so
    # `RegexValidator`'s `.search()`-based check would let `"acme\n"` through
    # even though the pattern "looks" fully anchored — `\Z` matches only the
    # true end of the string, with no such exception. This is deliberately a
    # SEPARATE pattern from the exported `SLUG_PATTERN` (which schemas.py
    # feeds straight into Pydantic's `Field(pattern=...)`): Pydantic v2
    # compiles `pattern=` with the Rust `regex` crate, which does not
    # recognize `\Z` (only lowercase `\z`) and would fail to compile — and
    # doesn't need the fix anyway, since Rust's `$` has no trailing-newline
    # quirk to begin with. See tests/test_trailing_newline_slug.py.
    regex=r"^[a-z0-9][a-z0-9-]*\Z",
    message=(
        "Slug must start with a lowercase letter or digit and contain only "
        "lowercase letters, digits and hyphens."
    ),
    code="invalid_slug",
)


def generate_invite_token() -> str:
    """A 48-char URL-safe random invite token."""
    return secrets.token_urlsafe(36)[:48]


class Workspace(models.Model):
    #: A TEAM is a closed space inside a workspace: named people and agents, and what they work
    #: on (agents, mail, sessions, tasks, files). Nothing is inherited into it: the owners,
    #: admins and superusers of the workspaces above are outside it unless it names them, and
    #: to anyone outside it is the same 404 as a team that does not exist. It is a row here, not
    #: a model of its own, so every tenancy gate already decides who reads it
    #: (docs/architecture/teams.md). People are shown a team, never a workspace.
    WORKSPACE, TEAM = "workspace", "team"
    KIND_CHOICES = [(WORKSPACE, "Workspace"), (TEAM, "Team")]

    slug = models.CharField(primary_key=True, max_length=64, validators=[validate_slug])
    display_name = models.CharField(max_length=200)
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default=WORKSPACE)
    #: What a TEAM is for, in its people's words. Its agents are given it, with who else is in the
    #: team, on every turn (`apps/agents/team_context.py`). Blank for a workspace.
    PURPOSE_MAX = 600
    purpose = models.CharField(max_length=PURPOSE_MAX, blank=True, default="", db_default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="workspaces_created",
    )
    settings = models.JSONField(default=dict, blank=True)
    # Workspaces form a TREE: an org (`dimagi`) sits above its divisions
    # (`connect`, `strategy`, …). What the tree grants is deliberately narrow —
    # an OWNER or ADMIN of an ancestor is an owner or admin of every descendant
    # (`WorkspaceMembership.INHERITS_DOWN`: admin flows down too), and no other ACCESS
    # flows down (a workspace vault attached at the root reaches every agent below
    # it, and grants no person anything). A parent's editors
    # and viewers get no access to a child: the org workspace takes access
    # requests from the whole email domain, so inheriting editor would hand
    # every employee every division's agents, which is the exact isolation a
    # division workspace exists to provide. Resolution lives in
    # `services.membership` (the sole authorizer), not here.
    #
    # PROTECT: deleting a parent must not silently orphan (or cascade-delete)
    # its divisions; the delete endpoint names the children in the way.
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
    )
    # Who may REQUEST an invitation: a person whose
    # login email is at one of these domains sees this workspace in
    # `GET /api/workspaces/requestable` and may `POST .../access-requests`.
    # Nothing here grants membership — an admin or owner approves the request
    # (or, while `auto_approve_role` is set, it is approved at that role).
    # Server-only: never client input (see WorkspaceCreateIn).
    access_request_domains = models.JSONField(
        default=list,
        blank=True,
        help_text="Email domains (lowercased, no leading '@') whose users may REQUEST "
        "an invitation to this workspace. A request grants nothing until approved.",
    )
    # Approve every access request the moment it is made, at THIS role. Blank =
    # off: a person approves each one. A per-workspace setting rather than code
    # so turning it off or lowering it is a settings change (a workspace owner,
    # `PUT /api/workspaces/{slug}/access-settings`). Capped at editor — an
    # automatic grant never makes an admin or owner. Off everywhere by
    # default; `dimagi` is set to editor (workspaces/0012) while it
    # bootstraps. An auto-approved request is still a
    # normal request record, and every admin and owner is still told.
    AUTO_APPROVE_CHOICES = [("", "Off"), ("viewer", "Viewer"), ("editor", "Editor")]
    auto_approve_role = models.CharField(
        max_length=16, blank=True, default="", choices=AUTO_APPROVE_CHOICES,
    )
    # The WORKSPACE hold: while `held`, no runner is handed a turn in this
    # workspace or any below it — the workspace-level sibling of the fleet hold
    # (harness.FleetHold) and the agent hold (agents.Agent.held), enforced in the
    # same one place, `harness.claim.claim_next_turn`. Turns keep enqueuing and wait
    # QUEUED; running work finishes (stopping it is a separate action). Set by
    # anyone holding `permissions.CONTROL` here: an owner or a superuser.
    held = models.BooleanField(default=False)
    held_note = models.CharField(max_length=500, blank=True, default="")
    held_at = models.DateTimeField(null=True, blank=True)
    # `django_settings`: inside this class body `settings` is the JSONField above.
    held_by = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["-created_at"])]

    def __str__(self) -> str:
        return f"{self.display_name} ({self.slug})"

    def save(self, *args, **kwargs):
        """Enforce the slug charset on the SAVE path, not just in the schema.

        `WorkspaceCreateIn` guards the API, but a shell, a management command
        or an ad-hoc script goes straight to `Workspace.objects.create()` — and
        an out-of-charset slug minted that way is exactly as dangerous as one
        minted over HTTP (see SLUG_PATTERN). Validation is scoped to the slug
        so this stays a tenancy guard rather than a surprise `full_clean()` on
        every field of an otherwise-valid save.
        """
        self.full_clean(
            exclude=[f.name for f in self._meta.fields if f.name != "slug"],
            validate_unique=False,
            validate_constraints=False,
        )
        self._check_no_cycle()
        self._check_team_shape()
        super().save(*args, **kwargs)

    @property
    def is_team(self) -> bool:
        return self.kind == self.TEAM

    def role_ancestor_slugs(self) -> list[str]:
        """The workspaces whose owners, admins and superusers are that here too: every
        ancestor, and none for a team, which is closed to the workspaces above it."""
        return [] if self.is_team else self.ancestor_slugs()

    def _check_team_shape(self) -> None:
        """A team sits inside a workspace and holds no workspace: below a closed space there
        would be a role that skips it. And no workspace turns into the other kind: one would
        shut out people who are in it, the other open a team to everyone above."""
        if self.is_team and not self.parent_id:
            raise ValidationError({"parent": "a team belongs to a workspace"})
        if self.parent_id and Workspace.objects.filter(slug=self.parent_id, kind=self.TEAM).exists():
            raise ValidationError({"parent": "a team cannot hold a workspace or another team"})
        if not self._state.adding:
            stored = Workspace.objects.filter(slug=self.slug).values_list("kind", flat=True).first()
            if stored is not None and stored != self.kind:
                raise ValidationError({"kind": "a workspace and a team cannot be turned into each other"})

    def ancestor_slugs(self) -> list[str]:
        """Slugs from the direct parent up to the root, nearest first."""
        return ancestor_chains({self.slug: self.parent_id})[self.slug]

    def _check_no_cycle(self) -> None:
        if not self.parent_id:
            return
        if self.parent_id == self.slug:
            raise ValidationError({"parent": "a workspace cannot be its own parent"})
        pid, steps = self.parent_id, 0
        while pid and steps <= MAX_DEPTH:
            if pid == self.slug:
                raise ValidationError({"parent": "that parent would create a cycle"})
            pid = Workspace.objects.filter(slug=pid).values_list("parent_id", flat=True).first()
            steps += 1
        if pid:
            raise ValidationError({"parent": f"workspace tree deeper than {MAX_DEPTH}"})


#: How deep the workspace tree may be walked. An org → division → team tree is
#: three; this is headroom, and a hard stop against a corrupted cycle.
MAX_DEPTH = 8


class WorkspaceMembership(models.Model):
    SUPERUSER, OWNER, ADMIN, EDITOR, VIEWER = "superuser", "owner", "admin", "editor", "viewer"
    #: A scoped member: in the workspace ONLY for what `scope` names (`{"apps": {key: app role}}`),
    #: and outside it for everything else. `services.membership` and every reader built on it
    #: answer None for a guest unless the caller opts in (`include_guests=True`), so the
    #: permission table never sees one (`permissions.ROLES` leaves it out) — see
    #: docs/architecture/access.md § App members.
    GUEST = "guest"
    ROLE_CHOICES = [(SUPERUSER, "Superuser"), (OWNER, "Owner"), (ADMIN, "Admin"), (EDITOR, "Editor"),
                    (VIEWER, "Viewer"), (GUEST, "App member")]
    # Total order — the single place role ORDERING lives. What each role may
    # DO is not here: that is `apps/workspaces/permissions.py`, which maps
    # every permission to the lowest role that holds it, and is the only thing
    # outside this app allowed to reason about roles at all
    # (`tests/test_roles_named_only_in_workspaces.py`).
    #
    # ADMIN sits between editor and owner: it runs the workspace
    # day to day — reads every log, manages invites and members below itself,
    # and the integrations (mailboxes, host sites, Slack sync) — without
    # the owner's keys: the shared vault, deleting or moving the workspace, the
    # Slack app itself, and agents' credentials.
    #
    # SUPERUSER sits above owner: everything an owner may do, in this
    # workspace and every one below it, as OVERSIGHT — it is not told. The owner is
    # the accountable person and gets the mail (blocking alerts, access requests,
    # owner notices: `services.owner_user_ids`, `services.mail_recipients`); a
    # superuser gets none of it, and can still hold or stop the workspace's work.
    # The workspace-level sibling of the system superuser (`User.is_superuser`),
    # which holds the same switches for the whole fleet.
    #
    # GUEST sits below viewer and holds no workspace permission at all: what it opens is its
    # `scope`, asked for by name by the few readers written for guests.
    ROLE_RANK = {GUEST: -1, VIEWER: 0, EDITOR: 1, ADMIN: 2, OWNER: 3, SUPERUSER: 4}
    #: The roles the workspace tree carries down to every descendant (see
    #: `Workspace.parent`). Never editor or viewer: those are what the org's
    #: domain-wide access requests grant.
    INHERITS_DOWN = (SUPERUSER, OWNER, ADMIN)

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="memberships"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="workspace_memberships",
    )
    role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    # What a GUEST is in for: `{"apps": {"<app key>": "<app role>"}}`. Empty for every other
    # role (`guests.validate_scope`, `services._grant`).
    scope = models.JSONField(default=dict, blank=True)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Provenance for a row an AppCredential's provisioning grant created, rather
    # than an organic human join/invite. Null for every other row. NOTHING WRITES
    # THIS: there is no provisioning grant, and the column is kept because it records how existing rows came to be —
    # dropping it would erase that, which is the one thing it is for.
    # A string ref ("tokens.AppCredential") avoids a hard Python import from
    # workspaces -> tokens (tokens already imports workspaces for
    # WorkspaceMembership's role constants, so a direct import back would be
    # circular). Lets a leaked-credential incident be found and bulk-reverted
    # by app rather than being indistinguishable from an organic join.
    # Which embedding app created this membership (null = a human joined, was
    # invited, or auto-joined). PROTECT, not SET_NULL: this is an audit field,
    # and deleting the credential would otherwise silently erase provenance on
    # exactly the rows an incident responder needs — the ones a leaked
    # credential created. Retire a credential by setting `revoked_at` (which
    # keeps the row and the trail); deleting one is blocked while it still has
    # provisioned memberships to answer for.
    provisioned_by_app = models.ForeignKey(
        "tokens.AppCredential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="provisioned_memberships",
    )
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "user"], name="uniq_ws_member"),
        ]
        indexes = [models.Index(fields=["user", "workspace"])]

    def __str__(self) -> str:
        return f"{self.user.email} = {self.role} on {self.workspace.slug}"


class WorkspaceInvite(models.Model):
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="invites"
    )
    email = models.CharField(max_length=200)
    role = models.CharField(
        max_length=16,
        choices=WorkspaceMembership.ROLE_CHOICES,
        # The role the inviting admin chose; accepting grants exactly it (never
        # lower than a role already held). Viewer unless they chose otherwise.
        default=WorkspaceMembership.VIEWER,
    )
    # A guest invite's scope, validated when the invite is made; accepting grants exactly it.
    scope = models.JSONField(default=dict, blank=True)
    token = models.CharField(max_length=64, unique=True, default=generate_invite_token)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="invites_sent",
    )
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # When canopy last emailed this invite's link (notifications.email_invite). Null
    # = never: email was off, the send failed, or it predates invite email.
    last_emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["email", "-created_at"]),
            models.Index(fields=["workspace", "-created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "email"],
                condition=models.Q(accepted_at__isnull=True, revoked_at__isnull=True),
                name="uniq_ws_invite_live_per_email",
            ),
        ]

    def __str__(self) -> str:
        return f"Invite {self.email} to {self.workspace.slug} as {self.role}"

    def is_pending(self) -> bool:
        if self.accepted_at is not None or self.revoked_at is not None:
            return False
        return self.expires_at > timezone.now()


class WorkspaceAccessRequest(models.Model):
    """Someone asking to be invited into a workspace.

    The only way in besides an invite: a person whose login email is at one of
    the workspace's `access_request_domains` asks; every admin and owner is
    notified; an admin or owner approves at a role (no higher than their own
    may grant) or denies. Approval is what creates the membership
    (`access_requests.approve_access_request`). With the workspace's
    `auto_approve_role` set, the request is approved at creation at that role,
    `auto=True`, `decided_by=None`. See docs/architecture/access.md.
    """

    PENDING, APPROVED, DENIED = "pending", "approved", "denied"
    STATUS_CHOICES = [(PENDING, "Pending"), (APPROVED, "Approved"), (DENIED, "Denied")]

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="access_requests"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="workspace_access_requests",
    )
    note = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PENDING)
    # The role an approval granted. Blank while pending or denied.
    role = models.CharField(
        max_length=16, choices=WorkspaceMembership.ROLE_CHOICES, blank=True, default="",
    )
    auto = models.BooleanField(default=False)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    # Optional words from whoever denied it, passed on to the requester.
    decision_reason = models.TextField(blank=True, default="")
    # What happened when the admins were told — {"emailed": [...], "failed":
    # [...], "pushed": n, "not_configured": bool}. Kept so a failed notification
    # is visible on the request itself, not only in a log line.
    notify_result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["workspace", "status", "-created_at"], name="ws_access_req_status_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "user"],
                condition=models.Q(status="pending"),
                name="uniq_ws_access_request_open",
            ),
        ]

    def __str__(self) -> str:
        return f"Access request {self.user_id} -> {self.workspace_id} ({self.status})"


def ancestor_chains(parents: dict[str, str | None]) -> dict[str, list[str]]:
    """`Workspace.ancestor_slugs` for many workspaces at once: {slug: [parent, …,
    root]}, nearest first, from each one's parent (`{slug: parent_id}`, which a
    caller holding the rows already has), from one read of the whole tree
    (`tree.current`), and none when every one of them is a root.

    Bounded by MAX_DEPTH so a cycle written around `save()` (a raw UPDATE)
    degrades to a truncated walk instead of an infinite loop inside an
    authorization check."""
    known = dict(parents)
    tree = None
    out: dict[str, list[str]] = {}
    for slug, pid in parents.items():
        chain: list[str] = []
        seen = {slug}
        while pid and pid not in seen and len(chain) < MAX_DEPTH:
            chain.append(pid)
            seen.add(pid)
            if pid in known:
                pid = known[pid]
            else:
                if tree is None:
                    from .tree import current  # noqa: PLC0415 — tree imports this module

                    tree = current()
                pid = tree.parent.get(pid)
        out[slug] = chain
    return out


class TestPerson(models.Model):
    """A login made for TESTING a workspace as one of its people would use it: never a person.

    Made only by `apps/agents/testpeople.py::create` (a workspace admin, or an agent acting for
    one), at an address on a verified canopy-hosted mail domain of the workspace, as a brand-new
    account that is never an existing one. Marked here so every reader can leave it out: no
    notifications, coaching or learning, no analytics facts, labelled "Test" on the members list.
    It lapses at `expires_at` unless renewed (the `workspaces.testpeople` tick deletes it).

    An ADOPTED test account (`adopted`) is an existing account a workspace owner approved, with a
    passkey, as an agent's test account (`apps/agents/testpeople.py::adopt`) — a real Google
    account on the workspace's own domain, say, so invite and Google sign-in can be tested. It is
    marked the same way, but it still signs in with Google, accepts invites and gets email (its
    mail is the agent's), and lapsing or deleting it only RELEASES it: its tokens and vault entry
    go, the account and its memberships stay.
    See docs/architecture/access.md § Getting into a workspace."""

    __test__ = False  # not a pytest class, whatever its name

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True,
                                related_name="test_person")
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="test_people")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                   related_name="+")
    #: The agent whose vault holds its token, and the name it is under (a record; never the value).
    agent_slug = models.CharField(max_length=100, blank=True, default="")
    vault_name = models.CharField(max_length=200, blank=True, default="")
    #: sha256 of the sealed value written: delete takes the vault entry out only while it is still this one.
    vault_value_sha = models.CharField(max_length=64, blank=True, default="")
    #: An existing account adopted as a test account (an owner's passkey approval), not one made here.
    adopted = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"test person {self.user_id} in {self.workspace_id}"


def is_test_person(user) -> bool:
    """Is `user` a test person (`TestPerson`)? For readers that cannot import `testpeople`
    (invites, the sign-in gates); everyone else asks `testpeople.is_test`."""
    pk = getattr(user, "pk", None)
    return bool(pk) and TestPerson.objects.filter(user_id=pk).exists()


def is_made_test_person(user) -> bool:
    """Is `user` a test person canopy MADE (not an adopted account)? The sign-in, invite and
    access-request gates ask this: a made one is signed in to only by its token, while an
    adopted one is a real account whose Google sign-in and invites are what is being tested."""
    pk = getattr(user, "pk", None)
    return bool(pk) and TestPerson.objects.filter(user_id=pk, adopted=False).exists()


def is_adopted_test_person(user) -> bool:
    """Is `user` an ADOPTED test account (a real account an owner adopted for an agent)? The one
    account the Google ID-token sign-in admits (`apps/common/auth_adapter.py`)."""
    pk = getattr(user, "pk", None)
    return bool(pk) and TestPerson.objects.filter(user_id=pk, adopted=True).exists()
