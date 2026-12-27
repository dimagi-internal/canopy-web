# Per-agent turn users and the shared toolchain

On a cloud box every agent's turns run as a Linux user of that agent's own (`ct-<runner>-<agent>`), which sees only
that agent's folders and none of the runner's secrets, and take their tools from one read-only toolchain root keeps
under `/opt/canopy-shared`. How they work: `docs/architecture/runners.md` § The turn broker, § The shared toolchain.

Both are on for every cloud runner with nothing set for it, its fleet or its tree. A sensitive-data box takes neither
from canopy-web: it always has the shared toolchain, and its turns always run as the runner. A turn that cannot run as its agent's own user does not run: it fails with the reason and canopy-web
queues it again.

## Is it working?

Read the runner's checks (`GET /api/harness/runners/{id}`). No shell is needed.

- **`turn_users`** green: the box's self check passed, with how many of the last day's turns ran as their own user.
  `(no agent)` counts turns that work in a repo as no agent: they run as the runner.
  Amber: some turn could not, and why the last one could not; or the last self check is more than 12 hours old (read
  `systemctl status canopy-turn-self-check.service`); or the box has never read its settings from canopy-web (read
  `journalctl -u canopy-egress-sync.service`). Red: the self check failed, naming each line.
- **`shared_env`**: the toolchain's last build. Amber: the last one failed, or root has not looked for new versions
  for six hours; the tools in use are the ones before it. Refresh the runner to try again now.

The self check (`turn_self_check.py`) makes a throwaway agent, starts a real turn as its user, and asks it what it
can and can't do: see the runner's config, the key broker, another agent's folders, another user's processes or another
home (no); write its
own home, session and clone, commit there, load every plugin and its hooks (yes). Root runs it when anything it tests
changed, every 6 hours, and every 30 minutes while it fails. By hand, as root on a box:

```
python3 /opt/canopy-runner/turn-broker/turn_self_check.py <runner-id>
```

It prints a PASS or FAIL per property. A FAIL is a finding about that box (systemd, mounts, ACLs, iptables).

## When turns are refused

| What the turn says | What to do |
|---|---|
| That Claude login is a folder of the runner's | Give the runner its logins as tokens |
| No plugins to give the turn | The runner has none installed: read its bootstrap log |
| The turn broker isn't answering | `systemctl status canopy-turn-broker.service`; root reinstalls it within a minute when it is not this box's code |
| Another agent on this machine has that user name | Rename the runner or the agent: their two names join into one that is taken |
| Couldn't make the turn's folders | Read `journalctl -u canopy-turn-broker.service`: it names the folder |

The runner's side is in `journalctl -u 'canopy-runner@*' | grep "own user"`. While a turn runs,
`ps -o user,etime,comm -u ct-<runner>-<agent>` shows it.

## Switching them off, and back on

`PUT /api/harness/runners/{id}/box-features` with `{"shared_env": true, "turn_users": false}` for one runner;
`/api/harness/runner-fleets/{id}/box-features` for a fleet's; `/api/harness/runner-fleets/trees/{id}/box-features` for
another tree's runners on it. The box applies it within a minute and hands busy runners off, so running turns go on.
Off, that runner's turns run as the runner, which can reach every agent's files on it: a way out of an outage, not a
place to stay. A box whose own `box.env` has the flag keeps it on whatever canopy-web says.

Folders already on root's side keep working through their links. To put one agent's back in the runner's home, once
its turns run as the runner: `turn_broker.py --release <runner-id> <agent>`.

## Known limits

- A confined or sensitive-data turn always runs as the runner, and so does one with no agent.
- A turn user has no `~/.config/gogcli` (the box's shared gog client).
- A runner's own Playwright browsers are not replaced: the shared folder is read-only, so a turn that needs another
  version installs it in its own home.
- It keeps agents from reading each other's folders and the runner's secrets. It is not a wall against an agent set
  on breaking out of a Linux user: they share a kernel.
