"""What a TEMPLATE update changes about who can see and do what — in plain words.

A workspace's own changes are judged one op at a time (`overlay.is_risky`). A
template update is not an op: it swaps the whole template version under the
workspace's changes, so it is judged here, by comparing the two versions on
the surfaces where a mistake exposes data or hands out power:

* roles — added, removed, or held by a different workspace capability;
* reading — a collection's `read`/`read_also`, a field's `read`, a `scope`, a collection
  that stops being `personal` or `encrypted`, a new collection every member reads, and a new
  unencrypted collection in an app that encrypts (where its pages could copy what they opened);
* the public — public and private-link pages, public projections, public and
  link actions (what a visitor can submit), private links;
* acting — an action's role and who it names (`actor_field`), a role's first write to a collection,
  a delete, a follow-on step (`then`, written as the app), an action that asks for a job;
* email — an action that starts to send one, who it goes to, and what holds it back;
* connections — the Salesforce and Google calls an app's pages may make, and as whom (`connections`);
* the browser — which tabs the extension's panel shows a page on, what it may
  read there, and above all what it may change there (`browser`, the adapters' `acts`);
* AI — the app's pages starting to send what they show to canopy's model (`ai`);
* retention — what is anonymized or deleted, and when;
* tasks — which project's tasks the app's pages act on, who may, and how (`tasks`,
  and the default of the setting that names the project).

Each finding is a sentence a non-developer can act on. Any finding means a
workspace admin publishes the update (`services.publish`), exactly as for a
risky change of the workspace's own. Nothing here names an app.

Something NEW is judged like a change (a new delete action is as wide as an old action that
starts to delete), and an action switched off counts as absent: switching it on is adding it.
A stored manifest may be older than a key read here, so every key is read with its default.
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


def _holders(role: str, m: dict) -> str:
    """The people who hold `role`, as the subject of "lets … do this"."""
    if role in OUTSIDE:
        return _who(role)
    if role == "member":
        return "every member"
    cap = ((m.get("roles") or {}).get(role) or {}).get("capability")
    return _role_text({"capability": cap}) if cap else f"people given '{role}' by name"


def _everyone(role: str, m: dict) -> bool:
    return role == "member" or ((m.get("roles") or {}).get(role) or {}).get("capability") == "read"


def _label_of(m: dict, coll: str) -> str:
    return ((m.get("collections") or {}).get(coll) or {}).get("label") or coll


def _recipients(action: dict, m: dict) -> list:
    """Where each email goes: the field or param, what it holds (a text one is a list of addresses), and
    the collection it is read from."""
    out = []
    for e in action.get("effects") or []:
        coll, name = action["collection"], str(e.get("to_field") or e.get("to_param") or "")
        if e.get("to_param"):
            kind = ((action.get("params") or {}).get(name) or {}).get("type")
        else:
            head, _, tail = name.partition(".")
            fields = m["collections"][coll]["fields"]
            if tail:
                coll = (fields.get(head) or {}).get("collection")
                fields = (m["collections"].get(coll) or {}).get("fields") or {}
            kind = (fields.get(tail or head) or {}).get("type")
        out.append((name, bool(e.get("to_param")), str(kind), str(coll)))
    return sorted(out)


def _looser_where(a: dict | None, b: dict | None) -> bool:
    """Could `b` match a record `a` does not? Each is {field: value | [values]}, every field required."""
    def vals(v) -> list:
        return v if isinstance(v, list) else [v]
    b = b or {}
    return any(k not in b or any(x not in vals(v) for x in vals(b[k])) for k, v in (a or {}).items())


#: What an email effect says that does not decide who gets it or how often: its words, its invite, its name.
_EMAIL_WORDS = {"type", "subject_setting", "subject_param", "body_setting", "body_param", "ics", "name", "audience", "why"}
_EMAIL_TO = {"to_field", "to_param"}  # `_recipients`


def _looser_email(a: dict, b: dict) -> bool:
    """Does `b` hold this email back less than `a`? `when` by what it matches; a number by its size (higher or
    gone is looser); any other key by being different, so a limit added to emails later is judged with no edit here."""
    for k in (set(a) | set(b)) - _EMAIL_WORDS - _EMAIL_TO:
        x, y = a.get(k), b.get(k)
        if x == y:
            continue
        if k == "when":
            if _looser_where(x, y):
                return True
        elif x is None and _number(y):
            continue  # a limit where there was none
        elif not (_number(x) and _number(y) and y < x):
            return True
    return False


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _emails_looser(a: dict, b: dict) -> bool:
    """Each email of `b` against the one of `a` at its place (the recipients already match)."""
    ea, eb = a.get("effects") or [], b.get("effects") or []
    key = lambda e: (str(e.get("to_field") or e.get("to_param")), str(e.get("subject_setting") or e.get("subject_param")))  # noqa: E731
    return any(_looser_email(x, y) for x, y in zip(sorted(ea, key=key), sorted(eb, key=key), strict=False))


def _actions(m: dict) -> dict:
    """The actions someone can run: one switched off is absent."""
    return {k: a for k, a in (m.get("actions") or {}).items() if a.get("enabled", True)}


def _writes(m: dict) -> set[tuple[str, str]]:
    """(role, collection) for every create or update someone can run."""
    return {(a["role"], a["collection"]) for a in _actions(m).values() if a["op"] != "delete"}


def _outside_does(a: dict) -> tuple:
    """What a visitor's or link holder's action does, beyond the fields it takes."""
    return tuple(a.get(k) or None for k in ("op", "collection", "set", "refs", "params", "link", "link_ref"))


def _action_changes(old: dict, new: dict) -> list[str]:
    """What the app's actions let people do that they could not: who runs them, what they delete, whom they
    email, what the app writes after them, what a visitor submits."""
    out: list[str] = []
    ao, an = _actions(old), _actions(new)
    collections = set(old.get("collections") or {})
    wrote = _writes(old)
    for k in sorted(an):
        b, a = an[k], ao.get(k)
        label, role, coll = b["label"], b["role"], b["collection"]
        where = _label_of(new, coll)
        deletes = b["op"] == "delete"
        said = False  # one sentence per reason, and none that only repeats another
        if a is None:
            if role in OUTSIDE:
                out.append(f"adds “{label}”, which {_who(role)} can submit")
                said = True
            if deletes:
                out.append(f"adds “{label}”, which lets {_holders(role, new)} delete {where}")
            if b.get("effects"):
                out.append(f"adds “{label}”, which emails people")
        else:
            if a["role"] != role:
                out.append(f"changes who can “{label}”: {a['role']} → {role}")
                said = True
            elif any(a.get(f) != b.get(f) for f in ("actor_field", "override_role")):
                out.append(f"changes who can “{label}”: which of the people with its role may run it on a record")
            elif role in OUTSIDE:
                if sorted(a.get("input") or []) != sorted(b.get("input") or []):
                    out.append(f"changes what {_who(role)} submits with “{label}”")
                if _outside_does(a) != _outside_does(b) or _looser_where(a.get("when"), b.get("when")) \
                        or (a.get("offered") and a["offered"] != b.get("offered")) \
                        or (b.get("per_hour") or 0) > (a.get("per_hour") or 0):
                    out.append(f"changes what {_who(role)} can do with “{label}”")
            if deletes and (a["op"], a["collection"]) != (b["op"], coll):
                out.append(f"lets “{label}” delete {where}")
            elif deletes and _looser_where(a.get("when"), b.get("when")):
                out.append(f"lets “{label}” delete more {where} records than before")
            if _recipients(a, old) != _recipients(b, new):
                out.append(f"changes who “{label}” emails")
            elif b.get("effects") and (_emails_looser(a, b) or _looser_where(a.get("when"), b.get("when"))):
                out.append(f"makes “{label}” email more freely")
            if b.get("bulk") and not a.get("bulk") and (deletes or b.get("effects")):
                out.append(f"lets “{label}” run on many records at once")
        # A follow-on step is written as the app, whatever the person running the action may write.
        steps = [s for s in b.get("then") or [] if s not in ((a or {}).get("then") or [])]
        for target in sorted({s["collection"] for s in steps}):
            out.append(f"after “{label}”, writes to {_label_of(new, target)} by itself")
        if b.get("job") and (a is None or a.get("job") != b["job"]):
            out.append(f"lets {_holders(role, new)} ask for the job '{b['job']}' with “{label}”")
        if not deletes and not said and coll in collections and not _own_records(new, coll) \
                and not any((r, coll) in wrote for r in (role, "member")):
            out.append(f"lets {_holders(role, new)} change {where}, with “{label}”")
    return out


def _own_records(m: dict, coll: str) -> bool:
    return bool(m["collections"][coll].get("personal"))


def _page_key(p: dict) -> tuple:
    """Compared by value, never by its text: the database does not keep the order of an object's keys."""
    return (p["audience"], p.get("role"), p.get("code"), p.get("sources"))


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
        if not cn[c].get("personal") and any(_everyone(r, new) for r in (cn[c].get("read") or "member",
                                                                         *(cn[c].get("read_also") or []))):
            out.append(f"adds {cn[c].get('label') or c}, which every member can read")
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
    # Shared code runs on every JSX page, those outside the workspace included.
    if (old.get("shared") or "") != (new.get("shared") or ""):
        reached = [p["title"] for p in new.get("pages") or [] if p["audience"] in OUTSIDE and p.get("code")]
        if reached:
            out.append("changes the shared code, which runs on its public and link pages: "
                       + ", ".join(f"“{t}”" for t in reached))
    out += _action_changes(old, new)
    # Private links.
    if (old.get("links") or {}) != (new.get("links") or {}):
        out.append("changes the private links the app sends (what their holders see or do)")
    # Calls to Salesforce or Google the app's pages may make: any change either way is for an admin to see.
    out += _connection_changes(old.get("connections") or [], new.get("connections") or [])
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


#: What a Google path reaches, by its first segment, in the words the person knows it by; a Drive path has none.
_GOOGLE = {"gmail": "Gmail", "calendar": "Google Calendar", "sheets": "Google Sheets", "docs": "Google Docs"}
_PROVIDERS = {"salesforce": "Salesforce", "google": "Google"}


def _provider(name) -> str:
    return _PROVIDERS.get(name, str(name).capitalize())


def _service(call: tuple) -> str:
    """The service one declared call reaches: "Salesforce", "Google Drive", "Gmail"."""
    provider, path = call[0], call[-1]
    return _GOOGLE.get(path.split("/")[0], "Google Drive") if provider == "google" else _provider(provider)


def _named(calls) -> str:
    names = sorted({_service(c) for c in calls})
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _calls(connections: list) -> set[tuple]:
    return {(e.get("provider"), kind, ln["method"], ln["path"])
            for e in connections for kind in ("reads", "writes") for ln in e.get(kind) or []}


def _identities(connections: list) -> dict:
    """Whose connection each call uses."""
    out: dict = {}
    for e in connections:
        for c in _calls([e]):
            out.setdefault(c, set()).add((e.get("as"), e.get("agent")))
    return out


def _connection_changes(old: list, new: list) -> list[str]:
    """One sentence per kind of change, naming the service it reaches. Never empty when the two differ."""
    if old == new:
        return []
    a, b = _calls(old), _calls(new)
    out = []
    if wrote := [c for c in b - a if c[1] == "writes"]:
        out.append(f"lets the app's pages change records in {_named(wrote)} that they could not before")
    if read := [c for c in b - a if c[1] == "reads"]:
        out.append(f"lets the app's pages read more from {_named(read)} than before")
    if a - b:
        out.append(f"takes away some of the {_named(a - b)} calls the app's pages could make")
    ia, ib = _identities(old), _identities(new)
    if moved := [c for c in a & b if ia[c] != ib[c]]:
        out.append(f"changes whose {_named(moved)} connection the app's pages use")
    return out or ["changes how the app's pages declare their connections"]


def _readers(c: dict) -> str:
    also = c.get("read_also") or []
    return " + ".join([c.get("read") or "member", *also])


def _who(role: str) -> str:
    return "anyone on the public pages" if role == "public" else "a private link's holder"
