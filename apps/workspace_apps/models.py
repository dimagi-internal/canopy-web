"""Workspace apps: templates in a store, and the instances workspaces customize.

Three layers, after Shopify's core / themes / apps and Salesforce's managed
packages (docs/architecture/workspace-apps.md):

* `AppTemplate` + `AppTemplateVersion` — what an app IS, published to the store:
  a manifest (`manifest.py`). canopy's own templates are synced from
  `bundled/<key>/`; a workspace's own app is a template the workspace owns.
  A released version is immutable.
* `AppInstallation` — one template in one workspace. It never COPIES the
  template: what runs is `template version + overlay` (`overlay.py`), the
  workspace's own keyed, additive changes. A template update is the same overlay
  over a newer version, so customizing never forks the app off its update path.
* `AppVersion` — every overlay the installation has had, append-only: drafts
  being tested, the published one, the ones it superseded. Publishing a draft and
  rolling back are both "make this version live".

An app is DATA, never server code, so installing or changing one — even one a
workspace wrote — runs nothing on the server. Records (`AppRecord`), their history
(`AppRecordEvent`) and files (`AppFile`) belong to the installation, and to a
`space`: "live", one draft's private test copy, or one person's practice.
"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

LIVE = "live"


class AppTemplate(models.Model):
    """An app in the store. `owner` is the workspace that publishes it, or none
    for canopy's own catalog (synced from the repo, readable by every member of
    every workspace — it holds no tenant data)."""

    #: canopy's own: the manifest key ("hiring"). A workspace's: "<workspace>/<key>".
    key = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    owner = models.ForeignKey("workspaces.Workspace", null=True, blank=True, on_delete=models.CASCADE,
                              related_name="app_templates")
    #: Shown in the store. An unlisted template installs only where it is owned.
    listed = models.BooleanField(default=True)
    #: Where it runs: `web` is a manifest served here, `local` is real code run on a
    #: person's computer (`apps/local_apps`). One catalog, so one store and one way of
    #: versioning; everything here that reads `collections` or `pages` filters to web.
    WEB, LOCAL = "web", "local"
    RUNTIMES = [(WEB, "On Canopy"), (LOCAL, "On your computer")]
    runtime = models.CharField(max_length=8, choices=RUNTIMES, default=WEB)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self) -> str:  # pragma: no cover
        return self.key


class AppTemplateVersion(models.Model):
    template = models.ForeignKey(AppTemplate, on_delete=models.CASCADE, related_name="versions")
    version = models.CharField(max_length=40)
    #: Validated (`manifest.validate`). Never edited once released.
    manifest = models.JSONField()
    changelog = models.TextField(blank=True, default="")
    released_at = models.DateTimeField(auto_now_add=True)
    #: Held only by an open draft trying it (`services.start_release_draft`): not released, so the store,
    #: installs and updates never offer it. Publishing that draft releases this same row; discarding deletes it.
    pending = models.BooleanField(default=False, db_default=False)

    class Meta:
        ordering = ["-released_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["template", "version"], name="app_template_version_once")]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.template_id}@{self.version}"


class AppInstallation(models.Model):
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE,
                                  related_name="app_installations")
    key = models.CharField(max_length=40)
    template = models.ForeignKey(AppTemplate, on_delete=models.PROTECT, related_name="installations")
    #: The published version. Null only in the instant between creating the
    #: installation and its first version.
    live = models.ForeignKey("AppVersion", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    #: The live version's composed manifest, cached: what every read and action uses.
    manifest = models.JSONField(default=dict)
    name = models.CharField(max_length=120)
    #: Off = the app's pages and actions answer 404 to everyone; its data stays.
    enabled = models.BooleanField(default=True)
    #: The app's PUBLIC pages and actions answer anonymous visitors. Off by default.
    public = models.BooleanField(default=False)
    #: Setup steps (manifest `setup`) a maintainer ticked off by hand, by id.
    setup_done = models.JSONField(default=list, blank=True)
    #: A maintainer put the setup list away before finishing it.
    setup_hidden = models.BooleanField(default=False)
    #: The vault holding the data keys of its encrypted collections (`encrypted_records.py`); made with the first
    #: version that declares one, deleted with the app.
    vault = models.OneToOneField("agents.Vault", null=True, blank=True, on_delete=models.SET_NULL, related_name="app")
    installed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    installed_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "key"], name="workspace_app_key_per_workspace"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.workspace_id}:{self.key}"


class AppVersion(models.Model):
    DRAFT, PUBLISHED, SUPERSEDED, DISCARDED = "draft", "published", "superseded", "discarded"
    STATUSES = [(s, s) for s in (DRAFT, PUBLISHED, SUPERSEDED, DISCARDED)]
    #: Why the version exists: a customization, a template update, a rollback, the install, or a
    #: new version of the workspace's own template published whole (`services.release`).
    ORIGINS = [(s, s) for s in ("install", "edit", "upgrade", "rollback", "release")]

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    template_version = models.ForeignKey(AppTemplateVersion, on_delete=models.PROTECT, related_name="+")
    #: The workspace's changes: a list of keyed operations (`overlay.py`).
    overlay = models.JSONField(default=list)
    status = models.CharField(max_length=12, choices=STATUSES, default=DRAFT)
    origin = models.CharField(max_length=12, choices=ORIGINS, default="edit")
    note = models.CharField(max_length=300, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    published_at = models.DateTimeField(null=True, blank=True)
    #: When its pages began to fail (`page_health.watch`): set once, and what its one alert stands on.
    failing_at = models.DateTimeField(null=True, blank=True)
    #: The last scenario run on this version: {ok, ran_at, results: [...]}.
    checks = models.JSONField(default=dict, blank=True)
    #: Agents a maintainer asked to work on THIS draft: they may read it, change
    #: it, test it and run its checks — never publish, discard or roll back. The
    #: draft closing ends it, so no grant outlives the work it was given for.
    helpers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="+")
    #: What going live with this version changed about who can see and do what, in plain words
    #: (`template_diff.changes` of the version it replaced against this one). Empty: nothing.
    reach_changes = models.JSONField(default=list, blank=True)
    #: The right it went live under: `admin`, `maintainer:content` or `maintainer:permissions`.
    published_under = models.CharField(max_length=24, blank=True, default="")

    class Meta:
        ordering = ["-number"]
        constraints = [
            models.UniqueConstraint(fields=["installation", "number"], name="app_version_number_once"),
            models.UniqueConstraint(fields=["installation"], condition=models.Q(status="draft"),
                                    name="app_version_one_draft"),
        ]

    @property
    def space(self) -> str:
        """Where this version's test copy keeps its records."""
        return LIVE if self.status != self.DRAFT else f"draft-{self.pk}"


class AppPractice(models.Model):
    """One person practising on the live version of an app, on made-up records of their own (`practice.py`).
    Gone, with everything in its space, when they leave or after a few hours."""

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="practices")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: Started with no made-up records, to try the app with files of one's own.
    empty = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def space(self) -> str:
        return f"practice-{self.pk}"


class AppRoleGrant(models.Model):
    """An app role given to one workspace member by name, beside the roles the
    manifest derives from workspace capabilities (`access.roles_for`). How a
    viewer becomes an interviewer, or the head of HR becomes the app's maintainer,
    without becoming a workspace editor or admin.

    For the `maintainer` role, `level` is how far the admin trusted them
    (`access.py`): `content` publishes versions that change nothing about who can
    see or do what; `permissions` may also publish ones that do (connections,
    browser, roles, readers, public surfaces) — the admin pre-approved that for
    this one app. Every other role ignores it.

    A grant names one person (`user`) or one TEAM (`team`), never both: a team's
    grant is held by each person of the team who is also a member of the app's
    workspace (`access.roles_for`). A team holds the app's own roles, never
    `maintainer`."""

    CONTENT, PERMISSIONS = "content", "permissions"
    LEVELS = [(CONTENT, "Content"), (PERMISSIONS, "Content and permissions")]

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="grants")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                             related_name="+")
    team = models.ForeignKey("workspaces.Workspace", null=True, blank=True, on_delete=models.CASCADE,
                             related_name="+")
    role = models.CharField(max_length=40)
    level = models.CharField(max_length=12, choices=LEVELS, default=CONTENT)
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    granted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["installation", "user", "role"], name="workspace_app_grant_once"),
            models.UniqueConstraint(fields=["installation", "team", "role"], name="workspace_app_team_grant_once",
                                    condition=models.Q(team__isnull=False)),
            models.CheckConstraint(condition=models.Q(user__isnull=False, team__isnull=True)
                                   | models.Q(user__isnull=True, team__isnull=False),
                                   name="workspace_app_grant_one_holder"),
        ]


class AppRecord(models.Model):
    """One record in one of an installation's collections. `data` holds only
    the fields the collection declares, validated on every write."""

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="records")
    space = models.CharField(max_length=40, default=LIVE)
    collection = models.CharField(max_length=40)
    data = models.JSONField(default=dict)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    #: Who wrote it, for a public action with no account: the address they gave.
    created_by_label = models.CharField(max_length=254, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["installation", "space", "collection", "-created_at"])]


class AppRecordEvent(models.Model):
    """Every action that wrote a record, append-only: the record's history, the
    app's audit log, and what public actions are rate-limited by."""

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="events")
    space = models.CharField(max_length=40, default=LIVE)
    #: Null once the record is deleted — the event of deleting it remains.
    record = models.ForeignKey(AppRecord, null=True, blank=True, on_delete=models.SET_NULL, related_name="events")
    record_ref = models.BigIntegerField()
    collection = models.CharField(max_length=40)
    action = models.CharField(max_length=40)
    op = models.CharField(max_length=10)
    #: {field: [before, after]} for an update; the written fields for a create.
    changes = models.JSONField(default=dict)
    #: What the action's effects did: [{"type": "email", "to": …, "status": …}].
    effects = models.JSONField(default=list, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    actor_label = models.CharField(max_length=254, blank=True, default="")
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at", "-id"]
        indexes = [models.Index(fields=["installation", "action", "client_ip", "-at"])]


class AppFile(models.Model):
    """A file a `file` field points at (a résumé). The bytes live in canopy's
    attachment bucket (`apps/canopy_sessions/attachment_storage.py`); `local`
    holds them only on a box with no bucket and DEBUG on (a dev laptop)."""

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="files")
    space = models.CharField(max_length=40, default=LIVE)
    name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    storage_key = models.CharField(max_length=500, blank=True, default="")
    local = models.BinaryField(null=True, blank=True)
    #: Set when a record first points at it; an unclaimed upload is swept.
    claimed = models.BooleanField(default=False)
    uploaded_by_label = models.CharField(max_length=254, blank=True, default="")
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class AppScheduledEmail(models.Model):
    """Retired: nothing writes or reads it (`AppEmail` replaced it), and a later migration drops it. It was
    an action's email held back until `send_at` (a rejection sent the next
    morning, not the minute someone clicked). Rendered when the action ran; sent
    by the clock only if its record still exists and still matches `when`, so an
    un-rejected candidate never gets the letter."""

    SCHEDULED, SENT, CANCELLED, FAILED = "scheduled", "sent", "cancelled", "failed"
    STATUSES = [(s, s) for s in (SCHEDULED, SENT, CANCELLED, FAILED)]

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="scheduled_emails")
    #: Deleting the record (retention, a removed candidate) takes its letter with it.
    record = models.ForeignKey(AppRecord, on_delete=models.CASCADE, related_name="scheduled_emails")
    action = models.CharField(max_length=40)
    to = models.TextField()
    subject = models.CharField(max_length=200)
    body = models.TextField()
    when = models.JSONField(default=dict, blank=True)
    send_at = models.DateTimeField()
    status = models.CharField(max_length=12, choices=STATUSES, default=SCHEDULED)
    note = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["status", "send_at"])]


class AppEmailControl(models.Model):
    """One switch of app email (`app_email/control.py`): the server's, a workspace's or an app's row, by `key`
    ("server", "ws:<slug>", "app:<slug>/<app key>"). No row means the default: server and workspace on, an app OFF.
    An app's row outlives its removal, switched off, so installing it again does not forget that it was paused.
    The server's row is also the lock the sender claims under, and holds the salt address hashes are made with."""

    key = models.CharField(max_length=200, unique=True)
    workspace = models.ForeignKey("workspaces.Workspace", null=True, blank=True, on_delete=models.CASCADE,
                                  related_name="+")
    on = models.BooleanField(default=False)
    #: canopy stopped it by itself (bounces, complaints): why, in plain words. Mail waits, held, until a person resumes.
    paused_reason = models.CharField(max_length=300, blank=True, default="")
    #: An app's reply-to: an address a person reads.
    reply_to = models.CharField(max_length=254, blank=True, default="")
    #: Caps a canopy admin raised here: {name: number} over `control.DEFAULTS`.
    limits = models.JSONField(default=dict, blank=True)
    #: The server's row: the salt of address hashes, and when the provider's events were last heard.
    salt = models.CharField(max_length=64, blank=True, default="")
    events_heard_at = models.DateTimeField(null=True, blank=True)
    #: An app's row: when its people were last sent the summary of held mail.
    summary_sent_at = models.DateTimeField(null=True, blank=True)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    changed_at = models.DateTimeField(auto_now=True)


class AppEmailApproval(models.Model):
    """An admin's yes to one email of one action, as it was then (`words.digest`). A message whose digest is no longer
    this one is held until someone approves it again. `stopped` is the action's own switch."""

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="email_approvals")
    action = models.CharField(max_length=40)
    effect = models.PositiveSmallIntegerField(default=0)
    digest = models.CharField(max_length=64)
    stopped = models.BooleanField(default=False)
    paused_reason = models.CharField(max_length=300, blank=True, default="")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    approved_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["installation", "action", "effect"], name="app_email_approval_once")]


class AppEmailSuppression(models.Model):
    """An address app email is never sent to again: it bounced, it complained, or its owner said stop. A salted hash,
    never the address. `app`: "" for every app, else only that one ("<workspace>/<app key>": the person chose so on
    the stop page)."""

    BOUNCED, COMPLAINED, STOPPED = "bounced", "complained", "stopped"
    REASONS = [(BOUNCED, "bounced"), (COMPLAINED, "complained"), (STOPPED, "asked for no more")]

    to_hash = models.CharField(max_length=64)
    app = models.CharField(max_length=200, blank=True, default="")
    reason = models.CharField(max_length=12, choices=REASONS)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["to_hash", "app"], name="app_email_suppressed_once"),
        ]


class AppEmail(models.Model):
    """One email of an app to ONE address (`app_email/outbox.py` writes it, `app_email/sender.py` sends it). The
    outcome facts stay; `to`, `subject`, `body` and `ics` are erased when they are no longer needed (`erase`)."""

    QUEUED, SENDING, SENT, HELD = "queued", "sending", "sent", "held"
    REFUSED, CANCELLED, FAILED, DISCARDED, UNKNOWN = "refused", "cancelled", "failed", "discarded", "unknown"
    STATES = [(s, s) for s in (QUEUED, SENDING, SENT, HELD, REFUSED, CANCELLED, FAILED, DISCARDED, UNKNOWN)]
    #: Still able to go out. Everything else has ended.
    OPEN = (QUEUED, SENDING, HELD)
    #: Handed to the provider, or perhaps: what the caps count.
    WENT = (SENDING, SENT, UNKNOWN)
    APP, TEST, PROBE = "app", "test", "probe"

    #: Carried to the provider as a tag, so its events find the row.
    uid = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    #: `test`: "send me a test"; `probe`: the server's own check that bounces reach canopy (no app).
    kind = models.CharField(max_length=6, default=APP)
    #: Null once the app is removed: the row stays, erased, so the caps and a late bounce still count.
    installation = models.ForeignKey(AppInstallation, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="emails")
    #: "<workspace>/<app key>" (`control.app_of`): what the caps count by, whichever installation wrote it.
    app = models.CharField(max_length=200, blank=True, default="")
    record = models.ForeignKey(AppRecord, null=True, blank=True, on_delete=models.SET_NULL, related_name="emails")
    record_ref = models.BigIntegerField(default=0)
    collection = models.CharField(max_length=40, blank=True, default="")
    action = models.CharField(max_length=40, blank=True, default="")
    effect = models.PositiveSmallIntegerField(default=0)
    name = models.CharField(max_length=120, blank=True, default="")
    digest = models.CharField(max_length=64, blank=True, default="")

    to = models.CharField(max_length=320, blank=True, default="")
    to_hash = models.CharField(max_length=64)
    subject = models.CharField(max_length=300, blank=True, default="")
    body = models.TextField(blank=True, default="")
    ics = models.TextField(blank=True, default="")
    ics_cancel = models.BooleanField(default=False)
    why = models.CharField(max_length=300, blank=True, default="")
    text_hash = models.CharField(max_length=64, blank=True, default="")

    state = models.CharField(max_length=10, choices=STATES, default=QUEUED)
    #: Why it is held, refused or cancelled: [{"code", "text", "hard"}].
    reasons = models.JSONField(default=list, blank=True)
    #: Reason codes a person released it past.
    waived = models.JSONField(default=list, blank=True)
    #: A visitor or a link holder set it off.
    outside = models.BooleanField(default=False)
    #: The person saw the count, the recipients and the text, and said yes (`outbox.NeedsConfirmation`).
    confirmed = models.BooleanField(default=False)
    #: The record values it was written from: {path: sha of the value}, and the guard {field: value} it needs to still hold.
    used = models.JSONField(default=dict, blank=True)
    guard = models.JSONField(default=dict, blank=True)

    send_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    claimed_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    erased_at = models.DateTimeField(null=True, blank=True)
    provider_id = models.CharField(max_length=120, blank=True, default="")
    #: What the provider said after taking it: delivered, bounced, complained, rejected.
    delivery = models.CharField(max_length=12, blank=True, default="")
    delivery_at = models.DateTimeField(null=True, blank=True)

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    released_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    released_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["state", "send_at"]),
            models.Index(fields=["installation", "state", "-created_at"]),
            models.Index(fields=["to_hash", "-created_at"]),
            models.Index(fields=["record", "to_hash"]),
            models.Index(fields=["app", "claimed_at"]),
            models.Index(fields=["claimed_at"]),
        ]

    def erase(self) -> None:
        """Forget who it was to and what it said; the outcome stays."""
        self.to = self.subject = self.body = self.ics = self.why = ""
        self.used, self.guard = {}, {}
        self.erased_at = self.erased_at or timezone.now()


class AppBundleBlob(models.Model):
    """One file's bytes in a bundle page's file set (`bundles.py`), stored once by content.
    Shared by every bundle that holds the same bytes, and by no workspace: a blob is reached
    only through a bundle that names it, so knowing it means knowing its content already."""

    sha256 = models.CharField(max_length=64, unique=True)
    size = models.PositiveIntegerField()
    data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)


class AppBundle(models.Model):
    """The files of a template version's bundle pages: {path: sha256}. `digest` is the hash of
    that mapping, so a bundle never changes and its URL (`/app-bundles/<digest>/…`) is cached for
    good. Written by `bundles.build`, never by hand; the manifest carries only its id and paths."""

    digest = models.CharField(max_length=64, unique=True)
    files = models.JSONField(default=dict)
    size = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)


class AppAiCall(models.Model):
    """One `canopy.ai.complete` call from an app page (`ai.py`): who asked, from which app, for
    which alias, what it cost and how it ended. Never the prompt or the answer: those are the
    page's data, and canopy keeps none of them. Also the per-viewer rate limit's count."""

    OK, FAILED, REFUSED = "ok", "failed", "refused"
    STATUSES = [(OK, "ok"), (FAILED, "failed"), (REFUSED, "refused")]

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="ai_calls")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    #: "live", or the draft's test copy it was asked from.
    space = models.CharField(max_length=40, default=LIVE)
    alias = models.CharField(max_length=20)
    #: The model the alias named when it was asked (`ai.ALIASES`), e.g. "vertex/gemini-3.5-flash".
    model = models.CharField(max_length=120, blank=True, default="")
    #: The page's own label for what it was doing ("record-summary"), free text, for reading the log.
    feature = models.CharField(max_length=60, blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUSES)
    error = models.CharField(max_length=300, blank=True, default="")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["user", "-created_at"]),
                   models.Index(fields=["installation", "-created_at"])]


class AppPageTotal(models.Model):
    """One page of one version on one day: how often it was opened (`error` empty), or in how many openings one error
    happened. A total with nobody's name, no message and no content (`page_health.py`)."""

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="page_totals")
    version = models.PositiveIntegerField()
    page = models.CharField(max_length=60)
    day = models.DateField()
    #: The error's type, one of `page_health.TYPES`; "" counts openings.
    error = models.CharField(max_length=40, blank=True, default="")
    #: The line in the page's code; 0 when not known or not kept.
    line = models.PositiveIntegerField(default=0)
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["installation", "version", "page", "day", "error", "line"],
                                               name="app_page_total_once")]
        indexes = [models.Index(fields=["day"])]


class AppJobRun(models.Model):
    """One run of a job an app declares, for one record: asked for by a person, approved by an
    owner with a passkey, and live until the record says the work is over or `hard_end` (`jobs.py`)."""

    WAITING, LIVE, ENDED, CLOSED = "waiting", "live", "ended", "closed"
    STATUSES = [(WAITING, "waiting for approval"), (LIVE, "live"), (ENDED, "ended"), (CLOSED, "never approved")]
    OPEN = (WAITING, LIVE)

    installation = models.ForeignKey(AppInstallation, on_delete=models.CASCADE, related_name="job_runs")
    #: The job's name in the manifest's `jobs`.
    name = models.CharField(max_length=40)
    record = models.ForeignKey(AppRecord, null=True, on_delete=models.SET_NULL, related_name="job_runs")
    #: The manifest's entry as it stood when this was asked for: what was approved is what runs.
    spec = models.JSONField()
    minutes = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=STATUSES, default=WAITING)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    approval = models.ForeignKey("approvals.ApprovalRequest", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    #: When the approved time is up, and when the clean-up that may follow it is cut off.
    access_until = models.DateTimeField(null=True, blank=True)
    hard_end = models.DateTimeField(null=True, blank=True)
    #: The latest turn that ran (or runs) the job; only this one is given anything.
    turn = models.ForeignKey("harness.Turn", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    #: When a machine first collected what the approval unlocked. Until then there is nothing to clean up.
    opened_at = models.DateTimeField(null=True, blank=True)
    starts = models.PositiveIntegerField(default=0)
    short_ends = models.PositiveIntegerField(default=0)
    next_start_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["installation", "name"], name="one_open_app_job_run",
                                               condition=models.Q(status__in=("waiting", "live")))]

    def over(self, now=None) -> bool:
        return self.hard_end is None or (now or timezone.now()) >= self.hard_end
