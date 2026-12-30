# Deploy, CI and the merge queue

Where canopy-web runs, how a change gets from a PR to production, and the AWS/IAM rules that keep the shared labs account safe. Frontend caching (why a deploy is never hidden behind a stale shell) is in [`frontend.md`](frontend.md).

## Where it runs

- **AWS ECS Fargate** on the shared labs platform (account `858923557655`, `us-east-1`), one container: Django serves the built SPA, the API and MCP. Database: the `canopy_web` DB on the shared RDS `labs-jj-postgres`.
- Served at **`https://canopy.dimagi.com/`**, at the root, behind the shared ALB via a host-header rule (`HostListenerRule`, priority 10, in `deploy/aws/canopy-web.cfn.yaml`). The certificate and the Cloudflare DNS record were made by hand and live in no repo.
- Runtime settings: `config/settings/connectlabs.py` (extends `production.py`; no `FORCE_SCRIPT_NAME` — setting it would serve canopy under a prefix everywhere).
- Infra: `deploy/aws/canopy-web.cfn.yaml` (CloudFormation).

### The vector extension

KB vectors (`apps/agents/kb_vectors.py`) are off unless `KB_VECTORS` is set. When on they need pgvector ≥ 0.8 (iterative index scans) in the `canopy_web` database. `vector` is not a trusted extension, so canopy-web's own role (`canopy_web`, not `rds_superuser`) cannot create it, and migration `apps/agents/migrations/0064_kb_passages.py` only runs `CREATE EXTENSION IF NOT EXISTS vector`, a no-op once it exists (it fails at the `halfvec` column on a PostgreSQL without pgvector). To create it on a new database: connect as the RDS master user (password in Secrets Manager `labs-jj-db-password`) from inside the canopy-web task over ECS Exec, since the RDS is not public, and run `CREATE EXTENSION IF NOT EXISTS vector;`; check with `SELECT extversion FROM pg_extension WHERE extname = 'vector'`. CI's PostgreSQL job and `docker compose` use the `pgvector/pgvector:pg18` image, where the superuser creates it in the migration. Upgrading the instance to a new PostgreSQL major: [`docs/runbooks/postgres-major-upgrade.md`](../runbooks/postgres-major-upgrade.md).

### Database statistics in the logs

`apps/common/db_stats.py` logs what Postgres says about canopy-web's tables once an hour (and once soon after a deploy): `DB_TABLE` (size, live/dead rows, sequential vs index scans: a big `seq_tup_read` on a big table is a query with no index to use), `DB_INDEX_UNUSED`, and `DB_STMT`, the heaviest statements from `pg_stat_statements`. Names and counts only. The labs RDS has no Performance Insights, so these lines and `SLOW_REQUEST`'s `slowest=` are how a slow query is found, and `SLOW_PLAN` (`apps/common/slow_plans.py`) why: any read over 300ms (`CANOPY_SLOW_PLAN_MS`) has its plan logged once an hour as structure only (node type, table/index, estimated rows), from a plain `EXPLAIN`. `pg_stat_statements` is, like `vector`, not a trusted extension: until the RDS master user runs `CREATE EXTENSION IF NOT EXISTS pg_stat_statements;` in `canopy_web` (as above), the job logs `DB_STMT unavailable` and the rest still runs.

### The old address still serves machines

The old address `https://labs.connect.dimagi.com/canopy/` (moved to `https://canopy.dimagi.com/`) still reaches the same container through the ALB's `/canopy/*` rule. `config/asgi_prefix.py` strips the prefix (`CANOPY_STRIP_PREFIX`, read in `config/asgi.py`) and `apps/common/legacy_prefix.py` decides:

- **Machine traffic** (API, WebSockets, OAuth, well-known, health) is served in place — runners, the canopy plugin, MCP clients, Slack, Gmail push and ace-web hold the old address and do not follow redirects reliably. Don't turn these into redirects.
- **Browser pages** (GET/HEAD outside machine prefixes) are 302'd to `canopy.dimagi.com`.
- Docs must name `https://canopy.dimagi.com/`: `tests/test_old_address_in_docs.py` fails on a markdown line naming `labs.connect.dimagi.com/canopy` that does not also name `canopy.dimagi.com`.

### Connection providers

No environment or secret settings: a workspace admin sets providers (Salesforce, Google) up in Settings → Connections and registers the callback shown there (`https://canopy.dimagi.com/auth/connections/<provider>/<workspace>/callback/`) with the provider; the client secret is stored encrypted in the database and is the only connection secret canopy-web holds ([`vault-connections-sealing.md`](vault-connections-sealing.md) § The guarantee, and its limits).

- Cloud boxes open and refresh connections with the canopy CLI, so each box needs a CLI at or above `CONNECTIONS_ZK_MIN_CLI` (`runner/ec2/cloud_runner.py`); an older one logs one `connections.stage_failed` and stages nothing. Release the CLI first (boxes pick it up), then canopy-web. A new CLI against an older canopy-web gets 404 from the material route and treats it as not connected, so do the two close together.
- Refreshing happens on the box, so an egress-locked runner (`RUNNER_EGRESS`, or a sensitive-data box) reaches the provider itself and its lock must admit the hosts the connection uses: `login.salesforce.com` (or `test.salesforce.com`) and the org's My Domain host for Salesforce, `oauth2.googleapis.com` for Google. They are deliberately not in `EGRESS_BASE_HOSTS` (every locked runner admits that, whether or not it holds a connection) and canopy-web does not add them: add them to the box's `RUNNER_EGRESS_ALLOW` or the runner's egress setting. Without them the stage fails as `connections.stage_failed`, the turn runs without a token, and that holder's revoke fails too: it keeps heartbeating, stays a revoker, and connecting the account again is refused as `revoking` until the sweep (`keeper.REVOKE_GRACE` in `apps/connections/keeper.py`).

### canopy-web can use a connection

The per-connection switch "canopy-web can use this" ([`vault-connections.md`](vault-connections.md) § OAuth connections are sealed to their owner) takes three pieces of deployment, in this order:

1. **The key's stack**, `deploy/aws/canopy-web-connections-key.cfn.yaml`: a KMS key (`ECC_NIST_P256`, `KEY_AGREEMENT`, alias `alias/canopy-web-connections`) whose policy gives `canopy-web-task-role` only `kms:DeriveSharedSecret` and `kms:GetPublicKey`. Deployed by hand with a labs admin login, like the role stack, and only with the owner's approval. Once step 2 sets the key, **new connections whose provider has `server_use_default` (Salesforce; not Google) seal to canopy-web by default** (`apps/connections/providers/base.py`), so each person or agent connecting is lending canopy-web their account unless they turn that off; existing connections stay as they are. Its `KeyAlias` output is the next step's value. The role stack grants no `kms:`; the key's policy names the role.
2. **canopy-web**: set the `ConnectionsServerKmsKey` parameter of `canopy-web.cfn.yaml` to that alias and deploy. It reaches the task as `CONNECTIONS_SERVER_KMS_KEY` (empty, the default, means canopy-web uses no connection and every connection behaves as switched off).
3. **Confirm the cloud boxes run a canopy CLI at or above `CONNECTIONS_ZK_MIN_CLI`**: an older CLI refuses any statement carrying `canopy_web`. Then set `ConnectionsServerStatements` to `true` and deploy: it reaches the task as `CONNECTIONS_SERVER_STATEMENTS` (default `false`, `config/settings/base.py`). While false, a share that omits canopy-web turns the switch off, and a connection with the switch on cannot also be shared with machines (`apps/connections/sharing.py`, `ShareServerOut.statements_enabled`).

Read the settings from the running task's environment (ECS Exec) or the task definition; `GET /api/connections/{id}/share` shows `server.available` (key readable now) and `server.statements_enabled`.

Connections v3 (RSA-4096) add two keys to the same stack and two parameters, `ConnectionsServerRsaKmsKey` and `ConnectionsServerRsaSignKmsKey` (`CONNECTIONS_SERVER_RSA_KMS_KEY`, `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY`; both empty by default = v1 only). The order and the owners' re-share are [`docs/runbooks/connections-rsa-keys.md`](../runbooks/connections-rsa-keys.md).

- **Roll back the image, not the setting.** With the key unset, a rotated token a machine writes back no longer includes canopy-web, so canopy-web drops out of that envelope until the owner's next share. A named canopy-web entry already in an envelope is kept, not stripped, while the key is unset.
- **Cut canopy-web off at once:** remove the task role's grant from the key's policy (redeploy the key stack without it). Every open and derive then fails; nothing in the database changes. KMS use is in CloudTrail.

### Protocol identity is pinned by host sites

canopy's protocol identity — CIMD client_id, assertion audience, own issuer, MCP resource — is `CANOPY_IDENTITY_BASE_URL` (`https://canopy.dimagi.com`, `config/settings/connectlabs.py`). ace-web's and connect-labs' `CANOPY_CLIENT_ID` / `CANOPY_BASE_URL` pin it, so changing it is a coordinated change with every host site. `CANOPY_FORMER_BASE_URLS` lists the old address so the Slack sync can recognise the commands and webhooks registered there and move them.

## Deploying

Merging to `main` does **not** deploy. Deploys run only from GitHub, via the **Deploy to Labs (AWS)** workflow (`.github/workflows/deploy-labs.yml`, `workflow_dispatch`):

```bash
gh workflow run "Deploy to Labs (AWS)" --ref main -f reason="<what ships>" -f session="<agent + session id, or a person>"
#   add -f skip_migrations=true only in an EMERGENCY
```

**Whoever merges a canopy-web change deploys it at once**, then checks about 5 minutes after that it is live and that nothing new went wrong. That check needs no AWS login: `GET /api/products/canopy/problems?since_release=<deployed commit>` (MCP `list_product_problems`) lists every error canopy-web logged since that release started, the never-seen ones first; `since.running` true and `since.new` 0 is clean, and 409 `release_not_heard` means ask again in a few minutes ([product-problems.md](product-problems.md) § After a deploy). Any member of the workspace that holds product `canopy` may read it, an agent's own login included. **Merge and deploy are one decision, made by whoever merges**: don't ask for a deploy separately. Every deploy ships main's tip, so merged work goes live with anyone's next deploy, and "merged, but not live until you say so" cannot be kept. Infrastructure changes (`deploy/aws`, CloudFormation, task roles) and new or wider access need the owner's yes once, before the merge; it covers both. Work that must wait stays in an open PR, or merges behind a setting that is off by default.

`reason` and `session` are required and non-blank: every session deploys as the same GitHub user, so the run's name (`Deploy canopy-web: <reason> [<session>]`) is what tells deploys apart in `gh run list`.

The workflow hard-fails on any ref other than `main`, and deploys main's tip as of when the run starts, not the dispatch-time sha — so a dispatch that waited behind another rollout ships everything merged meanwhile, and a queued deploy can never roll prod backwards. Dispatching the commit already serving ends green with build and deploy skipped; `-f force=true` rolls it again (e.g. to pick up a changed secret). The `guard` job in the workflow holds all of this.

Pipeline: record the live task definition → build → push to ECR (`labs-jj-canopy-web`) → **migrate** on a throwaway task def → create a CloudFormation change set (`aws cloudformation deploy --no-execute-changeset --parameter-overrides ImageTag=<sha>`) → **preflight** → `aws cloudformation execute-change-set`, which registers the real task definition and rolls the ECS service → **post-deploy watch** → held-back drops.

### Post-deploy watch and automatic rollback

A release can pass the target-group health check and still be broken: a DB-pool change that starves requests of connections serves `/health/` fine while the API and chat websockets fail. So once the service is stable on the new task definition, `deploy/aws/post_deploy_watch.py` watches it for a few minutes and trips when the log group's error lines (`CATEGORIES`, counted against `THRESHOLDS` over the whole watch), an `unhealthy` target or a failing `/health/` cross a limit; the module docstring and `THRESHOLDS` say what each limit is and how it was set. Re-check before changing them: `AWS_PROFILE=labs python -m deploy.aws.post_deploy_watch --start <iso> --end <iso>` prints every slice's counts and whether it trips.

On a trip the workflow runs `aws ecs update-service --task-definition <the one recorded before the deploy>`, waits for the service to stabilise, and fails the job with what tripped, sample lines and the rollback target in the run summary. That is the one `update-service` outside CloudFormation: the stack's `ImageTag` stays on the release that tripped, and the next deploy's change set moves the service on from there. Migrations stay applied, and the held-back drops never run, so the previous code still finds its columns. Fix forward with a new commit: redeploying the same commit is an empty change set and leaves the rollback in place. If the watch itself cannot read AWS it warns and does not roll back.

**A deploy hold stops the next deploy.** Every deploy ships main's tip, which after a rollback still has the bad commit. So a trip also opens an issue labelled `deploy-hold`, and the `guard` job refuses every deploy while one is open, naming it. To clear it: revert or fix on main, close the issue, dispatch again. To freeze deploys by hand, open one: `gh issue create --label deploy-hold --title "Deploy hold: <why>" --body "<until when>"`.

### Rolling out plain jobs to the cloud boxes

A plain job (a command from a repo's `.canopy/jobs.yaml`, run with no model) is sandboxed by a root broker on the box (`runner/ec2/job_broker.py`; the design is in [runner-jobs.md](runner-jobs.md)). The tests run it against stubs, so **do not rely on jobs on a box until `job_self_check.sh` has printed no FAIL on that box**, and treat turning jobs on like any deploy or fleet change: with the owner's approval.

1. Deploy canopy-web as above. A box that doesn't report `jobs` is never offered one.
2. Roll the runner bytes to the box (`update_runner.sh`, its timer, or the fleet flow in `runner-fleets.md`), then run `python3 /opt/canopy-runner/cloud_runner.py --setup-runners` as root once by hand: it makes the `canopy-job` user, `/var/lib/canopy-jobs`, the lock, the `CANOPY-JOB` iptables chain and the `canopy-job-broker` service. A sensitive-data box gets none of it and takes no jobs.
3. Run `sudo bash /opt/canopy-runner/job-broker/job_self_check.sh` as root. It starts real units through the broker and prints one PASS, FAIL or SKIP per thing a job must not reach. **Every line must be PASS, or SKIP for something absent on that box; read each SKIP and confirm it really is absent. Any FAIL means leave jobs off on that box and fix it first.** Fewer verdicts than the script expects, or a crashed client, is a FAIL (exit 1).
4. Only then rely on jobs: a runner asks the broker again every few minutes and reports `jobs` to canopy-web when the answer changes, with no restart.

To roll back, pause schedules with a job from Triggers; a box whose `canopy-job-broker` is stopped stops reporting `jobs` and takes none after that.

### CloudFormation owns the task definition and service

- One writer per resource: the pipeline only passes `ImageTag`; CFN registers the task definition and rolls the service. The post-deploy rollback is the one exception (above). Never register task-definition revisions or call `ecs update-service` outside CFN — the stack's `ImageTag` would go stale and the next plain `cloudformation deploy` would silently roll prod back.
- CFN resolves intrinsics (`!Ref`, `!Sub`) itself; don't add a step that reads the template outside CloudFormation.
- **The migration seam.** CFN rolls `Service` and its `TaskDefinition` atomically, so migrations run first on a throwaway task def built from the LIVE one with only the image swapped. Its env is therefore one deploy stale: if a deploy both changes an env var and ships a migration that reads it, deploy twice.
- Migrations are idempotent (`migrate --noinput`) and run before cutover, on every deploy whose diff from the live image touches a `migrations/` file, `pyproject.toml` or `uv.lock` (otherwise the migrate task is skipped; an unknown live sha or `force` migrates). Write them the obvious way — destructive migrations are fine, and a brief window of errors during a deploy is accepted; don't split a one-line migration into expand/contract PRs.
- **The pipeline does that split for drops.** The window hurts when the old task reads a column a migration just dropped: on a hot table, 30-40% of requests fail for about 3.5 minutes. So a deploy whose migration diff has a `RemoveField` or `DeleteModel` runs `migrate_for_rollout`, which applies everything except a tail of pure drops and makes those columns nullable; a plain `migrate` applies the drops after a successful rollout. If anything held back is more than a drop (an `AddField` or `RunPython` behind it, or a rename), new code might need it before cutover, so it falls back to a plain `migrate` and the window stays.
- **PR CI fails what the pipeline cannot hold.** `manage.py check_migration_rollout --base <sha>` (PR fast checks) replays the split on the PR's new migrations and fails on a fallback, on a rename of a column or table (`RenameField`, `RenameModel`, `AlterModelTable`, an `AlterField` that changes `db_column`), and on raw SQL that drops or renames a column or table the models still read; raw SQL dropping a column the code stopped naming in an earlier deploy is the safe second step and passes. A migration with a `# rollout-safe: <why>` line is skipped.

### Writing a migration

- Write it the obvious way; the pipeline holds a pure drop until after the rollout (above), and `check_migration_rollout` fails what it cannot hold, naming the fix: a rename of a column or table (add and copy now, drop in a later PR), raw SQL that drops or renames something the models still read, and a drop sharing its app's tail with an addition or `RunPython` (give the drop a migration of its own, last). `# rollout-safe: <why>` waives it when the window is genuinely fine.
- **Each of our apps keeps `migrations/max_migration.txt`, naming its one latest migration** ([django-linear-migrations](https://github.com/adamchainz/django-linear-migrations), a dev extra in `INSTALLED_APPS` for the development and test settings only; `FIRST_PARTY_APPS` in `config/settings/base.py` says which apps). Its `makemigrations` writes the file; `uv run python manage.py check` (PR fast checks and the queue) fails one that is missing or names anything but the app's single leaf. Two branches that each add an app's next migration both edit that file, so the second conflicts in git as soon as the first merges: GitHub marks the PR conflicting and the merge queue drops it on the conflict alone, instead of building it and failing `makemigrations --check` on two leaf nodes, which ejects and rebuilds every entry queued behind it. To fix it, rebase (or merge `origin/main`), and with the conflict still in the file run `uv run python manage.py rebase_migration <app_label>`: it renames your migration to the number after main's, points its dependency at main's latest and rewrites the file; then `git add` and continue. With more than one new migration in the app, renumber the rest by hand, each depending on the one before. A migration written under the production settings (no `makemigrations` override) leaves the file stale; `uv run python manage.py check` names the fix.
- **A `RunPython` that deletes or updates rows other tables reference goes in its own migration, ahead of any schema change to those tables.** It fails the deploy rather than erroring briefly: PostgreSQL queues deferred FK trigger events for those rows and then refuses the ALTER in the same transaction ("pending trigger events"). SQLite and CI's empty Postgres test DB never see it, because there are no rows to touch.
- **Work a migration queues starts after the rollout.** The release before it runs the clocks until the rollout ends, so rows made due at once are done by the old rule and nothing is left for the new one. Make them due `after_rollout()` (`apps/common/rollout.py`: an hour later), and see that nothing brings that column's rows forward meanwhile (`associate_due_at` is seen to). `check_migration_rollout` fails a new migration that sets a due time any other way, leaves it to a default, or sets a status to pending, queued or waiting. It does not see raw SQL, a due time cleared to mean now, or what a function the migration calls does.
- **A data migration's test lives until its migration deploys.** One that walks the graph back (`MigrationExecutor.migrate(BEFORE)`, marked `needs_migrations`) costs more with every later migration, and once the migration has run in production it guards nothing: delete it in a later PR once a deploy includes it. `tests/test_migrations_apply.py` stays: it proves the whole graph applies to an empty DB.

### Preflight

`deploy/aws/preflight.py` asks IAM (`iam:SimulatePrincipalPolicy`) whether the deploying role may perform every action the change set will call, and names the missing action instead of a 403 minutes into a rollout. Exit codes: 0 proceed; 1 block (the change set is deleted; migrations have already run); 2 the preflight could not evaluate — logged as a warning and the deploy proceeds, because a gate that cannot evaluate must not become an outage. A failed `ListChangeSets` hard-fails: reading it as "no changes" would produce a green deploy that shipped nothing.

### Deploys are not ordered by commit

The workflow's `concurrency` group (`deploy-labs-canopy-web`) serialises runs and never cancels one mid-flight, but a newer pending run replaces an older pending one, and every run deploys main's tip as of when it starts. After merging, confirm what shipped rather than assuming your run landed: `gh run list --workflow="Deploy to Labs (AWS)" --limit 3 --json headSha,conclusion`, then check the feature is live (e.g. a new endpoint in `https://canopy.dimagi.com/api/openapi.json`).

## Alarms

`deploy/aws/canopy-web-alarms.cfn.yaml` defines them: a high share of 5xx answers, many ERROR log lines, no healthy task, and many refused requests for an agent's credentials. No pipeline deploys it, because canopy-web's deploy role may write only its autoscaling alarms. An admin of the labs account runs, from an up-to-date `main`:

```bash
TG=$(aws elbv2 describe-target-groups --profile labs --region us-east-1 --names labs-jj-canopy-web-tg \
  --query 'TargetGroups[0].TargetGroupArn' --output text | sed 's/.*:targetgroup/targetgroup/')
aws cloudformation deploy --profile labs --region us-east-1 --stack-name canopy-web-alarms \
  --template-file deploy/aws/canopy-web-alarms.cfn.yaml --parameter-overrides "TargetGroupFullName=$TG"
```

That starts the two log counts (CloudWatch namespace `canopy-web`) and no alarm. After about a week, compare them with the limits in the template's parameters, then run the same `deploy` command with `AlarmTopicArn=<SNS topic ARN>` and any limit to change added to `--parameter-overrides`. The topic must be in the same account and region, with a confirmed subscription. The same command with `AlarmTopicArn=` switches the alarms off. The root brokers' own refusals stay in each machine's journal, so no alarm sees them.

## AWS IAM

### One deploy role per deployment

- Each deployment has its own GitHub OIDC role — `github-actions-{canopy-web,ace-web,connect-labs}-deploy` — generated by `deploy/aws/deploy_roles.py`, trusting exactly one repo and scoped to its own stack, secrets prefix, ECR repo, target group and log groups. The workflow assumes it through the `AWS_ROLE_ARN` secret.
- `deploy_roles.py` is applied **by hand** (`aws iam put-role-policy` / `update-assume-role-policy`); an edit there is not live until someone runs them. It includes the preflight's own grants (`iam:SimulatePrincipalPolicy`, `cloudformation:ListChangeSets`).
- Don't grant anything to the legacy shared `github-actions-labs-deploy` role: a stray consumer should fail with a named AccessDenied.
- **canopy-web's role must trust the IMMUTABLE OIDC subject, main only:** `repo:dimagi-internal@272902307/canopy-web@1193139337:ref:refs/heads/main`. The name-based form silently fails `AssumeRoleWithWebIdentity`. ace-web and connect-labs use the name-based form. Check with `gh api repos/dimagi-internal/<repo>/actions/oidc/customization/sub`.

### The shared task-execution role is scoped

`labs-jj-ecs-task-execution-role` is shared by every container in every labs app. It reads secrets only through scoped inline policies on four prefixes — `labs-jj-*`, `canopy-web/*`, `ace-web/*`, `labs/*` (`labs/SENTRY_DSN` is the one `labs-jj-*` does not match; connect-labs' Sentry needs it) — plus three named umami ARNs. Don't attach the AWS-managed `SecretsManagerReadWrite` (or any `secretsmanager:*` on `*`) to it — that lets any container read, overwrite or delete every secret in the account. Unprefixed secrets outside those four prefixes are referenced by ARN by ace-web and connect-labs; don't rename them.

### canopy-web's own task role

canopy-web runs as `canopy-web-task-role` (`deploy/aws/canopy-web-task-role.cfn.yaml`), canopy-web's alone. Don't put canopy's grants back on `labs-jj-ecs-task-role`: every labs container shares it, so connect-labs and ace-web could then send as canopy.dimagi.com, read inbound mail, and drive any agent's cloud capability. Every grant keeps one owner: the role stack owns the role, ECS Exec (`ssmmessages`) and an identity grant on the attachments bucket; `canopy-email` (`canopy-ses-send`) and `canopy-mail` (`canopy-mail`) attach their policies through `TaskRoleName`, a comma-separated list; each capability stack attaches `BrokerPolicy` through `BrokerRoleName`; each runner fleet's stack (`runner/ec2/fleet.cfn.yaml`) attaches `ScalerPolicy` — size and protect that one group — through `CanopyTaskRoleName`; the attachments bucket policy names the canopy-web stack's `TaskRoleArn`. The role also holds `bedrock:InvokeModel` for embeddings (`apps/contacts/embeddings.py`). The code's AWS calls are exactly those (`apps/common/email.py`, `apps/mail/ses.py`, `apps/canopy_sessions/attachment_storage.py`, `apps/capabilities/aws.py`, `apps/harness/fleets.py`, `apps/contacts/embeddings.py`); secrets and logs are the execution role's. `tests/test_task_role_stack.py` pins the stacks and the deploy role's `PassOwnTaskRoleToEcs`.

The shared role holds none of canopy's grants, and canopy-web's deploy role cannot pass it to canopy-web (`PassSharedTaskRolesToEcs` omits it). Verify the role from inside the running task over ECS Exec (`aws ecs execute-command`, needs a labs admin login): a notification email arrives (SES send); a workspace mail domain receives and an agent replies (inbound bucket + tenant send); a chat attachment uploads and downloads; a capability lease reaches `ready`, execs and releases.

A grant canopy needs goes into the role stack, or into the owning stack's `TaskRoleName` / `BrokerRoleName` — never onto the shared role. A new capability stack is deployed with `BrokerRoleName=canopy-web-task-role`.

## CI and merging

CI (`.github/workflows/ci.yml`) runs on every PR and in the merge queue; a push to `main` runs only the jobs that save the migrated test and e2e DBs to main's cache (no tests) (main moves only through the queue, so the pushed commit is the one the queue already passed). Required check: **Backend tests**, one gate over every suite: backend, migrations, the in-repo packages, frontend and the browser specs (queue only; a flaky test does not fail it → `docs/architecture/testing.md` § Browser suite). On a PR it passes on `PR fast checks` (which also verifies `frontend/src/api/generated.ts` is fresh and the `dimagi-canopy`, `canopy-ui` and `canopy-client` version bumps) and `PR frontend checks`.

The full suites run once, in the merge queue, sharded so no job sets the wait alone (`.github/workflows/ci.yml` lists the jobs), leaving out what the change cannot break; the whole suite runs on `main` every night (`docs/architecture/testing.md` § CI). On a PR the required check is a gate over the quick PR-only jobs: `PR fast checks` (ruff, migrations in sync, `generated.ts`, the source-walking ratchets, the backend test files the PR changed and those about the code it changed, the suites of the runner and package folders it changed, the docs' own checks, and for a changed doc the tests that read it), a runner broker on a real systemd when the PR changes one, the runner on real Windows when the PR changes its code, and `PR frontend checks` (`tsc -b` and `vitest related` on the PR's changed frontend files; the whole vitest suite when `package.json`, the lockfile or a vite/ts config changed; the design-token ratchet always). The gate itself, there and in the queue, asks for the review of a changed access rule → `docs/architecture/roles.md`. A queue failure ejects the PR and rebuilds every entry behind it, so whatever a PR can fail on its own belongs in these jobs.

Tests marked `nightly` (the exhaustive access walks) are left out of the queue and run every night in `.github/workflows/nightly-walks.yml`, which keeps one open issue (label `nightly-walks`) while they fail. The queue's backend shards print every test over 5 seconds, so a shard that runs long names its cause.

### Every PR: arm auto-merge, no strategy flag

```bash
gh pr merge <n> --auto                          # arm it — main moves constantly
gh pr view <n> --json autoMergeRequest          # confirm it took (non-null)
```

- **Never pass `--squash` or any strategy flag.** The merge queue owns the strategy; `gh` answers a strategy flag with `! The merge strategy for main is set by the merge queue`, which reads like a warning but leaves auto-merge **unarmed**.
- The queue tests your branch **merged with `main`**, so it can fail on things your PR alone never shows, including someone else's flaky test. **A queue failure ejects the PR and disarms auto-merge.** Symptom: your checks green, `mergeStateStatus: CLEAN`, PR still open, `autoMergeRequest: null`. Fix: confirm the failure isn't yours (`gh run view <queue-run> --log-failed`; the queue branch is `gh-readonly-queue/main/pr-<n>-<sha>`), then re-arm with `gh pr merge <n> --auto`.
- **The queue merges the commit it queued.** One pushed after that, or seconds before it, is left out and GitHub says nothing: four PRs reached `main` without their last commit in December 2026. So `Backend tests`, in the queue, compares each entry with the newest commit of its branch (`in_the_queue` in `scripts/access_review.py`) and fails when they differ, naming the commit; queue the PR again. It compares what the two hold, not their SHAs: the queue squashes, and GitHub records nowhere which commit it took. So a branch only brought up to date with `main` passes. When GitHub does not answer, after three tries, a PR that changes no access rule is let through with a warning on the run, and one that does is refused. **What is left:** while GitHub is silent, a lost commit still merges with only that warning, even a lost commit that changes an access rule; and a commit pushed after that job ran, which is seconds before the merge for the first entry in the queue and longer for one waiting on those in front of it. So push, then queue, and don't push to a queued PR.

### Branch protection: one ruleset

All protection lives in the `main protection` **ruleset**: requires a PR, the `Backend tests` check, the merge queue, and blocks deletion/force-push. There is no classic branch protection — don't add any (two sources of `strict` contradict, and the stricter silently wins).

- Merge queue parameters: `SQUASH`, 3 entries built at once and up to 5 merged together, no minimum wait. Grouping is `ALLGREEN`: every entry needs its own green run, and one that fails leaves the queue at once, so those behind it are tested again without it. Don't set it back to `HEADGREEN`: that keeps a failed entry in place, and good PRs behind it fail on its fault. Nor would each PR's own newest commit then be asked for: a run asks about its own entry only.
- `strict_required_status_checks_policy` is **off** on purpose: the queue already re-tests the merged result. Don't turn it back on.
- A `merge_queue` rule requires an organisation-owned repo (a personal-account repo rejects the rule type with a bare 422).
