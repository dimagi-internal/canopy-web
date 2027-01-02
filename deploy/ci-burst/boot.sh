#!/bin/bash
# One GitHub Actions job, then this machine powers off (which terminates it).
# Rendered by burst.py; @NAMES@ are filled in there. No credential is placed here except
# the single-use runner config, which is spent when this runner connects.
shutdown -P "+@MINUTES@"             # the hard limit, whatever happens to the burst
trap 'shutdown -c; shutdown -P now' EXIT   # any failure below also ends the machine
set -euxo pipefail
export DEBIAN_FRONTEND=noninteractive
# On disk, as on GitHub's machines. Ubuntu 26.04 keeps /tmp in memory, where Chromium's shared memory is refused space
# (fallocate ENOSPC): it drops requests and browser tests hang on a blank page.
systemctl mask tmp.mount
if mountpoint -q /tmp; then umount -l /tmp; fi
chmod 1777 /tmp
[ "$(findmnt -no FSTYPE -T /tmp)" != tmpfs ]   # no jobs on a machine where that did not work
systemctl disable --now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer || true
APT=(-o DPkg::Lock::Timeout=180 -o Acquire::Retries=3)
apt-get "${APT[@]}" update
apt-get "${APT[@]}" install -y --no-install-recommends \
  docker.io docker-buildx git git-lfs gh curl jq zip unzip zstd xz-utils rsync acl \
  build-essential pkg-config python3-venv postgresql-client

# Same user, uid and paths as GitHub's hosted image: cached virtualenvs hard-code them.
id runner 2>/dev/null || useradd -m -u 1001 -s /bin/bash runner
usermod -aG docker runner
echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/runner
install -d -o runner -g runner /opt/hostedtoolcache /home/runner/work

# GitHub's own limits (actions/runner-images, configure-limits.sh and configure-environment.sh).
printf '* %s\n' 'soft nofile 65536' 'hard nofile 65536' 'soft stack 16384' > /etc/security/limits.d/90-runner.conf
printf '%s\n' fs.inotify.max_user_watches=655360 fs.inotify.max_user_instances=1280 > /etc/sysctl.d/99-runner.conf
sysctl -q -p /etc/sysctl.d/99-runner.conf
ulimit -Ss 16384 && ulimit -n 65536   # what sudo passes on if its PAM setup does not read limits.d
[ "$(sudo -u runner -H bash -c 'ulimit -n')" = 65536 ]   # no jobs on a machine that did not take them

cd /home/runner
curl -fsSL --retry 5 -o /tmp/runner.tgz "https://github.com/actions/runner/releases/download/v@VERSION@/actions-runner-linux-x64-@VERSION@.tar.gz"
echo "@SHA256@  /tmp/runner.tgz" | sha256sum -c -
tar xzf /tmp/runner.tgz && rm /tmp/runner.tgz
./bin/installdependencies.sh || apt-get "${APT[@]}" install -y 'libicu[0-9][0-9]' libssl3t64
cat > .env <<'ENV'
LANG=C.UTF-8
ImageOS=ubuntu26
RUNNER_TOOL_CACHE=/opt/hostedtoolcache
AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache
ENV
chown -R runner:runner /home/runner
{ set +x; } 2>/dev/null   # keep the runner config out of the console log
# Not on the command line: every job's `ps` and `pgrep -f` would see a long random text, and a test that looks for a short
# name finds it there on some machines. The runner clears this variable before it takes a job.
install -m 600 -o runner -g runner /dev/null .setup && printf %s '@JITCONFIG@' > .setup
sudo -u runner -H bash -c 'export ACTIONS_RUNNER_INPUT_JITCONFIG="$(cat .setup)" && rm .setup && exec ./run.sh'
