"""What a TEMPLATE update changes about who can see and do what — in plain words.

A workspace's own changes are judged one op at a time (`overlay.is_risky`). A
template update is not an op: it swaps the whole template version under the
workspace's changes, so it is judged here, by comparing the two versions on
the surfaces where a mistake exposes data or hands out power:

* roles — added, removed, or held by a different workspace capability;
* reading — a collection's `read`/`read_also`, a field's `read`, a `scope`, a collection
  that stops being `personal` or `encrypted`, and a new unencrypted collection in an app that
  encrypts (where its pages could copy what they opened);
* the public — public and private-link pages, public projections, public and
  link actions (what a visitor can submit), private links;
* acting — an action's role;
* email — who an email goes to;
* Salesforce — the calls an app's pages may make, and as whom (`connections`);
* the browser — which tabs the extension's panel shows a page on, what it may
  read there, and above all what it may change there (`browser`, the adapters' `acts`);
* AI — the app's pages starting to send what they show to canopy's model (`ai`);
* retention — what is anonymized or deleted, and when;
* tasks — which project's tasks the app's pages act on, who may, and how (`tasks`,
  and the default of the setting that names the project).

Each finding is a sentence a non-developer can act on. Any finding means a
workspace admin publishes the update (`services.publish`), exactly as for a
risky change of the workspace's own. Nothing here names an app.
"""
from __future__ import annotations

from .browser import acts_of, tab_entries

OUTSIDE = ("public", "link")

#: A workspace capability, as the people who hold it (the store says it the same way).
HOLDERS = {"content.write": "every editor", "members.manage": "workspace admins", "integrations": "workspace admins",
           "read": "every member"}


def _role_text(spec: dict | None) -> str:
    cap = (spec or {}).get("capability")
    return HOLDERS.get(cap, f"everyone with the '{cap}' permission") if cap else "only people given it by name"


def _recipients(action: dict) -> list:
    return sorted(str(e.get("to_field") or e.get("to_param") or "") for e in action.get("effects") or [])


def _page_key(p: dict) -> tuple:
    return (p["audience"], p.get("role"), p.get("code"), repr(p.get("sources")))


def changes(old: dict, new: dict) -> list[str]:
    """Plain-language findings, empty when the update changes none of the surfaces above."""
    out: list[str] = []
    # Roles.
    ro, rn = old.get("roles") or {}, new.get("roles") or {}
    for r in sorted(set(rn) - set(ro)):
        out.append(f"adds the role '{r}', held by {_role_text(rn[r])}")
    for r in sorted(set(ro) - set(rn)):
        out.append(f"removes the role '{r}'")
    for r in sorted(set(ro) & set(rn)):
        if ro[r].get("capability") != rn[r].get("capability"):
            out.append(f"changes who holds '{r}': from {_role_text(ro[r])} to {_role_text(rn[r])}")
    # Reading.
    co, cn = old.get("collections") or {}, new.get("collections") or {}
    scoped = []
    for c in sorted(set(cn) & set(co)):
        a, b = co[c], cn[c]
        label = b.get("label") or c
        if a.get("read") != b.get("read") or sorted(a.get("read_also") or []) != sorted(b.get("read_also") or []):
            out.append(f"changes who reads {label}: {_readers(a)} → {_readers(b)}")
        if a.get("scope") != b.get("scope"):
            scoped.append(label)
        if a.get("personal") and not b.get("personal"):
            out.append(f"opens {label} to everyone who reads it: each person's records were their own")
        if a.get("encrypted") and not b.get("encrypted"):
            out.append(f"stops encrypting {label}: new records would be readable by canopy and its database")
        fo, fn = a.get("fields") or {}, b.get("fields") or {}
        for f in sorted(set(fo) & set(fn)):
            if fo[f].get("read") != fn[f].get("read"):
                out.append(f"changes who reads “{fn[f].get('label') or f}” on {label}: "
                           f"{fo[f].get('read') or 'whoever reads the record'} → {fn[f].get('read') or 'whoever reads the record'}")
        po, pn = a.get("public") or {}, b.get("public") or {}
        added = sorted(set(pn.get("fields") or []) - set(po.get("fields") or []))
        if added:
            out.append(f"shows more of {label} publicly: {', '.join(added)}")
        if po.get("where") != pn.get("where") and pn:
            out.append(f"changes which {label} records are public")
    if scoped:
        out.append(f"changes which records each person sees (per-record access) in: {', '.join(scoped)}")
    for c in sorted(set(cn) - set(co)):
        if cn[c].get("public"):
            out.append(f"adds {cn[c].get('label') or c}, shown publicly")
        if any(s.get("encrypted") for s in co.values()) and not cn[c].get("encrypted"):
            out.append(f"adds {cn[c].get('label') or c}, stored unencrypted beside the app's encrypted data")
    # Pages outside the workspace, and who reaches member pages.
    po = {p["slug"]: p for p in old.get("pages") or []}
    for p in new.get("pages") or []:
        before = po.get(p["slug"])
        outside = p["audience"] in OUTSIDE or (before and before["audience"] in OUTSIDE)
        if before is None:
            if p["audience"] in OUTSIDE:
                out.append(f"adds a {p['audience']} page, “{p['title']}”")
        elif outside and _page_key(before) != _page_key(p):
            out.append(f"changes the {p['audience']} page “{p['title']}”")
        elif before.get("role") != p.get("role"):
            out.append(f"changes who opens “{p['title']}”: {before.get('role')} → {p.get('role')}")
    # Actions: who may run them, what a visitor submits, whom they email.
    ao, an = old.get("actions") or {}, new.get("actions") or {}
    for k in sorted(an):
        b, a = an[k], ao.get(k)
        if a is None:
            if b["role"] in OUTSIDE:
                out.append(f"adds “{b['label']}”, which {_who(b['role'])} can submit")
            continue
        if a["role"] != b["role"]:
            out.append(f"changes who can “{b['label']}”: {a['role']} → {b['role']}")
        elif b["role"] in OUTSIDE and sorted(a.get("input") or []) != sorted(b.get("input") or []):
            out.append(f"changes what {_who(b['role'])} submits with “{b['label']}”")
        if _recipients(a) != _recipients(b):
            out.append(f"changes who “{b['label']}” emails")
    # Private links.
    if (old.get("links") or {}) != (new.get("links") or {}):
        out.append("changes the private links the app sends (what their holders see or do)")
    # Salesforce calls the app's pages may make: any change either way is for an admin to see.
    if (old.get("connections") or []) != (new.get("connections") or []):
        out.append(_connection_change(old.get("connections") or [], new.get("connections") or []))
    # The browser extension: which tabs a page is offered on, and what it may read or hear there.
    # Home entries are left out: a page opened from the panel's list reaches no tab, and a member
    # page is already theirs on canopy, so offering it in the panel widens nothing.
    if tab_entries(old) != tab_entries(new):
        out.append("changes which browser tabs the app's pages open beside, or what they may read from them")
        added = sorted(_browser_acts(new) - _browser_acts(old))
        if added:
            out.append("lets the app's pages change what is on the browser tab, not only read it (from a click): "
                       + ", ".join(f"{a} {c}" for a, c in added))
    # canopy's model: what the pages show leaves canopy for it (dropping it widens nothing).
    if new.get("ai") and not old.get("ai"):
        out.append("lets the app's pages send what they show to canopy's AI model")
    # Jobs: work outside canopy, with AWS roles and a locked vault once approved. Any change is an admin's.
    if (old.get("jobs") or {}) != (new.get("jobs") or {}):
        out.append("changes the jobs the app can ask to run, or what they may use once approved")
    # Host events: what a page sends to a site that frames it leaves canopy for that site.
    added_events = sorted({e["name"] for e in new.get("host_events") or []}
                          - {e["name"] for e in old.get("host_events") or []})
    if added_events:
        out.append("lets the app's pages send data to a site that frames them: " + ", ".join(added_events))
    # Retention.
    if (old.get("retention") or []) != (new.get("retention") or []):
        out.append("changes what candidate data is anonymized or deleted, and when")
    # Tasks: any change to what the pages may do to canopy tasks, or to which project, is an admin's.
    to, tn = old.get("tasks"), new.get("tasks")
    if to != tn:
        out.append("changes what the app's pages may do to the project's tasks, or who may")
    if _bound_default(old) != _bound_default(new) and tn:
        out.append("changes which project's tasks the app's pages act on")
    return out


def _browser_acts(m: dict) -> set[tuple]:
    return {(e.get("adapter"), c) for e in tab_entries(m) for c in acts_of(e.get("adapter"), e.get("capabilities"))}


def _bound_default(m: dict):
    key = (m.get("tasks") or {}).get("project_setting")
    return ((m.get("settings") or {}).get(key) or {}).get("value") if key else None


def _calls(connections: list) -> set[tuple]:
    return {(e.get("provider"), e.get("as"), e.get("agent"), kind, ln["method"], ln["path"])
            for e in connections for kind in ("reads", "writes") for ln in e.get(kind) or []}


def _connection_change(old: list, new: list) -> str:
    a, b = _calls(old), _calls(new)
    wrote = any(c[3] == "writes" for c in b - a)
    if b - a and wrote:
        return "lets the app's pages change records in Salesforce that they could not before"
    if b - a:
        return "lets the app's pages read more from Salesforce than before"
    if a - b:
        return "takes away some of the Salesforce calls the app's pages could make"
    return "changes whose Salesforce connection the app's pages use"


def _readers(c: dict) -> str:
    also = c.get("read_also") or []
    return " + ".join([c.get("read") or "member", *also])


def _who(role: str) -> str:
    return "anyone on the public pages" if role == "public" else "a private link's holder"
