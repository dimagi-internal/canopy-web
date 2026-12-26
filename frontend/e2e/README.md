# E2E tests (Playwright)

Browser tests for the agent workspace (`/agents/echo`) — board grouping, the
section panels, and the five task actions (approve / decline / reply / dispatch / done),
including acting from the fleet's Waiting on you on `/supervisor`.

```bash
cd frontend && npm run test:e2e
```

Playwright boots two servers itself (`webServer` in `playwright.config.ts`):
- **API** on :8000 via `e2e/backend.sh` (`fake_salesforce.py`, see below) — a throwaway **Postgres** (a `pgvector/pgvector:pg16`
  container when Docker is up; `E2E_DATABASE_URL` overrides; SQLite as the last resort), `REQUIRE_AUTH=False`,
  migrated + seeded (`e2e/seed.py`), which also **mints a Django session** and writes the key
  to `e2e/.auth/session.txt`. No Google OAuth needed.
- **SPA** on :3000 via `npm run dev` (proxies `/api` → :8000). The sandbox an app page or dynamic view is drawn
  in is the BUILT one: `backend.sh` runs `vite build` and the dev server proxies `/dynamic-views` and `/assets` to
  Django (`E2E_SKIP_BUILD=1` keeps the `dist/` you have).

`e2e/global-setup.ts` turns the minted session key into a Playwright `storageState`
cookie, so requests are authenticated exactly like a logged-in user (CSRF included).

Specs import `test` and `expect` from `e2e/fixtures.ts`, which also holds what they share:
the API with CSRF (`api`), seeded sign-ins (`sessionCookie`, `signedIn`, whose contexts close
with the test), the virtual authenticator, and `seeded`, which gives a retry its own copy of a
person the first attempt changed. The flake policy (one retry in CI, flaky never blocks,
`@quarantine`, the `flaky-test` issues) is in `docs/architecture/testing.md` § Browser suite.

## Chat with a runner (`chat-runner.spec.ts`)

Chat sends queue real turns (`CHAT_STUB_EXECUTOR=False`), and **`e2e/fake_runner.py`**
answers them the way a production runner does: it heartbeats, claims, binds the
session, writes a real Claude Code `.jsonl` transcript and ships its rows with
`canopy_transcript` through the real runner client (`runner/canopy_runner`). Only the
agent's words are scripted, so the server's ingest, the socket, the reducer and the
rendering all run for real. `seed_runner.py` gives it a cloud runner the e2e user owns,
enrolled in `dimagi` and assigned Echo, plus a token in `.auth/`.

The message text picks what the agent does:

| Send | The agent |
|---|---|
| anything | one tool call, then `echo: <text>` |
| `e2e:tools N` | N tool calls, then a reply (a tool-heavy turn) |
| `e2e:slow N` | N tool calls a second apart (watch a turn live) |
| `e2e:hang` | one tool call, then waits until the turn is stopped |
| `e2e:fail` | one tool call, then the turn fails |
| `e2e:newfile` | continues in a NEW transcript file, as after a failover or `/clear` |

To add a scenario, script the agent's side in `FakeRunner.script` and assert what a
person sees. The runner's log is `$TMPDIR/e2e-fake-runner-<user>.log`.

```bash
cd frontend && npx playwright test e2e/chat-runner.spec.ts --project=desktop
E2E_API_PORT=8011 npx playwright test e2e/chat-runner.spec.ts   # when :8000 is taken
```

CI runs it in the merge queue in the browser suite's chat shard, on Postgres.

## Passkeys and the vault key (`vault-new-key.spec.ts`)

"Create a new vault key" through real passkey ceremonies and the browser's real crypto,
against a Chromium virtual authenticator (`WebAuthn.addVirtualAuthenticator`). `hasPrf: true`
is a passkey that can hold a vault key; `hasPrf: false` signs but gives no PRF output. A
credential can move between the two (`passkeyStopsGivingPrf`), but its PRF output does not
survive the move, so nothing can reopen a PRF seal in another authenticator.

Each scenario has its own person from `seed.py`, because each replaces their key (and a
copy, `<name>-r1`, for a retry). They start
with a key sealed by a passphrase nobody knows (random ciphertext of the real shape), so the
old key genuinely cannot be opened, and also cannot be used to test carrying conversations
over. Registering a passkey counts as a step-up for that session, so each person has a second
session (`<name>-later`) for coming back without one. `backend.sh` pins `PASSKEY_RP_ID` and
`PASSKEY_ORIGINS` because the dev proxy rewrites Host.

CI runs it in the merge queue in the same chat shard.

## Connecting an agent to Salesforce (`agent-connect.spec.ts`)

An admin connects an agent from its External accounts tab: the Connect tap opens their vault
key with a PRF passkey (virtual authenticator), the real start and callback views run, and the
Connected page stores the sign-in for the agent's machine. Salesforce is the only stand-in:
`fake_salesforce.py` is the e2e API's entry point (`backend.sh`), canopy-web's own app with only
`SalesforceProvider._call` (its outbound HTTP) answered in-process; the test catches the start's
redirect to Salesforce's sign-in page and sends the browser to the callback with `code=e2e-<agent>`,
which signs in `<agent>@dimagi-ai.com`.

`seed_connect.py` gives each scenario its own admin and agent (Eva, Iris, Bea), each agent with one
cloud machine. Eva's and Iris's admins start with a vault key sealed by a passphrase and Secret Key
(`.auth/<name>-secret-key.txt`) whose private half the seed knows, so it can sign the vouch for
the machine; the test adds the passkey to that key under Settings. Bea's admin starts with a key
nobody can open, replaces it with one a passkey alone holds, then the passkey stops giving PRF.

CI runs it in the merge queue in the same chat shard.

## Checking a deployment (`prod-check.cjs`)

Not a Playwright test: a script that drives a deployed canopy-web (production by
default) in a real browser as the token's owner, after a deploy.

```bash
cd frontend && CANOPY_E2E_TOKEN=<your PAT> node e2e/prod-check.cjs
CANOPY_E2E_TOKEN=... LIVE_AGENT=ada SEND_EARLY=1 node e2e/prod-check.cjs   # plus one live chat
```

It mints an hour-long browser session from the token, then checks:
- the sessions list and its "Started by me" filter;
- the six most recently active sessions open at the newest row, and an idle one shows no "working" line;
- `/ide`'s filter and header.

With `LIVE_AGENT` it also sends one message to that agent and sees the reply arrive, the turn
settle and a reload show the same rows. It archives that session afterwards. `CANOPY_URL` and
`WORKSPACE` point it elsewhere. Screenshots go to `e2e/prod-shots/`.
