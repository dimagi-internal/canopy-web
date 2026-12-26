"""Schemas for workspace apps. App entries: docs/architecture/host-sites.md § App entries."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from ninja import Schema
from pydantic import Field

from apps.agents.schemas import ZkStateOut


class StoreAppOut(Schema):
    key: str
    name: str
    description: str
    version: str
    publisher: str
    changelog: str
    tagline: str = ""
    #: The first screenshot's file, for the card (`/workspace-app-store/{ws}/screenshot`).
    cover: str = ""


class StoreHighlightOut(Schema):
    title: str
    body: str


class StoreScreenshotOut(Schema):
    file: str
    caption: str


class StoreListingOut(Schema):
    tagline: str = ""
    overview: str = ""
    audience: str = ""
    data: str = ""
    highlights: list[StoreHighlightOut] = []
    screenshots: list[StoreScreenshotOut] = []


class StoreRoleOut(Schema):
    name: str
    description: str
    holders: str


class StorePageOut(Schema):
    title: str
    audience: str


class StoreRecordOut(Schema):
    label: str
    fields: int
    restricted: list[str]
    scoped: bool


class StoreVersionOut(Schema):
    version: str
    released_at: str
    changelog: str


class StoreEmailOut(Schema):
    name: str
    to: str
    optional: bool
    delayable: bool


class StoreAppDetailOut(Schema):
    key: str
    name: str
    description: str
    version: str
    publisher: str
    listing: StoreListingOut
    roles: list[StoreRoleOut]
    pages: list[StorePageOut]
    records: list[StoreRecordOut]
    settings: int
    retention: list[str]
    public_pages: list[str]
    emails: list[StoreEmailOut]
    versions: list[StoreVersionOut]
    installed: bool
    #: This workspace's own template. While installed nowhere, an admin may remove it (`remove_app_store_entry`).
    own: bool = False
    #: The manifest's `ai.purpose`: the app's pages send what they show to canopy's model for this.
    ai: str | None = None


class InstallationSummaryOut(Schema):
    key: str
    name: str
    description: str
    workspace: str
    template: str
    template_version: str
    live_version: int
    enabled: bool
    public: bool
    has_public_pages: bool
    upgrade_available: str | None = None
    has_draft: bool
    installed_at: datetime
    updated_at: datetime


class PageOut(Schema):
    slug: str
    title: str
    audience: str
    role: str
    nav: bool
    code: str
    sources: list[dict[str, Any]]
    slots: list[str] = []
    fills: dict[str, list[dict[str, Any]]] = {}
    forked: bool = False
    origin: str = "template"
    #: "jsx" (`code`), or "bundle": the app's own files, drawn from `bundle_url` (its `entry`).
    kind: str = "jsx"
    entry: str = ""
    bundle_url: str = ""
    #: "page" (inside canopy's header), or "full": the whole viewport, no canopy chrome.
    layout: str = "page"
    #: "fixed" (canopy's top bar and the app's header stay), or "collapsible": they fold away on scroll.
    chrome: str = "fixed"
    #: True where `code` and `fills` were left out (`?code=<another page>`): ask for this page by its slug.
    code_left_out: bool = False


class MenuGroupOut(Schema):
    label: str
    pages: list[str]


class MenuOut(Schema):
    """How the app's header groups its member pages (`manifest.py::_validate_menu`)."""
    primary: list[str] = []
    groups: list[MenuGroupOut] = []


class DraftInfoOut(Schema):
    id: int
    number: int
    origin: str
    template_version: str
    space: str


class PracticeIn(Schema):
    #: Start with no made-up records, to try the app with files of your own.
    empty: bool = False


class PracticeOut(Schema):
    id: int
    empty: bool
    #: When it ends by itself, and everything in it is deleted.
    ends_at: datetime


class AppAgentOut(Schema):
    """An agent this app offers: an agent of the app's workspace with an entry bound to it."""
    slug: str
    name: str
    #: The agent's entry for this app.
    entry: str
    #: The app roles its `app_role` access lines offer it to: anyone holding one reaches the entry.
    to_app_roles: list[str] = []
    #: How many person lines name someone for the entry; told only to whoever maintains the app.
    named_people: int | None = None


class InstallationOut(InstallationSummaryOut):
    my_roles: list[str]
    may_maintain: bool
    may_manage: bool
    pages: list[PageOut]
    #: Code the app's JSX pages use by name (the manifest's `shared`).
    shared: str = ""
    #: The manifest's page menu, when it declares one; without it canopy fits what it can and folds the rest.
    menu: MenuOut | None = None
    #: The collections' fields (labels, types, options) and the settings' values —
    #: what a page needs to draw fields it did not know about (an added question).
    data_model: dict[str, Any]
    settings: dict[str, Any]
    #: Whether what this app writes to people would go out now: every switch above it is on (its own included).
    #: A page that promises an email reads this (`canopy.app.email_on`).
    email_on: bool = False
    #: Set when this response describes a draft's test copy (`?draft=`).
    draft: DraftInfoOut | None = None
    #: The Salesforce calls the app's pages declare (`connections`), so the page can tell a read from a
    #: write before asking. The member surface only: `PublicAppOut` has none.
    connections: list[dict[str, Any]] = []
    #: The whole composed manifest, for someone who maintains the app; None otherwise.
    manifest: dict[str, Any] | None = None
    #: The agents this app offers, and to which of its app roles.
    agents: list[AppAgentOut] = []
    #: What a member page may send to a site that frames it (`canopy.host.emit`), as the manifest declares.
    host_events: list[dict[str, Any]] = []
    #: On a test copy only: the made-up answers its pages get where the live app asks Salesforce, Google or the
    #: project's tasks (the manifest's `samples`). None on the live app.
    samples: dict[str, Any] | None = None
    #: Set when this response describes the caller's own practice (`?practice=`).
    practice: PracticeOut | None = None
    #: Whether the page offers practice mode: the app has made-up data, or the caller maintains it.
    may_practice: bool = False
    #: On a test copy or in practice: the made-up records of each encrypted collection the caller's roles read, for the page
    #: to keep in its own memory. None on the live app.
    page_records: dict[str, list[dict[str, Any]]] | None = None
    #: The app roles an app member may be invited to or given here (`access.app_member_roles`), for
    #: someone who maintains the app; empty otherwise.
    app_member_roles: list[str] = []
    #: This app has encrypted collections the caller's roles read (`encrypted_records.py`): its live pages open with
    #: the app's key, in the browser (`GET …/vault`).
    needs_key: bool = False
    #: What someone installing their own manifest should know about its pages' code; empty otherwise.
    warnings: list[str] = []


class AppVaultVersionOut(Schema):
    """The live version, for the holder deciding whether it may open the data."""
    number: int
    note: str = ""
    published_by: str = ""
    published_at: datetime | None = None
    #: What it changed about who can see and do what (`AppVersion.reach_changes`).
    reach_changes: list[str] = []


class AppVaultOut(Schema):
    """The key of an app's encrypted collections (`encrypted_records.py`): ciphertext and public keys only."""
    zk: ZkStateOut
    #: The data key new records are sealed under (0: encryption is not set up yet).
    data_key: int
    #: Records saved before their collection was encrypted, and records under an earlier data key.
    clear: int
    stale: int
    version: AppVaultVersionOut


class AppToResealOut(Schema):
    id: int
    collection: str
    updated_at: str
    #: As stored: the fields, or the sealed record.
    data: dict[str, Any]


class AppResealRecordIn(Schema):
    id: int
    #: The sealed record and the `_updated_at` it was read at.
    input: dict[str, Any]


class AppResealIn(Schema):
    records: list[AppResealRecordIn]


class AppResealOut(Schema):
    done: int
    clear: int
    stale: int


class PublicAppOut(Schema):
    key: str
    name: str
    workspace: str
    workspace_name: str
    pages: list[PageOut]
    #: Code the app's JSX pages use by name (the manifest's `shared`).
    shared: str = ""
    data_model: dict[str, Any]
    settings: dict[str, Any]


class BundleFileIn(Schema):
    """One file of a bundle page's file set: its path in the bundle and exactly one of its bytes
    (base64), its text, or the sha256 of bytes already sent to `upload_workspace_app_bundle_blobs`."""
    path: str
    content_base64: str | None = None
    text: str | None = None
    sha256: str | None = None


class InstallIn(Schema):
    template: str = ""
    manifest: dict[str, Any] | None = None
    #: The files of the manifest's bundle pages (`"kind": "bundle"`), with your own `manifest` only.
    files: list[BundleFileIn] | None = None
    #: False installs it switched off: only those who manage apps see it, and its drafts can be tried first.
    enabled: bool = True


class BundleBlobsIn(Schema):
    files: list[BundleFileIn]


class BundleBlobOut(Schema):
    path: str
    sha256: str
    size: int


class InstallationPatch(Schema):
    enabled: bool | None = None
    public: bool | None = None


class ActionIn(Schema):
    #: The record an update or delete acts on.
    record: int | None = None
    input: dict[str, Any] = {}
    #: Values the action uses but never stores (the wording of one email).
    params: dict[str, Any] = {}
    #: From a 409 `confirm-email`: the person saw what this sends and said yes. Good once.
    confirm_email: str = ""


class TaskActionIn(Schema):
    #: The task it acts on (its key); omitted for a `create`.
    key: str | None = None
    #: The declared fields (`create`, `patch`), `body` (`comment`) or `due` (`spawn`).
    input: dict[str, Any] = {}


class PageReportIn(Schema):
    """One opening of a page, or one error in it. No message, stack or content: there is no field for one."""
    page: str = Field(max_length=60)
    #: The app version the browser drew; none on a public page (the live one).
    version: int | None = Field(None, ge=1, le=1_000_000)
    opened: bool = False
    error: str = Field("", max_length=40)
    line: int = Field(0, ge=0)


class PageReportOut(Schema):
    recorded: bool


class PageOpensOut(Schema):
    page: str
    title: str
    opened: int
    errors: int


class PageErrorOut(Schema):
    page: str
    title: str
    error: str
    line: int
    version: int
    times: int
    last_day: date


class PageHealthOut(Schema):
    days: int
    pages: list[PageOpensOut]
    errors: list[PageErrorOut]


class CreateManyIn(Schema):
    inputs: list[dict[str, Any]]
    params: dict[str, Any] = {}


class BulkActionIn(Schema):
    records: list[int]
    input: dict[str, Any] = {}
    params: dict[str, Any] = {}
    confirm_email: str = ""


class LinkOut(Schema):
    url: str
    token: str
    days: int


class LinkPageOut(Schema):
    key: str
    name: str
    workspace: str
    workspace_name: str
    link: str
    label: str
    record: dict[str, Any]
    page: PageOut
    #: Code the app's JSX pages use by name (the manifest's `shared`).
    shared: str = ""
    actions: dict[str, Any]
    data_model: dict[str, Any]
    settings: dict[str, Any]
    draft: bool


class HelperOut(Schema):
    """An agent the caller could ask to work on the app's draft."""
    slug: str
    name: str
    #: The workspace the agent lives in — where the chat with it is held.
    home: str
    login: str
    #: Its login is a member of the app's workspace, so it can reach the app.
    reachable: bool
    #: Already working on the open draft.
    helping: bool


class HelperIn(Schema):
    agent: str


class SetupStepOut(Schema):
    id: str
    title: str
    body: str
    go: str | None = None
    manual: bool
    done: bool


class SetupOut(Schema):
    steps: list[SetupStepOut]
    hidden: bool


class SetupIn(Schema):
    #: Tick (or untick) a step done by hand.
    step: str | None = None
    done: bool = True
    #: Put the whole list away, or bring it back.
    hidden: bool | None = None


class GrantIn(Schema):
    #: The member to give the role to; or name a `team` instead.
    email: str = ""
    #: A team of the workspace's organisation you are in: each of its people who is a member of this
    #: workspace holds the role. Not for `maintainer`.
    team: str = ""
    role: str


class GrantOut(Schema):
    id: int
    #: `team`: held by each of the team's people who is a member of this workspace.
    kind: Literal["person", "team"] = "person"
    #: The person's address; empty for a team.
    email: str = ""
    #: The team's slug; `elsewhere` for a team you are not in.
    team: str = ""
    #: The team's name; "a team elsewhere" for a team you are not in. Empty for a person.
    name: str = ""
    role: str
    granted_at: datetime


class VersionOut(Schema):
    number: int
    status: str
    origin: str
    template_version: str
    note: str
    changes: int
    created_by: str | None = None
    created_at: datetime
    published_by: str | None = None
    published_at: datetime | None = None
    #: What going live changed about who can see and do what, in plain words; empty for none.
    reach_changes: list[str] = []
    #: The right it went live under: `admin`, `maintainer:content`, `maintainer:permissions`.
    published_under: str = ""
    #: What its publisher should know about its pages' code (`manifest.page_warnings`), when it is published.
    warnings: list[str] = []


class ReleaseIn(Schema):
    #: The app's whole manifest, pages included — the shape installing your own app takes.
    manifest: dict[str, Any]
    note: str = ""
    #: Its bundle pages' files, as installing takes them; none keeps the live version's files.
    files: list[BundleFileIn] | None = None


class AppCheckIn(Schema):
    #: The app's whole manifest, pages included, as installing or publishing it takes.
    manifest: dict[str, Any]
    #: Its bundle pages' files, as publishing takes them; none checks it with the live version's.
    files: list[BundleFileIn] | None = None


class AppCheckScenarioOut(Schema):
    name: str
    ok: bool
    error: str = ""


class AppCheckPageOut(Schema):
    slug: str
    title: str
    audience: str
    kind: str


class AppCheckOut(Schema):
    """What publishing a manifest would do. Nothing was kept."""
    ok: bool
    #: Why it would be refused, in the words a release uses.
    problem: str
    key: str
    installed: bool
    live_version: str | None = None
    #: A draft is open: a release waits until it is published or discarded.
    draft_open: bool
    #: Each change to who can see or do what: publishing it needs a workspace admin or a `permissions` maintainer.
    needs_approval: list[str]
    scenarios: list[AppCheckScenarioOut]
    #: Keys canopy does not know, so they do nothing (a misspelling, usually).
    ignored: list[str]
    pages: list[AppCheckPageOut]


class MaintainerIn(Schema):
    #: A workspace member by address — a person, or an agent's own login.
    email: str = ""
    #: Or an agent, by slug; its login must be a member of the workspace.
    agent: str = ""
    level: Literal["content", "permissions"] = "content"


class MaintainerOut(Schema):
    id: int
    email: str
    #: The agent's slug when the maintainer is an agent's own login.
    agent: str | None = None
    name: str
    level: str
    granted_by: str | None = None
    granted_at: datetime


class DraftIn(Schema):
    #: Move the draft onto the newest template version (an update).
    upgrade: bool = False
    note: str = ""
    #: Or a whole new version of your workspace's own app to try first: its whole manifest, pages included.
    manifest: dict[str, Any] | None = None
    #: Its bundle pages' files, as installing takes them; none keeps the live version's files.
    files: list[BundleFileIn] | None = None


class DraftOut(Schema):
    id: int
    number: int
    origin: str
    template_version: str
    note: str
    space: str
    created_by: str | None = None
    created_at: datetime
    #: `services.review`: changes, risks, quarantine, template_change, forked_pages, warnings, checks.
    review: dict[str, Any]
    #: What publishing this draft would make live, as one hash. Send it back when publishing.
    digest: str


class RollbackIn(Schema):
    number: int


class FileOut(Schema):
    id: int
    name: str
    size: int
    content_type: str


class GuideOut(Schema):
    contract: str
    manifest: dict[str, Any]
    draft: int | None = None
    #: What `brief`, `page` or `topic` left out and how to ask for it; empty when everything is here.
    left_out: str = ""
    #: The names `topic` takes.
    topics: list[str] = []
    #: The page `page` named, whole: its code, its data sources, its slots and what fills them.
    page: dict[str, Any] | None = None


class BrowserAppOut(Schema):
    """One app page the browser extension's panel may show for a tab (`browser.py`)."""
    workspace: str
    workspace_name: str
    app_key: str
    app_name: str
    page_slug: str
    page_title: str
    adapter: str
    capabilities: list[str]
    #: Which of `capabilities` change the page (the registry's `acts`): the panel relays one only from a click.
    acts: list[str]
    events: list[str]
    #: The page's match patterns: the panel checks the tab against them again before every call.
    matches: list[str]


class BrowserHomePageOut(Schema):
    """A page the panel opens from its list of apps, with no tab (a manifest `browser` home entry)."""
    slug: str
    title: str


class BrowserHomeAppOut(Schema):
    """One of your apps the browser extension's panel can show, for its list of apps."""
    workspace: str
    workspace_name: str
    app_key: str
    app_name: str
    #: Its home pages you can open, in declared order: the first is what picking the app opens.
    #: Empty when the app declares none; its pages then open only beside a matching tab.
    pages: list[BrowserHomePageOut]
    #: The sites its pages open beside (`mail.google.com`), whichever tab is in front now.
    tab_hosts: list[str]
    #: The providers its pages call, from its manifest `connections` (`declarations.providers_for`): the
    #: sign-ins it needs. Settings and the panel show them beside each one's state in the extension.
    providers: list[str] = []


class AiCompleteIn(Schema):
    # Checked again, block by block, in ai.clean (the shapes are documented there and in
    # docs/architecture/app-ai.md); typed loosely here so a page's request reaches that one check.
    model: Literal["fast", "smart"] = "fast"
    system: str = ""
    messages: list[dict[str, Any]]
    max_tokens: int | None = None
    # Named in the request as `json_schema` (a field of that name would shadow Schema's own).
    answer_schema: dict[str, Any] | None = Field(None, alias="json_schema")
    tools: list[dict[str, Any]] = []
    web_search: bool = False
    feature: str = ""

