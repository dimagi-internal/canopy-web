# App email

How a [workspace app](workspace-apps.md) sends email. Code: `apps/workspace_apps/app_email/`.

An action declares its emails (`effects` in the manifest). Running the action never sends: it writes
one stored row per recipient, and one sender outside the request sends it later, or holds it for a
person, or refuses it. Every rule below is asked twice: when the row is written, so the person who
pressed the button hears the answer, and again when it is claimed, because time has passed.

## One path out

- **One row, one recipient** (`AppEmail`). Two people never see each other's address, and each address is
  claimed, capped, suppressed and stopped alone.
- **States.** `queued` → `sending` → `sent`, or `held` (a person decides), `refused` (a rule nobody at the
  app may waive), `cancelled` (the record changed, or a switch went off), `failed`, `discarded`, and
  `unknown` (the provider's answer never came).
- **An undo window.** Nothing goes for 2 minutes. An action's own delay is added on top.
- **Claimed once.** The sender locks the server's control row, takes one due row, asks every rule again
  and commits `sending` before it calls the provider. A second worker waits for that lock and then finds
  the row taken. The caps are counted under the same lock, so two workers cannot both take the last place.
- **Never twice on doubt.** Only an answer that proves nothing was accepted (throttled, could not
  connect) is retried: 1, 5, 30 and 120 minutes, then `failed`. A timeout after the request went out, a
  dropped connection or a crash leaves `unknown`, which is never sent again by itself. The provider's
  own event for that row (matched by a tag) settles it. The client makes no retries of its own.
- **Not sent if the record moved on.** The row keeps a fingerprint of the record values its text and
  recipient came from, taken after the action's `then` steps, plus the message's `when` and the literals the
  action set. When it is due: a deleted record or a guard that no longer holds cancels it; a changed address or
  changed text holds it; so does an earlier message to that person about that record that was undone, wording that is not what the
  admin approved, and an invite whose time has passed. A message whose own setting was switched off is cancelled.
- The action's result and the record's history carry the row's id, and read its state and its address from the
  row. So history shows the outcome, not what was hoped at the time, and erasing the row erases the address.

## Four switches

Server, workspace, app, action. All must be on, and each stops mail at once.

- **Server**: the setting `WORKSPACE_APPS_SEND_EMAIL`, a stop a canopy admin can press without a deploy
  (`PATCH /api/app-email-server`), and proof that bounces reach canopy: a configuration set
  (`WORKSPACE_APPS_SES_CONFIGURATION_SET`) and one probe to the provider's bouncing address whose event came back
  (`POST /api/app-email-server/probe`). Without that proof the server counts as off. Both are on the Supervisor
  page, for system superusers (`AppEmailCard`).
- **Workspace**: on unless an admin stops it.
- **App**: OFF for every app, installed today or tomorrow. A workspace admin, as a person and never an
  agent's login, turns it on from the app's Email screen. They see who each message goes to, when, and its
  text on the app's made-up records, and can send themselves a test. They name the reply-to address.
- **Action**: an admin's approval of each message as it is now: who runs it, who it goes to, when, its
  link and invite, and its wording (`digest`). A message that is new or changed since is held until approved.

**Nothing from while it was off is ever sent.** While a switch is off a message is `refused` and its text is
not stored. Turning a switch off cancels everything queued or held under it.

## Held: looks like a mistake

A person reads it and releases or discards it. Release waives only the reasons shown. The rest is asked again.

| Reason | What trips it |
|---|---|
| Unfilled | a placeholder with no value, or left-over `{{…}}`, `[Name]`, `undefined`, `null`, `None`, `NaN`, `[object Object]` |
| Empty | no subject, no text, or a greeting with no name |
| Address | malformed, reserved (`example.com`, `.test`), a test address, or one letter off a common provider |
| Repeated | the same words to the same address within a day (10 minutes for a message marked `reminder`) |
| Test wording | lorem ipsum, "test test", `TODO`, `asdf` |
| Invite | a time that has passed, cannot be read, or has no time zone (`ics.timezone_field`) |
| Many recipients | more than 8 addresses, and over twice the most that message has had |
| Burst | over 30 messages from the app in ten minutes |
| Link | a link to a host the app did not declare, written out or bare (`example.org/page`) |
| Same text | the same words to more than 10 people in a day |
| Not approved | the message is new or has changed: only an admin's approval clears it, never a release |

A placeholder that may be blank is written `{{field?}}`; when it is, its whole line is left out.

**canopy asks first.** Some presses answer `409 confirm-email` with the count, the people and the text, and do
nothing at all: a bulk action over more than 5 records, one send whose words or address the person typed
rather than an admin approved, and the 21st press of one message in ten minutes. canopy's own dialog, outside
the app's frame, shows it and repeats the call with the token it got. The token is good once, for ten minutes,
for that person running exactly that. A confirmed batch skips the many, same-text and burst checks. An agent,
by its own login or acting for a person, can neither confirm nor release: it is told a person must.

## Refused: cannot be waived there

- **Caps**, counted from the rows, per recipient, person, action, app, workspace and server
  (`control.DEFAULTS`). Only a canopy admin raises one.
- **A suppressed address**: it bounced, complained, or its owner asked for no more. For every app.
- **A link shortener** or a link written to hide its host, an address that cannot receive email, and a header
  with a line break in it. These stay held: they can only be discarded.
- **canopy's name.** An app, workspace or subject may not pass as canopy or its security mail.
- **An encrypted app's fields.** A message in an app with encrypted collections carries fixed wording,
  settings and its own link only, and no invite: a page could otherwise hand a decrypted value to an action.

An invite's place is read by the same rules as the text.

## A visitor cannot use canopy as a relay

A field is **visitor-written** if a public or link action takes it as input, or a `then` step copies it from
one. This is read from the manifest, so it holds however the record was made.

- An email from a public or link action to a visitor-written address has fixed wording. A visitor-written
  value may appear only if its type cannot carry words (date, number, yes/no, a listed option, a clock time).
- An email a member's action sends to such an address may carry visitor-written text only if it reads as a
  name: letters and the few signs names hold, at most 60 characters, nothing like an address or a link. Otherwise it
  is held.
- Mail a visitor sets off has its own low caps: two per address per message per day, 30 an hour per app. A bounce of
  it pauses only that message, so nobody outside can stop an app by feeding a form dead addresses.

## What each message carries

- **From** `"<App>, <Workspace> (via Canopy)" <apps@canopy.dimagi.com>`, never canopy's own sender.
- **Reply-To** the address the admin named, which is a member's or at a member's own email domain.
- Plain text, and the same text escaped as HTML with its links made pressable. HTML in a record arrives as the
  characters typed.
- A footer canopy writes: which app of which workspace sent it, why this person got it, and a link to stop.
  Opening the link changes nothing (mail scanners open links); its button does, and so does the mail client's
  own one-click unsubscribe. It covers every app on this server, or only this one if the
  person picks that. The same page takes it back. Address hashes are salted from the database, not `SECRET_KEY`.

## Bounces and complaints

App mail goes through `canopy-tenant-mail`, canopy's own configuration set, not the shared labs one, because
its events already reach `POST /api/mail/ses/events/`. A permanent bounce or a complaint suppresses the
address. An app pauses itself at 3 permanent bounces that are over 5% of a week's mail, or at 2
complaints. What was queued is then held, not lost, and the maintainers and workspace admins are told. The whole
server stops at 4% bounced of 100 or more, or 5 complaints in a week.

## The Email screen

`/w/<ws>/apps/<key>/customize/email`, for the app's maintainers and admins: switches, messages, and mail that is held,
scheduled, sent and refused, with release and discard for one or many. A viewer reads a message's text and address
only if their app role reads the record it is about; others see the reason and the outcome. A release records who did
it. The person who set a message off can stop it, or release it past an ordinary reason, from the notice canopy shows
above the app. Maintainers get one summary a day of what is held, never one email each.

## Keeping and deleting

- Address, subject and text are erased 30 days after a message ends; when its record is deleted or
  anonymized they go at once, for it and for the records that point at it (an interview's, for the person
  interviewed). Removing the app erases them too. The outcome, times, reasons and a hash of the address stay,
  so installing an app again resets no cap, no pause and nobody's stop.
- A held message not released in 14 days is discarded.
- No address, subject or text is ever logged.
- `subject-export` includes messages to that person.

## What an app declares

All optional, so an earlier manifest stays valid. On an effect: `why` (the footer's "You got this because …"),
`reminder: true`, `ics.timezone_field`, `ics.cancel: true` (takes the event off the calendar), and a `when` that may
look one ref away (`{"application.do_not_email": false}`). At the top: `email: {"hosts": ["example.org"]}`, the sites
its emails may link to. canopy's private links, links a member typed into a link field, and links in wording an admin
approved need no declaring. A setup step may check `{"email": true}`: done once an admin turned the email on. A member page
reads `app.emailOn` and says so when it is false, so it never promises an email that will not go.

## Tested with

`apps/workspace_apps/tests/test_app_email.py` and `test_app_email_checks.py`. Against the real provider, only its
mailbox simulator and addresses on our own domains.
