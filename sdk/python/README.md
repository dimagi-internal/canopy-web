# dimagi-canopy — the canopy SDK for Python

The Python half of the canopy SDK: what a site needs to embed a canopy agent
and let it act **as the site's visitor**, and what canopy itself uses on the
other end of the same wire.

| Package | Where | What |
|---|---|---|
| `canopy-client` | npm | layer 1 — framework-free browser transport |
| `canopy-ui` | npm | the shared React kit (chat, presence, shell) |
| **`dimagi-canopy`** | this directory | the server-side contract: host + canopy halves |

All three implement **host grant contract v1** (`canopy_sdk.contract.CONTRACT_VERSION == "1"`).

- **Import name: `canopy_sdk` — fixed.** The distribution name (`dimagi-canopy`)
  may still change before it is published to an index. A rename will only ever
  touch your requirements line, never your code.
- Not `canopy-sdk`: that PyPI name belongs to an unrelated project — the same
  lesson as the `@canopy` npm scope.

## Install

Until it is on an index, install from a release tag (each version bump that
reaches `main` is tagged `dimagi-canopy-v<version>` and gets a GitHub Release
with the sdist and wheel attached):

```
# requirements.txt / pyproject — from the tag
dimagi-canopy @ git+https://github.com/dimagi-internal/canopy-web@dimagi-canopy-v0.58.0#subdirectory=sdk/python

# or from the Release's wheel
dimagi-canopy @ https://github.com/dimagi-internal/canopy-web/releases/download/dimagi-canopy-v0.58.0/dimagi_canopy-0.58.0-py3-none-any.whl
```

Add the `django` extra (`dimagi-canopy[django] @ ...`) for `canopy_sdk.django`,
and the `ondemand` extra (boto3 + redis) for `canopy_sdk.ondemand`.
The core needs only PyJWT + `cryptography`; outbound fetches use the standard
library, address-pinned.

## What is in it

| Module | For | Key names |
|---|---|---|
| `canopy_sdk.contract` | both sides | `CONTRACT_VERSION`, `AGENT_CLAIM`, `WORKSPACE_CLAIM`, `ID_JAG_TYP`, `JWT_BEARER_GRANT`, `CLIENT_ASSERTION_TYPE`, lifetime caps, `ASSERTION_ALGORITHMS`, `GRANT_ALGORITHMS`, `jwk_thumbprint`, `ath`, `metadata_url`, `normalize_htu` |
| `canopy_sdk.host` | a host site | `HostConfig`, `sign_visitor_assertion`, `issue_id_jag`, `arrival_payload`, `mint_contact_token`, `PageRegistry`, `PageTokens`, `GrantHandler`, `ResourceVerifier`, `DPoPGate`, `verify_execution` → `Execution` (`sensitive_clearance`, `sub`), `verify_view` → `View`, `verify_subject` → `Subject`, `ProbeIdentity`, `ProbeHandler`, `authorization_server_metadata`, `protected_resource_metadata` |
| `canopy_sdk.consumer` | canopy | `verify_visitor_assertion`, `check_id_jag`, `ClientCredentials`, `client_assertion`, `execution_statement`, `view_statement`, `dpop_proof`, `request_token`, `parse_token_response`, `redeem_id_jag` |
| `canopy_sdk.site_agents` | both sides | the site agents API: `fetch_site_agents` → `SiteAgents` (`agent(slug)`, `site_settings_url`, `SiteAgent` + `problem_links` of `AgentProblem`, `AgentCapability`, `RunnerFlag`), `SiteAgentsError` (`code`, `status`), `request_assertion`, `verify_site_agents`; canopy's `verify_request`, `sign_site_agents`, `content_version` |
| `canopy_sdk.site` | both sides | the site's needs (`site.json`): `site_document`, `sign_site_document`; canopy's `verify_site_document` → `SiteNeeds` (`site`: `SiteFacts`; `surfaces`: `SiteSurface`), `site_document_url`, `WELL_KNOWN_PATH` |
| `canopy_sdk.resources` | both sides | links to results a host keeps: `resource_link`, `validate_link(s)`, `check_scheme`, `check_id_length`, `id_of`, `RESERVED_SCHEMES`, `MIME_TYPES`; "it changed": `notify_updated`, `updated_notification`, canopy's `verify_updated_notification`, `UPDATED_PATH`; see [Host-held results](#host-held-results-return-facts--a-link) |
| `canopy_sdk.contacts` | both sides | a host as the system of record for its people: `update_token`, `erase_token`, `check_item`, `check_record_uri`, `check_profile`, canopy's `verify_update` / `verify_erase`, `UPDATE_PATH`, `ERASE_PATH`; the host's client is `canopy_sdk.host.contacts` (`update_contacts`, `erase_contacts`); see [Your people: you are the system of record](#your-people-you-are-the-system-of-record) |
| `canopy_sdk.usage` | both sides | what your visitors spent with canopy's agents: `read_token`, `check_query`, canopy's `verify_read`, `SUMMARY_PATH`, `RECORDS_PATH`; the host's client is `canopy_sdk.host.usage` (`usage_summary`, `usage_records`); see [What your visitors spent](#what-your-visitors-spent) |
| `canopy_sdk.claude` | both sides | Anthropic's Messages API through canopy, for a site a canopy superuser authorized: `client_options(config)` for `anthropic.Anthropic` / `AsyncAnthropic`, `SiteCredentials`, `access_token`, `base_url`, canopy's `verify_token` |
| `canopy_sdk.stores` | a host | `JtiStore` (also the DPoP replay cache), `TokenStore`, `IssuedToken`, in-memory implementations |
| `canopy_sdk.fetch` | a host | SSRF-safe `get_json` / `get_text` / `post_form` (https only, vetted + pinned addresses, no redirects, bounded) |
| `canopy_sdk.django` | a Django host | settings (`CANOPY_HOST`), views, models + migrations, the DPoP ASGI gate, `execution.verify_execution(request)`, `execution.verify_view(request, uri=, subject=)`, `execution.verify_subject(request, rpc=)`, `site_agents.current()` / `last_error()` / `refresh()`, `canopy/site.json`, `{% canopy_panel %}` |
| `canopy_sdk.agent_tasks` | anything that calls an agent | `AgentTasks` (`create`, `get(id, wait_s=)`, `wait`, `cancel`, `run` → the result), `AgentTaskError` (`status`, `detail`, `errors`), `AgentTaskFailed`, `AgentTaskTimeout`; see [Agent tasks](#agent-tasks-call-an-agent-get-a-structured-result) |
| `canopy_sdk.ondemand` | a site that runs a dedicated capability | `OnDemandInstance`, `EphemeralInstance`, `run_command`, `send_command`, `Lease`, `JobStore`, `Job`, `assets.asset_path`; see [On-demand capabilities](#on-demand-capabilities). A server that sleeps until somebody opens it: `WakeOnVisit`; see [Wake on visit](#wake-on-visit) |
| `canopy_sdk.conformance` | anyone | `check_metadata`, `check_jwks`, `check_client`, `check_grant`, `check_mcp`, `run`; the live grant: `request_probe`, `check_live_grant`, `check_probe_tool`, `check_out_of_scope_refused`, `check_requires_dpop`, `run_live`; pytest fixtures |

## A Django host in five steps

```python
# settings.py
INSTALLED_APPS += ["canopy_sdk.django"]          # app label: canopy_host
MIDDLEWARE += ["canopy_sdk.django.middleware.CanopyPageTokenMiddleware"]  # optional
CANOPY_HOST = {
    "SIGNING_KEY": env("CANOPY_SIGNING_KEY"),     # Ed25519 or P-256 PEM — never RSA/HMAC
    "CANOPY_BASE_URL": "https://canopy.dimagi.com",
    "APP_NAME": "connect-labs",                   # your host-site name in canopy
    "WORKSPACE": "connect",                       # the canopy workspace it is registered in
    "AGENT_SLUG": "ace",                          # the default agent
    # The grant: all four present turns it on.
    "CLIENT_ID": "https://canopy.dimagi.com/oauth/client.json",
    "ISSUER": "https://labs.connect.dimagi.com",
    "RESOURCE": "https://labs.connect.dimagi.com/mcp/",
    "TOKEN_ENDPOINT": "https://labs.connect.dimagi.com/o/token/",
    "SCOPE_TOOLS": {"marketplace:read": ["marketplace_orgs_get", "marketplace_rounds_list"]},
    "PAGE_SCOPES": {"marketplace:network": ["marketplace:read"]},   # URL name -> scopes
    "USER_CLAIMS": "myapp.canopy.user_claims",    # vouch for email_verified on purpose
}
```

```python
# urls.py
from canopy_sdk.django import views as canopy_views
from canopy_sdk.django.views import jwt_bearer_view
from oauth2_provider.views import TokenView       # if you already run django-oauth-toolkit

urlpatterns += [
    path("canopy/", include("canopy_sdk.django.urls")),   # jwks.json, site.json, panel-token/, token/
    # so canopy finds site.json from your address alone (registration by address):
    path(".well-known/canopy-site.json", canopy_views.site_document),
    path("o/token/", jwt_bearer_view(TokenView.as_view())),  # jwt-bearer here, the rest to DOT
]
```

```python
# asgi.py — in front of your MCP app
from canopy_sdk.django.asgi import dpop_gate
from canopy_sdk.host import presented_dpop_jkt
mcp_app = dpop_gate(mcp_app)

# The gate is safe to install unconditionally: while the grant is off a DPoP
# request is refused 401 invalid_dpop_proof and everything else passes through.

# ...and in your MCP bearer-token verifier, after your own PATs/OAuth tokens
# (None while the grant is off; never raises for configuration):
from canopy_sdk.django.asgi import resolve_delegated
principal = resolve_delegated(raw_token, presented_dpop_jkt.get())
if principal:            # a delegated token: run AS principal.subject,
    ...                  # limited to principal.allowed_tools (principal.filter_tools(tools))
```

```django
{# the page #}
{% load canopy_host %}
{% canopy_panel resource="labs-marketplace://orgs" backing_tool="marketplace_orgs_get" visible_ids=slugs %}
```

**A page that changes what it shows without reloading** tells the agent through
`window.canopyHost` (0.5.0), available once the panel has rendered and announced
by a `canopy:ready` event on `document`:

```js
function share(host) {
  host.updatePageState({ visible_ids: ["10::asha"], filters: { run_id: 70, worker: "10::asha" } });
}
if (window.canopyHost) share(window.canopyHost);
else document.addEventListener("canopy:ready", (e) => share(e.detail), { once: true });
```

`updatePageState` merges into the declared state (canopy replaces state on every
push) and keeps `resource` and `backing_tool` as the server rendered them.
`canopyHost.widget` is the widget, for the rest of its API.

The conversation open in the panel (0.22.1): `canopyHost.session()` is `{id, resource,
private}` or `null`, and every change is announced as `canopy:session` on `document`
(`event.detail`). `resource` is the page it was started on, as canopy recorded it. Never
its title or words — a pointer, to keep and reopen with `canopyHost.openSession(id)`,
which canopy opens as the visitor under its own session ACL (canopy-web's embedding
guide §5e).

### `CANOPY_HOST` as a callable

When the values derive from settings a later module overrides (a public URL per
environment) or that tests override one at a time, make `CANOPY_HOST` a
callable — resolved on every read — instead of a dict:

```python
def canopy_host():
    from django.conf import settings
    public = settings.PUBLIC_URL.rstrip("/")
    return {"SIGNING_KEY": settings.CANOPY_SIGNING_KEY, "ISSUER": public,
            "RESOURCE": f"{public}/mcp/", "TOKEN_ENDPOINT": f"{public}/o/token/", ...}

CANOPY_HOST = canopy_host          # or the dotted path "myapp.canopy.canopy_host"
```

A plain dict still works. Prefer a callable to a custom `Mapping`: Django's
debug page masks secrets only inside a real dict, and shows a callable by name.

The panel mints at `PANEL_TOKEN_URL` (a literal), else `reverse(PANEL_TOKEN_URL_NAME)`
(a URL name of your own, e.g. `"labs:canopy_token"`), else the SDK's
`canopy_host:panel_token`.

### Which page is the visitor on? Two modes, one API

A page grants scopes only if it is in `PAGE_SCOPES`, and the registry — not the
browser — decides which. And only when the panel asks: `panel_token` adds the
ID-JAG only to a mint whose JSON body is `{"grant": true}`, which canopy's panel
sends once the person has sent a message in it — never on page load. What differs is how a mint names its page;
`registry.scopes_for(value, user_id)` (`canopy_sdk.host.PageRegistry` /
`PageTokens`, or `canopy_sdk.django.conf.page_scopes(value, user)`) answers
either way.

| `PAGE_MODE` | For | The mint's `?page=` is | Class |
|---|---|---|---|
| `"signed"` (default) | a server-rendered page | a token the server signed over the route's URL name and the user, rendered into the page by `{% canopy_panel %}` | `PageTokens` |
| `"key"` | a single-page app | a page KEY the browser names (`"opp-workbench"`), or its path when `PAGE_PATTERNS` maps key → regex | `PageRegistry` |

Why key mode is safe without a signature — the server of an SPA never renders
a route, so a signature would only sign whatever the browser asked for:

- a page key can only **select** among scopes the host registered; an unknown
  key gets no grant, and scopes the browser sends are never read;
- key mode is **read-only by default**: a scope not ending in `:read` is refused
  at construction unless listed in `WRITABLE_SCOPES` on purpose;
- the delegated token runs **as the visitor**, so every tool still applies the
  visitor's own ACL.

A browser naming the wrong page picks among read-only views of its own data.

```python
CANOPY_HOST = {..., "PAGE_MODE": "key",
               "PAGE_SCOPES": {"opp-workbench": ["opps:read"]},
               "PAGE_PATTERNS": {"opp-workbench": r"/w/[^/]+/opps/[^/]+/?"}}  # optional
# the SPA: canopy.init({tokenUrl: () => `/canopy/panel-token/?page=${key}`, ...})
```

### A page that chooses its own agent (and runner requirements)

One site, several agents: connect-labs offers ACE on the marketplace and
`labsdata` — on sensitive-data runners only — on its data pages. `AGENT_SLUG` and `RUNNER_REQUIREMENTS`
stay the site-wide defaults; a page overrides them for itself:

```python
# a view (signed mode)
ctx = panel_context(request, resource="labs-data://visits", agent="labsdata",
                    runner_requirements=["sensitive_data"], panel={"mode": "docked", "width": 560})
```
```django
{% canopy_panel resource="labs-data://visits" agent="labsdata" runner_requirements=sensitive_data panel=wide %}
```

- The choice is **signed into the page token** beside the route, so the browser
  cannot keep the page's scopes and swap its agent. A tampered token is no page
  at all: default agent, no scopes, no grant.
- The mint signs it into the visitor assertion as `canopy_agent`, and canopy
  **binds** the token to it: the widget offers only that agent, no other agent's
  conversation can be started, listed, opened or sent into with that token, and
  the host grant it redeems is usable by that agent's turns and Views only.
- `runner_requirements` **add to** `RUNNER_REQUIREMENTS` — a page raises the floor,
  never lowers it. To keep `sensitive_data` off the rest of the site, take it out of
  `RUNNER_REQUIREMENTS` and name it on the pages that need it.
- The agent must be on the host site's allow-list in canopy; an arrival
  bound to any other agent is refused.
- A page that grants no scopes may still choose its agent; it gets a page token
  for that alone.
- **Key mode** cannot sign a browser-named page, so the choice lives in config:
  `"PAGE_AGENTS": {"opp-data": {"agent": "labsdata", "runner_requirements": ["sensitive_data"]}}`
  (keys must be in `PAGE_SCOPES`). `panel_context(agent=...)` raises in key mode.
- `panel=` overrides `PANEL` key by key for one render: `mode`, `launcher_label`,
  `theme`, `width`, `open`, `target` (a CSS selector, for `mode: "inline"`),
  `expandable`, `initial_display` (`"normal"` | `"expanded"`). Keys you leave
  unset keep the widget's defaults.

Without Django: `arrival_payload(config, sub, scopes=..., agent_slug="labsdata",
bind_agent=True, runner_requirements=["sensitive_data"])`, and `PageTokens.issue(route, uid,
agent=..., runner_requirements=...)` / `registry.page(value, uid)` (a `Page`:
`scopes`, `agent`, `runner_requirements`).

`mint_contact_token` returns canopy's whole response — `token`, `expires_at`,
`kind` (`"user"` or `"contact"`), `host_grant`, … — so a host that routes on
`kind` needs no client of its own.

Then `migrate`, merge `canopy_sdk.host.authorization_server_metadata(config, your_doc)`
into your RFC 8414 document (and `protected_resource_metadata` into RFC 9728), and
run the conformance checks below.

Without Django, the same pieces are plain objects: build a `HostConfig`, sign
with `arrival_payload`, serve `GrantHandler(...).handle(form, dpop_header)` from
your token endpoint, and wrap your MCP ASGI app in `DPoPGate(app, verifier)`.
Provide a `JtiStore` and `TokenStore` shared across workers that **fail closed**.

**canopy-web is a host too.** Nothing assumes the host is not canopy:
issuer, resource, client id and every URL are configuration. canopy-web mounts
`HostConfig`, `GrantHandler`, `ResourceVerifier`, `DPoPGate` and the
`canopy_sdk.django` stores in-process so agents on canopy's own pages call its
OWN MCP (`/api/mcp/`) as the visitor — see canopy-web `apps/host_grants/self_host.py`
and `docs/architecture/embedding-a-canopy-agent.md`.

## On-demand capabilities

`canopy_sdk.ondemand` (the `ondemand` extra) runs a **dedicated capability** — an
Android emulator, a simulation model, anything too heavy or too stateful for the
web tier — on its own EC2 instance that is **stopped while idle** and started by
its consumer when needed. It was extracted from ace-web's cloud mobile runner.
The instance is never terminated: every idle path only stops it, so its disk
(and anything the AMI baked) survives between uses.

### The capability contract

A capability is a name (`emod`, `ace-mobile`: lowercase, digits, hyphens) shared
by the stack, the AMI and the consumer. Given `<capability>`:

| Piece | Who provides it | Contract |
|---|---|---|
| **Ready file** `/run/<capability>/ready` | the AMI | created once the capability can take work; `ensure_running` polls for it over SSM (override with `OnDemandInstance(ready_file=...)`) |
| **Activity marker** `/var/run/<capability>/last-activity` | the consumer | `OnDemandInstance.touch()` updates its mtime over SSM; `ensure_running` touches it, and a consumer doing long work should touch it periodically |
| **Watchdog** `idle-shutdown.sh` + `ondemand-idle-shutdown.service` / `.timer` | the AMI, from this package | every 60 s, halts the box once the marker is older than `IDLE_SECONDS` (default 3600). A missing marker is "not idle yet" (`/var/run` is tmpfs, so every boot starts without one). Install the script as `/usr/local/bin/ondemand-idle-shutdown`, both units under `/etc/systemd/system/`, enable the timer, and write `/etc/default/ondemand-idle-shutdown` with `CAPABILITY=<capability>` (and optionally `IDLE_SECONDS`, `ACTIVITY_FILE`) |
| **SSM agent** | the AMI | all access is SSM: the security group has no inbound rule and there is no SSH key |
| **Stack** `ondemand-capability.cfn.yaml` | the capability's owner | one stack per capability, below |

Idle shutdown has three layers: the consumer's own `stop()`, the in-VM watchdog
(a halt becomes a stop because the launch template sets
`InstanceInitiatedShutdownBehavior: stop`), and a CloudWatch alarm that stops the
instance after `IdleStopMinutes` (default 60) minutes of max CPU below 5 %,
matching the watchdog's 3600 s default.

The assets ship inside the wheel; get their paths with
`canopy_sdk.ondemand.assets.asset_path(name)`, e.g. to copy them into a Packer
build:

```python
from canopy_sdk.ondemand.assets import asset_path
asset_path("idle-shutdown.sh")              # also: ondemand-idle-shutdown.service / .timer
asset_path("ondemand-capability.cfn.yaml")
```

### The CloudFormation template

```
aws cloudformation deploy --stack-name ondemand-<capability> \
  --template-file "$(python -c 'from canopy_sdk.ondemand.assets import asset_path; print(asset_path("ondemand-capability.cfn.yaml"))')" \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Capability=<capability> OwnerTag=<team> AmiId=ami-... \
    InstanceType=m8i.xlarge VpcId=vpc-... SubnetId=subnet-... ConsumerTaskRoleName=<role>
```

| Parameter | Default | |
|---|---|---|
| `Capability` | — | the capability name; tags the instance (`capability`) and names every resource `ondemand-<capability>-…` |
| `OwnerTag` | — | the `owner` tag on every resource |
| `AmiId` | — | the capability's AMI (SSM agent, watchdog, ready file); root volume at `/dev/sda1` (Ubuntu HVM) |
| `InstanceType` | — | nested virtualization needs an m8i/c8i/r8i-class type |
| `VpcId`, `SubnetId` | — | the subnet needs outbound 443 for SSM and S3 |
| `ConsumerTaskRoleName` | — | the consumer's existing role (e.g. its ECS task role); the stack attaches `ConsumerPolicy` to it and does not own it |
| `UserData` | `""` | base64 user data for the launch template |
| `NestedVirtualization` | `"false"` | `"true"` adds `CpuOptions.NestedVirtualization: enabled` (KVM in the instance) |
| `RootVolumeGb` | `30` | encrypted gp3 root volume |
| `RootVolumeIops` | `""` | gp3 provisioned IOPS, 3000–80000; empty or `0` = unset (gp3 baseline 3000) |
| `RootVolumeThroughput` | `""` | gp3 throughput in MiB/s, 125–2000; empty or `0` = unset (baseline 125). Above 750 needs more IOPS (≤ 0.25 MiB/s per IOPS) |
| `RootVolumeInitializationRate` | `""` | EBS volume initialization rate, MiB/s, 100–300: pulls the AMI snapshot into a fresh volume at that rate instead of lazily on first read (billed per GiB). Empty or `0` = unset. Pays most in ephemeral mode, where every lease starts from a cold volume |

Resources: an egress-only security group (443, DNS); an instance role with
`AmazonSSMManagedInstanceCore` plus get/put on the artifacts bucket, and its
instance profile; a launch template (IMDSv2 only, encrypted gp3, detailed
monitoring, stop on shutdown); the instance (pinned to the launch template's
latest version number, so a launch-template edit replaces it with a new id); an
artifacts bucket (only `requests/` and `results/` expire, after 7 days); `IdleStopAlarm`; and `ConsumerPolicy`, which grants the consumer
`ec2:StartInstances` / `StopInstances` and `ssm:SendCommand` only on instances
tagged `capability=<capability>` (plus the `AWS-RunShellScript` document, the
read-only `ec2:DescribeInstances` / `ec2:DescribeInstanceStatus` and
`ssm:GetCommandInvocation`, read on the bucket, and put under `requests/`).

**Deleting the stack does not delete the runner.** The instance, the artifacts
bucket, and what the instance depends on to keep working — its security group,
instance role and instance profile — are all `Retain`, so a stack delete leaves
a working, stoppable instance behind (and completes, rather than failing on a
security group still attached to it). Removing the runner for good means
terminating the instance, then deleting those four resources and the bucket by
hand. The launch template, alarm and `ConsumerPolicy` go with the stack.

Outputs: **`InstanceId`** and **`ArtifactsBucketName`** — the consumer's settings.

### Ephemeral mode (`Mode=ephemeral`)

The same template with `Mode=ephemeral` creates **no instance**: a launch template a
broker launches one fresh instance from per lease (`EphemeralInstance.launch`, with
`ClientToken=<lease id>` so a retry never starts a second one) and terminates after.
canopy-web's cloud capabilities are the broker; the whole contract — parameters
(`Owner`, `BrokerRoleName`, `ExecAllow`, `MaxInstanceLifetimeSeconds`; `AmiId`,
`ConsumerTaskRoleName`, `IdleStopMinutes` unused), the outputs, the SSM AMI parameter
`/canopy/capabilities/<Owner>/<Capability>/ami`, the broker and instance-role scopes, and
what the image must do — is `docs/architecture/capabilities.md` in canopy-web. In short,
the stack guards itself: the instance role reaches only its own `vm/${aws:userid}/` prefix
and is denied `ssm:GetParameter*` (no `AmazonSSMManagedInstanceCore`); the broker may send
only the stack's exec document, which runs an argv only if argv[0] is on `ExecAllow`; and a
stack-owned Lambda terminates any of the capability's instances older than
`MaxInstanceLifetimeSeconds`, every 5 minutes. There is no idle alarm in this mode (an
alarm names one instance); a halt terminates the instance.

```python
from canopy_sdk.ondemand import TAG_BROKER, EphemeralInstance

vm = EphemeralInstance(region="us-east-1", launch_template_id="lt-…",
                       capability="android-emulator", owner="ace")
iid = vm.launch(lease_id=lease_id, user_data={"lease_id": lease_id, "params": {}, ...},
                tags={TAG_BROKER: "canopy.dimagi.com"})
base = f"vm/{instance_role_id}:{iid}/lease/{lease_id}"          # the machine's own prefix
cid = vm.run_document_async(iid, exec_document, {
    "Argv": [b64_nul_terminated_argv], "LeaseId": [lease_id],
    "LeaseIn": [f"s3://{bucket}/{base}/in/"], "LeaseOut": [f"s3://{bucket}/{base}/out/"],
    "ExecutionTimeout": ["300"]}, timeout_s=300, output_bucket=bucket,
    output_prefix=f"{base}/exec", document_version="$LATEST")
vm.invocation(cid, iid)            # read back from SSM, from any process
vm.list_tagged()                   # every live instance of this capability + owner
vm.terminate(iid)
```

### Consumer usage

```python
import redis
from canopy_sdk.ondemand import JobStore, Lease, OnDemandInstance, SSMFailure

r = redis.Redis.from_url(REDIS_URL, decode_responses=True)   # decode_responses is required
box = OnDemandInstance(INSTANCE_ID, "us-east-1", "emod")     # InstanceId output, region, capability
lease, jobs = Lease(r, "emod"), JobStore(r, "emod")

job = jobs.create("simulate", owner=user_id)
# ...then, in a worker (thread, Celery task):
if not lease.acquire_wait(owner=job.job_id, timeout_s=300):
    jobs.fail(job.job_id, "runner busy", code="busy")
else:
    try:
        running = box.ensure_running()        # starts a stopped box; waits for the ready file
        result = box.run(["/opt/emod/run.sh --config /tmp/cfg.json"], timeout_s=1800)
        box.touch()                           # keep the watchdog from halting it mid-session
        jobs.complete(job.job_id, {"stdout": result.stdout, "cold": running.cold})
    except SSMFailure as e:
        jobs.fail(job.job_id, str(e), code="ssm")
    finally:
        lease.release(job.job_id)
```

`box.status()` reports the EC2 state and, while running, seconds since the last
touch; `box.stop()` stops it now rather than waiting for the watchdog.

### Wake on visit

For a server **people open**, or one another service calls, that is idle most of the day. One stack per server (the
**waker**: a Lambda function, a small table, an alarm; under $1 a month) stops it when nobody is using it and starts
it when somebody comes. The server can be a stoppable EC2 instance or an ECS service of 0 or 1 tasks. Its own stack
stays as it is, and deleting the waker's stack leaves it on its old route.

```bash
python -m canopy_sdk.ondemand wake-on-visit > waker.yaml
aws cloudformation deploy --stack-name demo-waker --template-file waker.yaml --capabilities CAPABILITY_IAM \
  --parameter-overrides Name=demo Owner=me Title="The demo" InstanceId=i-... \
    ListenerArn=... TargetGroupArn=... RulePriority=24 Paths='/demo,/demo/*'   # its own rule is 25
```

- **While it is awake** the waker's listener rule matches nothing, and requests go to the server as before.
- **While it sleeps** the rule takes the path. A person gets a page that starts the server, says how long that takes
  (measured at each start) and takes them on once the server is healthy. If they were sending a form, it offers to
  send it again. A program gets a `503` in JSON.
- **It sleeps** after `IdleMinutes` with fewer than `MinRequests` requests. The meter is the load balancer's own
  count, which leaves out health checks. Without a load balancer, name a metric that counts real requests
  (`MetricNamespace`, `MetricName`), such as a log metric filter.
- **Crawlers don't wake it.** Fetching any URL, as a crawler or a link preview does, only returns the page. The wake
  is a separate `POST` that the page's script sends once the page is visible, and named bots are refused that too.
- **It fails awake.** If the waker can't read the meter or change the rule, it does not stop the server. The alarm
  (`AlarmTopicArn`) fires then, and when a server is not ready `StartTimeoutMinutes` after starting.

Before turning it on, in this order:

1. **The server must come back by itself** after a stop and start, every service and every mount. Try it on a copy.
2. **The target group's health check must mean "ready for people"**, not "nginx is up": it decides when visitors are
   let through. For an ECS service without a load balancer that is the container's health check.
3. **Deploy with `SleepEnabled=false`** (the default). It then stops nothing, and logs `would_sleep` in each minute
   it would have been asleep. Check that against real use: a wrong metric name reads as "nobody is here".
4. Set `SleepEnabled=true`.

Programs that need the server hold it awake. Give their role in `CallerRoleNames`:

```python
from canopy_sdk.ondemand import WakeOnVisit

demo = WakeOnVisit("demo-waker", "us-east-1")
with demo.held("nightly-check", minutes=60):   # starts it, waits until ready, lets go at the end
    check()
demo.wake(by="labs")                           # or only start it: returns at once, with state and usual_s
```

A shell script does the same with `aws lambda invoke --function-name demo-waker --payload
'{"action": "hold", "by": "deploy-123", "minutes": 60}'`, then `{"action": "status"}` until `ready`, then `release`.
A hold ends by itself after its minutes, so a script that dies can't keep the server on.

To know: somebody saving from a page left open past the idle time gets an error, and must reload. Stopping an
instance empties its memory and `/tmp`, and a public address that is not an Elastic IP changes.

## Conformance

```python
from canopy_sdk import conformance
report = conformance.run(
    "https://labs.example.org", "https://labs.example.org/mcp/",
    jwks_url="https://labs.example.org/labs/canopy/jwks.json",
    id_jag=test_id_jag, credentials=client_the_host_accepts,   # optional: grant + MCP round trip
)
print(report); report.raise_for_failures()
```

Without the host's signing key there is no ID-JAG to redeem, but whoever holds
canopy's CLIENT keys can still prove the host accepts canopy as its client:

```python
report = conformance.check_client(issuer, resource, credentials=canopy_client_credentials)
# client_accepted: invalid_grant for a throwaway-signed ID-JAG = the client got through
```

That is what canopy-web's **Host sites → Test connection** runs, beside
`check_metadata` and `check_jwks`, from canopy's own server.

Network is used only inside those calls, through replaceable transports. For
your own CI, opt in to the fixtures with `-p` — on the command line or in
`addopts`:

```toml
# pyproject.toml
[tool.pytest.ini_options]
addopts = "-p canopy_sdk.conformance.pytest_plugin"
# fixtures: canopy_client, canopy_client_documents, canopy_redeem, canopy_mcp_headers,
#           canopy_live (skipped unless --canopy-issuer / --canopy-resource are given)
```

(`pytest -p canopy_sdk.conformance.pytest_plugin` does the same for one run.)
Not `pytest_plugins = [...]` in a conftest: pytest accepts that only in the
rootdir's top-level `conftest.py` and refuses it anywhere else.

## The site agents API and the site's needs

canopy tells your site, signed, which agents it may show and on what terms —
so your settings are CHOSEN from canopy's answer instead of typed. No new
secret: you ask with your own signing key (`CANOPY_HOST["SIGNING_KEY"]`, the
one at your `jwks.json`), canopy answers with its client key (the one that
signs `Canopy-Execution`, found through `CLIENT_ID`).

```python
from canopy_sdk.django import site_agents

current = site_agents.current()    # cached 5 min; stale up to 24 h; then None
if current is None:
    ...                             # show no agent (fail closed)
agent = current.agent("labsdata") if current else None
if agent and agent.ready and agent.handles_sensitive and agent.ready_with_flag("sensitive_data"):
    ...                             # may be shown over sensitive data
reasons = agent.problem_links if agent else ()   # AgentProblem(text, url): render each as a link
agent.url if agent else ""          # the agent's page in canopy
current.site_settings_url           # this site's page in canopy: allow agents, keys, test
flags = current.runner_flags        # every flag canopy knows, with its meaning — not a constant
current.version                     # record it with each settings save

error = site_agents.last_error()    # why the last refresh failed, or None after a success
site_agents.refresh()               # a "re-read now" button: raises SiteAgentsError
```

Never build a canopy URL yourself: every one a host shows is in the answer
(`site_settings_url`, `SiteAgent.url`, `SiteAgent.problem_links[].url`).

**Which tenant.** A Host-site name is unique only within a canopy
workspace. Set `CANOPY_HOST["WORKSPACE"]` to the workspace's slug: the SDK signs
it as `canopy_workspace` into every site agents request and visitor assertion,
and canopy selects the site's registration by it. Without it canopy falls back
to the agent (`AGENT_SLUG`), which stops working the moment that agent is
deleted or moved to another workspace. With both, they must agree (a moved
agent is refused with `workspace_mismatch`, not silently re-routed). The site
agents request sends the workspace alone when it is set. The cache is per
tenant selector, so a change takes effect on the next read.

**When it fails.** `current()` returns the last good copy (stale) or None;
`last_error()` says why, as a `SiteAgentsError`: `code` and a `message` safe to
show your operator, and `status` when canopy answered. The codes a host acts on:

| code | meaning |
|---|---|
| `not_configured` | this host lacks `SIGNING_KEY`, `CANOPY_BASE_URL` or `APP_NAME` |
| `unreachable` | canopy could not be reached at all (network, DNS, TLS) |
| `unknown_issuer` | canopy has no host site by `APP_NAME` in the tenant named |
| `ambiguous_issuer` | several workspaces have one by that name — set `WORKSPACE` |
| `workspace_mismatch` | `WORKSPACE` and the agent name different workspaces |
| `bad_signature` | canopy's registered keys for the site do not verify your key |
| `refused` | canopy refused without naming a code (`status` says how) |

Outside Django: `canopy_sdk.site_agents.fetch_site_agents(canopy_url, site_name, signing_key,
ClientKeyResolver(), client_id=...)` → `SiteAgents`, or `SiteAgentsError(code)`. It GETs
`{canopy}/api/sites/agents` through `canopy_sdk.fetch` (pinned, bounded, no
redirects) and checks the signature, `typ`, `iss`, `aud` (your site name),
`exp`, `v` and that `version` is the digest of the content.

**Your needs, back to canopy.** Mount `canopy_sdk.django.urls` and it serves
`canopy/site.json` beside `canopy/jwks.json`: your `PAGE_SCOPES` (titled by
`PAGE_TITLES`) and what `SITE_NEEDS` returns, signed with your key. canopy's
Host sites page reads it and shows, per agent, whether it meets your
`sensitive_data.requires` and why not.

It can also say, for the person asked to let an agent use one of your pages, who you are and what
each scope means: have `SITE_NEEDS` return `"title": "Connect Labs"` and
`"scope_labels": {"marketplace:read": "read the network's organisations and rounds"}`. canopy's
prompt prints them beside the raw scope names, as what your site says its scopes cover. They are
descriptive only (never enforced); leave them out and the prompt falls back to your site's name
and the raw scopes.

It also carries a `site` block — your own facts, which canopy's owner would
otherwise type: `origins` (`CANOPY_HOST["ORIGINS"]`, else the origin of `ISSUER`,
else the address canopy fetched the document from), `jwks_url` (`JWKS_URL`, else
the SDK's `jwks.json` route), `issuer` and `mcp_resource` (`ISSUER` and
`RESOURCE`, while the grant is on). canopy's host sites page reads them
when its owner clicks "Fill from the site" and saves them only on the owner's
confirm. Mount `views.site_document` at `/.well-known/canopy-site.json` too
(above) so the site's address alone is enough to find it.

```python
def site_needs():
    return {"sensitive_data": {"requires": {"handles_sensitive": True, "runner_flag": "sensitive_data"}},
            "uses": {"agents": ["ace", "labsdata"], "sensitive_data_agents": ["labsdata"],
                     "version": current_site_agents_version()},
            "titles": {"labs:workflow:run": "A workflow run"}}

CANOPY_HOST = {..., "SITE_NEEDS": "myapp.canopy.site_needs"}
```

## Agent tasks: call an agent, get a structured result

A page's backend, or any script, can call a canopy agent INLINE: hand it a task, its
input and the JSON Schema of the answer, and get back a result that validates against
it — not a chat panel, not a transcript. The token is a canopy personal access token
of someone who may run a turn for the agent (an editor of its workspace, or above).

```python
from canopy_sdk.agent_tasks import AgentTasks, AgentTaskFailed

SCHEMA = {"type": "object", "required": ["decisions"], "properties": {"decisions": {
    "type": "array", "items": {"type": "object", "required": ["id", "action", "reason"],
    "properties": {"id": {"type": "string"}, "action": {"enum": ["keep", "archive"]},
                   "reason": {"type": "string"}}}}}}

tasks = AgentTasks("https://canopy.dimagi.com", token=os.environ["CANOPY_PAT"])
try:
    result = tasks.run("bailey", "gmail-triage.review", {"emails": batch}, SCHEMA,
                       instructions="Decide each email.", timeout_s=900)
except AgentTaskFailed as exc:
    print(exc.task["error"])                 # e.g. "the agent ended without a result"
```

`run` is `create` then `wait`, which loops the server's long-poll (`get(id, wait_s=20)`)
until the task is `done`, `failed` or `cancelled`. canopy queues one turn for the agent;
the task is done only when the agent submits a valid result — a turn that ends without
one is followed up twice, then the task fails, and it fails at `timeout_s` (≤ 3600)
regardless. `input` is at most 1 MiB of JSON. `name` names the agent's skill to use
(`gmail-triage.review` → `gmail-triage`). The task is read-and-answer only: the agent
is told to take no outbound action. Requests go through `canopy_sdk.fetch` (https only);
pass `transport=` for anything else. Contract: canopy-web
`docs/architecture/agent-tasks.md`.

## Site sign-offs: a person's passkey behind one action

A site that wants a person to approve something (labs, before it mints a full-access
MCP token) asks canopy instead of building passkeys of its own. canopy asks the person
for their passkey on its own page and hands back an approval signed with its client key
(the key the site agents list is signed with). The approval completes exactly one
pending action the site created, named by its `site_ref`; it is not a credential.

```python
from canopy_sdk.django import sign_offs

asked = sign_offs.request(subject=user.email, action_key="labs.mcp_token.full",
                          title="Create a full-access labs MCP token", site_ref=pending.ref,
                          return_url=request.build_absolute_uri(reverse("tokens_approved")))
return redirect(asked.approve_url)          # SignOffError("no_approver") if canopy knows nobody

# back at return_url?sign_off=<jws>&id=<id> (or ?declined=<id>)
approval = sign_offs.verify(request.GET["sign_off"], action_key="labs.mcp_token.full",
                            site_ref=pending.ref, subject=user.email)
# spend approval.jti once, in the transaction that acts on it

state = sign_offs.status(asked.id)          # when someone else approves: .state, .approval
```

Who may approve is canopy's answer, and it is the visitor bar the panel already uses: a
person whose verified address resolves to them and who is a member of the site's
workspace approves their own (15 minutes); for one of the workspace's agents, its owner
or an admin approves (24 hours); anyone else is `no_approver`, and the site decides what
that means. `return_url` must be https on an origin the site registered (its Site
URLs or its Signing keys URL). The wire is `canopy_sdk.sign_offs`.

### On the site's own page (no trip to canopy)

The person can approve without leaving the page: canopy's frame opens over it as a small
dialog (no launcher, no chat), the passkey is asked in that frame, on canopy's origin,
and the page is told only how it ended. Ask as above, then render instead of redirecting:

```django
{% load canopy_host %}
<p>Waiting for your passkey… <button data-canopy-sign-off-open>Approve</button></p>
{% canopy_sign_off asked.id then=collect_url %}
```

When the person decides, the browser POSTs `sign_off` (the id) and `state` (`approved`,
`declined` or `expired`) to `then`. That view does not believe the browser: it reads
the request from canopy and checks the approval itself.

```python
state = sign_offs.status(request.POST["sign_off"])     # the id the host stored for pending
if state.state == "approved":
    approval = sign_offs.verify(state.approval, action_key=..., site_ref=pending.ref,
                                subject=user.email)
```

The frame mints its token at the panel's endpoint (`TOKEN_URL`, no page), so a site that
shows the panel needs nothing more. Without Django: `canopy.signOff({baseUrl, app,
tokenUrl, csrfToken, id})` from canopy's `/embed/widget.js` resolves with `{id, state}`.
Keep `approve_url` as the fallback when the dialog cannot load.

## Host-held results: return facts + a link

A tool that produces data — a query's rows, a chart, a draft edit and its diff —
returns **facts** for the model and a standard MCP **`resource_link`** (MCP 2025-06-18
tool-result content) naming a **result the host keeps**. canopy carries the link,
never the data: in a sensitive conversation the link is all it stores. The person's
View in the chat and the agent (`site_read`) read it back from the host with
`resources/read`, as themselves; the host's own ACL decides.

**Keeping the result is the host's own MCP business**, not the SDK's: store it however
you store things, give it a URI under a scheme of your own, and answer
`resources/read` on that scheme in your MCP server as the reader. The SDK does the two
things canopy needs:

* **Declare the scheme.** canopy keeps a link only under a scheme your `site.json`
  declares (`site.resource_schemes`, read live — no owner step):
  `CANOPY_HOST["RESOURCE_SCHEMES"] = ["labs-result"]` on Django, or
  `site_document(..., site={"resource_schemes": [...]})` without it. Never `http(s)`,
  `data`, `ui`, `file`… (`check_scheme`, `RESERVED_SCHEMES`). Declare how long your ids
  are too (0.22+): `CANOPY_HOST["RESOURCE_ID_LENGTHS"] = {"labs-result": 24}`
  (`site.resource_id_lengths`; 16–64, `check_id_length`). On Django a bad entry in
  either fails the system check `canopy_host.E011` at startup: one would make the whole
  `site.json` malformed.
* **Keep the link an address.** canopy keeps `{type, uri, name, mimeType}` of a link
  (`validate_link`), never its `description`, `_meta` or `annotations`; in a
  sensitive conversation, where links rest in plaintext, not its `name` either, and
  only links your own tools returned. A URI is `<scheme>://<id>` with a url-safe id
  (`id_of`: exactly your declared length, else at most `MAX_ID_LENGTH`, 64) — no path,
  query or fragment —, its `mimeType` one of `MIME_TYPES`, and a result keeps at most
  `MAX_LINKS` (10): make the id opaque, never a query or a filter.
* **Relay "it changed".** A View may `resources/subscribe` to a link; canopy holds the
  subscription. When a result changes, tell canopy:
  `canopy_sdk.resources.notify_updated(canopy_url, site_name, site_key, [uri, ...],
  workspace=...)` POSTs a notification signed with your site key (`iss` = your site
  name, `aud` = `<canopy>/api/sites/resources-updated`, 60 s, single use, `uris`, never
  data); canopy tells each subscribed View `notifications/resources/updated`, and the
  View re-reads as its viewer. Best effort: a View that misses one shows its last read.

A minimal host (FastMCP 2.12+), with its own store:

```python
import json, secrets
from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError
from mcp.types import TextContent
from canopy_sdk.resources import resource_link

mcp = FastMCP("labs")
RESULTS = {}   # yours: a table with an owner and an expiry, a cache, object storage...

@mcp.tool
def data_query(sql: str):
    columns, rows = run_query(sql)                          # as the visitor, under your ACL
    rid = secrets.token_urlsafe(18)
    RESULTS[rid] = {"owner": current_subject(), "columns": columns, "rows": rows}
    facts = {"row_count": len(rows), "columns": columns, "sample": rows[:5], "sql": sql}
    link = resource_link(f"labs-result://{rid}", "Query result", description=f"{len(rows)} rows")
    return [TextContent(type="text", text=json.dumps(facts)), link]

@mcp.resource("labs-result://{rid}{?page,page_size}", mime_type="application/json")
def result(rid: str, page: str = "1", page_size: str = "100"):
    kept = RESULTS.get(rid)
    if kept is None or not may_read(current_subject(), kept):   # your ACL
        raise ResourceError("not found")
    if kept.get("sensitive") and not cleared(f"labs-result://{rid}"):  # the tool's own rule
        raise ResourceError("forbidden: sensitive")
    start = (int(page) - 1) * int(page_size)                    # large results page here,
    return json.dumps({**kept, "rows": kept["rows"][start:start + int(page_size)]})  # not in chat
```

`current_subject()` is whoever the MCP request acts for — on a delegated request canopy
made for a visitor, `DelegatedPrincipal.subject` (the ID-JAG's `sub`) from the
`DPoPGate`. `cleared(uri)` is the rule your tool applies before it releases sensitive
data — `verify_execution` + `sensitive_clearance` for an agent's turn, `verify_view` for
the person's own View — asked again on every read, because a result is a second door to
the same rows. Expire results on your own schedule.

## Your people: you are the system of record

The people your site brings to canopy stay YOURS. canopy keeps, per person, an anchor keyed
by your own id (the visitor assertion's `sub`), a pointer to your record of them, and a
small profile you own — never the authority for anything you hold.

```python
# settings.py
CANOPY_HOST = {..., "PERSON_SCHEME": "labs-worker",   # site.json: site.person_scheme
               "RETENTION_DAYS": 90}                  # optional: site.retention_days

from canopy_sdk.django import conf
from canopy_sdk.host.contacts import erase_contacts, update_contacts

update_contacts(conf.get_host_config(), [
    {"sub": "personalid:ana", "display_name": "Ana", "record_uri": "labs-worker://ana",
     "profile": {"stage": "deliver", "language": "fr"}, "version": 17}])
# -> {"results": [{"sub": "personalid:ana", "contact_id": 812, "status": "updated"}]}
erase_contacts(conf.get_host_config(), ["personalid:ana"])
# -> {"results": [{"sub": "personalid:ana", "status": "erased"}]}
```

- Each request is a compact JWS signed by your site key, POSTed as the body
  (`application/jwt`) to `/api/sites/contacts` or `/api/sites/contacts/erase`: `iss` your
  host-site name, `aud` that URL, at most 60 s, single-use `jti`, at most 100 people.
- canopy creates a missing person (`created`), and overwrites `display_name`,
  `record_uri` and `profile` only when `version` is newer than the one it holds
  (`updated`; else `stale`, nothing changed). It never touches what the workspace wrote
  itself (notes, attributes).
- `record_uri` must be `<PERSON_SCHEME>://<id>` with a url-safe id (letters, digits, `-`,
  `_`), at most 256 characters; `profile` a JSON object of at most 40 keys and 4096 bytes:
  labels an agent may see on every turn (stage, language, programme, consent), never history.
- Erasure deletes the person's contact sessions and their content, tokens, act-as-you
  permissions and the facts canopy recorded about them in that workspace, and
  answers `not_found` on a second call.

### What your visitors spent

canopy counts the tokens each visitor's messages used, on a subscription too, and prices them at Anthropic's list
price. Read your own visitors' share to show it, limit it or charge for it:

```python
from canopy_sdk.host.usage import usage_records, usage_summary

usage_summary(conf.get_host_config(), sub="acct:7f3a", since="2026-12-01")["totals"]["list_price_microusd"]
# -> 412000 ($0.41)
page = usage_records(conf.get_host_config(), after=saved)  # upsert page["records"] by id, save page["next_cursor"]
```

- `sub` is your own id for the person, the one in your visitor assertion. Only your own visitors are returned.
- Each request is a compact JWS signed by your site key, POSTed as the body (`application/jwt`) to
  `/api/sites/usage` or `/api/sites/usage/records`: `typ` `canopy-usage-read+jwt`, `iss` your host-site name, `aud`
  that URL, at most 60 s, single-use `jti`, `canopy_workspace` your workspace, and `query`. A site that is not Python
  signs the same.
- A record is one turn, model and UTC day. It may grow while the turn runs, and one that no longer holds comes back with
  zeros, so keep the newest copy of each `id`.
- The numbers arrive up to 10 minutes after the work. canopy enforces no limit: check the summary before you open a chat.

### Answering an agent about ONE of your people: the subject statement

A contact (one of your own people, with no canopy account and so no passkey or act-as-you
grant) can still have its agent ask your MCP about THEM, if the agent's owner marked its
host-site entry for your site `contact_scoped`. canopy's gateway then sends, on every
request:

```
Authorization: CanopySubject <jws>   # typ canopy-subject+jwt, canopy's client key, aud = your RESOURCE
DPoP: <proof>                        # htm, htu, iat, jti — no ath: there is no token
Canopy-Execution: <jws>              # as always, now with sub
```

```python
from canopy_sdk.django.execution import verify_subject   # or canopy_sdk.host.verify_subject

subject = verify_subject(request, rpc=(method, params))   # SubjectRefused if anything is off
if subject.sub != f"personalid:{worker.username}":       # YOU authorize every call against sub
    raise PermissionDenied
```

`Subject` is `(site, sub, agent, turn, session, capability, claims)`; `sub` is your own id for
the person (the visitor assertion's `sub`), which canopy takes from the turn's initiator, never
from the agent. Checked: `typ`, the key canopy's client metadata names, `aud`, `iss`, 60 s, the
DPoP proof's binding to `cnf.jkt` and its `htm`/`htu`, `rpc`, and both `jti`s spent once (pass
a shared `replay_store` in a multi-worker host; the Django wrapper does). The `DPoPGate`
passes a `CanopySubject` request through untouched; pass `jkt=subject.jkt` to
`verify_execution`. Your MCP framework sees `Authorization: CanopySubject`, not `Bearer`:
route it to `verify_subject` before your bearer-token verifier.

### One site, several surfaces

A site whose people differ by part (staff on its pages, its own people over a relay) stays ONE
host site, signed with one key, and declares each part as a **surface** in `site.json`:

```python
CANOPY_HOST = {..., "SURFACES": {"workers": {
    "title": "Connect Worker messaging",
    "sensitive": False,                                  # required: never assumed
    "mcp_resource": "https://labs.example.org/messaging/canopy/mcp/",
    "person_scheme": "labs-worker"}}}
```

- An agent's host-site entry for your site names the surface it serves (`surface: workers`,
  beside `contact_scoped: true`). With no surfaces your site is one surface, as before.
- canopy lets one of your contacts hold a conversation only on a surface you declare
  `sensitive: false`; that conversation is not sensitive, so the arrival that starts it must
  carry no `sensitive_data` runner requirement (sign a relay's assertions with a `HostConfig`
  whose `runner_requirements` is empty). Your pages keep whatever your visitor assertions require.
- A contact's subject-bound calls go to the surface's `mcp_resource`, never your site's
  `RESOURCE`, so verify them with a `HostConfig` whose `resource` is that URL: it is the
  statement's `aud`. canopy refuses a surface resource on another origin than your registered
  MCP server's.
- A `record_uri` may be under your site's `PERSON_SCHEME` or any surface's `person_scheme`.

## A product: report which parts of it are used

`canopy_sdk.products.ProductClient` sends canopy a product's weekly counts per area and its list of areas, signed with
the key your site already has (`ProductClient.from_host(config, "my-product")`), or with a product key when it is not a
host site. Counts only, never a person. Steps and the wire: `docs/architecture/connecting-a-product.md` in canopy-web.

`canopy_sdk.errors.install(client, release=…, root=…)` (in Django, `canopy_sdk.django.errors.install("my-product",
release=…)`) also tells canopy which kinds of error the product has, in web requests and background jobs: the class, where
in the code, how often, and whether the website or the background worker had it. In Django, a 5xx a view returned without
raising counts too, as `HTTP503` at that view. Never the message, the data or a person. It
cannot raise into your code or slow it.

## The live probe (optional, recommended)

Conformance stops where a visitor starts: a REAL grant needs an ID-JAG signed by
your key, which canopy never holds — so a broken chain used to surface only when
a visitor asked an agent for something and it could not do it. A **probe
identity** lets canopy walk the whole chain on a schedule, with nobody at a
keyboard: your probe endpoint signs a real ID-JAG for ONE dedicated principal,
canopy redeems it through the normal jwt-bearer path, and makes real MCP calls
with the token.

```python
CANOPY_HOST = {
    ...,
    "PROBE": {
        "ENDPOINT": "https://labs.example.org/canopy/probe/",  # its public URL (DPoP htu)
        "SUBJECT_RESOLVER": "myapp.canopy.probe_user_id",       # -> str; or "SUBJECT": "1234"
        "SCOPE": "marketplace:read",                            # must be <x>:read
        "TOOL": "marketplace_rounds_list",                      # one SCOPE unlocks
        "ARGUMENTS": {},
        "DENIED_TOOL": "marketplace_orgs_update",               # optional: a real tool OUTSIDE SCOPE
        "PAGE": "marketplace:network",                          # optional, for your audit
    },
}
# urls.py — views.probe_endpoint is canopy_host:probe in canopy_sdk.django.urls
```

**The principal is a dedicated, low-privilege account — never a real person's.**
It must be active (your `SUBJECT_ACTIVE`), and the tool call must be meaningful
for it (it must succeed). A subject that resolves to nothing turns the probe off.

What the endpoint does (`canopy_sdk.host.ProbeHandler`): accepts ONLY canopy's
configured client, authenticated with `private_key_jwt` (the token endpoint's own
check; `aud` = your issuer or the probe URL) plus a DPoP proof for the probe URL
by a key that is not the client key; refuses any request that names a principal,
tool or arguments (`sub`, `subject`, `login_hint`, `user_id`, …) or a scope or
resource other than the probe's; spends every `jti` only after every check
passed; and answers with a real ID-JAG (≤ 300 s, single-use `jti`, carrying
`"canopy_probe": true` so your audit can tell probe traffic from a visitor's)
plus the tool and arguments to call:

```json
{"id_jag": "…", "subject": "1234", "scope": "marketplace:read", "resource": "https://…/mcp/",
 "tool": "marketplace_rounds_list", "arguments": {}, "denied_tool": "…", "page": "…", "expires_in": 120}
```

Unconfigured, the endpoint answers 404 and your RFC 8414 metadata does not name
it. Configured, the metadata carries `"canopy_probe_endpoint": "<ENDPOINT>"`.

canopy asserts, every 30 minutes per host site and on **Test connection**:
(a) the probe tool succeeds, (b) a tool outside the scope is not listed and is
refused when called, (c) the same call without a valid DPoP proof (none, a
stranger's key, a plain bearer) is refused. The same steps for your own CI or a
script:

```python
from canopy_sdk import conformance
report = conformance.run_live(issuer, resource, credentials=canopy_client_credentials)
# or step by step: check_live_grant -> check_probe_tool / check_out_of_scope_refused / check_requires_dpop
```

canopy-web's own CI runs this package's host half against its real arrival and
redemption code (`tests/test_sdk_round_trip.py`), so the two sides cannot drift.

---

## Host grant contract v1

This section pins the WIRE CONTRACT so both sides can be built in parallel.
Principle: **the host (which signed the user in) issues the grant; canopy only redeems.**
Canopy never holds a key a host trusts to assert a user. Every value below is a
constant in `canopy_sdk.contract`.

### Identifiers
- Canopy client_id (a CIMD URL, MCP 2026-07-28 client registration):
  `https://canopy.dimagi.com/oauth/client.json`
  (generally `{CANOPY_PUBLIC_BASE}/oauth/client.json`). Served by canopy, public, JSON:
  `{"client_id": <that url>, "client_name": "canopy", "jwks_uri": "{base}/oauth/jwks.json",
    "token_endpoint_auth_method": "private_key_jwt",
    "grant_types": ["urn:ietf:params:oauth:grant-type:jwt-bearer"],
    "dpop_bound_access_tokens": true}`
- Canopy JWKS: `{CANOPY_PUBLIC_BASE}/oauth/jwks.json` — the CLIENT-AUTH public key(s)
  (`use: sig`, with `kid`). Algorithms: PS256 over RSA-4096 (what a new key should be), or the
  legacy EdDSA (Ed25519) or ES256. Never HMAC.
- Host issuer / authorization server: the host's RFC 8414 metadata. Canopy
  discovers `token_endpoint` from it and validates `issuer`.
- Host MCP resource: the host's RFC 9728 `resource`.

### 0. The visitor assertion (arrival)
The host POSTs `{"assertion": <JWS>, "agent_slug": "<agent>"}` to
`{canopy base}/api/auth/contact-token`, server to server. The assertion: signed
with the host's key (PS256 over RSA-4096 for a new key; legacy EdDSA, ES256 or RS256 — asymmetric only; `kid` = the key's
RFC 7638 thumbprint), `iss` = the host's host-site name, `sub` = the host's
OWN id for its signed-in user (never anything the browser sent), `aud` = canopy's
base URL, `iat`, `exp` ≤ 120s after `iat`, a single-use `jti`; optional `name`,
`email`, `email_verified`, `canopy_runner_requirements`, `canopy_agent` and
`canopy_workspace`.

| claim | meaning |
|---|---|
| `canopy_runner_requirements` | optional list of flags (today only `sensitive_data`). `CANOPY_HOST["RUNNER_REQUIREMENTS"]`, plus the page's own. canopy runs the visitor's conversations only on runners whose owner declared every listed flag; unknown values are refused. |
| `canopy_workspace` | optional workspace slug (`CANOPY_HOST["WORKSPACE"]`): which canopy workspace's registration of `iss` is meant. canopy selects by it, and refuses with 409 `workspace_mismatch` when the body's `agent_slug` is not an agent of that workspace. Absent = the workspace of `agent_slug`, or the one live site by that name. |
| `canopy_agent` | optional agent slug: the page BOUND this arrival to one agent. Must equal the body's `agent_slug` (else 400 `agent_mismatch`) and be on the site's allow-list (else 403). canopy holds the minted token and the host grant redeemed with it to that agent. Absent = the site's whole allow-list. |

### 1. Host issues an ID-JAG at arrival — only once the person has asked
In the SAME call, the body gains one optional field: `"id_jag": "<compact JWS>"`.
Absent = no grant.

The grant is the person's **act-as-you permission**: a time-limited permission they
give in the moment, so the agent acts within their own access on the page they are
on. canopy's panel never asks for one on load. Its mints POST `{}` to the host's
token endpoint until the person sends their first message in the panel, then
`{"grant": true}` (and keeps doing so while that tab stays open, until the person
presses "Stop" in the panel or on canopy's Settings). **A host issues an `id_jag`
only for a mint whose body says `"grant": true`** — `canopy_sdk.django`'s
`panel_token` does exactly that. Expect the first mint with a grant only after the
person's first send, and roughly one every five minutes after that while the tab
stays open. canopy keeps the grant unusable until the person confirms it with their
canopy passkey in the panel; it then lasts 30 minutes from that touch, and the later
grants of the same page carry the same end. A visitor who arrives as a contact (no
canopy account) is never redeemed one: an `id_jag` with a contact's arrival is
ignored.

ID-JAG (draft-ietf-oauth-identity-assertion-authz-grant):
- header: `typ: "oauth-id-jag+jwt"`, `alg` EdDSA|ES256, `kid` = the host's
  signing key (the one canopy already verifies assertions with).
- claims:
  - `iss` = host issuer; `aud` = host issuer (the host grants for its own AS)
  - `sub` = the host's own id for the visitor — MUST equal the assertion's `sub`
  - `client_id` = canopy's client_id (above)
  - `resource` = host MCP resource URL
  - `scope` = space-separated scopes for THIS PAGE, decided server-side by the host
    from its own route registry (never from anything the browser sent). Default
    read-only. An unregistered page gets NO id_jag.
  - `iat`, `exp` (≤ 300s after iat), `jti` (unique)
- The page's identity reaches the host's token endpoint as a SERVER-signed page
  token embedded in the rendered HTML (host-internal; canopy never sees it —
  `canopy_sdk.host.PageTokens`) — or, for a single-page app, a page KEY the browser names that only selects among the host's registered read-only scopes (`canopy_sdk.host.PageRegistry`).

### 2. Canopy redeems it (RFC 7523 jwt-bearer + private_key_jwt + DPoP)
`POST {host token_endpoint}` form-encoded:
- `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`
- `assertion=<the ID-JAG>`
- `client_id=<canopy client_id>`
- `client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer`
- `client_assertion=<JWS signed by canopy's client key: iss=sub=client_id,
   aud=host issuer, iat, exp ≤ 60s, jti>`
- `resource=<host MCP resource>` (RFC 8707), optional `scope` (subset only)
- header `DPoP: <proof>` (RFC 9449; canopy's DPoP key, distinct from the client key;
  `htm=POST`, `htu=token_endpoint`, `iat`, `jti`)

Host MUST: accept only the configured canopy client_id; fetch its CIMD → `jwks_uri`
(cache ≤ 1h, SSRF-safe: https only, no private IPs) and verify `client_assertion`;
verify the ID-JAG with its OWN key; check `aud`==its issuer, `client_id`==authenticated
client, `resource` matches, `exp`, single-use `jti` (all three JWTs); verify the DPoP
proof and refuse one signed by the client key.
Response 200 JSON: `{"access_token": "...", "token_type": "DPoP", "expires_in": ≤1800,
"scope": "..."}` — **no refresh_token**. The token is bound to the DPoP key's JWK
thumbprint (`cnf.jkt`), to `sub` (the visitor), `client_id` (canopy), the scope, and
carries actor `act: {"sub": "<canopy client_id>"}`. Errors: RFC 6749 JSON
(`invalid_grant`, `invalid_client`, `invalid_dpop_proof`, `invalid_scope`,
`invalid_target`, `unsupported_grant_type`). A host may answer `use_dpop_nonce`
once; canopy retries with a fresh client assertion and proof.

### 3. Canopy calls the host MCP as the visitor (canopy-web is the gateway)
Streamable HTTP to the host MCP resource with
`Authorization: DPoP <access_token>` + `DPoP: <proof>` (`htm`, `htu`=MCP URL,
`ath`=b64url(SHA-256(access_token)), `iat`, `jti`; nonce support optional in v1).
Informational header `Canopy-Actor: <agent slug>` (host logs it; not trusted for authz).
Host MUST: for a token carrying `cnf.jkt`, require and verify DPoP (replay cache on
proof `jti`, `iat` within ±60s); run the tool AS `sub`; allow only tools mapped to the
token's scopes; audit `sub`, `act`, client, actor header. Tokens WITHOUT `cnf` (normal
OAuth sign-ins, PATs) are unchanged — direct users of the host MCP see no difference.

#### `Canopy-Execution` — what canopy vouches for, per request

On an agent's turn every request carries `Canopy-Execution: <JWT>` (`typ:
canopy-execution+jwt`), signed by canopy's **client key** (the JWKS its client
metadata names, `kid` = thumbprint). Claims: `iss` = canopy's client_id, `aud` = your
MCP resource, `iat`/`exp` (≤ 60s), single-use `jti`, `cnf.jkt` = the DPoP key proved
on this request, `ath` = the access token's hash, and the facts:

| claim | value |
| --- | --- |
| `agent` | the agent's slug |
| `capability` | the capability the turn runs in |
| `declaration` | `{data: "sensitive", capability, declared_by, declared_at}` — the capability's `data: sensitive` interface setting and who last published it — or `null` |
| `runner` | `{id, name, flags: [{flag, declared_by, declared_at}]}`, flags **in force** (declared by a person and matched by the box's own report) |
| `runner_posture` | `{data_mode, config_hash}` from the box's latest heartbeat |
| `requirements` | the conversation's runner requirements |
| `turn`, `session` | ids |

Verify it, then decide:

```python
from canopy_sdk.django.execution import ExecutionRefused, verify_execution  # Django
# framework-free: canopy_sdk.host.verify_execution(request, config=..., client_keys=..., replay_store=...)

try:
    execution = verify_execution(request)        # jkt: the key DPoPGate proved; ath: Authorization
except ExecutionRefused as exc:                  # no_statement, bad_signature, bad_audience,
    ...                                          # bad_issuer, too_long, unbound, replayed, ...
refusal = execution.sensitive_clearance(agents={"labsdata"})   # None, or the reason
```

`sensitive_clearance(agents=, require=("sensitive_data",))` is the whole rule: the agent is on your
allowlist, its capability is marked `data: sensitive`, the runner's flags in force
and its reported `data_mode` include `sensitive_data`, and the conversation requires `sensitive_data`. Record
`agent`, `runner` and the declarer on your audit log. A view call (a person
clicking in an MCP Apps View) carries no `Canopy-Execution`: no agent is executing. A
missing statement is never proof of that — see `Canopy-View` below. canopy's
gateway itself refuses to call you at all for a `sensitive_data` conversation whose capability is
not marked `data: sensitive`. The two attestations — that the box's
model key is zero-data-retention, and that the agent behaves as declared — are a
person's word, recorded; the statement says whose.

#### `Canopy-View` — the person's own View, stated, never inferred

When a person's own MCP Apps View reads a resource you keep (`resources/read`), canopy
adds `Canopy-View: <JWT>` (`typ: canopy-view+jwt`), signed by the same client key:
`actor: "view"`, `sub` = YOUR id for the person (the delegated grant's subject), `uri` =
the resource, `session` = the conversation, `iat`/`exp` (≤ 60s), single-use `jti`,
`cnf.jkt` and `ath` (required), `rpc` (below), plus informational `viewer` and `agent`. canopy sends it
only when the principal behind the View request is a person acting as themselves — never
an agent's turn, a conversation's caller token or an agent's own login — and only for a
conversation that person is in. It never rides beside `Canopy-Execution`.

```python
from canopy_sdk.django.execution import ViewRefused, verify_view  # Django
# framework-free: canopy_sdk.host.verify_view(request, config=..., client_keys=..., replay_store=..., uri=..., subject=...)

try:
    view = verify_view(request, uri=uri_being_read, subject=str(user.pk))
except ViewRefused as exc:                       # no_statement, agent_call, wrong_person,
    ...                                          # wrong_resource, expired, replayed, unbound, ...
```

**Both statements name the request they ride.** `rpc` = `contract.rpc_digest(method,
params)` of the JSON-RPC request (for `tools/call` the tool name and arguments, for
`resources/read` the URI, its query pairs decoded, sorted and re-encoded with `urlencode`,
so `%26` never hashes like `&`; a malformed string is hashed, never raised on). Pass
`rpc=(method, params)` to `verify_execution` / `verify_view` and a statement lifted from
one call cannot ride another on the same token (`wrong_request`). For one deploy window
(0.22) the verifiers also accept a `resources/read` digest in the pre-0.22 form
(`contract.rpc_matches`); the two forms agree on every URI whose query needs no escaping.

If you release more to a person's View than to an agent, release it on a verified
`View` only. **No statement means refused**, not "the person is looking": anything that
can make canopy call you without a statement would otherwise get the person's share.

### Freshness
Canopy re-obtains an ID-JAG whenever the widget re-mints its token (the widget
re-mints on expiry; canopy asks it to at ≤ 5 min cadence while open). When the
access token has expired and no fresh ID-JAG arrived, a host call in that
visitor's turn FAILS ("I need you back on the page"); it never falls back to the
agent's own credential.

### Scopes (connect-labs v1)
`marketplace:read` → the read-only marketplace tools
(`marketplace_orgs_get`, `marketplace_rounds_list`). The host owns the
scope→tool and route→scope maps.

### Security properties this package keeps
Asymmetric algorithms only, chosen by the verifier and never read from a
token's header; key shape checked against the algorithm; constant-time
comparison of every identifier; every `jti` single-use, consumed only after
every other check passed, in a store that fails closed; no token, assertion or
proof in any log line, exception message or refusal body; outbound fetches
https-only to vetted, pinned, public addresses with no redirects.

## Versioning and release

`version` in `pyproject.toml` (kept equal to `canopy_sdk.__version__`) is the
release: merging a bump to `main` makes `release-dimagi-canopy.yml` build the
sdist + wheel, tag `dimagi-canopy-v<version>` and publish a GitHub Release. CI
refuses a change under `src/` without a bump. `CONTRACT_VERSION` moves only for a
wire change a deployed peer would notice. See `CHANGELOG.md`.
