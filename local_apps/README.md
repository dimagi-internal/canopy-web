# Local apps

A local app is a `manifest.json` plus a program, run as its own process on a person's computer. This folder is source only: an app reaches people by being submitted and approved, not by being here.

**Write one.** Read JSON lines on stdin, write JSON lines on stdout, standard library only. You get `{"type":"start","settings":{...},"run_id":"..."}` first and must stop promptly on `{"type":"stop"}`, or the host kills you after 5 seconds. Say what's happening with `status` and `event`, and call Canopy with `canopy.call` for an op your manifest declares. You hold no credential and get only `PATH`, `HOME`, `LANG` and `TMPDIR`.

**Keep logs clean.** Event and status fields are numbers or short identifiers; the host replaces anything longer with its length. The one named exception is `session_url`.

**Where its stream comes from.** A person installs one app. If it listens to something, the manifest's `source` names a second program in the same package, which the host starts and relays: it writes `segment`, then `ended` or `gone`, and owns its own cursor and quirks. The app must drop anything unsent on `gone`. Keeping the two programs separate is what lets a different source replace this one with no change to the app.

**Offer an item for the account menu.** `menu` lists up to five items, each `{key, label, path, pick, links}`. `path` is one of canopy-web's own pages, never another site. Every person can add an item to their own menu from Settings → Personal menu, whether or not they installed the app (`docs/architecture/account-menu.md`); the app only offers it. With `pick: "agent"` the agents the person may use show under the item, each opening `path?agent=<slug>&workspace=<slug>`; `links`, up to three `{label, path}`, show beside them. The person chooses which show. An item names no setting that turns it on (`shown_when` is refused): whether it is in someone's menu is theirs to decide. An item isn't part of what people accept, because the page it opens says what it does. Voice assistant's menu item is the example: its agents, plus Meeting.

**Try it.** `canopy-runner app dev-install <folder>`, then `canopy-runner app start <key>`. Nothing leaves the computer: Canopy calls go to a local stub and what would have been sent lands in `~/.canopy/apps/<key>/would-send.jsonl`.

**Publish it.** `canopy-runner app pack <folder>` shows what would ship; `canopy-runner app submit <folder>` sends it for review, with `CANOPY_WEB_PAT` set. Bump `version` for every change.

**Test it.** Put tests in `tests/` with a file name unique across `local_apps/`; the main backend suite collects them, and packing leaves them out.
