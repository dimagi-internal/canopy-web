# CI burst

Our own GitHub Actions machines for a busy few hours, then nothing. For when dozens of sessions fill the
org's concurrent-job limit (20 on GitHub Free) and jobs wait for a slot.

**Everything is in canopy: the [GitHub CI app](https://canopy.dimagi.com/w/dimagi/apps/github-ci/bursts).**
An operator (dimagi's admins, or anyone named one) asks for a burst; a dimagi **owner approves it with a passkey**.

## How it works

```
GitHub CI app --ask--> an owner's passkey --unlocks--> burst.py, on a canopy machine, no AI model
     ^                                                   |-- starts and ends machines (AWS, two roles)
     '---------------- numbers, status -----------------'-- points heavy jobs here or back (GitHub tokens)
```

- Heavy jobs read their runner from the repo variable `CI_HEAVY_RUNNER` and use `ubuntu-latest` without it:
  connect-labs `pytest-shard`; canopy-web `test-backend`, `test-migrations-and-packages`, `test-e2e`. Deploys never do.
- `burst.py` sets the variable once every repo has a machine online, usually within 3 minutes of the approval, and
  removes it before ending anything.
- Each machine takes one job and powers off, which terminates it. `burst.py` asks AWS every 15 seconds which are gone and
  starts their replacements, in turns between the repos, while the jobs it last counted need them. It starts them one by one:
  four side by side were up sooner, but ran their first tests at about half the speed. One that is not
  online 8 minutes after it started is ended and replaced.
- `burst.py` stops every 15 minutes and canopy starts it again within a minute. Machines, running jobs and where new jobs go
  are untouched, so a 30-minute burst tests everything a longer one does.
- **Machines follow the jobs.** Once a minute `burst.py` gives each repo a machine for every job it has running or
  waiting, and one spare; the number asked for is the most at once. One idle for 3 minutes beyond that is ended, after
  GitHub agrees to let it go. When they do not all fit, the repo furthest short gets the next, and each keeps one.
- One machine takes one job at a time. The test jobs use all four cores and the same database port, and AWS charges by
  the core, so fewer, larger machines would cost the same and mix jobs that must not meet.
- A repo that cannot get machines (no capacity at AWS, a refused token) does not stop the others; the page says why.
- Between bursts: no machines and no cost. The empty network, the launch template and the two roles stay.

## Noticing that one is needed

`watch.py` is a plain job (`ci-burst-watch`) on a schedule of an agent that is an operator, every 10 minutes, with no model. When 10
jobs have each waited 3 minutes for GitHub's machines it presses Run now on one other schedule of that agent, which is
switched off and so never starts by itself. That turn asks for a burst unless one is on or asked for; an owner approves it as
always. The job's login can press that one button and nothing else.

GitHub answers 60 calls an hour without a login, so a look reads at most five runs: those that have not begun, then the newest.
Replayed over six days of December 2026, it saw all three days with a queue, each at the look where the queue began, and
asked for nothing on the three without one.

## When it ends

It ends by itself:

- at its time limit;
- when some repo still has no machine online 15 minutes after the approval;
- when a repo's jobs wait and none of its machines takes one: after about 4 minutes if a machine is online, 10 if none is;
- when a repo's token is no longer in the vault. That repo's jobs keep coming to machines that are gone until someone
  deletes its `CI_HEAVY_RUNNER`; the page says so.

One that fails raises an alert (canopy's `app_job_failed`): the workspace's steward agent has it first and may hand it to
whoever started the burst. With no steward nobody is mailed; the starter and the admins see it in canopy. One that only falls short of the machines asked for says so on the page, and raises none.

Every machine also has its own power-off timer. If canopy itself is down mid-burst the machines still go, but jobs sent
to them wait until canopy is back, or until someone deletes `CI_HEAVY_RUNNER`.

## Why it shares no code with the runner fleets

Both start EC2 machines, and little else is the same. A fleet (`apps/harness/fleets.py`) sets the size of an Auto Scaling group,
whose machines live for weeks and are emptied of chats before they go. A burst starts each machine for one job, with that job's
key in its boot script, and the machine ends itself; a group could do neither. The nearest relative is the SDK's
`EphemeralInstance`: also one machine a lease. It needs boto3, its own tags and a role that may send commands, and this job has the
standard library and two narrow roles. What would be shared is one call each to start, list and end.

## Isolation

- **Machines:** own network, no inbound rule, web-only outbound, no SSH key, **no IAM role**, one job each.
- **AWS:** two roles, given only to an approved run of this job (canopy-web's `CANOPY_APP_JOB_AWS_ROLES`, and each role's own
  trust). `ci-burst` starts four sizes of machine in that network, for the approved time only. `ci-burst-destroy` ends those
  machines and nothing else, and stays open until everything is down. AWS cannot cap how many are started; `burst.py` never has more than 16 up.
- **GitHub, repo by repo.** Nothing org-wide is changed. A repo is in only because one of its admins saved a token for it,
  and a machine serves only the repo it was started for.
- **What that token could do.** GitHub manages a repo's runners only under its "Administration" permission, which also covers
  changing settings and deleting the repo. So make it for one repo, let it expire, and keep it only in the **locked vault**: no
  agent can read that, and it opens only for this job while an approved burst is on. No CI machine ever sees it.
- **Strangers:** a public repo's outside PR can edit `runs-on` itself. Requiring approval for all outside contributors is what
  stops it; a burst refuses to start for a repo without that setting. Read a stranger's workflow changes before approving.

## Adding a repo

1. In its `ci.yml`, give the heavy jobs the same `runs-on` line as connect-labs' `pytest-shard`.
2. Add it to the app's "Repos that opted in" setting, and do what the app's "GitHub tokens" card says.
3. Name it in `ci-burst-watch` (`.canopy/jobs.yaml`), if it is public.

A token lasts 90 days: save a new one over it.
To take a repo out, remove it from the setting and delete its token. Do neither while a burst is on.

## Setting it up, once

1. AWS: deploy `stack.cfn.yaml` as `ci-burst` in us-east-1 (`--capabilities CAPABILITY_NAMED_IAM`). It takes rights to create IAM roles.
2. canopy, in dimagi: the agent `github-ci`; the project `github-ci` with it as a member; a vault marked **locked**, attached to
   that project; the app, from `app/` (below).
3. In each repo, an admin saves a token and sets Settings, Actions, General, "Require approval for all external
   contributors". Then try 4 machines for 30 minutes.

The image is the Ubuntu release behind `ubuntu-latest`, with GitHub's paths, because the repos' caches are shared. Move `ImageId`
in `stack.cfn.yaml` and `ImageOS` in `boot.sh` when GitHub moves.

A job that passes on GitHub's machines and fails on ours means the two differ. `boot.sh` sets what has mattered so far: the
user, the paths, the packages, `/tmp` on disk, no setup code in the process list, and the limits on open files, stack and
watched files. GitHub's own set-up is in `actions/runner-images`, under `images/ubuntu/scripts/build`. To find a new
difference, run the failing test on both with one setting changed at a time: `strace -f -Z` names the system call that is
refused.

## Changing the app

Raise `version` in `app/manifest.json`. Copy `app/` somewhere private and, in the copy, give the `vault_url` setting the vault's
address as its `default`: this repo is public, so it is not here, and publishing without it empties the live one. Then
`canopy app check`, `preview` and `publish` on the copy, with `--workspace dimagi`. A key that canopy-web learned in the same
pull request (as `failed` was) is refused until that is deployed.

The made-up burst that is on has dates in 2099, so that Practice never says it has gone quiet; the page shows only their times.

## Emergency

**Wind down** in the app. Only if canopy is down: delete the `CI_HEAVY_RUNNER` variable in each repo's Actions settings,
then terminate the instances tagged `ci-burst=runner`. While canopy is up this does not stop a burst: `burst.py` starts
new machines, and sets the variable again when it next hands over. Never switch the app off during a burst: that locks
the job out of its own clean-up.

## Why 16

Replaying the busiest three hours of 23, 24 and 27 December 2026 (a 5-minute test job, up to 35 wanted at once):

| | 9 in 10 jobs start within | Cost of 3 hours |
|---|---|---|
| GitHub's machines, as it was | 9 minutes | - |
| up to 12, following the jobs | 10 minutes | $9 |
| **up to 16, following the jobs** | **3 minutes** | **$10** |
| 28 always on, split 16 to 12 | 8 minutes | $24 |

A fixed split fails because the mix moves: canopy-web had half the work on one of those days and nine tenths on another.
