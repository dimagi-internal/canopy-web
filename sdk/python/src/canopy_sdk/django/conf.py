"""``CANOPY_HOST`` — the one setting the Django integration reads.

::

    CANOPY_HOST = {
        # The arrival (visitor assertion). Required for the panel.
        "SIGNING_KEY": env("CANOPY_SIGNING_KEY"),        # RSA-4096 PEM (PS256); legacy Ed25519 / P-256
        # What this host accepts on what canopy signs: a subset of
        # contract.GRANT_ALGORITHMS (list or comma string). Unset accepts all of
        # them; narrow it (e.g. "PS256") once the rotation window has closed.
        "ACCEPTED_ALGORITHMS": None,
        "CANOPY_BASE_URL": "https://labs.connect.dimagi.com/canopy",
        "APP_NAME": "connect-labs",                       # your host-site name
        "WORKSPACE": "connect",     # the canopy workspace (tenant) the site is registered in
        "AGENT_SLUG": "ace",        # the default agent; also names the tenant when WORKSPACE is unset
        # A relay host's reply push (canopy_sdk.host.replies): the URL canopy POSTs replies
        # to, which verify_reply requires as `aud`. site.json declares it (site.reply_url),
        # and canopy adopts it when its origin is one of the site's registered origins.
        "REPLY_URL": "https://labs.connect.dimagi.com/canopy/replies/",
        "REPLY_MODE": "final",      # site.reply_mode: "final" (one post a turn) or "stream"
        # The grant. All four present turns it on; any missing turns it off.
        "CLIENT_ID": "https://labs.connect.dimagi.com/canopy/oauth/client.json",
        "ISSUER": "https://labs.connect.dimagi.com",
        "RESOURCE": "https://labs.connect.dimagi.com/mcp/",
        "TOKEN_ENDPOINT": "https://labs.connect.dimagi.com/o/token/",
        # What each scope unlocks, and which pages grant which scopes.
        "SCOPE_TOOLS": {"marketplace:read": ["marketplace_orgs_get"]},
        "PAGE_SCOPES": {"marketplace:network": ["marketplace:read"]},
        # How a mint names its page (canopy_sdk.host.pages): "signed" (default)
        # — the server renders the page and signs its URL name; or "key" — an
        # SPA, whose browser names a PAGE_SCOPES key (or a path PAGE_PATTERNS
        # recognises). Key mode accepts only ":read" scopes unless listed in
        # WRITABLE_SCOPES.
        "PAGE_MODE": "signed",
        "PAGE_PATTERNS": {},        # key mode: {key: regex over location.pathname}
        "WRITABLE_SCOPES": [],
        # Key mode: the agent (and extra runner requirements) a page chose —
        # {key: {"agent": "labsdata", "runner_requirements": ["sensitive_data"]}}. In
        # signed mode a page chooses through panel_context(agent=...,
        # runner_requirements=...) instead, signed into its page token.
        "PAGE_AGENTS": {},
        # Optional hooks (dotted paths or callables):
        "SUBJECT_FOR_USER": None,   # user -> str; default str(user.pk)
        "SUBJECT_ACTIVE": None,     # sub -> bool; default: an active user with that pk
        "USER_CLAIMS": None,        # user -> {"name", "email", "email_verified"}
        "RETIRED_KEYS": [],
        "RUNNER_REQUIREMENTS": ["sensitive_data"],  # optional: only run my visitors on sensitive-data runners
        "PAGE_TOKEN_MAX_AGE": 7200,
        # What this site asks of canopy's agents, published signed at
        # canopy/site.json (canopy_sdk.site): a callable (or dotted path)
        # returning {"sensitive_data": {"requires": {"handles_sensitive": True,
        # "runner_flag": "sensitive_data"}}, "uses": {"agents": [...], "sensitive_data_agents":
        # [...], "version": "<site agents version>"}, "titles": {page_key: title},
        # "title": "<this site's display name>", "scope_labels": {scope: "what it lets an
        # agent do, in a phrase"}}. The last two are what canopy's permission prompt says
        # ("ACE needs your permission to interact with this page and data on <title>", then
        # one line per scope); both optional, descriptive only, never enforced.
        # The pages and their scopes are PAGE_SCOPES; PAGE_TITLES names them.
        "SITE_NEEDS": None,
        "PAGE_TITLES": {},
        # site.json also declares this site's own facts, so canopy's owner adopts
        # them instead of typing them: origins (default: the origin of ISSUER,
        # else of the request canopy fetched site.json with), jwks_url (default:
        # the SDK's jwks.json route), issuer (ISSUER) and mcp_resource (RESOURCE).
        "ORIGINS": [],               # optional override: every origin that frames the panel
        "JWKS_URL": "",              # optional override: where canopy should read your keys
        # The URI schemes of the links this site's tools return (MCP resource_link to a
        # result the host keeps, in its own MCP server). Declared in site.json's
        # site.resource_schemes; canopy keeps a link only under a declared scheme.
        "RESOURCE_SCHEMES": [],     # e.g. ["labs-result"]
        # site.resource_id_lengths: the exact length of a scheme's result ids, so canopy
        # keeps a link under it only as <scheme>:// plus that many url-safe characters.
        "RESOURCE_ID_LENGTHS": {},  # e.g. {"labs-result": 24}
        # This site is the system of record for the people it brings to canopy: the URI
        # scheme of its own record of a person (site.person_scheme). A contact's record_uri
        # (canopy_sdk.host.contacts.update_contacts) must be under it.
        "PERSON_SCHEME": "",        # e.g. "labs-worker"
        # site.retention_days: how long canopy keeps your contacts' conversations (the
        # shorter of this and the workspace's own rule wins). None: canopy's rules alone.
        "RETENTION_DAYS": None,     # e.g. 90
        # site.json's surfaces: the parts of this site that serve different people, each saying
        # whether its conversations hold sensitive data and where a contact's subject-bound tool
        # calls go (canopy_sdk.site). A mapping, or SITE_NEEDS may return "surfaces".
        "SURFACES": {},             # e.g. {"workers": {"sensitive": False, "mcp_resource": "https://…/mcp/workers/",
                                    #                   "person_scheme": "labs-worker"}}
        # Where the panel mints. Default: reverse("canopy_host:panel_token").
        "PANEL_TOKEN_URL": "",       # a literal URL, or
        "PANEL_TOKEN_URL_NAME": "",  # a URL name of the host's own, reversed per request
        # The widget's options (any one also per render: panel_context(panel={...})).
        # mode: overlay | docked | inline (inline needs target, a CSS selector);
        # width in px; open: start open; expandable: offer the full-screen
        # button; initial_display: "normal" | "expanded" (a visitor's own
        # remembered choice wins).
        "PANEL": {"launcher_label": "Ask an agent", "mode": "overlay", "theme": {},
                  "width": 400, "open": False, "target": "", "expandable": True,
                  "initial_display": "normal"},
        # canopy's live probe (optional; absent = the probe endpoint 404s and is
        # not advertised). A DEDICATED low-privilege principal — never a real
        # person — one read-only scope, and the one call canopy makes with it.
        # Mount views.probe_endpoint (in urls.py as canopy_host:probe) at ENDPOINT.
        "PROBE": {
            "ENDPOINT": "https://labs.connect.dimagi.com/canopy-host/probe/",
            "SUBJECT": "1234",            # the host's own id for the probe user, or
            "SUBJECT_RESOLVER": None,     # a callable/dotted path -> str, read per request
            "SCOPE": "marketplace:read",
            "TOOL": "marketplace_rounds_list",
            "ARGUMENTS": {},
            "DENIED_TOOL": "",            # a real tool outside SCOPE your MCP must refuse
            "PAGE": "marketplace:network",
        },
    }

``CANOPY_HOST`` may also be a CALLABLE returning that dict (or a dotted path to
one), resolved on every read — for a host whose values derive from settings a
later settings module overrides (``PUBLIC_URL`` per environment) or that tests
override one at a time::

    def canopy_host():
        from django.conf import settings
        return {"SIGNING_KEY": settings.CANOPY_SIGNING_KEY,
                "ISSUER": settings.PUBLIC_URL, ...}

    CANOPY_HOST = canopy_host        # or "myapp.canopy.canopy_host"

Prefer that to a custom ``Mapping``: Django's debug page masks secrets only
inside a real ``dict`` (by key — ``SIGNING_KEY`` matches), and shows a callable
by name, never by value. What the SDK reads is always a fresh ``dict``.

Read on every call rather than cached at import, so ``override_settings`` in a
host's tests takes effect.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from django.conf import settings
from django.utils.module_loading import import_string

from ..host.config import HostConfig, HostNotConfigured, ProbeIdentity
from ..host.pages import KEY, MODES, SIGNED, Page, PageRegistry, PageTokens

log = logging.getLogger("canopy_sdk.django")


def raw() -> dict:
    """``CANOPY_HOST`` resolved now: a dict, a ``Mapping``, or a callable (or
    dotted path to one) returning either. Always a new ``dict``."""
    value = getattr(settings, "CANOPY_HOST", None)
    if isinstance(value, str) and value:
        value = import_string(value)
    if callable(value) and not isinstance(value, Mapping):
        value = value()
    return dict(value or {})


def _hook(name: str, default):
    value = raw().get(name)
    if not value:
        return default
    return import_string(value) if isinstance(value, str) else value


def is_configured() -> bool:
    cfg = raw()
    return bool(cfg.get("SIGNING_KEY") and cfg.get("CANOPY_BASE_URL") and cfg.get("APP_NAME"))


def get_host_config() -> HostConfig:
    cfg = raw()
    if not cfg.get("SIGNING_KEY"):
        raise HostNotConfigured("CANOPY_HOST['SIGNING_KEY'] is not set")
    return HostConfig(
        signing_key=cfg["SIGNING_KEY"],
        canopy_base_url=cfg.get("CANOPY_BASE_URL", ""),
        app_name=cfg.get("APP_NAME", ""),
        issuer=cfg.get("ISSUER", ""),
        resource=cfg.get("RESOURCE", ""),
        token_endpoint=cfg.get("TOKEN_ENDPOINT", ""),
        canopy_client_id=cfg.get("CLIENT_ID", ""),
        canopy_audience=cfg.get("CANOPY_AUDIENCE", ""),
        scope_tools=cfg.get("SCOPE_TOOLS") or {},
        retired_keys=tuple(cfg.get("RETIRED_KEYS") or ()),
        probe=_probe_or_none(cfg),
        runner_requirements=tuple(cfg.get("RUNNER_REQUIREMENTS") or ()),
        workspace=str(cfg.get("WORKSPACE") or ""),
        reply_url=str(cfg.get("REPLY_URL") or ""),
        accepted_algorithms=cfg.get("ACCEPTED_ALGORITHMS") or None,
    )


def _probe_or_none(cfg: Mapping) -> ProbeIdentity | None:
    # A broken probe block must not take the real grant down with it: visitors'
    # grants keep working, the probe is off, and the log says why.
    try:
        probe = probe_identity(cfg)
        if probe is not None:
            unlocked = (cfg.get("SCOPE_TOOLS") or {}).get(probe.scope) or ()
            unlocked = [unlocked] if isinstance(unlocked, str) else list(unlocked)
            if probe.tool not in unlocked or (probe.denied_tool and probe.denied_tool in unlocked):
                raise ValueError("the probe's TOOL must be one its SCOPE unlocks, and DENIED_TOOL must not")
        return probe
    except Exception:  # noqa: BLE001
        log.exception("CANOPY_HOST['PROBE'] is not usable; the live probe is off")
        return None


def _in_event_loop() -> bool:
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def probe_identity(cfg: Mapping | None = None) -> ProbeIdentity | None:
    """``CANOPY_HOST["PROBE"]`` as a ``ProbeIdentity``, or ``None`` when it is
    absent or its subject resolves to nothing (the probe user does not exist
    here yet). ``SUBJECT_RESOLVER`` — a callable or dotted path returning the
    subject — wins over a literal ``SUBJECT``, so a host can look its probe
    user up by name at request time. A malformed block raises: a probe that is
    half-configured is a deployment fault, not a quiet "off"."""
    block = (raw() if cfg is None else cfg).get("PROBE")
    if not block:
        return None
    block = dict(block)
    resolver = block.get("SUBJECT_RESOLVER")
    if resolver and _in_event_loop():
        # The MCP DPoP gate builds its config on the event loop, where a
        # resolver's database read is forbidden — and it never needs the probe,
        # which is served (and advertised) only by synchronous views.
        return None
    if resolver:
        fn = import_string(resolver) if isinstance(resolver, str) else resolver
        block["SUBJECT"] = fn() or ""
    if not str(block.get("SUBJECT") or "").strip():
        return None
    return ProbeIdentity.from_mapping(block)


def page_mode() -> str:
    mode = str(raw().get("PAGE_MODE") or SIGNED)
    if mode not in MODES:
        raise ValueError(f"CANOPY_HOST['PAGE_MODE'] must be one of {MODES}, not {mode!r}")
    return mode


def page_tokens() -> PageTokens:
    """The SIGNED-mode registry (a server-rendered page's token)."""
    cfg = raw()
    return PageTokens(
        settings.SECRET_KEY, cfg.get("PAGE_SCOPES") or {},
        scope_tools=cfg.get("SCOPE_TOOLS") or {},
        max_age=int(cfg.get("PAGE_TOKEN_MAX_AGE") or 7200),
        salt="canopy_sdk.django.page",
        writable_scopes=cfg.get("WRITABLE_SCOPES") or (),
    )


def page_registry() -> PageRegistry:
    """The registry for ``PAGE_MODE``: ``PageTokens`` (signed) or ``PageRegistry`` (key)."""
    if page_mode() == KEY:
        cfg = raw()
        return PageRegistry(cfg.get("PAGE_SCOPES") or {}, scope_tools=cfg.get("SCOPE_TOOLS") or {},
                            patterns=cfg.get("PAGE_PATTERNS") or {},
                            writable_scopes=cfg.get("WRITABLE_SCOPES") or (),
                            agents=cfg.get("PAGE_AGENTS") or {})
    return page_tokens()


def page_for(value, user) -> Page | None:
    """The page ``value`` (a signed page token, or a page key) names for
    ``user`` — its scopes and the agent and requirements it chose — or ``None``.
    The mint's one question."""
    user_id = getattr(user, "pk", None) if user is not None else None
    return page_registry().page(value, user_id)


def page_scopes(value, user) -> tuple[str, ...]:
    """The scopes the page ``value`` grants ``user`` — ``()`` for anything else."""
    page = page_for(value, user)
    return page.scopes if page is not None else ()


def agent_slug() -> str:
    return str(raw().get("AGENT_SLUG") or "")


def workspace() -> str:
    """``WORKSPACE``: the canopy workspace (tenant) slug the site is registered
    in. Sent as ``canopy_workspace`` on everything the SDK signs for canopy."""
    return str(raw().get("WORKSPACE") or "").strip()


def site_facts_overrides() -> dict:
    """``ORIGINS`` / ``JWKS_URL`` as set (``site.json``'s ``site`` block fills the rest)."""
    cfg = raw()
    origins = cfg.get("ORIGINS") or []
    origins = [origins] if isinstance(origins, str) else list(origins)
    return {"origins": [str(o) for o in origins if o], "jwks_url": str(cfg.get("JWKS_URL") or "")}


def resource_schemes() -> list[str]:
    """The URI schemes ``site.json`` declares (``RESOURCE_SCHEMES``): the schemes of the
    links this host's tools return to results it keeps."""
    value = raw().get("RESOURCE_SCHEMES") or []
    value = [value] if isinstance(value, str) else list(value)
    return list(dict.fromkeys(str(s) for s in value if s))


def resource_id_lengths() -> dict:
    """``RESOURCE_ID_LENGTHS`` as declared (``{scheme: length}``); checked by
    ``canopy_host.E011`` at startup and again when ``site.json`` is built."""
    value = raw().get("RESOURCE_ID_LENGTHS") or {}
    return dict(value) if isinstance(value, Mapping) else value


def person_scheme() -> str:
    """``PERSON_SCHEME`` as set: the URI scheme of this site's records of its people,
    declared in ``site.json`` as ``site.person_scheme`` (checked by ``canopy_host.E012``)."""
    return str(raw().get("PERSON_SCHEME") or "").strip()


def retention_days():
    """``RETENTION_DAYS`` as set (None when unset), declared as ``site.retention_days``."""
    value = raw().get("RETENTION_DAYS")
    return None if value in (None, "") else value


def reply_mode() -> str:
    """``REPLY_MODE`` as set ("" when unset), declared as ``site.reply_mode``."""
    return str(raw().get("REPLY_MODE") or "").strip()


def surfaces() -> dict:
    """``SURFACES`` as set (``{}`` when unset), declared as ``site.json``'s ``surfaces``."""
    value = raw().get("SURFACES") or {}
    return dict(value) if isinstance(value, Mapping) else value


def panel_options() -> dict:
    return dict(raw().get("PANEL") or {})


def _default_subject_for_user(user) -> str:
    return str(user.pk)


def _default_subject_active(subject: str) -> bool:
    from django.contrib.auth import get_user_model

    try:
        return get_user_model().objects.filter(pk=subject, is_active=True).exists()
    except (TypeError, ValueError):
        return False


def _default_user_claims(user) -> dict:
    # `email_verified` defaults to False: vouching for an address is a decision
    # the host makes on purpose (USER_CLAIMS), never a default.
    name = ""
    for attr in ("get_display_name", "get_full_name"):
        fn = getattr(user, attr, None)
        if callable(fn):
            name = fn() or ""
            if name:
                break
    return {"name": name or user.get_username(), "email": getattr(user, "email", "") or "",
            "email_verified": False}


def site_needs() -> dict:
    """What ``SITE_NEEDS`` returns now (``{}`` when unset)."""
    return dict(_hook("SITE_NEEDS", dict)() or {})


def site_pages(titles=None) -> list[dict]:
    """``PAGE_SCOPES`` as ``site.json``'s pages, titled from ``titles`` (the
    needs hook's) over ``PAGE_TITLES``."""
    cfg = raw()
    names = {**(cfg.get("PAGE_TITLES") or {}), **(titles or {})}
    out = []
    for key, scopes in (cfg.get("PAGE_SCOPES") or {}).items():
        scopes = [scopes] if isinstance(scopes, str) else list(scopes or ())
        out.append({"key": str(key), "title": str(names.get(key) or ""), "scopes": scopes})
    return out


def subject_for_user(user) -> str:
    return str(_hook("SUBJECT_FOR_USER", _default_subject_for_user)(user))


def subject_active():
    return _hook("SUBJECT_ACTIVE", _default_subject_active)


def user_claims(user) -> dict:
    claims = dict(_hook("USER_CLAIMS", _default_user_claims)(user) or {})
    return {k: claims[k] for k in ("name", "email", "email_verified") if k in claims}
