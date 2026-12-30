# shellcheck shell=bash disable=SC2034  # sourced; the constants are read by the sourcer
# runner/ec2/_lib.sh — what up.sh, wire.sh and down.sh must agree on, in ONE place.
# Sourced, never executed. Functions + constants: no AWS or network calls.
#
# The runner NAME is the identity everything else derives from:
#   - Runner.name in canopy-web (what wire.sh discovers and down.sh retires),
#   - the CloudFormation stack (one box per stack),
#   - the per-agent bootstrap readiness rows (keyed by runner name).
# Two boxes must never share a name unless one is replacing the other.

#: The live box. No-argument up.sh / wire.sh / down.sh mean exactly this, as they
#: always have — changing either default would point a bare command at a
#: different stack than the one in production.
DEFAULT_RUNNER_NAME="cloud-ec2-1"
DEFAULT_STACK="canopy-cloud-runner"

#: The first-boot seed (shared by every runner stack, like all canopy/cloud-runner/*
#: secrets — see down.sh --purge-secrets) of cloud_runner.py: a JSON manifest plus N parts named
#: "<manifest>-part-<i>". Chunked because Secrets Manager caps a value at 65536
#: bytes and cloud_runner.py stopped fitting in one (2026-10-04: 91 KB gz+b64).
SEED_SECRET="canopy/cloud-runner/runner-seed"
SEED_PART_PREFIX="canopy/cloud-runner/runner-seed-part-"

# runner_name_ok <name> — a name usable as a Runner.name AND inside a stack name
# (CloudFormation: [A-Za-z][-A-Za-z0-9]*, <=128 chars).
runner_name_ok() {
  [[ "$1" =~ ^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$ ]]
}

# stack_for_name <runner-name> — the default stack for a runner name.
#   cloud-ec2-1    -> canopy-cloud-runner          (the live box, unchanged)
#   cloud-ec2-test -> canopy-cloud-runner-test     (a leading "cloud-ec2-" is dropped)
#   standby        -> canopy-cloud-runner-standby
stack_for_name() {
  local name="$1"
  if [[ "$name" == "$DEFAULT_RUNNER_NAME" ]]; then
    printf '%s\n' "$DEFAULT_STACK"
    return
  fi
  printf '%s-%s\n' "$DEFAULT_STACK" "${name#cloud-ec2-}"
}

# lost_with_it < <canopy-web's `…/sole-holdings` answer> — one line per secret nobody could
# open once the machine is gone: whose, its name, who lent it. Exit 0: none; 1: some, printed;
# 2: that was not an answer. Never read 2 as "none".
lost_with_it() {
  python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    rows, hidden = d["holdings"], d.get("hidden", 0)
except Exception:
    sys.exit(2)
for h in rows:
    whose = "vault " + h["vault"] if h.get("vault") else ", ".join(h["agents"])
    print("     - " + whose + ": " + h["name"] + (" (lent by " + h["lent_by"] + ")" if h.get("lent_by") else ""))
if hidden:
    print("     - " + str(hidden) + " more, of agents or vaults you cannot see")
sys.exit(1 if rows or hidden else 0)'
}

#: What marks an agent's session: every turn a runner starts has CANOPY_TURN_ID, and an
#: agent's repo sets CANOPY_AGENT in any session opened in it. A person's own shell or Claude
#: session has neither (CLAUDECODE and CANOPY_AGENT_SLUG can be there, so they do not count).
#: The same list: scripts/script_provenance.py, canopy_runner/pair.py.
AGENT_SESSION_VARS=(CANOPY_TURN_ID CANOPY_AGENT)

# refuse_in_agent_session <script> — exits when an agent's session runs a script that signs
# in with a person's own canopy-web token. Call it after the arguments are checked and
# before the token file is looked for.
refuse_in_agent_session() {
  local var
  for var in "${AGENT_SESSION_VARS[@]}"; do
    [[ -n "${!var:-}" ]] || continue
    echo "!! $1 signs in to canopy-web as the person whose token is on this machine, and this is an agent's session ($var is set)." >&2
    echo "   Nothing was read or changed. Ask that person to run it in their own terminal: runner/ec2/$1" >&2
    exit 1
  done
}

# whole_number <flag> <value> — exits unless the value is a whole number.
whole_number() {
  [[ "$2" =~ ^[0-9]{1,6}$ ]] || { echo "!! $1: a whole number, not '$2'" >&2; exit 1; }
}

# runner_uuid <flag> <value> — exits unless the value is a runner's id.
runner_uuid() {
  [[ "$2" =~ ^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$ ]] || { echo "!! $1: a runner's id (a uuid), not '$2'" >&2; exit 1; }
}
