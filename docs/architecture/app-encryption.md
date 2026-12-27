# Encrypted app data

A workspace app may mark a collection `"encrypted": true`. Its records are then sealed in the browser of the person who
writes them, under a key that only people hold, and canopy-web stores ciphertext it cannot open. The app's own code does
not change: it calls `app.query` and `app.act` as for any collection, and never holds a key.

It is for data that must stay unreadable if canopy-web's database is copied, or to someone who administers the
workspace: a household's finances, health notes, a personnel file. Apps that need the server to read their
records (public pages, emails, jobs, agents) keep ordinary collections.

## The keys

One set of rules, the vault's ([vault.md](vault.md), [vault-crypto.md](vault-crypto.md)); an app adds no cryptography of
its own.

| Key | Made by | Kept as |
|---|---|---|
| A person's vault key | them, once (Settings → Security) | sealed by their passkey, and a recovery code |
| The app's vault key | the first person to open the app with a role that reads the data | one copy per person let in (`VaultKeyWrap`), in the app's own `Vault` (`kind=app`, `AppInstallation.vault`) |
| A data key, numbered | with the vault key, and again at every key change | a value of that vault, `~data-key-<n>` |

A record is `{"_sealed": "zk1:…", "_uid": …, "_dk": n}` in `AppRecord.data`: all its fields as one JSON text, AES-256-GCM
under data key `n`, bound to the app's vault, the collection and the record's own random `_uid`, so a stored record
cannot be passed off as another one (`frontend/src/workspaceApps/sealedCalls.ts`, checked in shape by
`apps/workspace_apps/encrypted_records.py::_envelope`).

The page around the sandbox seals and opens records (`AppFrame` → `sealedCalls`). The opened key lives in that page's
memory: a reload, **Lock**, or 15 minutes without a click, key press or scroll (`useIdleLock.ts`) forgets it, and one
passkey touch opens it again.

## Who can open it

- **A role makes someone eligible, and opens nothing.** Whoever holds an app role that reads an encrypted collection may
  hold its key (`encrypted_records.people`, through `vault_members.on_app_members`). They wait until someone who already holds the
  key lets them in from their own browser, after checking the fingerprint of their vault key with them. An admin
  can give themselves the role; they then wait like anyone else.
- **Only people.** An agent's login, a runner and a key keeper never qualify, and an agent working for a person is
  refused (`agent_host._refuse_encrypted`). The key's routes need a passkey confirmation in the browser, so no token can
  make, pass on or replace a key, and an act-as-you permission does not reach them (`act_as.EXCLUDED_PATTERNS`).
- **A new version of the app is approved first.** A page's code sees the opened records, so whoever can publish a version
  could have it send them somewhere. The live version a holder last accepted is a value under the vault key
  (`~approved-version`): the page opens nothing for another version until a holder accepts that one, and
  canopy-web cannot write the value.
- **Someone who loses the role** is refused at once by the server. The app's bar then asks a holder to change the key: a
  new vault key and a new data key, copies for the holders who still qualify, and every record sealed again in batches
  (`encrypted_records.rotate`, `reseal`). What that person already saw, they saw.
- **Someone who replaces their own vault key keeps their copies.** No keeper passes an app's key on, so their browser
  opens each copy with the old key and sends it wrapped to the new one, stored in the same transaction
  (`apps/agents/credentials/app_keys.py`). When they are the only holder and cannot open the old key, the replacement
  is refused (409 `app_data_at_stake`) until they accept, in so many words, that the data is lost.

## What an app gives up

canopy-web cannot do what needs a field's value. The manifest is refused (`manifest._validate_encrypted`) when an
encrypted collection has a public projection, a `scope`, `personal`, a file field, a `ref` in or out, a per-field `read`,
a private link, or an action with `then`, `set`, `when`, effects, a job or params; when its `read` is `member`; or when
an action's role could write what it cannot read. One key opens all of an app's encrypted collections, so the same
roles must read each of them. A retention rule may only delete it, by age.

The page does the rest itself, from the same declarations: types, required fields, defaults, `where`, `order`.
canopy-web can page, count and match an encrypted collection only by what it can read: the records' ids and their own
times (`encrypted_records.read_page`). A match or an order on a field, and a count of such a match, are worked out in
the browser (`frontend/src/workspaceApps/sealedCalls.ts`), which reads the whole collection to do it and refuses above
`MAX_SEARCH` records. Such a page's cursor holds a field's value, so it stays in the browser. An update names the
`updated_at` it read and is refused if the record changed since, since the server cannot merge what it cannot read.

On a test copy (a draft's, or practice mode) the page keeps these collections in its own memory (`pageVault.ts`): the made-up
records, and whatever somebody types or reads from a file, are sealed under key pairs made there and never sent, and the
same screens and flows run over that stand-in (`VaultServer` in `appVault.ts`) with no passkey, real key or trusted person
involved. So a builder tries the locking end to end with no role in the live app. Fixtures and scenarios on the server
hold sample data, stored as they are; practice refuses these collections there (`practice.refuse_encrypted`). A page shown on a host
site or in the browser extension cannot open encrypted records and says to open the app on canopy; and an app with
encrypted collections offers canopy's agent panel nothing about its page.

## Turning it on for data already there

Publish a version that marks the collection. The first person to unlock the app seals every earlier record in the
background, keeping its times. Once none is left unencrypted, the values the history kept from before are emptied (who
did what, and when, stays) and emails still held for those records are deleted. A record that cannot be sealed (over
1.5 million characters) holds up no other, and the app's bar says how many are left. Database backups from before keep the old records until they expire. A later version cannot
stop encrypting, or drop, a collection that holds sealed records, nor encrypt one whose records hold files (`encrypted_records.refuse_unsealing`), and one that adds an unencrypted
collection beside an encrypted one needs an admin (`template_diff.changes`).

## Its limits

- **A copied database** shows how many records there are, their sizes and times, who wrote them, and who holds a key. Not
  what they say.
- **canopy-web serves the code that decrypts.** Someone controlling the running servers could serve a page that leaks the
  data of whoever unlocks it next; encryption in a web page cannot prevent that.
- **An older copy of a record** put back by someone who can write to the database opens as if current.
- **A page's parameters stay in the browser**, after the `#` of its address, but they are in its history and in any
  link someone copies.
- **What the app sends out is outside this.** A page that asks canopy's model a question sends what it puts in it.
- **Nobody can recover it.** If every holder loses both passkey and recovery code, the data is gone. Making or changing
  the key needs a recovery code for that reason; a second holder is the better safeguard.

The routes are `…/{key}/vault` and below in `apps/workspace_apps/api.py`; the screens are
`frontend/src/workspaceApps/useAppEncryption.tsx` and `frontend/src/vault/appVault.ts`; the whole path runs in a real
browser in `frontend/e2e/app-encryption.spec.ts`.
