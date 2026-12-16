# The account menu

The menu behind a person's picture: their personal pages, then ONE ordered list of entries they chose from what apps
offer. Every entry is treated alike, whatever app offered it and wherever that app runs: added, ordered, removed and
configured (which items show under it) the same way. The server builds it (`apps/account_menu/services.py::entries`,
`GET /api/account-menu/`); the SPA draws it (`AccountMenuItems` in `frontend/src/components/AppLayout/AppLayout.tsx`),
and the person shapes it in Settings → Personal menu, its own section of the left rail
(`frontend/src/components/settings/PersonalMenuPanel.tsx`).

**See also:** [workspace-apps.md](workspace-apps.md), [local-apps.md](local-apps.md).

## Apps offer; the person's menu decides

An app only OFFERS (`apps/account_menu/providers.py`), each provider answering "what may this person put in their menu
from me?" in one shape, `Offer`: a stable id, a label, where it opens, where it comes from, and the items that may show
under it (`Child`), with how the app groups them (`child_menu`). Offers are worked out only from what the web can see:
which apps exist and whether the person may use them, never where an app runs.

- `workspace_offers`: every workspace app the person may open (`workspace_apps.access.openable_across`); the items
  under it are its pages they may open (`access.visible_pages`), grouped as its manifest's `menu` groups them on its
  own header.
- `store_offers`: what each app in canopy's store declares in its manifest `menu` (`local_apps.services.menu_offers`,
  its published version), offered to everyone whether or not they installed it anywhere. Under it: its `links`, then
  the agents the person may use when it asks for one. Whether the page it opens can do its work (a voice note needs
  the person's laptop running Meeting assistant) is that page's to say.

A new kind of app is a new provider returning `Offer`s; `apps/account_menu/tests/test_account_menu.py` holds every
provider to the shape. The menu never asks which provider an offer came from.

What is in the menu is the person's alone: `AccountMenu.entries`, first to last, each `{"id", "show"}`, where `show` is
the items they keep under it (null: all it offers). An entry whose offer is gone (an app they can no longer open, one
withdrawn from the store) is not shown, and comes back with the offer.

## Routes

`GET /available/` lists every offer, saying whether it is in the menu; `PUT`/`DELETE /entries/{id}` puts one in (last)
or takes it out; `PUT /order` arranges them; `GET`/`PUT /entries/{id}/children` lists and chooses what shows under an
entry (only what it offers). Adding, removing or choosing for an id the person may not have is a 404 and writes nothing.
Every route is the person's own: `@gate("self")`, an agent acting for them is refused (`api._the_person_themself`),
and the writes are on `harness.act_as.PERSON_ONLY`.

The SPA draws every entry with the same code: one with nothing under it is a link; one with items opens to list them,
grouped by the header's own `buildMenu` (`frontend/src/workspaceApps/appNav.ts`), with "Choose…"
(`frontend/src/components/accountMenu/ChooseChildren.tsx`, also in Settings) when it offers more than one.
