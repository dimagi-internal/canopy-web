#!/usr/bin/env bash
# Spin DOWN a canopy cloud runner: delete its CloudFormation stack (instance, SG,
# role, key pair), remove the local SSH key, and RETIRE its runner row in
# canopy-web — which deletes every assignment row, source rule and workspace-order
# entry naming it, so nothing is left routing work at a box that no longer exists.
#
#   ./down.sh                          # the live box: stack canopy-cloud-runner, runner cloud-ec2-1
#   ./down.sh --name cloud-ec2-test    # a second box: stack canopy-cloud-runner-test
#   ./down.sh --keep-runner            # RECYCLE: leave the row for wire.sh to swap onto the new box
#   ./down.sh --purge-secrets          # also delete the shared secrets (refused while another
#                                      # runner stack still reads them)
#
# Before it deletes anything it asks canopy-web which vault values and lent tokens only this
# machine can open: they are gone with its keys. Any, and it stops; --accept-loss goes on.
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck source=_lib.sh
source ./_lib.sh

PROFILE="${AWS_PROFILE:-labs}"
REGION="${AWS_REGION:-us-east-1}"
AWS=(aws --profile "$PROFILE" --region "$REGION")
BASE_URL="https://canopy.dimagi.com"
TOKEN_FILE="$HOME/.claude/canopy/workbench-token"
NAME="$DEFAULT_RUNNER_NAME"
STACK_ARG=""
RUNNER_ID=""
PURGE=0
KEEP_RUNNER=0
ACCEPT_LOSS=0
STALE_SECONDS=90   # a box heartbeats every 20s; silent this long = gone

usage() {
  cat <<'USAGE'
usage: ./down.sh [options]

  --name <runner-name>   the runner to tear down (default cloud-ec2-1, the live box)
  --stack <stack>        its stack (default: the machine canopy-web says the runner is on, so a
                         renamed runner finds its own box; derived from --name if it has no row)
  --runner-id <uuid>     retire exactly this runner row instead of every row on the box
  --keep-runner          delete the stack but leave the runner row and its routing — for a
                         recycle, where ./wire.sh swaps the NEW box into the old one's slots.
                         (Retiring first would delete the rows wire.sh has to copy.)
  --purge-secrets        also delete the canopy/cloud-runner/* secrets. They are SHARED by
                         every runner stack, so this is refused while any other runner stack exists.
  --accept-loss          go on although some secrets can be opened by this machine alone (they are
                         listed; each has to be given again), or canopy-web could not be asked
  --base-url <url>       canopy-web (default https://canopy.dimagi.com)
  -h, --help             this
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --stack) STACK_ARG="$2"; shift 2 ;;
    --runner-id) RUNNER_ID="$2"; shift 2 ;;
    --keep-runner) KEEP_RUNNER=1; shift ;;
    --purge-secrets) PURGE=1; shift ;;
    --accept-loss) ACCEPT_LOSS=1; shift ;;
    --base-url) BASE_URL="${2%/}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown arg: $1" >&2; usage; exit 1 ;;
  esac
done

runner_name_ok "$NAME" || { echo "!! invalid runner name '$NAME'" >&2; exit 1; }
[[ -z "$RUNNER_ID" ]] || runner_uuid --runner-id "$RUNNER_ID"
refuse_in_agent_session down.sh
STACK="${STACK_ARG:-${STACK:-}}"   # settled below, once canopy-web can be asked

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if [[ "$KEEP_RUNNER" != "1" ]]; then
  [[ -f "$TOKEN_FILE" ]] || {
    echo "!! no canopy-web token at $TOKEN_FILE — needed to retire the runner row." >&2
    echo "   Mint one (/canopy:canopy-web-pat-mint), or pass --keep-runner to leave the row." >&2
    exit 1
  }
fi
CANOPY_TOKEN="$(cat "$TOKEN_FILE" 2>/dev/null || true)"

api() {  # METHOD PATH -> body on stdout
  curl -sS -X "$1" "${BASE_URL}$2" -H "Authorization: Bearer ${CANOPY_TOKEN}"
}

# Every agent the token can see, as {"items": [...]}. The flat list first; a
# token whose workspaces span more than one tenant tree gets a 422 there
# (canopy-web's read rule), so then ask each workspace by name.
agents_json() {
  local flat
  flat="$(api GET "/api/agents/?limit=200")"
  if printf '%s' "$flat" | python3 -c 'import json,sys; sys.exit(0 if isinstance(json.load(sys.stdin).get("items"), list) else 1)' 2>/dev/null; then
    printf '%s\n' "$flat"
    return 0
  fi
  local ws
  for ws in $(api GET "/api/workspaces/" | python3 -c 'import json,sys; print(" ".join(w["slug"] for w in json.load(sys.stdin)))'); do
    api GET "/api/w/${ws}/agents/?limit=200"
    echo
  done | python3 -c '
import json, sys
seen = {}
for line in sys.stdin:
    try:
        d = json.loads(line)
    except Exception:
        continue
    for a in d.get("items") or []:
        seen.setdefault(a["slug"], a)
print(json.dumps({"items": list(seen.values())}))
'
}

# Every runner the token can see, as a JSON list — the flat list, or (a token that
# spans tenant trees gets a 422 there) each workspace's, merged. Fails if canopy-web
# gave no list at all: "could not ask" must never read as "no such runner".
runners_json() {
  local ws
  {
    api GET /api/harness/runners/; echo
    for ws in $(api GET "/api/workspaces/" | python3 -c '
import json, sys
try: print(" ".join(w["slug"] for w in json.load(sys.stdin)))
except Exception: pass'); do
      api GET "/api/w/${ws}/harness/runners/"; echo
    done
  } | python3 -c '
import json, sys
seen, answered = {}, False
for line in sys.stdin:
    try: rows = json.loads(line)
    except Exception: continue
    if isinstance(rows, list):
        answered = True
        for r in rows: seen.setdefault(r["id"], r)
if not answered: sys.exit("!! canopy-web gave no list of runners")
print(json.dumps(list(seen.values())))
'
}

# ── 0. which stack ───────────────────────────────────────────────────────────────
# A runner can be RENAMED in canopy-web after its stack is made, so its name need not
# give its stack. Its row says which
# machine it is on (`machine`, the stack's name), and what it was first called
# (`paired_as`). Two boxes answering to one name (a recycle) is not ours to guess.
if [[ -z "$STACK" ]]; then
  STACK="$(stack_for_name "$NAME")"
  if [[ -n "$CANOPY_TOKEN" ]]; then
    runners_json > "$TMP/all.json" || { echo "   Pass --stack to name it yourself. Nothing was changed." >&2; exit 1; }
    FOUND="$(NAME="$NAME" RID="$RUNNER_ID" DERIVED="$STACK" PREFIX="$DEFAULT_STACK" python3 - "$TMP/all.json" <<'PY'
import json, os, sys
E = os.environ
rows = [r for r in json.load(open(sys.argv[1])) if r.get("kind") == "cloud" and r.get("status") != "retired"]
if E["RID"]:
    mine = [r for r in rows if r["id"] == E["RID"]]
else:
    mine = [r for r in rows if r.get("name") == E["NAME"]] or [r for r in rows if r.get("paired_as") == E["NAME"]]
stacks = {r.get("machine") or "" for r in mine} - {""}
foreign = {m for m in stacks if m != E["PREFIX"] and not m.startswith(E["PREFIX"] + "-")}
if foreign:
    sys.exit(f"!! {E['NAME']} is on {', '.join(sorted(foreign))}, not a standalone runner stack (a fleet's machine: fleet.sh)")
if len(stacks) > 1:
    sys.exit(f"!! {E['NAME']} names runners on several boxes: {', '.join(sorted(stacks))}. Pass --stack with the one to delete.")
if stacks:
    print(stacks.pop())
elif any((r.get("paired_as") or r.get("name")) != r.get("name") for r in mine):
    sys.exit(f"!! {E['NAME']} was renamed and canopy-web does not know its machine. Pass --stack.")
PY
)" || { echo "   Nothing was changed." >&2; exit 1; }
    [[ -z "$FOUND" ]] || STACK="$FOUND"
  fi
fi
echo ">> runner '$NAME' / stack '$STACK'"

# Purge guard FIRST, before anything is deleted: the secrets are shared, and the
# live box re-reads canopy-pat on every service start.
if [[ "$PURGE" == "1" ]]; then
  OTHERS=$("${AWS[@]}" cloudformation list-stacks \
    --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE UPDATE_ROLLBACK_COMPLETE ROLLBACK_COMPLETE \
      CREATE_IN_PROGRESS UPDATE_IN_PROGRESS \
    --query "StackSummaries[?starts_with(StackName, '${DEFAULT_STACK}')].StackName" --output text \
    | tr '\t' '\n' | grep -vxE "${STACK}(-ecdh|-observe-grant)?" | grep -v '^$' || true)
  if [[ -n "$OTHERS" ]]; then
    echo "!! --purge-secrets refused: these runner stacks still read canopy/cloud-runner/*:" >&2
    echo "$OTHERS" | sed 's/^/     /' >&2
    echo "   Tear them down first, or drop --purge-secrets. Nothing was changed." >&2
    exit 1
  fi
fi

# ── the secrets that go with it ──────────────────────────────────────────────────
# Asked before anything is deleted, --keep-runner too: a recycled box has new keys. The rows
# are the ones retired below, plus any of them still heartbeating (this box is, until it goes).
stop_unless_accepted() {  # <why>
  [[ "$ACCEPT_LOSS" == "1" ]] && { echo "   --accept-loss: going on."; return 0; }
  echo "!! $1 Nothing was changed." >&2
  echo "   Give each one again after, or first let another running machine of the agent get a copy" >&2
  echo "   (route the agent to it as well and wait a few minutes). Or pass --accept-loss." >&2
  exit 1
}
if [[ -z "$CANOPY_TOKEN" ]]; then
  stop_unless_accepted "no canopy-web token at $TOKEN_FILE, so which secrets only this machine can open is unknown."
else
  runners_json > "$TMP/before.json" || { echo "   Nothing was changed." >&2; exit 1; }
  ASK="$(NAME="$NAME" RID="$RUNNER_ID" STACK="$STACK" python3 - "$TMP/before.json" <<'PY'
import json, os, sys
E = os.environ
ids = [E["RID"]] if E["RID"] else []
for r in json.load(open(sys.argv[1])):
    machine = r.get("machine") or ""
    named = not E["RID"] and not machine and E["NAME"] in (r.get("name"), r.get("paired_as"))
    if r.get("kind") == "cloud" and r.get("status") != "retired" and (machine == E["STACK"] or named):
        ids.append(r["id"])
ids = list(dict.fromkeys(ids))
if ids:
    print(ids[0] + "/sole-holdings?machine=true" + "".join("&also=" + i for i in ids[1:]))
PY
)"
  if [[ -n "$ASK" ]]; then
    RC=0; LOST="$(api GET "/api/harness/runners/${ASK}" | lost_with_it)" || RC=$?
    if [[ "$RC" == "1" ]]; then
      echo ">> only this machine can open these, and they are lost when it goes:"
      echo "$LOST"
      stop_unless_accepted "some secrets can be opened by this machine alone."
    elif [[ "$RC" != "0" ]]; then
      stop_unless_accepted "canopy-web did not say which secrets only this machine can open."
    fi
  elif "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
    stop_unless_accepted "canopy-web lists no runner on $STACK, so which secrets only this machine can open is unknown."
  fi
fi

# ── 1. the stack ─────────────────────────────────────────────────────────────────
# The stacks beside it first: the observe grant (a policy on the runner's role, which
# CloudFormation cannot delete while it is attached), then the ECDH key stack (up.sh
# made it; it names the role). The KMS keys themselves are RETAINED by that stack, so
# they are listed at the end for a person to schedule.
if "${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}-observe-grant" >/dev/null 2>&1; then
  echo ">> deleting observe grant stack ${STACK}-observe-grant"
  "${AWS[@]}" cloudformation delete-stack --stack-name "${STACK}-observe-grant"
  "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "${STACK}-observe-grant"
fi
KEYS=""
if "${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}-ecdh" >/dev/null 2>&1; then
  KEYS="$("${AWS[@]}" cloudformation describe-stack-resources --stack-name "${STACK}-ecdh" \
    --query "StackResources[?ResourceType=='AWS::KMS::Key'].PhysicalResourceId" --output text)"
  echo ">> deleting ECDH key stack ${STACK}-ecdh"
  "${AWS[@]}" cloudformation delete-stack --stack-name "${STACK}-ecdh"
  "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "${STACK}-ecdh"
fi
if "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  echo ">> deleting stack $STACK"
  "${AWS[@]}" cloudformation delete-stack --stack-name "$STACK"
  "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "$STACK"
  echo "==> stack deleted."
else
  echo "   stack $STACK does not exist — nothing to delete"
fi
rm -f "./${STACK}-key.pem"

# ── 2. the runner row (and with it every route to it) ────────────────────────────
# After the stack, never before: a retired runner 404s its own box, and a box
# that is still running would re-pair as a fresh row.
#
# Every row ON THIS MACHINE (one box can host several runners), and any with this name
# whose machine is unknown — but only rows that have gone SILENT: the stack's box is
# gone, so its rows stop heartbeating. A row with this name that is still heartbeating
# belongs to some other box (a replacement wire.sh already swapped in) and is
# left alone — retiring it would take a live runner out of the fleet.
if [[ "$KEEP_RUNNER" == "1" ]]; then
  echo "   --keep-runner: leaving the '$NAME' runner row and its routing for wire.sh"
else
  if [[ -n "$RUNNER_ID" ]]; then
    printf '%s\n' "$RUNNER_ID" > "$TMP/retire.txt"
  else
    echo ">> finding runner rows on '$STACK' (or named '$NAME') that stopped heartbeating"
    for _ in $(seq 1 36); do
      runners_json > "$TMP/runners.json"
      WAITING=$(NAME="$NAME" STACK="$STACK" STALE="$STALE_SECONDS" python3 - "$TMP/runners.json" "$TMP/retire.txt" <<'PY'
import datetime as dt, json, os, sys
rows = json.load(open(sys.argv[1]))
now = dt.datetime.now(dt.timezone.utc)
stale, fresh = [], []
for r in rows if isinstance(rows, list) else []:
    if r.get("kind") != "cloud" or r.get("status") == "retired":
        continue
    machine = r.get("machine") or ""
    named = os.environ["NAME"] in (r.get("name"), r.get("paired_as"))
    if machine != os.environ["STACK"] and not (named and not machine):
        continue
    hb = r.get("last_heartbeat_at")
    age = (now - dt.datetime.fromisoformat(hb.replace("Z", "+00:00"))).total_seconds() if hb else 1e9
    (stale if age >= float(os.environ["STALE"]) else fresh).append((r["id"], int(age)))
open(sys.argv[2], "w").write("".join(f"{i}\n" for i, _ in stale))
for i, age in fresh:
    print(f"{i} (last heartbeat {age}s ago)")
PY
)
      [[ -z "$WAITING" ]] && break
      sleep 5
    done
    if [[ -n "${WAITING:-}" ]]; then
      echo "   still heartbeating, so NOT this stack's box — left alone:"
      echo "$WAITING" | sed 's/^/     /'
    fi
  fi
  if [[ -s "$TMP/retire.txt" ]]; then
    while IFS= read -r rid; do
      [[ -n "$rid" ]] || continue
      # The box is gone and the loss was settled above: nothing left to refuse for.
      api POST "/api/harness/runners/${rid}/retire?accept_loss=true" > "$TMP/retire-out.json"
      python3 -c "
import json, sys
r = json.load(open('$TMP/retire-out.json'))
if not isinstance(r, dict) or 'dropped_routes' not in r:
    sys.exit('   !! retire $rid failed: ' + json.dumps(r)[:300])
d = r['dropped_routes']
print(f\"   retired $rid ({r.get('runner')}): {len(d)} route(s) dropped\")
for x in d:
    print(f\"     - {x['agent']} {x['source'] or 'default order'}{' for ' + x['actor'] if x['actor'] else ''}\")
"
    done < "$TMP/retire.txt"

    # Verify rather than trust: no agent's list or rules may still name it.
    agents_json > "$TMP/agents.json"
    LEFT=0
    for slug in $(python3 -c "import json;print(' '.join(a['slug'] for a in json.load(open('$TMP/agents.json')).get('items', [])))"); do
      api GET "/api/agents/${slug}/runners" > "$TMP/v-rows.json"
      api GET "/api/agents/${slug}/runner-rules" > "$TMP/v-rules.json"
      if python3 - "$TMP/retire.txt" "$TMP/v-rows.json" "$TMP/v-rules.json" <<'PY'
import json, sys
ids = set(filter(None, open(sys.argv[1]).read().split()))
hit = 0
for f in sys.argv[2:]:
    rows = json.load(open(f))
    hit += sum(1 for r in rows if isinstance(rows, list) and r.get("runner_id") in ids)
sys.exit(1 if hit else 0)
PY
      then :; else echo "   !! $slug still routes to a retired runner"; LEFT=1; fi
    done
    [[ "$LEFT" == "0" ]] && echo "==> runner retired; no assignment rows or rules name it."
  else
    echo "   no silent '$NAME' runner row to retire"
  fi
fi

if [[ -n "$KEYS" ]]; then
  echo "   KMS keys kept (the key stack retains them; no box can use them now). Once every vault"
  echo "   has another holder, schedule each (cancellable for 30 days):"
  for k in $KEYS; do
    echo "     aws --profile $PROFILE --region $REGION kms schedule-key-deletion --key-id $k --pending-window-in-days 30"
  done
fi

# ── 3. secrets (optional) ────────────────────────────────────────────────────────
if [[ "$PURGE" == "1" ]]; then
  # Every secret a runner stack reads. The four a human stages via secrets.sh, the
  # first-boot seed up.sh publishes (manifest + parts), and the legacy single-value
  # seed (runner-code + runner-code-sha) that older stacks read.
  # gog-keyring-password must be listed: a "full" purge that left it
  # behind would let a rebuild pass on inherited state — the exact false green a
  # purge-then-rebuild exists to rule out. Kept in step with
  # secrets.sh/up.sh/_lib.sh/runner.cfn.yaml by tests/test_purge_secrets_is_complete.py.
  for s in canopy/cloud-runner/canopy-pat \
           canopy/cloud-runner/gog-keyring-password \
           canopy/cloud-runner/runner-seed \
           canopy/cloud-runner/runner-code \
           canopy/cloud-runner/runner-code-sha; do
    echo ">> deleting secret $s"
    "${AWS[@]}" secretsmanager delete-secret --secret-id "$s" --force-delete-without-recovery >/dev/null || true
  done
  # The seed's parts are a family (one per 60 KB), so they go by prefix.
  # shellcheck disable=SC2043  # a list of one today; a new family is one more word
  for prefix in canopy/cloud-runner/runner-seed-part-; do
    "${AWS[@]}" secretsmanager list-secrets --filters "Key=name,Values=$prefix" \
      --query 'SecretList[].Name' --output text | tr '\t' '\n' | while read -r s; do
      [[ -n "$s" && "$s" != "None" ]] || continue
      echo ">> deleting secret $s"
      "${AWS[@]}" secretsmanager delete-secret --secret-id "$s" --force-delete-without-recovery >/dev/null || true
    done
  done
fi
