# apps/mail/schemas.py
from __future__ import annotations

from ninja import Schema
from pydantic import ConfigDict, Field

from apps.common.schemas import StrictModel

from . import product_html


class DnsRecordOut(Schema):
    purpose: str
    type: str
    name: str
    value: str
    priority: int | None = None
    ok: bool | None = None
    found: list[str] = []
    note: str = ""
    """Why this may be an old answer; "" when the domain's own name servers gave it."""


class MailRouteOut(Schema):
    id: int
    local_part: str
    address: str
    kind: str
    agent_slug: str = ""
    forward_to_user_id: int | None = None
    forward_to_email: str = ""
    enabled: bool
    auto: bool = False
    """Made and kept by the domain's every-agent switch; editing it makes it yours."""
    keep_copy: bool = False
    """A forward route also keeps each message in the destination's canopy inbox."""


class MailDomainShareOut(Schema):
    workspace: str
    daily_send_cap: int


class MailDomainOut(Schema):
    id: int
    name: str
    status: str
    receiving: bool
    mx_provider: str
    suspended_reason: str
    verification_error: str = ""
    """Why SES stopped verifying the domain (its DKIM or MAIL FROM check FAILED after 72 h);
    "" while verifying or verified. The status stays `pending` meanwhile."""
    verification_restarted_at: str | None = None
    restart_note: str = ""
    """On a Re-check's answer only: whether it restarted SES verification, and why not."""
    daily_send_cap: int
    records: list[DnsRecordOut]
    routes: list[MailRouteOut]
    can_manage: bool
    owned: bool = True
    owner_workspace: str = ""
    can_share: bool = False
    shares: list[MailDomainShareOut] = []
    sign_in: bool = False
    """People with a verified Google account at this domain may sign in and ask to join
    the workspace (Google Workspace logins on a domain whose mail canopy hosts)."""
    can_set_sign_in: bool = False
    agent_addresses: bool = False
    """Every agent that may use the domain gets `<slug>@<domain>`, kept in sync."""
    agent_addresses_skipped: list[str] = []
    """This workspace's agents the switch could not give an address: another route holds it."""
    mx_points_at_google: bool = False
    """Its MX goes to Google: mail for it would reach Google, not canopy — a warning."""


class MailDomainListOut(Schema):
    enabled: bool
    can_manage: bool = False
    team: bool = False
    """This is a team: it may hold one team address (route kind `team`), which reaches all its agents."""
    team_address: str = ""
    """The team's address, "" when it has none (or this is not a team)."""
    items: list[MailDomainOut]


class MailDomainIn(Schema):
    name: str


class MailDomainPatchIn(Schema):
    daily_send_cap: int | None = None
    unsuspend: bool = False
    agent_addresses: bool | None = None
    """Give every agent that may use the domain `<slug>@<domain>` (and keep it so); False
    removes the addresses it made. Sending it again re-syncs."""
    sign_in: bool | None = None
    """Owner only, verified domains only: let Google accounts @this domain sign in and
    ask to join (they are approved at the workspace's auto-approve role, if any)."""


class MailDomainShareIn(Schema):
    workspace: str
    daily_send_cap: int | None = None


class MailRouteIn(Schema):
    local_part: str
    kind: str
    """`agent` (an agent's mailbox, `agent_slug`), `forward` (to a member, `forward_to_user_id`),
    `drop`, or `team`: the team's one address, delivered to every agent of the team that has its
    own address (set in the team's own workspace; agent_slug and forward_to_user_id stay empty)."""
    agent_slug: str = ""
    forward_to_user_id: int | None = None
    enabled: bool = True
    keep_copy: bool | None = None
    """Forward routes: also keep each message in the destination's canopy inbox. Omitted on
    an existing forward route: unchanged. A new one starts on."""


class MailInboundLogOut(Schema):
    id: int
    recipient: str
    original_from: str
    subject: str
    outcome: str
    delivery: str = ""
    """A forwarded copy, as SES last reported it: sent, delivered (the destination's mail server
    took it), bounced, complained or rejected. "" when none is known."""
    verdicts: dict[str, str] = {}
    created_at: str


class MailInboundLogListOut(Schema):
    retention_days: int
    items: list[MailInboundLogOut]


class MailUploadOut(Schema):
    id: str
    filename: str
    content_type: str
    size: int


class MailAttachmentOut(Schema):
    filename: str
    content_type: str
    size: int
    url: str
    kept: bool = True
    """False: over the per-message attachment limit, so only its name, type and size were kept
    (`url` is "")."""


class MailMessageOut(Schema):
    id: int
    direction: str
    message_id: str
    from_addr: str
    from_name: str
    to: list[str]
    cc: list[str]
    bcc: list[str] = []
    reply_to: list[str] = []
    subject: str
    text: str
    html: str
    delivery_status: str
    verdicts: dict[str, str] = {}
    created_at: str
    attachments: list[MailAttachmentOut] = []
    thread_id: str = ""
    """Set on the answer to a send: the thread the message started."""


class MailThreadOut(Schema):
    thread_id: str
    address: str
    agent: str
    subject: str
    message_count: int
    unread: bool
    archived: bool
    last_message_at: str
    forwarded: bool = False
    """A copy kept from a forward route: only its destination can read it."""
    spam: bool = False
    trashed: bool = False
    counterpart: str = ""
    counterpart_name: str = ""
    """The other party's display name on the newest message, when it has one."""
    snippet: str = ""
    """The start of the newest message's text, quoted lines left out. List rows only."""
    has_attachments: bool = False
    default_reply_to: list[str] = []
    reply_from: str = ""
    """The address a reply goes out from; "" when this caller cannot reply here."""
    messages: list[MailMessageOut] = []
    earlier: list[MailMessageOut] = []
    """An agent in a team only: the team's mail in this conversation from before this mailbox was
    on it, from its teammates' copies, oldest first. Not counted in `message_count`."""


class MailThreadListOut(Schema):
    agent_address: str = ""
    items: list[MailThreadOut]
    unread_total: int = 0
    """Unread threads in this inbox, archived ones excluded."""
    addresses: list[str] = []
    """The addresses this inbox can send from: an agent's live addresses, or the caller's own
    forwarding addresses on a live domain (never a catch-all)."""
    has_more: bool = False
    """More threads match than this page holds: ask again with a larger `offset`."""


class MailReplyIn(Schema):
    text: str
    html: str = ""
    to: list[str] = []
    cc: list[str] = []
    bcc: list[str] = []
    attachments: list[str] = []
    """Ids from `POST /api/mail/uploads/{workspace}`, sent with the message."""


class MailSendIn(Schema):
    agent: str = ""
    """The agent to send as. Omitted: send as yourself, from `from_address` — one of your own
    forwarding addresses (never someone else's or a catch-all); the thread is private to you."""
    to: list[str]
    cc: list[str] = []
    bcc: list[str] = []
    attachments: list[str] = []
    """Ids from `POST /api/mail/uploads/{workspace}`, sent with the message."""
    subject: str
    text: str
    html: str = ""
    from_address: str | None = None
    """Which of the agent's addresses to send from (one of its live routes here). Omitted:
    the route for the agent's own address, else its first."""


class MailThreadStateIn(Schema):
    unread: bool | None = None
    archived: bool | None = None
    spam: bool | None = None
    trashed: bool | None = None


class MailDraftIn(Schema):
    agent: str = ""
    thread_id: str = ""
    from_address: str = ""
    to: str = ""
    cc: str = ""
    bcc: str = ""
    subject: str = ""
    text: str = ""
    uploads: list[str] = []


class MailDraftOut(Schema):
    id: str
    agent: str
    thread_id: str
    thread_subject: str = ""
    from_address: str
    to: str
    cc: str
    bcc: str
    subject: str
    text: str
    uploads: list[MailUploadOut] = []
    updated_at: str


class MailDraftListOut(Schema):
    items: list[MailDraftOut]


class MailEmptiedOut(Schema):
    deleted: int


class MailResolveOut(Schema):
    backend: str
    workspace: str
    agent: str
    address: str = ""


class AgentAddressOut(Schema):
    address: str
    backend: str
    """"ses" (a canopy-hosted route) or "gmail" (a Google mailbox)."""
    primary: bool = False
    """The agent's own address (`Agent.email`)."""


class AgentMailboxOut(Schema):
    """Where an agent's address lives. `kind`: hosted (canopy-hosted, nothing to sign in),
    google (signed in with Google), none. For hosted: `live` = mail to it is the agent's turn
    now; `route` = mine | taken | none; `verified` = the domain's DNS checks out."""

    kind: str
    address: str = ""
    domain: str = ""
    verified: bool = False
    live: bool = False
    route: str = ""
    addresses: list[AgentAddressOut] = []
    """Every address the agent has: its own (primary), its canopy-hosted routes and its
    Gmail push mailboxes, lowercase, each once."""
    hosted_domains: list[str] = []
    """The canopy-hosted domains this agent's workspace may give it an address on."""
    can_route: bool = False
    """Whether the caller may create the mailbox route (workspace admin or owner)."""
    used_bytes: int = 0
    """Bytes the hosted address's mailbox holds (in and out), 0 unless `kind` is hosted."""
    cap_bytes: int = 0
    """The most one mailbox may hold before its oldest mail is evicted; 0 = no cap."""


class AgentMailboxIn(Schema):
    address: str


class ProductMailIn(StrictModel):
    """One message from a product to one person. There is no sender to name: an admin named it."""

    model_config = ConfigDict(str_strip_whitespace=False, hide_input_in_errors=True)

    to: str = Field(min_length=3, max_length=320, description="One email address.")
    subject: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n\x00]*[^\s\x00][^\r\n\x00]*$",
                         description="One line. Mail programs show it in lists, so it holds no link or code.")
    text: str = Field(min_length=1, max_length=10_000, pattern=r"^[^\x00]*$", description="Plain text. Canopy keeps no copy.")
    html: str | None = Field(None, min_length=1, max_length=product_html.MAX_CHARS, pattern=r"^[^\x00]*$", description=(
        "The same message as HTML, sent beside `text`. Laid-out text and https links only: an image, script, form, style "
        "sheet or comment refuses it (`bad_html`). Canopy keeps no copy."))
    idempotency_key: str = Field(min_length=8, max_length=200, pattern=r"^[^\x00]*$", description=(
        "Yours, one per message: the same key never sends twice for 30 days, however often you retry."))


class ProductMailSentOut(Schema):
    status: str
    """`sent`; on a duplicate, how the first went: `sent`, `delivered`, `bounced`, `complained` or `rejected`."""
    duplicate: bool
    """The key had already sent this message, so nothing was sent now."""
    sent_today: int
    daily_limit: int


class ProductMailReadyOut(Schema):
    ready: bool
    code: str
    """The refusal a send would get now; "" when ready."""
    reason: str
    from_address: str
    sent_today: int
    daily_limit: int


class ProductMailSettingIn(StrictModel):
    enabled: bool
    local_part: str = Field(min_length=1, max_length=64, description="The one address it sends from, before the @.")
    daily_cap: int = Field(ge=1, le=2500, description="The most messages it may send in 24 hours.")


class ProductMailSuppressedOut(Schema):
    id: int
    address: str
    """A hint (`p***@example.org`): the whole address is not kept."""
    reason: str
    """`bounced` or `complained`."""
    at: str


class ProductMailAdminOut(Schema):
    slug: str
    name: str
    enabled: bool
    local_part: str
    address: str
    daily_cap: int
    sends_elsewhere: str
    """The address on another domain it already sends from, "" when none."""
    sent_today: int
    last_7_days: dict[str, int]
    """How many messages stand at each status."""
    suppressed: list[ProductMailSuppressedOut]


class ProductMailAdminListOut(Schema):
    most: int
    """What all products together may send from this domain in 24 hours."""
    items: list[ProductMailAdminOut]
