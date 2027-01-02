"""The app manifest: the whole of what an app is, and the one validator for it.

An app declares what it is, and can do nothing it did not declare:

* ``roles`` — who may do what, each derived from a WORKSPACE capability
  (`apps/workspaces/permissions.py`), never from a role name, or given only by
  grant. Built in: ``member`` (anyone in the workspace) and ``public`` (anyone,
  on the app's public pages only).
* ``collections`` — typed records. Each names the role that may ``read`` it and,
  optionally, a ``public`` projection: the ``where`` every anonymous read is
  narrowed to and the only ``fields`` it returns.
* ``actions`` — the ONLY writes: create, update or delete one record of one
  collection, from declared ``input`` fields, by one role, with optional
  ``effects`` the platform performs (an email). A ``public`` action is a form an
  anonymous visitor submits; it only creates and is rate-limited per address.
* ``pages`` — dynamic-view code drawn in the sandbox, for an ``audience``, with
  named ``slots`` a workspace may fill without forking the page. A member page may
  instead be ``"kind": "bundle"`` with an ``entry`` HTML file of the app's ``bundle``:
  static files uploaded with the version (`bundles.py`), whose index (``id``, ``size``,
  ``files``) canopy writes, never the author. A bundle page has no code, slots or sources.
  A member page may say ``"layout": "full"``: drawn at the whole viewport with no canopy header
  (the frame scrolls itself, so its ``position: fixed`` is the viewport's), or ``"chrome": "collapsible"``:
  canopy's top bar and the app's header fold away as the person scrolls down (`_chrome`).
* ``shared`` — code every JSX page and slot fill of the app may use by name (helpers, components):
  one string, declared once, versioned and reviewed with the app. Its public pages get it too.
* ``settings`` — the knobs a workspace sets without code (careers intro, email
  wording). ``fixtures`` seed a draft's test copy, and ``samples`` are the made-up answers it gives
  where the live app asks Salesforce, Google, the AI model or the project's tasks (`samples.py`); ``scenarios`` are the
  plain-language checks a version must pass before it is published.
* ``links`` — a private page for ONE record, opened from a signed link the app
  emails (a candidate picking an interview time, answering an offer). The
  holder reads that record's declared fields and runs only the ``link`` actions
  named, on that record alone.
* ``retention`` — rules the platform enforces on a clock: records matching a
  ``where`` and untouched for N days have fields blanked (anonymized) or are
  deleted, so personal data does not outlive its purpose.

An action may also guard on the record's state (``when``), on who the record
names (``actor_field``: only the approver approves), on what the record offers
(``offered``: a link holder picks one of the interview times on it, `services.is_offered`),
take ``params`` that are
used but never stored (the wording of one email), and declare ``then`` steps —
records the platform writes after it (a stage-change log row; a job opening once
no approval is pending). A field may be readable by one role only (``read``): a
candidate's voluntary demographic answers, an offer's salary.

Also declared here: ``bulk`` (one non-create action over up to ``MAX_BULK`` records
in `services.py`, each handled alone), collection ``read_also`` (more roles that may
read it whole), collection ``scope`` (record-level access, `scope.py`), effect
``delay_param`` (hold an email back N hours),
``then`` ``link_back``, ``public.feed`` (JobPosting JSON-LD and an XML feed from
public fields only) and ``setup`` (a maintainer's first-run checklist, at most 12
steps). A workspace's own actions (overlay ``add_action``) may not declare ``then``
or be link actions: both act beyond the caller, so only a template declares them.

``tasks`` lets the app's pages act on canopy tasks of ONE project, as the viewer
(`tasks.py`): the role that ``read``s them and named ``actions``, each one ``do``
(`TASK_DO`) by one role over a fixed field allowlist (`TASK_FIELDS`). The project
is never named here: it is the value of a text setting (``project_setting``) a
workspace admin binds. TEMPLATE-ONLY, like ``then``: no overlay op may carry it
(`overlay.compose`), and rebinding its setting is a risky change (`overlay.is_risky`).

A collection may be ``personal``: each record is its writer's alone (`services._own`; no role
reads past it) — a per-person store of settings and caches. It may name a ``key`` (a required text
field): a ``create`` with a key the writer already has updates that record instead. Nothing points at
a personal collection, no link opens one, and its actions are members' own (no email, no ``then``).
A ``json`` field holds any JSON value up to ``max_kb`` serialized; it is never matched, ordered,
public, ``set`` or mailed, and its history records that it changed, never its value.

A collection may be ``encrypted``: every live record is one sealed blob the server cannot open
(`encrypted_records.py`, docs/architecture/app-encryption.md). canopy's page around the app seals and opens it with a key
only people hold, so the app's own code reads and writes as usual and never sees a key. What needs the server
to read a value is refused on it (`_validate_encrypted`): no public projection, scope, link, ref, file, field
``read``, email, ``set``, ``when``, ``then`` or job, and its writers are its readers.

``menu`` (optional) groups the member pages in the app's header: ``primary`` pages shown as tabs, and
named ``groups`` shown as menus; a page it does not list goes under "More" (`_validate_menu`). Without
it, canopy shows the tabs that fit and puts the rest under "More".

``browser`` says which member pages the browser extension's side panel shows, on
which tab URLs, and what each may ask of the tab's adapter (`browser.py`).

``ai`` (``{"purpose": "…"}``) lets the app's member pages ask canopy's model
(`canopy.ai.complete`, `ai.py`): what they send leaves canopy for the model, so it is
declared, shown in the store, and a version that adds or drops it is an admin's to
publish (`template_diff`). TEMPLATE-ONLY: no overlay op reaches it.

``host_events`` (at most ``MAX_HOST_EVENTS``, each ``{name, label, description, payload_schema?}``) are
the messages a member page may send to a site that frames it (`canopy.host.emit`, from a click,
docs/architecture/embedding-app-pages.md). They carry no authority: the host re-checks everything.
What they carry leaves canopy for that site, so a version that adds one is an admin's to publish
(`template_diff`). TEMPLATE-ONLY, like ``ai``: no overlay op reaches it.

``jobs`` name plain jobs an action may ask a workspace owner to approve (``"job": name`` on a ``create``): the
agent and repo command that runs, the record it works for, the role it acts on that record with, the hours, and the
locked vaults and AWS roles the approval unlocks (`jobs.py`). TEMPLATE-ONLY.

A template's manifest is the base; a workspace's changes are an overlay on it
(`overlay.py`), and what runs is the two composed — validated here again, so a
composition that breaks a rule is refused like a hand-written one.
"""
from __future__ import annotations

import json
import re
from typing import Any

from apps.connections import declarations
from apps.dynamic_views import catalog as dv_catalog
from apps.dynamic_views import services as dv_services
from apps.harness import job_repos
from apps.workspaces import permissions as perms

from . import browser, bundles, relative_dates, samples, scope
from .app_email.checks import SHORTENERS

IDENT = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
SLUG = re.compile(r"^[a-z][a-z0-9-]{0,38}[a-z0-9]$|^[a-z]$")
KEY = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")
_RAW_FORM = re.compile(r"<form[\s>]")
_MODAL = re.compile(r"\b(?:window\.)?(?:confirm|alert|prompt)\s*\(\s*[`'\"]")
#: canopy's own page of every app (`/w/<ws>/apps/<key>/customize`).
RESERVED_SLUGS = ("customize",)
_DEFINES_PAGE = re.compile(r"^(?:async\s+)?function\s+(?:View|Fill)\s*\(|^(?:const|let|var)\s+(?:View|Fill)\s*=", re.M)
_MODULE = re.compile(r"^\s*(?:import\s*[\w{*'\"]|export\s)", re.M)
_DEFINES_FILL = re.compile(r"\bfunction\s+Fill\s*\(|\b(?:const|let|var)\s+Fill\s*=")

BUILTIN_ROLES = ("member", "public", "link")
FIELD_TYPES = ("text", "longtext", "email", "url", "number", "bool", "enum", "date", "ref", "file", "json")
SETTING_TYPES = ("text", "longtext", "bool", "color", "email", "number")
OPS = ("create", "update", "delete")
AUDIENCES = ("member", "public", "link")
#: Values an action's ``set`` may use instead of a constant.
SET_TOKENS = ("$actor.email", "$actor.name", "$now", "$today")
#: A `then` step's values may also name the acting record or a param.
_THEN_VALUE = re.compile(r"^\$(record\.(id|[a-z][a-z0-9_]{0,39})|param\.[a-z][a-z0-9_]{0,39})$")
PARAM_TYPES = ("text", "longtext", "email", "date", "enum", "bool", "number")
EFFECT_TYPES = ("email",)

MAX_COLLECTIONS = 24
MAX_FIELDS = 60
MAX_ACTIONS = 150
MAX_PAGES = 30
#: One JSX page's code. Measured in a browser: the frame compiles 500 kB in under a second of a mid-range
#: phone's time (about 0.75 s, a slow phone 1.1 s), once each time the page opens. A slot fill keeps a view's limit.
MAX_PAGE_CODE_BYTES = 500_000
#: Past this the publisher is told (`page_warnings`), long before a version is refused.
WARN_PAGE_CODE_BYTES = 250_000
MAX_THEN = 5
MAX_LINK_DAYS = 60
MAX_FILE_MB = 10
#: A `json` field's size cap, serialized: the default and the most a manifest may give.
DEFAULT_JSON_KB, MAX_JSON_KB = 64, 256
DEFAULT_PUBLIC_PER_HOUR = 10
MAX_AI_PURPOSE = 300
#: One version's release notes.
MAX_CHANGELOG = 5000
#: `host_events`: how many an app declares, what a name looks like, and the most a payload schema may be.
MAX_HOST_EVENTS = 10
HOST_EVENT_NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
MAX_HOST_EVENT_SCHEMA_BYTES = 16 * 1024


def _fail(where: str, why: str):
    raise ValueError(f"{where}: {why}")


def _words(where: str, value, most: int) -> str:
    """Text somebody wrote, refused when it is over `most` characters: cutting it would lose words unseen."""
    text = str(value or "")
    if len(text) > most:
        _fail(where, f"is {len(text):,} characters; at most {most:,}. Shorten it")
    return text


def check_shared_code(code) -> str:
    """The app's shared code: what its JSX pages may use by name. The sandbox rules of a page."""
    if not isinstance(code, str):
        _fail("shared", "must be the code itself, a string")
    if len(code.encode()) > dv_services.MAX_CODE_BYTES:
        _fail("shared", f"is larger than {dv_services.MAX_CODE_BYTES // 1000} kB")
    if _DEFINES_PAGE.search(code):
        _fail("shared", "is not a page: it may not define `View` or `Fill`")
    if _MODULE.search(code):
        _fail("shared", "is not a module: declare functions and constants, with no `import` or `export`")
    _check_sandbox("shared", code)
    return code


def _check_sandbox(where: str, code: str) -> None:
    """Calls the sandbox silently ignores, refused before a person clicks one."""
    if _MODAL.search(code):
        _fail(where, "use the kit's <Button confirm=\"…\"> (or show the message on the page), not "
                     "confirm()/alert()/prompt(): the sandbox has no allow-modals, so confirm() returns false "
                     "without asking and the button never acts")
    if _RAW_FORM.search(code):
        _fail(where, "use the kit's <Form onSubmit>, not <form>: the sandbox has no allow-forms, "
                     "so a <form> never submits — its button would silently do nothing")


def check_page_code(where: str, code: str, *, fill: bool = False) -> str:
    """Page (`function View`) or slot-fill (`function Fill`) code: the sandbox's rules."""
    if fill:
        code = code or ""
        if not code.strip() or len(code.encode()) > dv_services.MAX_CODE_BYTES:
            _fail(where, "a slot fill is JSX defining `function Fill(props)`, at most "
                         f"{dv_services.MAX_CODE_BYTES:,} bytes")
        if not _DEFINES_FILL.search(code):
            _fail(where, "a slot fill must define `function Fill(props)`")
    else:
        try:
            code = dv_services.validate_code(code, max_bytes=MAX_PAGE_CODE_BYTES, instead=(
                "Split it into pages, or make it a bundle page (\"kind\": \"bundle\"); don't shorten the code to fit"))
        except ValueError as exc:
            _fail(where, str(exc))
    _check_sandbox(where, code)
    return code


_DECLARED = re.compile(r"\b(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)")


def looks_shortened(code: str) -> bool:
    """Was this code shortened by a tool: nearly every name it declares is one or two characters. Judged only
    with enough names to tell; a few short ones (`i`, `el`) are how people write."""
    names = set(_DECLARED.findall(code))
    return len(names) >= 40 and sum(len(n) <= 2 for n in names) >= 0.7 * len(names)


def page_warnings(m: dict) -> list[str]:
    """What the person publishing `m` should hear about its pages' code. Nothing here refuses it."""
    out = []
    for p in m.get("pages") or []:
        code = p.get("code") or ""
        size = len(code.encode())
        if size > WARN_PAGE_CODE_BYTES:
            out.append(f"page '{p['slug']}' is {size:,} bytes of code; at {MAX_PAGE_CODE_BYTES:,} it is refused. "
                       "Split it into pages, or make it a bundle page, before then")
        if looks_shortened(code):
            out.append(f"page '{p['slug']}': its code looks shortened (its names are one or two letters). Publish it "
                       "as it was written: people review the published copy, and changes are made to it")
    return out


def _validate_roles(raw) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        _fail("roles", "must be an object of {name: {capability, description?}}")
    out = {}
    for name, spec in raw.items():
        if not IDENT.match(name) or name in BUILTIN_ROLES:
            _fail(f"roles.{name}", "must be an identifier, and not 'member' or 'public'")
        if not isinstance(spec, dict):
            _fail(f"roles.{name}", "must be an object")
        cap = spec.get("capability")
        if cap is not None and cap not in perms.MINIMUM_ROLE:
            _fail(f"roles.{name}.capability", f"must be one of: {', '.join(sorted(perms.MINIMUM_ROLE))}, "
                                                "or omitted for a role given only by grant")
        out[name] = {"capability": cap, "description": _words(f"roles.{name}.description", spec.get("description"), 300),
                     "origin": spec.get("origin", "template")}
    return out


def _validate_field(where: str, spec, collections: set[str], roles: set[str] | None = None) -> dict:
    if not isinstance(spec, dict):
        _fail(where, "must be an object with a type")
    ftype = spec.get("type")
    if ftype not in FIELD_TYPES:
        _fail(f"{where}.type", f"must be one of: {', '.join(FIELD_TYPES)}")
    out: dict[str, Any] = {"type": ftype, "required": bool(spec.get("required", False)),
                           "origin": spec.get("origin", "template")}
    for text in ("label", "help"):
        if spec.get(text):
            out[text] = _words(f"{where}.{text}", spec[text], 300)
    if spec.get("hidden"):
        out["hidden"] = True
    if spec.get("read") is not None:
        # Only this role reads the field; everyone else gets the record without it.
        if roles is not None and (spec["read"] not in roles or spec["read"] in BUILTIN_ROLES):
            _fail(f"{where}.read", "must name a role of this app (not member, public or link)")
        out["read"] = spec["read"]
    if ftype in ("text", "longtext"):
        default_max = 500 if ftype == "text" else 20_000
        mx = spec.get("max", default_max)
        if not isinstance(mx, int) or not 1 <= mx <= 50_000:
            _fail(f"{where}.max", "must be an integer from 1 to 50000")
        out["max"] = mx
    if ftype == "number":
        for bound in ("min", "max"):
            if bound in spec:
                if not isinstance(spec[bound], (int, float)) or isinstance(spec[bound], bool):
                    _fail(f"{where}.{bound}", "must be a number")
                out[bound] = spec[bound]
    if ftype == "enum":
        options = spec.get("options")
        if not isinstance(options, list) or not options or not all(isinstance(o, str) and o for o in options):
            _fail(f"{where}.options", "must be a non-empty list of strings")
        if len(set(options)) != len(options):
            _fail(f"{where}.options", "are not unique")
        out["options"] = list(options)
        #: A workspace may add options between `fixed_first` and `fixed_last`.
        out["extensible"] = bool(spec.get("extensible", False))
        for end in ("fixed_first", "fixed_last"):
            if spec.get(end):
                if spec[end] not in options:
                    _fail(f"{where}.{end}", "must be one of the options")
                out[end] = spec[end]
        hidden = spec.get("hidden_options") or []
        if not isinstance(hidden, list) or any(h not in options for h in hidden):
            _fail(f"{where}.hidden_options", "must list options")
        if hidden:
            out["hidden_options"] = list(hidden)
        labels = spec.get("option_labels") or {}
        if not isinstance(labels, dict) or any(k not in options for k in labels):
            _fail(f"{where}.option_labels", "must map options to labels")
        if labels:
            out["option_labels"] = {k: _words(f"{where}.option_labels.{k}", v, 120) for k, v in labels.items()}
    if ftype == "ref":
        target = spec.get("collection")
        if target not in collections:
            _fail(f"{where}.collection", "must name a collection of this app")
        out["collection"] = target
    if ftype == "file":
        accept = spec.get("accept") or [".pdf", ".doc", ".docx"]
        if not isinstance(accept, list) or not all(isinstance(a, str) and a.startswith(".") for a in accept):
            _fail(f"{where}.accept", "must be a list of extensions like '.pdf'")
        out["accept"] = [a.lower() for a in accept]
        mb = spec.get("max_mb", 5)
        if not isinstance(mb, (int, float)) or not 0 < mb <= MAX_FILE_MB:
            _fail(f"{where}.max_mb", f"must be at most {MAX_FILE_MB}")
        out["max_mb"] = mb
    if ftype == "json":
        kb = spec.get("max_kb", DEFAULT_JSON_KB)
        if not isinstance(kb, int) or isinstance(kb, bool) or not 1 <= kb <= MAX_JSON_KB:
            _fail(f"{where}.max_kb", f"must be an integer from 1 to {MAX_JSON_KB}")
        out["max_kb"] = kb
    if "default" in spec:
        out["default"] = spec["default"]
    return out


def _validate_where(where: str, raw, fields: dict, *, lists: bool = False) -> dict:
    """{field: value}; with `lists`, a value may also be a list (any of)."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        _fail(where, "must be an object of {field: value}")
    for k, v in raw.items():
        if k not in fields:
            _fail(f"{where}.{k}", "is not a field of the collection")
        if fields[k]["type"] == "json":
            _fail(f"{where}.{k}", "a json field is never matched on")
        vals = v if (lists and isinstance(v, list)) else [v]
        if not vals or any(not isinstance(x, (str, int, float, bool)) or x is None for x in vals):
            _fail(f"{where}.{k}", "must be a string, number or boolean" + (" (or a list of them)" if lists else ""))
    return dict(raw)


def _validate_collections(raw, roles: set[str]) -> dict:
    if not isinstance(raw, dict) or not raw:
        _fail("collections", "must be a non-empty object of {name: {fields, read, public?}}")
    if len(raw) > MAX_COLLECTIONS:
        _fail("collections", f"at most {MAX_COLLECTIONS}")
    names = set(raw)
    out = {}
    for name, spec in raw.items():
        where = f"collections.{name}"
        if not IDENT.match(name):
            _fail(where, "name must be an identifier")
        if not isinstance(spec, dict):
            _fail(where, "must be an object")
        fields_raw = spec.get("fields")
        if not isinstance(fields_raw, dict) or not fields_raw:
            _fail(f"{where}.fields", "must be a non-empty object")
        if len(fields_raw) > MAX_FIELDS:
            _fail(f"{where}.fields", f"at most {MAX_FIELDS}")
        fields = {}
        for fname, fspec in fields_raw.items():
            if not IDENT.match(fname) or fname in ("id", "created_at", "updated_at"):
                _fail(f"{where}.fields.{fname}", "must be an identifier, and not id/created_at/updated_at")
            fields[fname] = _validate_field(f"{where}.fields.{fname}", fspec, names, roles)
        read = spec.get("read", "member")
        if read not in roles or read == "public":
            _fail(f"{where}.read", "must name a role of this app (not 'public' — use the public projection)")
        entry = {"fields": fields, "read": read, "title_field": spec.get("title_field") or next(iter(fields)),
                 "label": _words(f"{where}.label", spec.get("label") or name, 120), "origin": spec.get("origin", "template")}
        also = spec.get("read_also") or []
        if not isinstance(also, list) or any(r not in roles or r in BUILTIN_ROLES for r in also):
            _fail(f"{where}.read_also", "must list roles of this app that may also read it")
        if also:
            entry["read_also"] = list(also)
        if entry["title_field"] not in fields:
            _fail(f"{where}.title_field", "must be a field")
        personal = spec.get("personal", False)
        if not isinstance(personal, bool):
            _fail(f"{where}.personal", "must be true or false")
        if personal:
            entry["personal"] = True
            if spec.get("public") is not None or spec.get("scope") is not None:
                _fail(f"{where}.personal", "a personal collection is its writers' alone: no public projection "
                                           "and no scope")
        encrypted = spec.get("encrypted", False)
        if not isinstance(encrypted, bool):
            _fail(f"{where}.encrypted", "must be true or false")
        if encrypted:
            entry["encrypted"] = True
            if personal or spec.get("public") is not None or spec.get("scope") is not None:
                _fail(f"{where}.encrypted", "an encrypted collection has no public projection, no scope and is not "
                                            "personal: its key opens every record of the app")
            if read == "member" or "link" in (read, *also):
                _fail(f"{where}.read", "an encrypted collection names a role of its own (not 'member'): that role "
                                       "is who may be given its key")
        pkey = spec.get("key")
        if pkey is not None:
            if not personal:
                _fail(f"{where}.key", "only a personal collection has a key (one record per person and key)")
            if pkey not in fields or fields[pkey]["type"] != "text" or not fields[pkey]["required"]:
                _fail(f"{where}.key", "must name a required text field of the collection")
            entry["key"] = pkey
        public = spec.get("public")
        if public is not None:
            if not isinstance(public, dict):
                _fail(f"{where}.public", "must be an object of {where?, fields}")
            pfields = public.get("fields")
            if not isinstance(pfields, list) or not pfields or any(f not in fields for f in pfields):
                _fail(f"{where}.public.fields", "must list fields of the collection")
            if any(fields[f]["type"] == "file" for f in pfields):
                _fail(f"{where}.public.fields", "a file is never public")
            if any(fields[f].get("read") for f in pfields):
                _fail(f"{where}.public.fields", "a field only one role may read is never public")
            if any(fields[f]["type"] == "json" for f in pfields):
                _fail(f"{where}.public.fields", "a json field is never public")
            entry["public"] = {"where": _validate_where(f"{where}.public.where", public.get("where"), fields),
                               "fields": list(pfields)}
            if public.get("feed") is not None:
                entry["public"]["feed"] = _validate_feed(f"{where}.public.feed", public["feed"], pfields)
        out[name] = entry
    return out


def _validate_effect(where: str, raw, fields: dict, settings: dict, params: dict, links: dict,
                     collections: dict) -> dict:
    """An email the platform sends after the action: to an address ON the record
    (or one hop through a ref, or a param), worded by settings or by params the
    person wrote for this one send, optionally carrying a calendar invite and a
    private link."""
    if not isinstance(raw, dict) or raw.get("type") not in EFFECT_TYPES:
        _fail(where, f"must be an object with type one of: {', '.join(EFFECT_TYPES)}")
    out: dict[str, Any] = {"type": "email"}
    if raw.get("to_param") is not None:
        if raw["to_param"] not in params or params[raw["to_param"]]["type"] not in ("email", "text"):
            _fail(f"{where}.to_param", "must name an email (or text list of emails) param of the action")
        out["to_param"] = raw["to_param"]
    else:
        to = raw.get("to_field")
        head, _, tail = str(to or "").partition(".")
        if tail:
            if head not in fields or fields[head]["type"] != "ref":
                _fail(f"{where}.to_field", "'ref.field' must start with a ref field of the collection")
        elif to not in fields or fields[to]["type"] not in ("email", "text"):
            _fail(f"{where}.to_field", "must name an email field of the collection (or 'ref.email')")
        out["to_field"] = to
    for k in ("subject", "body"):
        s, p = raw.get(f"{k}_setting"), raw.get(f"{k}_param")
        if p is not None:
            if p not in params or params[p]["type"] not in ("text", "longtext"):
                _fail(f"{where}.{k}_param", "must name a text param of the action")
            out[f"{k}_param"] = p
        if s is not None or p is None:
            if s not in settings or settings[s]["type"] not in ("text", "longtext"):
                _fail(f"{where}.{k}_setting", "must name a text setting of the app")
            out[f"{k}_setting"] = s
    gate = raw.get("enabled_setting")
    if gate is not None:
        if gate not in settings or settings[gate]["type"] != "bool":
            _fail(f"{where}.enabled_setting", "must name a bool setting of the app")
        out["enabled_setting"] = gate
    when = raw.get("when")
    if when is not None:
        out["when"] = _validate_email_when(f"{where}.when", when, fields, collections)
    ics = raw.get("ics")
    if ics is not None:
        if not isinstance(ics, dict):
            _fail(f"{where}.ics", "must be {date_field, time_field, duration_field?, title_setting?}")
        for k in ("date_field", "time_field"):
            if ics.get(k) not in fields:
                _fail(f"{where}.ics.{k}", "must name a field of the collection")
        if fields[ics["date_field"]]["type"] != "date":
            _fail(f"{where}.ics.date_field", "must be a date field")
        if ics.get("duration_field") is not None and ics["duration_field"] not in fields:
            _fail(f"{where}.ics.duration_field", "must name a field of the collection")
        if ics.get("location_field") is not None and ics["location_field"] not in fields:
            _fail(f"{where}.ics.location_field", "must name a field of the collection")
        if ics.get("timezone_field") is not None and fields.get(ics["timezone_field"], {}).get("type") not in ("text", "enum"):
            _fail(f"{where}.ics.timezone_field", "must name a text field holding a zone name (Europe/London)")
        out["ics"] = {k: ics[k] for k in ("date_field", "time_field", "duration_field", "location_field",
                                          "timezone_field") if ics.get(k)}
        if ics.get("cancel"):  # takes the event off the calendar it was put on
            out["ics"]["cancel"] = True
    if raw.get("link") is not None:
        if raw["link"] not in links:
            _fail(f"{where}.link", "must name a link of this app")
        out["link"] = raw["link"]
    delay = raw.get("delay_param")
    if delay is not None:
        if delay not in params or params[delay]["type"] != "number":
            _fail(f"{where}.delay_param", "must name a number param (hours) of the action")
        if out.get("ics"):
            _fail(f"{where}.delay_param", "an invite is sent at once, never delayed")
        out["delay_param"] = delay
    for k in ("name", "audience"):  # how the store names it: "Application received", "to the applicant"
        if raw.get(k) is not None:
            if not isinstance(raw[k], str) or not raw[k].strip() or len(raw[k]) > 80:
                _fail(f"{where}.{k}", "must be a short text (at most 80 characters)")
            out[k] = raw[k].strip()
    if raw.get("why") is not None:
        if not isinstance(raw["why"], str) or not raw["why"].strip() or len(raw["why"]) > 200:
            _fail(f"{where}.why", "must say why the person gets it, in at most 200 characters (“you applied for a job”)")
        out["why"] = raw["why"].strip()
    if raw.get("reminder"):  # the same words may go to the same person again, once it is not a double click
        out["reminder"] = True
    return out


def _validate_email_when(where: str, raw, fields: dict, collections: dict) -> dict:
    """A `when` whose keys may also be one ref away: `{"application.do_not_email": false}`."""
    if not isinstance(raw, dict):
        return _validate_where(where, raw, fields)
    near = {k: v for k, v in raw.items() if "." not in str(k)}
    out = _validate_where(where, near, fields) if near or not raw else {}
    for k, v in raw.items():
        head, dot, tail = str(k).partition(".")
        if not dot:
            continue
        if fields.get(head, {}).get("type") != "ref":
            _fail(f"{where}.{k}", "'ref.field' must start with a ref field of the collection")
        other = collections[fields[head]["collection"]]["fields"]
        out[k] = _validate_where(f"{where}.{head}", {tail: v}, other)[tail]
    return out


_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def _validate_email(raw) -> dict | None:
    """`email: {hosts: [...]}`: the sites this app's emails may link to besides canopy's own private links."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"hosts"}:
        _fail("email", "must be {hosts: [...]}")
    hosts = raw.get("hosts") or []
    if not isinstance(hosts, list) or len(hosts) > 20:
        _fail("email.hosts", "must be a list of at most 20 host names")
    for h in hosts:
        if not isinstance(h, str) or not _HOST.match(h) or h in SHORTENERS:
            _fail("email.hosts", f"'{h}' is not a host name an email may link to (example.org; no link shorteners)")
    return {"hosts": sorted(set(hosts))}


def _validate_params(where: str, raw) -> dict:
    """Values an action takes but never stores: they word one email, or feed `then`."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict) or len(raw) > 10:
        _fail(where, "must be an object of at most 10 {name: {type, label?, required?}}")
    out = {}
    for k, spec in raw.items():
        if not IDENT.match(k) or not isinstance(spec, dict) or spec.get("type") not in PARAM_TYPES:
            _fail(f"{where}.{k}", f"must be an identifier naming {{type}} of: {', '.join(PARAM_TYPES)}")
        out[k] = _validate_field(f"{where}.{k}", spec, set())
    return out


def _validate_then(where: str, raw, coll: str, collections: dict, params: dict) -> list:
    """Records the platform writes after the action, as the app (not the actor):
    `create` a record of a collection, or `update` the record a ref field points
    at — `unless` some record still matches (no approval left pending)."""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_THEN:
        _fail(where, f"must be a list of at most {MAX_THEN}")
    fields = collections[coll]["fields"]
    out = []
    for i, step in enumerate(raw):
        sw = f"{where}[{i}]"
        if not isinstance(step, dict) or step.get("op") not in ("create", "update"):
            _fail(sw, "must be {op: create, collection, set} or {op: update, ref, set, unless?}")
        if step["op"] == "create":
            target = step.get("collection")
            if target not in collections:
                _fail(f"{sw}.collection", "must name a collection of this app")
            entry = {"op": "create", "collection": target}
        else:
            ref = step.get("ref")
            if ref == "$record":
                target = coll
            elif ref not in fields or fields[ref]["type"] != "ref":
                _fail(f"{sw}.ref", "must name a ref field of the action's collection, or '$record'")
            else:
                target = fields[ref]["collection"]
            entry = {"op": "update", "ref": ref, "collection": target}
        tfields = collections[target]["fields"]
        sets = step.get("set")
        if not isinstance(sets, dict) or not sets:
            _fail(f"{sw}.set", "must be a non-empty object of {field: value}")
        for k, v in sets.items():
            if k not in tfields:
                _fail(f"{sw}.set.{k}", f"is not a field of '{target}'")
            if isinstance(v, str) and v.startswith("$"):
                m = _THEN_VALUE.match(v)
                if v in SET_TOKENS:
                    continue
                if not m:
                    _fail(f"{sw}.set.{k}", f"tokens are {', '.join(SET_TOKENS)}, $record.<field>, $param.<name>")
                name = v.split(".", 1)[1]
                if v.startswith("$record.") and name != "id" and name not in fields:
                    _fail(f"{sw}.set.{k}", f"'{coll}' has no field '{name}'")
                if v.startswith("$param.") and name not in params:
                    _fail(f"{sw}.set.{k}", f"the action has no param '{name}'")
        entry["set"] = dict(sets)
        back = step.get("link_back")
        if back is not None:
            if step["op"] != "create":
                _fail(f"{sw}.link_back", "records the id of a record a create step made")
            if back not in fields or fields[back]["type"] != "ref" or fields[back]["collection"] != target:
                _fail(f"{sw}.link_back", f"must be a ref field of '{coll}' pointing at '{target}'")
            entry["link_back"] = back
        if step.get("when") is not None:
            entry["when"] = _validate_where(f"{sw}.when", step["when"], fields, lists=True)
        if step.get("if_target") is not None:
            if step["op"] != "update":
                _fail(f"{sw}.if_target", "guards the record an update step changes")
            entry["if_target"] = _validate_where(f"{sw}.if_target", step["if_target"], tfields, lists=True)
        unless = step.get("unless")
        if unless is not None:
            if not isinstance(unless, dict) or unless.get("collection") not in collections:
                _fail(f"{sw}.unless", "must be {collection, where} naming a collection")
            ufields = collections[unless["collection"]]["fields"]
            uwhere = unless.get("where") or {}
            if not isinstance(uwhere, dict) or any(k not in ufields for k in uwhere):
                _fail(f"{sw}.unless.where", "must use fields of that collection")
            for k, v in uwhere.items():
                if isinstance(v, str) and v.startswith("$") and not _THEN_VALUE.match(v):
                    _fail(f"{sw}.unless.where.{k}", "may name $record.<field> or $param.<name>")
            entry["unless"] = {"collection": unless["collection"], "where": dict(uwhere)}
        out.append(entry)
    return out


def _validate_offered(where: str, raw, op: str, inputs: list, fields: dict) -> dict:
    """`{"field": "slot_options", "inputs": ["date", "time"]}`: the caller's inputs must be one of the lines the
    record already holds in `field` (`services.is_offered`)."""
    if not isinstance(raw, dict) or set(raw) != {"field", "inputs"}:
        _fail(where, "must be {field, inputs}: the record's list of choices, one per line, and the inputs that pick one")
    if op != "update":
        _fail(where, "checks what the existing record offers, so only an update takes one")
    if not isinstance(raw["field"], str) or fields.get(raw["field"], {}).get("type") != "longtext":
        _fail(f"{where}.field", "must name a longtext field of the collection, one choice per line")
    if raw["field"] in inputs:
        _fail(f"{where}.field", "is also an input: the caller would write the list they choose from")
    picks = raw["inputs"]
    if not isinstance(picks, list) or not picks or any(p not in inputs or fields[p]["type"] not in ("text", "date")
                                                       for p in picks):
        _fail(f"{where}.inputs", "must list text or date inputs of the action, in the order a line gives them")
    return {"field": raw["field"], "inputs": list(picks)}


def _validate_actions(raw, roles: set[str], collections: dict, settings: dict, links: dict) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        _fail("actions", "must be an object of {name: {role, op, collection, input?, set?, refs?, effects?}}")
    if len(raw) > MAX_ACTIONS:
        _fail("actions", f"at most {MAX_ACTIONS}")
    out = {}
    for name, spec in raw.items():
        where = f"actions.{name}"
        if not IDENT.match(name):
            _fail(where, "name must be an identifier")
        if not isinstance(spec, dict):
            _fail(where, "must be an object")
        role = spec.get("role")
        if role not in roles:
            _fail(f"{where}.role", "must name a role of this app")
        op = spec.get("op")
        if op not in OPS:
            _fail(f"{where}.op", f"must be one of: {', '.join(OPS)}")
        coll = spec.get("collection")
        if coll not in collections:
            _fail(f"{where}.collection", "must name a collection of this app")
        fields = collections[coll]["fields"]
        if role == "public" and op != "create":
            _fail(f"{where}.op", "a public action may only create: an anonymous visitor changes nothing that exists")
        if role == "link":
            link = links.get(spec.get("link"))
            if link is None:
                _fail(f"{where}.link", "a link action names the link (of this app) whose holder runs it")
            if name not in link["actions"]:
                _fail(f"{where}.link", f"link '{spec['link']}' does not list this action")
            if op == "update" and coll != link["collection"]:
                _fail(f"{where}.collection", "a link action updates only the link's own record")
            if op == "create":
                lr = spec.get("link_ref")
                if lr not in fields or fields[lr]["type"] != "ref" or fields[lr]["collection"] != link["collection"]:
                    _fail(f"{where}.link_ref", "a link action creates only a record pointing (link_ref) at the link's record")
            if op == "delete":
                _fail(f"{where}.op", "a link action never deletes")
        inputs = spec.get("input") or []
        if not isinstance(inputs, list) or any(f not in fields for f in inputs):
            _fail(f"{where}.input", "must list fields of the collection")
        if op == "delete" and inputs:
            _fail(f"{where}.input", "a delete takes no input")
        params = _validate_params(f"{where}.params", spec.get("params"))
        if set(params) & set(inputs):
            _fail(f"{where}.params", "a param is not also an input")
        sets = spec.get("set") or {}
        if not isinstance(sets, dict):
            _fail(f"{where}.set", "must be an object of {field: value}")
        for k, v in sets.items():
            if k not in fields:
                _fail(f"{where}.set.{k}", "is not a field of the collection")
            if k in inputs:
                _fail(f"{where}.set.{k}", "is also an input: a set field is the action's, not the caller's")
            if fields[k]["type"] == "json":
                _fail(f"{where}.set.{k}", "a json field is only ever the caller's input")
            if isinstance(v, str) and v.startswith("$") and v not in SET_TOKENS:
                if not (v.startswith("$param.") and v.split(".", 1)[1] in params):
                    _fail(f"{where}.set.{k}", f"tokens are {', '.join(SET_TOKENS)} or $param.<name>")
        refs = spec.get("refs") or {}
        if not isinstance(refs, dict):
            _fail(f"{where}.refs", "must be an object of {ref_field: {where}}")
        norm_refs = {}
        for k, r in refs.items():
            if k not in inputs or fields[k]["type"] != "ref":
                _fail(f"{where}.refs.{k}", "must be a ref field the action takes as input")
            target = collections[fields[k]["collection"]]["fields"]
            norm_refs[k] = {"where": _validate_where(f"{where}.refs.{k}.where", (r or {}).get("where"), target)}
        if role == "public":
            for k in inputs:
                if fields[k]["type"] == "ref" and k not in norm_refs:
                    _fail(f"{where}.refs.{k}", "a public action must say which records a ref may point at")
        when = spec.get("when")
        if when is not None and op == "create":
            _fail(f"{where}.when", "guards the existing record, so only an update or delete takes one")
        actor_field = spec.get("actor_field")
        if actor_field is not None:
            if op == "create" or actor_field not in fields or fields[actor_field]["type"] not in ("email", "text"):
                _fail(f"{where}.actor_field", "must name an email field of the record (update/delete only)")
        offered = _validate_offered(f"{where}.offered", spec["offered"], op, inputs, fields) \
            if spec.get("offered") is not None else None
        effects_raw = spec.get("effects") or []
        if not isinstance(effects_raw, list) or len(effects_raw) > 5:
            _fail(f"{where}.effects", "must be a list of at most 5")
        effects = [_validate_effect(f"{where}.effects[{i}]", e, fields, settings, params, links, collections)
                   for i, e in enumerate(effects_raw)]
        if role in ("public", "link") and any("enabled_setting" not in e for e in effects):
            _fail(f"{where}.effects", "a public or link action's email must be switchable by a bool setting "
                                      "(enabled_setting)")
        if role in ("public", "link") and any("to_param" in e for e in effects):
            _fail(f"{where}.effects", "a public or link action emails only an address on the record")
        entry = {"role": role, "op": op, "collection": coll, "input": list(inputs), "set": dict(sets),
                 "refs": norm_refs, "label": _words(f"{where}.label", spec.get("label") or name, 120), "effects": effects,
                 "enabled": bool(spec.get("enabled", True)), "origin": spec.get("origin", "template"),
                 "params": params, "then": _validate_then(f"{where}.then", spec.get("then"), coll, collections,
                                                          params),
                 "bulk": bool(spec.get("bulk", False)) and op != "create" and role not in ("public", "link")}
        if spec.get("job") is not None:  # checked against the app's `jobs` in `_validate_jobs`
            if op != "create" or role in ("public", "link"):
                _fail(f"{where}.job", "is asked for by an action that creates the record, for a signed-in person")
            entry["job"] = spec["job"]
        if when is not None:
            entry["when"] = _validate_where(f"{where}.when", when, fields, lists=True)
        if offered is not None:
            entry["offered"] = offered
        if actor_field is not None:
            entry["actor_field"] = actor_field
            # A role that may act on any record regardless (an admin standing in for an approver).
            ov = spec.get("override_role")
            if ov is not None and ov not in roles:
                _fail(f"{where}.override_role", "must name a role of this app")
            if ov:
                entry["override_role"] = ov
        if role == "link":
            entry["link"] = spec["link"]
            if op == "create":
                entry["link_ref"] = spec["link_ref"]
        if role in ("public", "link"):
            per_hour = spec.get("per_hour", DEFAULT_PUBLIC_PER_HOUR)
            if not isinstance(per_hour, int) or not 1 <= per_hour <= 1000:
                _fail(f"{where}.per_hour", "must be an integer from 1 to 1000")
            entry["per_hour"] = per_hour
        out[name] = entry
    return out


#: What a feed entry may carry: schema.org JobPosting's words, mapped to public fields.
FEED_TYPES = ("JobPosting",)
FEED_KEYS = ("title", "description", "location", "employment_type", "date_posted", "valid_through",
             "salary_min", "salary_max", "salary_currency", "salary_unit", "remote", "country", "department")


def _validate_feed(where: str, raw, pfields: list) -> dict:
    """A public collection's machine-readable feed (Google for Jobs JSON-LD, an
    RSS/XML feed job boards pull), built only from public fields."""
    if not isinstance(raw, dict) or raw.get("type") not in FEED_TYPES:
        _fail(where, f"must be {{type: one of {', '.join(FEED_TYPES)}, map, page}}")
    fmap = raw.get("map")
    if not isinstance(fmap, dict) or "title" not in fmap:
        _fail(f"{where}.map", "must map at least 'title' to a public field")
    for k, v in fmap.items():
        if k not in FEED_KEYS:
            _fail(f"{where}.map.{k}", f"must be one of: {', '.join(FEED_KEYS)}")
        if v not in (*pfields, "created_at", "updated_at"):
            _fail(f"{where}.map.{k}", "must name a public field (or created_at/updated_at)")
    page = raw.get("page")
    if not isinstance(page, str) or not SLUG.match(page):
        _fail(f"{where}.page", "must name the public page that shows one entry (opened as ?id=<id>)")
    return {"type": raw["type"], "map": dict(fmap), "page": page,
            "organization_setting": str(raw.get("organization_setting") or "")}


def _validate_links(raw, collections: dict) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict) or len(raw) > 10:
        _fail("links", "must be an object of at most 10 {name: {collection, fields, actions, days?}}")
    out = {}
    for name, spec in raw.items():
        where = f"links.{name}"
        if not IDENT.match(name) or not isinstance(spec, dict):
            _fail(where, "must be an identifier naming an object")
        coll = spec.get("collection")
        if coll not in collections:
            _fail(f"{where}.collection", "must name a collection of this app")
        fields = collections[coll]["fields"]
        lfields = spec.get("fields")
        if not isinstance(lfields, list) or not lfields:
            _fail(f"{where}.fields", "must list the fields the link's holder may read")
        for f in lfields:
            head, _, tail = f.partition(".")
            if head not in fields:
                _fail(f"{where}.fields", f"'{f}' is not a field of '{coll}'")
            if fields[head].get("read"):
                _fail(f"{where}.fields", f"'{head}' is readable by one role only")
            if tail:  # one hop through a ref: the job's title on an interview link
                if fields[head]["type"] != "ref":
                    _fail(f"{where}.fields", f"'{head}' is not a ref")
                tf = collections[fields[head]["collection"]]["fields"]
                if tail not in tf or tf[tail].get("read") or tf[tail]["type"] == "file":
                    _fail(f"{where}.fields", f"'{f}' cannot be read through a link")
        acts = spec.get("actions") or []
        if not isinstance(acts, list) or not all(isinstance(a, str) for a in acts):
            _fail(f"{where}.actions", "must list action names")
        days = spec.get("days", 30)
        if not isinstance(days, int) or not 1 <= days <= MAX_LINK_DAYS:
            _fail(f"{where}.days", f"must be 1 to {MAX_LINK_DAYS}")
        page = spec.get("page")
        if not isinstance(page, str) or not SLUG.match(page):
            _fail(f"{where}.page", "must name the link page (audience 'link') the holder opens")
        out[name] = {"collection": coll, "fields": list(lfields), "actions": list(acts), "days": days, "page": page,
                     "label": _words(f"{where}.label", spec.get("label") or name, 120)}
    return out


def _validate_retention(raw, collections: dict, settings: dict) -> list:
    """Rules the platform runs on a clock. Each rule's `where` is ANDed with an
    age: records whose `date_field` (default updated_at) is older than
    `after_days`, or the number in setting `after_setting`, have `anonymize`
    fields blanked, or are deleted with their files."""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > 20:
        _fail("retention", "must be a list of at most 20 rules")
    out = []
    for i, r in enumerate(raw):
        where = f"retention[{i}]"
        if not isinstance(r, dict) or not IDENT.match(str(r.get("name") or "")):
            _fail(where, "needs a name (an identifier)")
        coll = r.get("collection")
        if coll not in collections:
            _fail(f"{where}.collection", "must name a collection of this app")
        fields = collections[coll]["fields"]
        entry: dict[str, Any] = {"name": r["name"], "collection": coll,
                                 "label": _words(f"{where}.label", r.get("label") or r["name"], 200),
                                 "where": _validate_where(f"{where}.where", r.get("where"), fields, lists=True)}
        if r.get("after_setting") is not None:
            s = settings.get(r["after_setting"])
            if s is None or s["type"] != "number":
                _fail(f"{where}.after_setting", "must name a number setting (days)")
            entry["after_setting"] = r["after_setting"]
        else:
            days = r.get("after_days")
            if not isinstance(days, int) or not 1 <= days <= 3650:
                _fail(f"{where}.after_days", "must be 1 to 3650 days (or use after_setting)")
            entry["after_days"] = days
        df = r.get("date_field", "updated_at")
        if df not in ("created_at", "updated_at") and (df not in fields or fields[df]["type"] != "date"):
            _fail(f"{where}.date_field", "must be created_at, updated_at or a date field")
        entry["date_field"] = df
        hold = r.get("hold_field")
        if hold is not None:
            # A legal hold: records with this bool field true are never touched.
            if hold not in fields or fields[hold]["type"] != "bool":
                _fail(f"{where}.hold_field", "must name a bool field of the collection")
            entry["hold_field"] = hold
        if r.get("delete"):
            entry["delete"] = True
        else:
            anon = r.get("anonymize")
            if not isinstance(anon, list) or not anon or any(f not in fields for f in anon):
                _fail(f"{where}.anonymize", "must list fields to blank (or set delete: true)")
            if any(fields[f]["required"] and fields[f]["type"] not in ("text", "longtext", "email", "url")
                   for f in anon):
                _fail(f"{where}.anonymize", "a required field that is not text cannot be blanked")
            entry["anonymize"] = list(anon)
        cascade = r.get("cascade") or []
        if not isinstance(cascade, list):
            _fail(f"{where}.cascade", "must list 'collection.ref_field' whose records go with it")
        for c in cascade:
            cc, _, cf = str(c).partition(".")
            cfield = (collections.get(cc) or {}).get("fields", {}).get(cf)
            if not cfield or cfield["type"] != "ref" or cfield["collection"] != coll:
                _fail(f"{where}.cascade", f"'{c}' must be a ref field pointing at '{coll}'")
        if cascade:
            # Records that point at it (notes, scorecards) hold its person's words: deleted with it.
            entry["cascade"] = list(cascade)
            marks = r.get("mark") or {}
            if not isinstance(marks, dict) or any(k not in fields for k in marks):
                _fail(f"{where}.mark", "must set fields of the collection")
            entry["mark"] = dict(marks)
        out.append(entry)
    return out


def _validate_source(where: str, raw, audience: str, collections: dict) -> dict:
    if not isinstance(raw, dict):
        _fail(where, "must be an object")
    alias = str(raw.get("alias") or "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", alias):
        _fail(f"{where}.alias", "must be an identifier")
    if "collection" in raw:
        coll = raw["collection"]
        if coll not in collections:
            _fail(f"{where}.collection", "must name a collection of this app")
        if audience == "public" and "public" not in collections[coll]:
            _fail(f"{where}.collection", f"'{coll}' has no public projection, so a public page cannot read it")
        entry = {"alias": alias, "collection": coll}
        fields = collections[coll]["fields"]
        if raw.get("where"):
            entry["where"] = _validate_where(f"{where}.where", raw["where"], fields, lists=True)
        if raw.get("order"):
            order = str(raw["order"])
            if order.lstrip("-") not in (*fields, "created_at", "updated_at"):
                _fail(f"{where}.order", "must be a field, created_at or updated_at, optionally prefixed '-'")
            entry["order"] = order
        if raw.get("limit") is not None:
            if not isinstance(raw["limit"], int) or not 1 <= raw["limit"] <= 2000:
                _fail(f"{where}.limit", "must be an integer from 1 to 2000")
            entry["limit"] = raw["limit"]
        return entry
    if audience == "public":
        _fail(where, "a public page reads only the app's own collections")
    # A canopy catalog read: the dynamic-view rule, applied by the dynamic-view validator.
    return dv_catalog.validate_sources([raw])[0]


PAGE_KINDS = ("jsx", "bundle")
#: How canopy frames a member page: inside its header (the default), or "full": the frame at the whole
#: viewport, no canopy chrome, the frame its own scroll container (`_layout`).
PAGE_LAYOUTS = ("page", "full")


def _layout(where: str, spec: dict, audience: str) -> dict:
    """`{"layout": "full"}` for a full-bleed member page, else nothing (the default is never stored)."""
    layout = spec.get("layout", "page")
    if layout not in PAGE_LAYOUTS:
        _fail(f"{where}.layout", "must be 'page' (the default) or 'full'")
    if layout == "full" and audience != "member":
        _fail(f"{where}.layout", "only a member page can be drawn full-bleed")
    return {"layout": "full"} if layout == "full" else {}


#: How canopy's own chrome (its top bar and the app's header) sits around a member page: "fixed" (the
#: default) or "collapsible": it folds away as the person scrolls down and comes back on scroll up or
#: from the header's toggle, whose choice canopy remembers per app (`frontend/src/workspaceApps/appChrome.ts`).
PAGE_CHROMES = ("fixed", "collapsible")


def _chrome(where: str, spec: dict, audience: str) -> dict:
    """`{"chrome": "collapsible"}` for a member page that lets canopy's chrome fold away, else nothing."""
    chrome = spec.get("chrome", "fixed")
    if chrome not in PAGE_CHROMES:
        _fail(f"{where}.chrome", "must be 'fixed' (the default) or 'collapsible'")
    if chrome != "collapsible":
        return {}
    if audience != "member":
        _fail(f"{where}.chrome", "only a member page is drawn inside canopy's chrome")
    if spec.get("layout") == "full":
        _fail(f"{where}.chrome", "a full-bleed page (\"layout\": \"full\") has no canopy chrome to collapse")
    return {"chrome": "collapsible"}


#: The app header's page menu (`_validate_menu`).
MAX_MENU_PRIMARY = 12
MAX_MENU_GROUPS = 6
MAX_MENU_LABEL = 32


def _validate_menu(raw, pages: list[dict]) -> dict | None:
    """How the app's header groups its member pages: `{"primary": [slug…], "groups": [{"label", "pages"}]}`.

    Each slug names a member page of the app, once. A page it does not list, or one a workspace adds,
    is shown under "More"; a page the viewer cannot open, or one taken off the menu (`nav: false`), is
    skipped where it is listed. None when undeclared or empty, so an app without it keeps its shape."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        _fail("menu", 'must be an object: {"primary": [page slugs], "groups": [{"label": …, "pages": [page slugs]}]}')
    extra = sorted(set(raw) - {"primary", "groups"})
    if extra:
        _fail("menu", f"has only 'primary' and 'groups', not {', '.join(map(repr, extra))}")
    member = {p["slug"] for p in pages if p["audience"] == "member"}
    seen: set[str] = set()

    def slugs(where: str, lst, cap: int, *, empty_ok: bool) -> list[str]:
        if not isinstance(lst, list) or (not lst and not empty_ok):
            _fail(where, "must be a list of page slugs" if empty_ok else "must be a non-empty list of page slugs")
        if len(lst) > cap:
            _fail(where, f"at most {cap}")
        for s in lst:
            if s not in member:
                _fail(where, f"'{s}' is not a member page of this app")
            if s in seen:
                _fail(where, f"'{s}' is listed twice in the menu")
            seen.add(s)
        return list(lst)

    primary = slugs("menu.primary", raw.get("primary", []), MAX_MENU_PRIMARY, empty_ok=True)
    groups_raw = raw.get("groups", [])
    if not isinstance(groups_raw, list):
        _fail("menu.groups", "must be a list of {label, pages}")
    if len(groups_raw) > MAX_MENU_GROUPS:
        _fail("menu.groups", f"at most {MAX_MENU_GROUPS}")
    groups, labels = [], set()
    for i, g in enumerate(groups_raw):
        where = f"menu.groups[{i}]"
        if not isinstance(g, dict) or set(g) - {"label", "pages"}:
            _fail(where, "must be {label, pages}")
        label = g["label"].strip() if isinstance(g.get("label"), str) else ""
        if not label or len(label) > MAX_MENU_LABEL:
            _fail(f"{where}.label", f"must be 1-{MAX_MENU_LABEL} characters")
        if label.casefold() in labels:
            _fail(f"{where}.label", f"'{label}' is used twice")
        labels.add(label.casefold())
        groups.append({"label": label, "pages": slugs(f"{where}.pages", g.get("pages"), MAX_PAGES, empty_ok=False)})
    if not primary and not groups:
        return None
    return {"primary": primary, "groups": groups}


def _validate_pages(raw, roles: set[str], collections: dict, links: dict | None = None,
                    bundle: dict | None = None) -> list:
    if not isinstance(raw, list) or not raw:
        _fail("pages", "must be a non-empty list")
    if len(raw) > MAX_PAGES:
        _fail("pages", f"at most {MAX_PAGES}")
    out, seen = [], set()
    for i, spec in enumerate(raw):
        where = f"pages[{i}]"
        if not isinstance(spec, dict):
            _fail(where, "must be an object")
        slug = spec.get("slug")
        if not isinstance(slug, str) or not SLUG.match(slug):
            _fail(f"{where}.slug", "must be lowercase letters, digits and hyphens")
        if slug in seen:
            _fail(f"{where}.slug", f"'{slug}' is used twice")
        if slug in RESERVED_SLUGS:
            _fail(f"{where}.slug", f"'{slug}' is canopy's own page of every app")
        seen.add(slug)
        audience = spec.get("audience", "member")
        if audience not in AUDIENCES:
            _fail(f"{where}.audience", "must be 'member', 'public' or 'link'")
        role = spec.get("role", audience if audience in ("public", "link") else "member")
        if audience == "link":
            if role != "link":
                _fail(f"{where}.role", "a link page's role is 'link'")
        elif role not in roles or role == "link" or (audience == "member") == (role == "public"):
            _fail(f"{where}.role", "a member page names a role of this app; a public page's role is 'public'")
        kind = spec.get("kind", "jsx")
        if kind not in PAGE_KINDS:
            _fail(f"{where}.kind", "must be 'jsx' (the default) or 'bundle'")
        if kind == "bundle":
            out.append(_bundle_page(where, spec, slug, audience, role, bundle))
            continue
        if spec.get("entry"):
            _fail(f"{where}.entry", "only a bundle page (\"kind\": \"bundle\") has an entry")
        code = check_page_code(f"{where}.code", spec.get("code") or "")
        sources_raw = spec.get("sources") or []
        if audience == "link" and sources_raw:
            _fail(f"{where}.sources", "a link page reads only its link's record")
        if not isinstance(sources_raw, list) or len(sources_raw) > 20:
            _fail(f"{where}.sources", "must be a list of at most 20")
        sources = [_validate_source(f"{where}.sources[{j}]", s, audience, collections)
                   for j, s in enumerate(sources_raw)]
        if len({s["alias"] for s in sources}) != len(sources):
            _fail(f"{where}.sources", "aliases must be unique")
        slots = spec.get("slots") or []
        if not isinstance(slots, list) or any(not isinstance(s, str) or not IDENT.match(s) for s in slots):
            _fail(f"{where}.slots", "must be a list of identifiers")
        fills = spec.get("fills") or {}
        if not isinstance(fills, dict) or any(s not in slots for s in fills):
            _fail(f"{where}.fills", "may only fill declared slots")
        norm_fills = {s: [{"key": f["key"], "code": check_page_code(f"{where}.fills.{s}", f.get("code"), fill=True)}
                          for f in fl] for s, fl in fills.items()}
        out.append({"slug": slug, "title": _words(f"{where}.title", spec.get("title") or slug, 120), "audience": audience,
                    "role": role, "nav": bool(spec.get("nav", True)), "code": code, "sources": sources,
                    "slots": list(slots), "fills": norm_fills, "origin": spec.get("origin", "template"),
                    "forked": bool(spec.get("forked", False)), **_layout(where, spec, audience),
                    **_chrome(where, spec, audience)})
    return out


def _bundle_page(where: str, spec: dict, slug: str, audience: str, role: str, bundle: dict | None) -> dict:
    """A page drawn from the app's uploaded files (`bundles.py`): its entry HTML, nothing else."""
    if audience != "member":
        _fail(f"{where}.audience", "a bundle page is a member page")
    if bundle is None:
        _fail(f"{where}.entry", "a bundle page needs the app's files: send them as `files` with the version")
    entry = spec.get("entry")
    bundles.check_path(f"{where}.entry", entry)
    if bundles.ext(entry) not in bundles.HTML:
        _fail(f"{where}.entry", "must be an .html file")
    if entry not in bundle["files"]:
        _fail(f"{where}.entry", f"'{entry}' is not one of the bundle's files")
    for k in ("code", "slots", "fills", "sources"):
        if spec.get(k):
            _fail(f"{where}.{k}", "a bundle page is its files: it has no code, slots or sources "
                                  "(it reads through app.query)")
    return {"slug": slug, "title": _words(f"{where}.title", spec.get("title") or slug, 120), "audience": audience, "role": role,
            "nav": bool(spec.get("nav", True)), "kind": "bundle", "entry": entry, "code": "", "sources": [],
            "slots": [], "fills": {}, "origin": spec.get("origin", "template"), "forked": False,
            **_layout(where, spec, audience), **_chrome(where, spec, audience)}


def _validate_settings(raw) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        _fail("settings", "must be an object of {key: {type, label, default?}}")
    out = {}
    for key, spec in raw.items():
        where = f"settings.{key}"
        if not IDENT.match(key) or not isinstance(spec, dict):
            _fail(where, "must be an identifier naming an object")
        t = spec.get("type")
        if t not in SETTING_TYPES:
            _fail(f"{where}.type", f"must be one of: {', '.join(SETTING_TYPES)}")
        value = spec.get("value", spec.get("default"))
        out[key] = {"type": t, "label": _words(f"{where}.label", spec.get("label") or key, 120), "help": _words(f"{where}.help", spec.get("help"), 300),
                    "default": spec.get("default"), "value": coerce_setting(where, t, value)}
    return out


def coerce_setting(where: str, t: str, value):
    if value is None:
        return None
    if t == "bool":
        if not isinstance(value, bool):
            _fail(where, "must be true or false")
        return value
    if t == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100_000:
            _fail(where, "must be a number from 0 to 100000")
        return value
    if not isinstance(value, str):
        _fail(where, "must be text")
    if t == "color" and not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        _fail(where, "must be a colour like #1f6feb")
    if len(value) > (20_000 if t == "longtext" else 500):
        _fail(where, "is too long")
    return value


def _validate_fixtures(raw, collections: dict) -> dict:
    """Sample records a draft's test copy is seeded with. A ref names another
    fixture by its `_as` alias ("@job_engineer")."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict) or any(c not in collections for c in raw):
        _fail("fixtures", "must be an object of {collection: [records]}")
    for c, rows in raw.items():
        if not isinstance(rows, list) or len(rows) > 200 or not all(isinstance(r, dict) for r in rows):
            _fail(f"fixtures.{c}", "must be a list of at most 200 objects")
        fields = collections[c]["fields"]
        for i, row in enumerate(rows):
            for k, v in row.items():
                relative_dates.check(f"fixtures.{c}[{i}].{k}", v, date_only=fields.get(k, {}).get("type") == "date")
    return raw


def _validate_scenarios(raw, roles: set[str], actions: dict, collections: dict) -> list:
    """Plain-language checks run against a scratch copy before publishing:
    `steps` are actions run as a role, `expect` counts what should then exist."""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > 50:
        _fail("scenarios", "must be a list of at most 50")
    out = []
    for i, sc in enumerate(raw):
        where = f"scenarios[{i}]"
        if not isinstance(sc, dict) or not str(sc.get("name") or "").strip():
            _fail(where, "needs a name")
        steps = sc.get("steps")
        if not isinstance(steps, list) or not steps:
            _fail(f"{where}.steps", "must be a non-empty list")
        relative_dates.check(f"{where}.steps", steps)
        for j, st in enumerate(steps):
            sw = f"{where}.steps[{j}]"
            if not isinstance(st, dict):
                _fail(sw, "must be an object")
            if "act" in st:
                if st["act"] not in actions:
                    _fail(f"{sw}.act", "must name an action of this app")
                if st.get("as", actions[st["act"]]["role"]) not in roles:
                    _fail(f"{sw}.as", "must name a role of this app")
            elif "expect" in st:
                ex = st["expect"]
                if not isinstance(ex, dict) or ex.get("collection") not in collections:
                    _fail(f"{sw}.expect", "must name a collection")
            else:
                _fail(sw, "is an {act, as?, input, record?, save?} or an {expect: {collection, where?, count}}")
        out.append({"name": _words(f"{where}.name", sc["name"], 200), "steps": steps, "origin": sc.get("origin", "template")})
    return out


_SHOT = re.compile(r"^screenshots/[a-z0-9][a-z0-9-]{0,60}\.(png|jpg|webp)$")


def _validate_listing(raw) -> dict:
    """What the store shows before anyone installs: a tagline, an overview, the
    highlights, who it is for, what data it keeps, and screenshots (files beside
    a bundled template's manifest; a workspace's own template has none)."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        _fail("listing", "must be an object")
    out: dict[str, Any] = {k: str(raw.get(k) or "")[:limit] for k, limit in
                           (("tagline", 200), ("overview", 4000), ("audience", 1000), ("data", 2000))}
    highlights = raw.get("highlights") or []
    if not isinstance(highlights, list) or len(highlights) > 12 or any(
            not isinstance(h, dict) or not h.get("title") for h in highlights):
        _fail("listing.highlights", "must be a list of at most 12 {title, body}")
    out["highlights"] = [{"title": _words("listing.highlights.title", h["title"], 120),
                          "body": _words("listing.highlights.body", h.get("body"), 600)} for h in highlights]
    shots = raw.get("screenshots") or []
    if not isinstance(shots, list) or len(shots) > 12:
        _fail("listing.screenshots", "must be a list of at most 12 {file, caption}")
    for i, sh in enumerate(shots):
        if not isinstance(sh, dict) or not _SHOT.match(str(sh.get("file") or "")):
            _fail(f"listing.screenshots[{i}].file", "must be screenshots/<name>.png|jpg|webp")
    out["screenshots"] = [{"file": sh["file"], "caption": _words("listing.screenshots.caption", sh.get("caption"), 300)} for sh in shots]
    return out


#: What marks a setup step done: a setting changed from its default, an app
#: role given to someone by name, at least `min` live records, the public pages
#: switched on, the app's email switched on, or the person ticking it.
SETUP_CHECKS = ("setting", "role_granted", "records", "public", "email", "manual")


def _validate_setup(raw, settings: dict, roles: set[str], collections: dict, pages: list[dict]) -> list[dict]:
    """The first-run list a maintainer sees on the app until every step is done
    (or they hide it): what to do, where to do it, and how the app can tell."""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > 12:
        _fail("setup", "must be a list of at most 12 steps")
    slugs = {p["slug"] for p in pages if p["audience"] == "member"}
    out, seen = [], set()
    for i, s in enumerate(raw):
        where = f"setup[{i}]"
        if not isinstance(s, dict) or not IDENT.match(str(s.get("id") or "")) or s["id"] in seen:
            _fail(f"{where}.id", "must be a unique identifier")
        seen.add(s["id"])
        if not str(s.get("title") or "").strip():
            _fail(f"{where}.title", "is required")
        check = s.get("check")
        if not isinstance(check, dict) or len(check) != 1 or next(iter(check)) not in SETUP_CHECKS:
            _fail(f"{where}.check", f"must be one of {{{', '.join(SETUP_CHECKS)}: …}}")
        kind, arg = next(iter(check.items()))
        if kind == "setting" and arg not in settings:
            _fail(f"{where}.check.setting", "must name a setting of the app")
        if kind == "role_granted" and arg not in roles:
            _fail(f"{where}.check.role_granted", "must name a role of the app (or maintainer)")
        if kind == "records":
            if not isinstance(arg, dict) or arg.get("collection") not in collections:
                _fail(f"{where}.check.records", "must be {collection, min?}")
            if not isinstance(arg.get("min", 1), int):
                _fail(f"{where}.check.records.min", "must be a whole number")
            arg = {"collection": arg["collection"], "min": max(1, arg.get("min") or 1)}
        if kind in ("public", "email", "manual"):
            arg = True
        go = s.get("go")
        if go is not None and go != "customize" and go not in slugs:
            _fail(f"{where}.go", "must be a member page of the app, or 'customize'")
        out.append({"id": s["id"], "title": _words(f"{where}.title", str(s["title"]).strip(), 120),
                    "body": _words(f"{where}.body", s.get("body"), 600),
                    "check": {kind: arg}, "go": go})
    return out


#: What an app task action does (`tasks.py`): file a task, finish or reopen one, comment, make a
#: recurring task's instance, or change its fields. Never approve, reply or nudge: those start turns.
TASK_DO = ("create", "done", "reopen", "comment", "spawn", "patch")
#: The fields a `patch` may declare. Never the agent, the assignee, the status, the project, the
#: parent, the template or `on_approve`: status moves only through done/reopen, and the rest move work.
TASK_PATCH_FIELDS = ("title", "notes", "due", "priority", "labels")
#: A `create` may also make a recurring template, and give the task to a person who reads the app's tasks.
TASK_CREATE_FIELDS = (*TASK_PATCH_FIELDS, "recurrence", "assignee_email")
TASK_FIELDS = {"patch": TASK_PATCH_FIELDS, "create": TASK_CREATE_FIELDS}
MAX_TASK_ACTIONS = 20


def _validate_tasks(raw, roles: set[str], settings: dict) -> dict | None:
    """The one project's tasks the app's pages may act on (module docstring)."""
    if raw in (None, ""):
        return None
    if not isinstance(raw, dict):
        _fail("tasks", "must be an object of {project_setting, read, actions}")
    extra = sorted(set(raw) - {"project_setting", "read", "actions"})
    if extra:
        _fail("tasks", f"takes project_setting, read and actions, not {', '.join(extra)} — the project is "
                       "bound by an admin through the setting, never named in the template")
    own = roles - {"public", "link"}
    key = raw.get("project_setting")
    if key not in settings or settings[key]["type"] != "text":
        _fail("tasks.project_setting", "must name a text setting of this app (the project's handle)")
    if raw.get("read") not in own:
        _fail("tasks.read", "must name a role of this app (not public or link)")
    actions = raw.get("actions")
    if not isinstance(actions, dict) or not actions or len(actions) > MAX_TASK_ACTIONS:
        _fail("tasks.actions", f"must be an object of 1 to {MAX_TASK_ACTIONS} {{name: {{role, do, fields?}}}}")
    out = {}
    for name, spec in actions.items():
        where = f"tasks.actions.{name}"
        if not IDENT.match(str(name)) or not isinstance(spec, dict):
            _fail(where, "must be an identifier naming an object")
        extra = sorted(set(spec) - {"role", "do", "fields", "label"})
        if extra:
            _fail(where, f"takes role, do, fields and label, not {', '.join(extra)}")
        if spec.get("role") not in own:
            _fail(f"{where}.role", "must name a role of this app (not public or link)")
        do = spec.get("do")
        if do not in TASK_DO:
            _fail(f"{where}.do", f"must be one of: {', '.join(TASK_DO)}")
        fields = spec.get("fields") or []
        allowed = TASK_FIELDS.get(do, ())
        if not isinstance(fields, list) or len(set(fields)) != len(fields) or any(f not in allowed for f in fields):
            _fail(f"{where}.fields", f"'{do}' may declare only: {', '.join(allowed) or 'none'}")
        if do == "patch" and not fields:
            _fail(f"{where}.fields", "a patch declares the fields it changes")
        if do == "create" and "title" not in fields:
            _fail(f"{where}.fields", "a create takes the task's title")
        out[name] = {"role": spec["role"], "do": do, "fields": list(fields),
                     "label": _words(f"{where}.label", spec.get("label") or name, 120)}
    return {"project_setting": key, "read": raw["read"], "actions": out}


def _validate_connections(raw) -> list:
    """The Salesforce calls the app's pages may make (`apps.connections.declarations`).
    An agent named for a shared connection is checked for shape only: the app has
    no workspace yet, and a call resolves it."""
    try:
        return declarations.validate(raw)
    except ValueError as exc:
        _fail("connections", str(exc))


def _validate_ai(raw) -> dict | None:
    """The app's pages may ask canopy's model (`ai.py`); `purpose` is the sentence an admin
    reads before installing it ("drafts replies and summarizes a contact's history")."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"purpose"}:
        _fail("ai", 'must be {"purpose": "<what the pages use the model for>"}')
    purpose = str(raw.get("purpose") or "").strip()
    if not purpose:
        _fail("ai.purpose", "say what the app's pages use the model for")
    if len(purpose) > MAX_AI_PURPOSE:
        _fail("ai.purpose", f"at most {MAX_AI_PURPOSE} characters")
    return {"purpose": purpose}


#: A plain job's name in a repo's `.canopy/jobs.yaml`. Its repo's shape is `harness.job_repos`'s.
_JOB = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ROLE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MAX_JOB_HOURS = 8
_JOB_KEYS = {"agent", "repo", "job", "collection", "role", "hours_field", "max_hours", "vault_project", "aws", "running",
             "approved", "declined", "lost", "failed", "approval_field", "note_field", "summary"}


def _validate_jobs(raw, roles: dict, collections: dict, actions: dict) -> dict:
    """Work outside canopy an action asks for and an owner approves (`jobs.py`): {name: {agent, repo, job (in
    that repo's .canopy/jobs.yaml), collection, role (the job's own, on its one record), hours_field, max_hours,
    vault_project?, aws? {while_approved: [role], until_done: [role]}, running (the record while the work is on),
    approved / declined / lost (what canopy sets then), failed? (how the record looks when the job itself says it
    failed: that raises an alert, `alerts_job.py`), approval_field, note_field? (where canopy says why the job could
    not start), summary}}."""
    asked = {a["job"] for a in actions.values() if a.get("job") is not None}
    if raw in (None, {}):
        if asked:
            _fail("jobs", f"must declare the jobs its actions ask for: {', '.join(sorted(map(str, asked)))}")
        return {}
    if not isinstance(raw, dict) or len(raw) > 5:
        _fail("jobs", "must be an object of at most 5 {name: {agent, repo, job, collection, role, …}}")
    out = {}
    for name, spec in raw.items():
        where = f"jobs.{name}"
        if not IDENT.match(name) or not isinstance(spec, dict):
            _fail(where, "must be an object, under an identifier")
        if set(spec) - _JOB_KEYS:
            _fail(where, f"unknown: {', '.join(sorted(set(spec) - _JOB_KEYS))}")
        for k, ok, words in (("agent", KEY.fullmatch, "an agent's slug"),
                             ("job", _JOB.fullmatch, "a job's name in the repo's .canopy/jobs.yaml"),
                             ("repo", job_repos.is_shape, "a GitHub repo: owner/name, or the name of one of the "
                                                          "agent's own organisation")):
            if not isinstance(spec.get(k), str) or not ok(spec[k]):
                _fail(f"{where}.{k}", f"must be {words}")
        coll = spec.get("collection")
        if coll not in collections:
            _fail(f"{where}.collection", "must name a collection of this app")
        fields = collections[coll]["fields"]
        if spec.get("role") not in roles:
            _fail(f"{where}.role", "must name one of the app's own roles")
        if fields.get(spec.get("hours_field"), {}).get("type") != "number":
            _fail(f"{where}.hours_field", "must name a number field of the collection")
        if fields.get(spec.get("approval_field"), {}).get("type") != "url":
            _fail(f"{where}.approval_field", "must name a url field of the collection")
        note = spec.get("note_field") or ""
        if note and (not isinstance(note, str) or fields.get(note, {}).get("type") != "text"):
            _fail(f"{where}.note_field", "must name a text field of the collection")
        hours = spec.get("max_hours", MAX_JOB_HOURS)
        if type(hours) is not int or not 1 <= hours <= MAX_JOB_HOURS:
            _fail(f"{where}.max_hours", f"must be 1 to {MAX_JOB_HOURS}")
        summary = str(spec.get("summary") or "").strip()
        if not summary or len(summary) > 200:
            _fail(f"{where}.summary", "say what it starts, in at most 200 characters ({{field}} is the record's)")
        project = spec.get("vault_project") or ""
        if project and (not isinstance(project, str) or len(project) > 100):
            _fail(f"{where}.vault_project", "must be a project's handle")
        aws_raw = spec.get("aws") or {}
        if not isinstance(aws_raw, dict) or set(aws_raw) - {"while_approved", "until_done"}:
            _fail(f"{where}.aws", "must be {while_approved: [role], until_done: [role]}")
        aws = {k: list(aws_raw.get(k) or []) for k in ("while_approved", "until_done")}
        if any(not isinstance(r, str) or not _ROLE_NAME.fullmatch(r) for v in aws.values() for r in v) \
                or sum(map(len, aws.values())) > 4:
            _fail(f"{where}.aws", "names at most 4 AWS roles")
        running = _validate_where(f"{where}.running", spec.get("running"), fields, lists=True)
        sets = {k: _validate_where(f"{where}.{k}", spec.get(k), fields) for k in ("approved", "declined", "lost")}
        if not running or not all(sets.values()):
            _fail(where, "says `running`, `approved`, `declined` and `lost` as {field: value}")

        def still(values: dict) -> bool:
            return all((values.get(k) in v if isinstance(v, list) else values.get(k) == v)
                       for k, v in running.items() if k in values)

        if not still(sets["approved"]) or still(sets["declined"]) or still(sets["lost"]):
            _fail(f"{where}.running", "holds once approved, and no longer once declined or lost")
        failed = _validate_where(f"{where}.failed", spec.get("failed"), fields)
        if failed and still(failed):
            _fail(f"{where}.failed", "must give a field `running` uses a value that says the work is over")
        starters = [a for a in actions.values() if a.get("job") == name]
        if not starters or any(a["collection"] != coll or not still(a["set"]) for a in starters):
            _fail(where, "needs an action with this `job` that creates its record, already matching `running`")
        out[name] = {"agent": spec["agent"], "repo": spec["repo"], "job": spec["job"], "collection": coll,
                     "role": spec["role"], "hours_field": spec["hours_field"], "max_hours": hours,
                     "vault_project": project, "aws": aws, "running": running, **sets,
                     "approval_field": spec["approval_field"], "summary": summary,
                     **({"note_field": note} if note else {}), **({"failed": failed} if failed else {})}
    if asked - set(out):
        _fail("jobs", f"does not declare {', '.join(sorted(map(str, asked - set(out))))}")
    return out


def _validate_host_events(raw) -> list | None:
    """The messages a member page may send to a site that frames it (`canopy.host.emit`). Only the
    declared names are sent; the shell checks each against this list, and the host re-checks what it
    receives. `payload_schema` (a JSON Schema object) documents the payload for the host's author;
    canopy does not judge a payload by it."""
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > MAX_HOST_EVENTS:
        _fail("host_events", f"must be a list of at most {MAX_HOST_EVENTS} {{name, label, description, payload_schema?}}")
    out, seen = [], set()
    for i, e in enumerate(raw):
        where = f"host_events[{i}]"
        if not isinstance(e, dict):
            _fail(where, "must be an object {name, label, description, payload_schema?}")
        extra = sorted(set(e) - {"name", "label", "description", "payload_schema"})
        if extra:
            _fail(where, f"takes name, label, description and payload_schema, not {', '.join(extra)}")
        name = e.get("name")
        if not isinstance(name, str) or not HOST_EVENT_NAME.match(name):
            _fail(f"{where}.name", "must be 1-41 lowercase letters, digits and hyphens, starting with a letter")
        if name in seen:
            _fail(f"{where}.name", f"'{name}' is declared twice")
        seen.add(name)
        label = str(e.get("label") or "").strip()
        description = str(e.get("description") or "").strip()
        if not label:
            _fail(f"{where}.label", "say in a few words what the event does (shown to an admin)")
        if not description:
            _fail(f"{where}.description", "say what the page sends and when")
        item = {"name": name, "label": _words(f"{where}.label", label, 120),
                "description": _words(f"{where}.description", description, 1000)}
        schema = e.get("payload_schema")
        if schema is not None:
            if not isinstance(schema, dict):
                _fail(f"{where}.payload_schema", "must be a JSON Schema object")
            try:
                size = len(json.dumps(schema).encode())
            except (TypeError, ValueError):
                _fail(f"{where}.payload_schema", "must be plain JSON")
            if size > MAX_HOST_EVENT_SCHEMA_BYTES:
                _fail(f"{where}.payload_schema", f"at most {MAX_HOST_EVENT_SCHEMA_BYTES // 1024} kB")
            item["payload_schema"] = schema
        out.append(item)
    return out


def _validate_personal(collections: dict, actions: dict, links: dict) -> None:
    """A personal collection's records are their writers' alone (`services._own`), so nothing may reach
    them another way: no record of another collection points at one, no link opens one, and its actions
    are a member's own writes, never a visitor's or a link holder's, with no email and no `then` (both act
    beyond the caller). A `then` step elsewhere never writes into one."""
    personal = {c for c, spec in collections.items() if spec.get("personal")}
    if not personal:
        return
    for cname, spec in collections.items():
        for fname, f in spec["fields"].items():
            if f["type"] == "ref" and f["collection"] in personal:
                _fail(f"collections.{cname}.fields.{fname}", f"nothing may point at the personal collection "
                                                             f"'{f['collection']}'")
    for lname, link in links.items():
        if link["collection"] in personal:
            _fail(f"links.{lname}.collection", "a personal collection's records are never opened by a link")
    for aname, a in actions.items():
        where = f"actions.{aname}"
        if any(step["collection"] in personal for step in a["then"]) and a["collection"] not in personal:
            _fail(f"{where}.then", "a then step never writes a personal collection")
        if a["collection"] not in personal:
            continue
        if a["role"] in ("public", "link"):
            _fail(f"{where}.role", "a personal collection is written only by its members, as themselves")
        if a["effects"] or a["then"]:
            _fail(where, "an action on a personal collection sends no email and has no then steps")


def _validate_encrypted(collections: dict, actions: dict, links: dict, retention: list, jobs: dict) -> None:
    """The server holds an encrypted collection's records as ciphertext (`encrypted_records.py`), so nothing on it may
    need the server to read, compare or set a value."""
    sealed = {c for c, spec in collections.items() if spec.get("encrypted")}
    if not sealed:
        return
    # One key opens them all, so whoever may read one may read every one.
    if len({frozenset((collections[c]["read"], *(collections[c].get("read_also") or []))) for c in sealed}) > 1:
        _fail("collections", f"{', '.join(sorted(sealed))} are encrypted under the app's one key, so the same roles must "
                             "read each of them (`read` and `read_also`): put data for other people in an app of "
                             "its own")
    for cname, spec in collections.items():
        for fname, f in spec["fields"].items():
            where = f"collections.{cname}.fields.{fname}"
            if f["type"] == "ref" and (cname in sealed or f["collection"] in sealed):
                _fail(where, "a ref needs the server to read both records: on an encrypted collection keep the other "
                             "record's id in a number field")
            if cname in sealed and f["type"] == "file":
                _fail(where, "an encrypted collection holds no files: a file is stored unencrypted")
            if cname in sealed and f.get("read"):
                _fail(where, "one key opens the whole record, so a field of it has no `read` role of its own")
    for lname, link in links.items():
        if link["collection"] in sealed:
            _fail(f"links.{lname}.collection", "an encrypted record is never opened by a link")
    for aname, a in actions.items():
        where = f"actions.{aname}"
        if any(step["collection"] in sealed for step in a["then"]):
            _fail(f"{where}.then", "a then step runs on the server, which cannot write an encrypted collection")
        if a["collection"] not in sealed:
            continue
        spec = collections[a["collection"]]
        if a["role"] not in (spec["read"], *(spec.get("read_also") or [])):
            _fail(f"{where}.role", "writes an encrypted collection, so its role must be one that reads it (they hold the key)")
        for k in ("set", "when", "offered", "then", "effects", "actor_field", "job", "params"):
            if a.get(k):
                _fail(f"{where}.{k}", "runs on the server, which cannot read an encrypted record")
    for i, r in enumerate(retention):
        if r["collection"] in sealed and (r["where"] or r.get("hold_field") or not r.get("delete")
                                          or r["date_field"] not in ("created_at", "updated_at")):
            _fail(f"retention[{i}]", "on an encrypted collection a rule only deletes, by created_at or updated_at")
    for jname, j in jobs.items():
        if j["collection"] in sealed:
            _fail(f"jobs.{jname}.collection", "a job works on a record the server can read")


def _field_names(m: dict) -> set[tuple[str, str]]:
    return {(c, f) for c, spec in (m.get("collections") or {}).items() for f in (spec.get("fields") or {})}


def refuse_new_dunder_fields(m: dict, *earlier: dict) -> None:
    """ValueError if `m` declares a field whose name holds `__` that none of `earlier` (this app's
    earlier versions) already declared on that collection. Asked where a manifest or change is
    WRITTEN, never in `validate`: stored versions are re-validated on every compose, and a field
    an app already has keeps working (`services._data_keys` reads any name as one key)."""
    known = set().union(*(_field_names(e) for e in earlier))
    for c, f in sorted(_field_names(m) - known):
        if "__" in f:
            _fail(f"collections.{c}.fields.{f}", "a field's name may not hold '__' (two underscores in a row)")


#: Given with their default, these are left out of the stored manifest: written down, but not ignored.
_DEFAULTS = {"layout": "page", "chrome": "fixed", "kind": "jsx"}


def ignored(raw, kept, where: str = "") -> list[str]:
    """What `validate` dropped from `raw` without a word, as paths: a misspelt key does nothing, and nothing says so."""
    if isinstance(raw, list) and isinstance(kept, list) and len(raw) == len(kept):
        return [x for i, (a, b) in enumerate(zip(raw, kept, strict=True)) for x in ignored(a, b, f"{where}[{i}]")]
    if not isinstance(raw, dict) or not isinstance(kept, dict):
        return []
    out = []
    for k, v in raw.items():
        at = f"{where}.{k}" if where else str(k)
        if k in kept:
            out += ignored(v, kept[k], at)
        elif v not in (None, "", False, [], {}) and _DEFAULTS.get(k) != v and at != "bundle":
            out.append(at)
    return out


def validate(raw) -> dict:
    """A normalised copy of `raw`, or ValueError naming what is wrong."""
    if not isinstance(raw, dict):
        raise ValueError("manifest must be an object")
    key = raw.get("key")
    if not isinstance(key, str) or not KEY.match(key):
        _fail("key", "must be 3-40 lowercase letters, digits and hyphens, starting with a letter")
    if key in ("store", "personal"):
        _fail("key", "'store' is the app store's own address")
    name = str(raw.get("name") or "").strip()
    if not name:
        _fail("name", "is required")
    roles = _validate_roles(raw.get("roles"))
    names = set(roles) | set(BUILTIN_ROLES)
    settings = _validate_settings(raw.get("settings"))
    collections = _validate_collections(raw.get("collections"), names)
    scope.validate(collections, raw.get("collections"), names, settings, _fail)
    links = _validate_links(raw.get("links"), collections)
    actions = _validate_actions(raw.get("actions"), names, collections, settings, links)
    for lname, link in links.items():
        for a in link["actions"]:
            if a not in actions or actions[a]["role"] != "link" or actions[a].get("link") != lname:
                _fail(f"links.{lname}.actions", f"'{a}' must be an action of role 'link' naming this link")
    bundle = bundles.validate_index(raw.get("bundle"))
    pages = _validate_pages(raw.get("pages"), names, collections, links, bundle)
    for lname, link in links.items():
        if not any(p["slug"] == link["page"] and p["audience"] == "link" for p in pages):
            _fail(f"links.{lname}.page", f"'{link['page']}' must be a page with audience 'link'")
    tasks = _validate_tasks(raw.get("tasks"), names, settings)
    _validate_personal(collections, actions, links)
    for cname, c in collections.items():
        feed = (c.get("public") or {}).get("feed")
        if feed and not any(p["slug"] == feed["page"] and p["audience"] == "public" for p in pages):
            _fail(f"collections.{cname}.public.feed.page", f"'{feed['page']}' must be a public page")
    changelog = str(raw.get("changelog") or "")
    if len(changelog) > MAX_CHANGELOG:
        _fail("changelog", f"is {len(changelog):,} characters; at most {MAX_CHANGELOG:,}. Say only what this version "
                           "changes: every earlier version keeps its own notes")
    out = {
        "key": key, "name": _words("name", name, 120), "description": _words("description", raw.get("description"), 2000),
        "version": _words("version", raw.get("version"), 40), "changelog": changelog,
        "roles": roles, "settings": settings, "collections": collections, "actions": actions, "pages": pages,
        "links": links, "connections": _validate_connections(raw.get("connections")),
        "retention": _validate_retention(raw.get("retention"), collections, settings),
        "listing": _validate_listing(raw.get("listing")),
        "setup": _validate_setup(raw.get("setup"), settings, set(roles) | {"maintainer"}, collections, pages),
        "fixtures": _validate_fixtures(raw.get("fixtures"), collections),
        "scenarios": _validate_scenarios(raw.get("scenarios"), names, actions, collections),
    }
    if raw.get("shared"):  # only when declared, so an app without it keeps its exact shape
        out["shared"] = check_shared_code(raw["shared"])
    if tasks is not None:  # likewise
        out["tasks"] = tasks
    if bundle is not None:  # likewise
        out["bundle"] = bundle
    ai = _validate_ai(raw.get("ai"))
    if ai is not None:  # likewise
        out["ai"] = ai
    email = _validate_email(raw.get("email"))
    if email is not None:  # likewise
        out["email"] = email
    made_up = samples.validate(raw.get("samples"), connections=out["connections"], ai=ai, tasks=tasks)
    if made_up is not None:  # likewise
        out["samples"] = made_up
    menu = _validate_menu(raw.get("menu"), pages)
    if menu is not None:  # likewise
        out["menu"] = menu
    browser_entries = browser.validate(raw.get("browser"), pages)
    if browser_entries is not None:  # likewise: only when declared
        out["browser"] = browser_entries
    host_events = _validate_host_events(raw.get("host_events"))
    if host_events:  # likewise: only when declared (an empty list is none)
        out["host_events"] = host_events
    jobs = _validate_jobs(raw.get("jobs"), roles, collections, actions)
    if jobs:  # likewise
        out["jobs"] = jobs
    _validate_encrypted(collections, actions, links, out["retention"], jobs)
    return out
