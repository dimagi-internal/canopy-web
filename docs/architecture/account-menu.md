# The account menu

The menu behind a person's picture: their personal pages, then ONE list that every kind of app adds to, in the order
they keep it. The server builds the list (`apps/account_menu/services.py::entries`, `GET /api/account-menu/`); the SPA
draws it (`AccountMenuItems` in `frontend/src/components/AppLayout/AppLayout.tsx`), and the person shapes it in
Settings → Personal menu, its own section of the left rail (`frontend/src/components/settings/PersonalMenuPanel.tsx`):
what is in it, in order, each entry with its own settings beside it, and everything they could add.

**See also:** [workspace-apps.md](workspace-apps.md), [local-apps.md](local-apps.md).

## What adds to it

Every entry is an `Entry` with a stable `id` and a `kind`. A new kind of entry is a new `kind` in `services.py`, drawn
by the same component; never a second menu or section.

- **`local`**: an item a local app (on the person's own computer) declares in its manifest
  (`apps/local_apps/manifest.py::_menu`, e.g. Voice assistant), shown once they turn it on in the app's settings
  (`local_apps.services.menu_items`). An item may list agents to open it for (`pick: "agent"`; which ones is the
  person's choice, `LocalAppMenuChoice`, at most `services.MAX_AGENTS`) and links beside them (Meeting).
- **`workspace`**: a workspace app the person added (`AppMenuPin`), from any workspace they can open it in, with the
  star on its header or Settings → Your menu. It opens the app; when they can open more than one of its pages, those
  are its sub-menu (`pages`), grouped as the app groups them on its own header (`page_menu`, the manifest's `menu`).
  The SPA groups them with the header's own `buildMenu` (`frontend/src/workspaceApps/appNav.ts`): one grouping rule.

Each app keeps the data that says what it adds; `account_menu` owns only how the person arranged it
(`AccountMenuOrder`): the order (ids first to last, anything not listed after them in its default place: local items,
then workspace apps in the order added), and the local items they took out whose app has no on/off setting for them.

## Adding, removing, configuring

One list of everything a person could have (`GET /api/account-menu/available/`, `services.available`): every item
their local apps offer, on or off (`local_apps.services.menu_offers`), then every workspace app they can open, grouped
by where it comes from. `PUT`/`DELETE /api/account-menu/entries/{id}` puts any of them in or takes it out
(`services.set_in_menu`): a workspace app is pinned; a local item is switched on or off in its app, on every computer
that has it (`local_apps.services.set_menu_item`), or, when the app has no switch for it, kept out by the menu.

An entry's settings sit beside it, never in a second place: an agent item's agents (`ChooseAgents`, in the menu and in
Settings → Personal menu alike, `PUT /api/account-menu/local/{app}/{item}/agents`), and for a local item a link to its
app's own page for the rest (`settings_path`). A workspace app's sub-menu is the app's: its pages, grouped as its
maintainers group them in its manifest.

## Who sees what

- An entry is the person's own: every route is `@gate("self")`, refuses an agent acting for them
  (`api._the_person_themself`), and the writes are on `harness.act_as.PERSON_ONLY`.
- A workspace app is listed, added or removed only while the person may open it: `workspace_apps.access.may_open`,
  and `access.openable_across` for the lists (each organisation once, `wsvc.each_organisation`, then the apps an app
  member's scope names). Its pages are `access.visible_pages` for their roles, the same rule the app page uses. A
  switched-off app or lost access hides the entry; the pin stays and the entry comes back with the access. Adding or
  removing an app the person cannot open is a 404, never a write in that workspace.
