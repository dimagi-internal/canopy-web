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
- `burst.py` sets the variable once every repo has a machine online, and removes it before ending anything.
- Each machine takes one job and powers off, which terminates it; `burst.py` starts its replacement.
- Jobs stop coming up to 15 minutes before the approved time, while one still waiting can get a machine. Those
  running finish (at most 45 minutes), then all is ended.
- canopy runs `burst.py` as a plain job (`.canopy/jobs.yaml`) and starts it again if it stops, so it keeps no state and
  hands over by itself every 110 minutes. It holds one canopy machine's only job slot while a burst is on.
- Between bursts: no machines and no cost. The empty network, the launch template and the two roles stay.

It ends by itself at its time limit, when a repo has no machine online in 15 minutes, and when GitHub gives our idle
machines no jobs. Every machine also has its own power-off timer. If canopy itself is down mid-burst the machines
still go, but jobs sent to them wait until canopy is back, or until someone deletes `CI_HEAVY_RUNNER`.

## Isolation

- **Machines:** own network, no inbound rule, web-only outbound, no SSH key, **no IAM role**, one job each.
- **AWS:** two roles, given only to an approved run of this job (canopy-web's `CANOPY_APP_JOB_AWS_ROLES`, and each role's own
  trust). `ci-burst` starts four sizes of machine in that network, for the approved time only. `ci-burst-destroy` ends those
  machines and nothing else, and stays open until everything is down. AWS cannot cap how many are started; `burst.py` never has more than 28 up.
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

`SHARES` in `burst.py` divides the machines; a repo not named there counts 10. A token lasts 90 days: save a new one over it.
To take a repo out, remove it from the setting and delete its token. Do neither while a burst is on.

## Setting it up, once

1. AWS: deploy `stack.cfn.yaml` as `ci-burst` in us-east-1 (`--capabilities CAPABILITY_NAMED_IAM`). It takes rights to create IAM roles.
2. canopy, in dimagi: the agent `github-ci`; the project `github-ci` with it as a member; a vault marked **locked**, attached to
   that project; the app, from `app/` (below).
3. Each repo's admin saves a token. Then try 4 machines for 30 minutes.

The image is the Ubuntu release behind `ubuntu-latest`, with GitHub's paths, because the repos' caches are shared. Move `ImageId`
in `stack.cfn.yaml` and `ImageOS` in `boot.sh` when GitHub moves.

## Changing the app

Raise `version` in `app/manifest.json`. Copy `app/` somewhere private and, in the copy, give the `vault_url` setting the vault's
address as its `default`: this repo is public, so it is not here, and publishing without it empties the live one. Then
`canopy app check`, `preview` and `publish` on the copy, with `--workspace dimagi`.

The made-up burst that is on has dates in 2099, so that Practice never says it has gone quiet; the page shows only their times.

## Emergency

**Wind down** in the app. Without canopy: delete the `CI_HEAVY_RUNNER` variable in each repo's Actions settings, then terminate the
instances tagged `ci-burst=runner`. Never switch the app off during a burst: that locks the job out of its own clean-up.
