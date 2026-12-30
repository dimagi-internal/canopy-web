#!/usr/bin/env bash
# A runner FLEET: an Auto Scaling group of interchangeable cloud runners that
# canopy-web grows and shrinks with the work waiting for it (README "Runner fleets").
#
#   aws sso login --profile labs
#   ./fleet.sh up   --name dimagi --workspace dimagi [--instance-type m7i.xlarge]
#                   [--min 1] [--max 4] [--warm 1] [--agents ace,eva] [--projects canopy-web]
#                   [--account-list "jj credentials"] [--volume-size 60]
#                   [--runners tree:dimagi,tree:marshellis [--remove-tree <ws>]]
#   ./fleet.sh keys --name dimagi
#   ./fleet.sh down --name dimagi [--accept-loss]
#
# `keys` gives an approved fleet whose -ecdh stack predates RSA keys its RSA-4096 keys
# (docs/runbooks/runner-rsa-keys.md), and touches nothing else: not the fleet's own
# stack, its members, its bounds or its settings. It keeps the stack's tree key slots,
# prints each new key's fingerprint from KMS and sends the keys to canopy-web, where
# they wait for your passkey. Running it again changes nothing.
#
# `up` builds (or updates) the stack canopy-fleet-<name> and its -ecdh key stack,
# then asks canopy-web for the fleet with YOUR workbench token and prints the approve
# link: one passkey touch, once, ever. From then on every instance the group starts
# joins by itself — AWS vouches for it — and canopy-web sizes the group. Re-running
# `up` on an approved fleet updates the stack and the bounds; it asks nothing.
#
# `--account-list`: the members read one of your existing account lists (by name or
# id) — a list other runners of yours already read, in this workspace tree or another;
# without it the fleet gets a new set of its own. Only asked when the fleet is created.
#
# `--runners`: every member runs one runner per workspace tree listed (the fleet's own
# --workspace among them), each its own user, runner and KMS key, as on a box of several
# runners. Each OTHER tree is offered to canopy-web and printed with its approve link:
# an ADMIN of THAT tree's root workspace approves it (you, if you are one; else send
# them the link). You must be able to run work at each tree's root. Until then its runners wait and the fleet's own still run. A tree's key
# slot is pinned; dropping a tree needs --remove-tree <ws> (it is retired in canopy-web).
#
# `--volume-size`: GiB of disk per member (default 60, kept on a re-run). Every tree of
# --runners shares it. A change reaches members started after it, not running ones.
#
# `down` retires the fleet in canopy-web (nothing joins, the scaler lets go), empties
# the group (each member's chats move as it goes), then deletes both stacks. The KMS
# key is retained by its stack's policy.
#
# `down` and --remove-tree stop before anything changes while the machines that go are the
# only ones that can open a vault value or a token somebody lent an agent, and list them.
# --accept-loss goes on: each has to be given again.
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck source=_lib.sh
source ./_lib.sh

PROFILE="${AWS_PROFILE:-labs}"
REGION="${AWS_REGION:-us-east-1}"
AWS=(aws --profile "$PROFILE" --region "$REGION")
BASE_URL="${CANOPY_BASE_URL:-https://canopy.dimagi.com}"
TOKEN_FILE="$HOME/.claude/canopy/workbench-token"
CMD="${1:-}"; shift || true
NAME="" WORKSPACE="" INSTANCE_TYPE="" MIN=1 MAX=4 WARM=1 AGENTS="" PROJECTS="" APPROVE_MINUTES=30 ACCOUNT_LIST=""
RUNNERS="" REMOVE_TREES="" VOLUME_SIZE="" ACCEPT_LOSS=false

usage() {
  sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-2}"
}
die() { echo "!! $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --workspace) WORKSPACE="$2"; shift 2 ;;
    --instance-type) INSTANCE_TYPE="$2"; shift 2 ;;
    --min) MIN="$2"; shift 2 ;;
    --max) MAX="$2"; shift 2 ;;
    --warm) WARM="$2"; shift 2 ;;
    --agents) AGENTS="$2"; shift 2 ;;
    --projects) PROJECTS="$2"; shift 2 ;;
    --approve-minutes) APPROVE_MINUTES="$2"; shift 2 ;;
    --account-list) ACCOUNT_LIST="$2"; shift 2 ;;
    --runners) RUNNERS="$2"; shift 2 ;;
    --volume-size) VOLUME_SIZE="$2"; shift 2 ;;
    --remove-tree) REMOVE_TREES="${REMOVE_TREES:+$REMOVE_TREES,}$2"; shift 2 ;;
    --accept-loss) ACCEPT_LOSS=true; shift ;;
    -h|--help) usage 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[[ "$CMD" == "up" || "$CMD" == "down" || "$CMD" == "keys" ]] || usage
if [[ "$CMD" == "keys" ]]; then
  # Everything but the name comes from the live stacks: there is nothing to restate.
  [[ -z "$WORKSPACE$INSTANCE_TYPE$AGENTS$PROJECTS$ACCOUNT_LIST$RUNNERS$REMOVE_TREES$VOLUME_SIZE" ]] \
    || die "keys takes --name only: it reads everything else from the fleet's stacks"
fi
[[ "$NAME" =~ ^[a-z]([a-z0-9-]{0,38}[a-z0-9])?$ ]] || die "--name: a lowercase slug of at most 40 characters"
whole_number --min "$MIN"
whole_number --max "$MAX"
whole_number --warm "$WARM"
whole_number --approve-minutes "$APPROVE_MINUTES"
(( MIN >= 1 && MIN <= MAX )) || die "--min must be at least 1 and at most --max"
[[ -z "$VOLUME_SIZE" || "$VOLUME_SIZE" =~ ^[1-9][0-9]*$ ]] || die "--volume-size: a whole number of GiB"
# extra_trees [<the fleet's own tree>] — --runners' other trees (tree:<ws>,…: trees only, the
# fleet's own among them, fleet.cfn.yaml's Runners). With no own tree, only the list is checked.
extra_trees() {
  RUNNERS="$RUNNERS" HOME_WS="$1" python3 - <<'PY'
import os, re, sys
items = [x.strip() for x in os.environ["RUNNERS"].split(",") if x.strip()]
ids = []
for item in items:
    m = re.fullmatch(r"tree:([a-z0-9][a-z0-9-]{0,27})", item)
    if not m:
        sys.exit(f"!! --runners: '{item}' — a fleet's members run tree:<workspace> runners only")
    ids.append(m.group(1))
if len(set(ids)) != len(ids):
    sys.exit("!! --runners names a tree twice")
home = os.environ["HOME_WS"]
if home and home not in ids:
    sys.exit(f"!! --runners must include the fleet's own tree, tree:{home}")
print(" ".join(i for i in ids if i != home))
PY
}
[[ -z "$RUNNERS" ]] || extra_trees "$WORKSPACE" >/dev/null || exit 1
refuse_in_agent_session fleet.sh
STACK="canopy-fleet-${NAME}"

for tool in aws python3 git curl; do
  command -v "$tool" >/dev/null 2>&1 || die "'$tool' is not on PATH"
done
CANOPY_TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE" 2>/dev/null || true)"
TMPC="$(mktemp -d)"
trap 'rm -rf "$TMPC"' EXIT
canopy() {  # canopy METHOD PATH [json-body] — body to stdout, HTTP code to $TMPC/code
  local method="$1" path="$2" body="${3:-}"
  local args=(-sS -o "$TMPC/body" -w '%{http_code}' -X "$method" "${BASE_URL}${path}"
              -H "Authorization: Bearer ${CANOPY_TOKEN}")
  [[ -n "$body" ]] && args+=(-H 'Content-Type: application/json' --data "$body")
  curl "${args[@]}" > "$TMPC/code" 2>/dev/null || echo 000 > "$TMPC/code"
  cat "$TMPC/body" 2>/dev/null || true
}
json() {  # json <file> <python expression over d>
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(eval(sys.argv[2]))' "$1" "$2"
}
canopy GET /api/harness/runner-fleets/ > "$TMPC/fleets.json"
[[ "$(cat "$TMPC/code")" == "200" ]] \
  || die "your workbench token at $TOKEN_FILE is dead or missing (HTTP $(cat "$TMPC/code")) — run /canopy:canopy-web-pat-mint"
"${AWS[@]}" sts get-caller-identity --query Account --output text >/dev/null \
  || die "AWS credentials for profile '$PROFILE' are not valid — run: aws sso login --profile $PROFILE"
FLEET_ID=$(NAME="$NAME" python3 -c 'import json,os,sys
print(next((f["id"] for f in json.load(open(sys.argv[1])) if f["name"] == os.environ["NAME"]), ""))' "$TMPC/fleets.json")

# ── down ─────────────────────────────────────────────────────────────────────────
if [[ "$CMD" == "down" ]]; then
  if [[ -n "$FLEET_ID" ]]; then
    canopy POST "/api/harness/runner-fleets/${FLEET_ID}/retire?accept_loss=${ACCEPT_LOSS}" > "$TMPC/retire.json"
    if [[ "$(cat "$TMPC/code")" == "409" ]]; then
      echo "   only this fleet's machines can open these, and they are lost when it goes:" >&2
      lost_with_it < "$TMPC/retire.json" >&2 || true
      die "nothing was changed. Have another machine get a copy first, or pass --accept-loss"
    fi
    [[ "$(cat "$TMPC/code")" == "200" ]] || die "canopy-web could not retire fleet $NAME (HTTP $(cat "$TMPC/code"))"
    echo ">> fleet $NAME retired in canopy-web: nothing joins, the scaler has let go"
  fi
  if "${AWS[@]}" autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$STACK" \
       --query 'AutoScalingGroups[0].AutoScalingGroupName' --output text 2>/dev/null | grep -q "$STACK"; then
    echo ">> emptying group $STACK (each member's chats move as it goes)"
    # canopy-web protects every member from scale-in and lifts it only while the
    # fleet is live; once retired nothing lifts it, and a protected member never leaves.
    ids=$("${AWS[@]}" autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$STACK" \
            --query 'AutoScalingGroups[0].Instances[?ProtectedFromScaleIn].InstanceId' --output text 2>/dev/null || true)
    if [[ -n "$ids" && "$ids" != "None" ]]; then
      # shellcheck disable=SC2086
      "${AWS[@]}" autoscaling set-instance-protection --auto-scaling-group-name "$STACK" \
        --instance-ids $ids --no-protected-from-scale-in
    fi
    # One still waiting on the launch hook (it never joined: a fleet that was never
    # approved) is held there for an hour, and the stack delete waits on it.
    waiting=$( { "${AWS[@]}" autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$STACK" \
                   --query 'AutoScalingGroups[0].Instances[?ends_with(LifecycleState, `Pending:Wait`)].InstanceId' --output text
                 "${AWS[@]}" autoscaling describe-warm-pool --auto-scaling-group-name "$STACK" \
                   --query 'Instances[?ends_with(LifecycleState, `Pending:Wait`)].InstanceId' --output text; } 2>/dev/null || true)
    for i in $waiting; do
      [[ "$i" == "None" ]] && continue
      "${AWS[@]}" autoscaling complete-lifecycle-action --auto-scaling-group-name "$STACK" \
        --lifecycle-hook-name canopy-ready --instance-id "$i" --lifecycle-action-result ABANDON >/dev/null 2>&1 || true
    done
    "${AWS[@]}" autoscaling update-auto-scaling-group --auto-scaling-group-name "$STACK" \
      --min-size 0 --max-size 0 --desired-capacity 0
    "${AWS[@]}" autoscaling delete-warm-pool --auto-scaling-group-name "$STACK" --force-delete >/dev/null 2>&1 || true
    for _ in $(seq 1 60); do
      n=$("${AWS[@]}" autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$STACK" \
            --query 'length(AutoScalingGroups[0].Instances)' --output text 2>/dev/null || echo 0)
      [[ "$n" == "0" || "$n" == "None" ]] && break
      sleep 10
    done
  fi
  for s in "$STACK" "${STACK}-ecdh"; do
    if "${AWS[@]}" cloudformation describe-stacks --stack-name "$s" >/dev/null 2>&1; then
      echo ">> deleting stack $s"
      "${AWS[@]}" cloudformation delete-stack --stack-name "$s"
      "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "$s"
    fi
  done
  echo "==> DOWN. fleet $NAME"
  exit 0
fi

# ── up ───────────────────────────────────────────────────────────────────────────
# Only an APPROVED fleet is one to update. A pending one (its approval ran out) is
# asked for again, which replaces its invitation, and its group stays empty until then.
FLEET_ID=$(NAME="$NAME" python3 -c 'import json,os,sys
print(next((f["id"] for f in json.load(open(sys.argv[1]))
            if f["name"] == os.environ["NAME"] and f.get("status") == "active"), ""))' "$TMPC/fleets.json")
[[ "$CMD" == "up" || -n "$FLEET_ID" ]] \
  || die "no approved fleet of yours is called $NAME: keys adds keys to an approved fleet (fleet.sh up makes one)"
if [[ -z "$FLEET_ID" ]]; then
  [[ -n "$WORKSPACE" ]] || die "a new fleet needs --workspace <slug>: the workspace its members serve"
  canopy GET "/api/harness/runner-invitations/check?workspace=${WORKSPACE}" > "$TMPC/check.json"
  [[ "$(cat "$TMPC/code")" == "200" ]] \
    || die "you may not run work in workspace '$WORKSPACE' (HTTP $(cat "$TMPC/code")): $(cat "$TMPC/check.json")"
fi
# The fleet's own tree: --workspace, or the existing fleet's.
HOME_WS="${WORKSPACE:-$(NAME="$NAME" python3 -c 'import json,os,sys
print(next((f["workspace"] for f in json.load(open(sys.argv[1])) if f["name"] == os.environ["NAME"]), ""))' "$TMPC/fleets.json")}"
EXTRA_TREES=""
if [[ -n "$RUNNERS" ]]; then
  EXTRA_TREES="$(extra_trees "$HOME_WS")" || exit 1
  for ws in $EXTRA_TREES; do
    canopy GET "/api/harness/runner-invitations/check?workspace=${ws}" > "$TMPC/check.json"
    [[ "$(cat "$TMPC/code")" == "200" ]] \
      || die "tree '$ws': you hold root on every member, so you must be able to run work there (HTTP $(cat "$TMPC/code")): $(cat "$TMPC/check.json")"
  done
  echo ">> runners per member: $RUNNERS (other trees: ${EXTRA_TREES:-none})"
fi
tree_id_of() {  # <workspace> — the id of the fleet's tree for it, from $TMPC/fleet.json
  WS="$1" python3 -c 'import json,os,sys
print(next((t["id"] for t in json.load(open(sys.argv[1])).get("trees", [])
            if t["workspace"] == os.environ["WS"]), ""))' "$TMPC/fleet.json" 2>/dev/null || true
}
# A tree that leaves takes its key with it (the slot goes blank below), so what only its
# runners can open is asked before any stack is touched.
if [[ -n "$REMOVE_TREES" && -n "$FLEET_ID" && "$ACCEPT_LOSS" != "true" ]]; then
  canopy GET "/api/harness/runner-fleets/${FLEET_ID}" > "$TMPC/fleet.json"
  for ws in ${REMOVE_TREES//,/ }; do
    tree_id=$(tree_id_of "$ws")
    [[ -n "$tree_id" ]] || continue
    RC=0; LOST=$(canopy GET "/api/harness/runner-fleets/trees/${tree_id}/sole-holdings" | lost_with_it) || RC=$?
    [[ "$RC" == "0" ]] && continue
    [[ "$RC" == "1" ]] && printf '   only the runners of tree %s can open these, and they are lost with it:\n%s\n' "$ws" "$LOST" >&2
    [[ "$RC" == "1" ]] || echo "   canopy-web did not say which secrets only the runners of tree $ws can open" >&2
    die "nothing was changed. Have another machine get a copy first, or pass --accept-loss"
  done
fi
# The fleet's own stack, its seed and its members: `up` only. `keys` leaves them as they are.
if [[ "$CMD" == "up" ]]; then
INSTANCE_TYPE="${INSTANCE_TYPE:-m7i.xlarge}"
# Turns one more member is expected to absorb (one per 1.5 GiB), so canopy-web knows how many
# to start for the turns waiting. An estimate for growing, not a limit: a member takes what its
# memory holds (cloud_runner.py's `claim_gate`).
MEM=$("${AWS[@]}" ec2 describe-instance-types --instance-types "$INSTANCE_TYPE" \
        --query 'InstanceTypes[0].MemoryInfo.SizeInMiB' --output text) || die "no instance type $INSTANCE_TYPE"
MEMBER_TURNS=$(( MEM / 1536 )); (( MEMBER_TURNS >= 1 )) || MEMBER_TURNS=1

# The first-boot seed every member installs (as up.sh publishes it): a fleet must
# not start members on whatever seed a box last left in Secrets Manager.
CODE_SHA=$(git log -1 --format=%H -- cloud_runner.py 2>/dev/null || true)
CODE_AT=$(git log -1 --format=%ct -- cloud_runner.py 2>/dev/null || true)
[[ -n "$CODE_SHA" ]] || die "cannot resolve the runner source sha (shallow clone?)"
[[ -z "$(git status --porcelain -- cloud_runner.py)" ]] || die "uncommitted changes to cloud_runner.py — commit them first"
put_secret() {  # <id> <file> <description>
  if "${AWS[@]}" secretsmanager describe-secret --secret-id "$1" >/dev/null 2>&1; then
    "${AWS[@]}" secretsmanager put-secret-value --secret-id "$1" --secret-string "file://$2" >/dev/null
  else
    "${AWS[@]}" secretsmanager create-secret --name "$1" --description "$3" --secret-string "file://$2" >/dev/null
  fi
}
PARTS=$(python3 seed.py build cloud_runner.py "$TMPC/seed" --sha "$CODE_SHA" --committed-at "${CODE_AT:-0}")
echo ">> publishing cloud_runner.py seed ${CODE_SHA:0:12} ($PARTS part(s))"
for (( i = 0; i < PARTS; i++ )); do
  put_secret "${SEED_PART_PREFIX}$i" "$TMPC/seed/part-$i" "cloud_runner.py seed part $i — published by up.sh/fleet.sh"
done
put_secret "$SEED_SECRET" "$TMPC/seed/manifest.json" "cloud_runner.py seed manifest — published by up.sh/fleet.sh"

echo ">> rendering the fleet template (runner.cfn.yaml's own cloud-init)"
python3 fleet_template.py fleet.cfn.yaml runner.cfn.yaml > fleet.rendered.cfn.yaml
"${AWS[@]}" cloudformation validate-template --template-body file://fleet.rendered.cfn.yaml >/dev/null
PARAMS=("FleetName=$NAME" "InstanceType=$INSTANCE_TYPE" "MaxMembers=$MAX")
# Only the zones that offer the type: AWS otherwise tries one that does not (us-east-1e
# has no t3) and launches late, after a failed attempt.
ZONES=$("${AWS[@]}" ec2 describe-instance-type-offerings --location-type availability-zone \
          --filters "Name=instance-type,Values=$INSTANCE_TYPE" --query 'InstanceTypeOfferings[].Location' \
          --output text | tr -s '\t ' '\n' | sort | paste -sd, -)
[[ -n "$ZONES" ]] || die "no zone in $REGION offers $INSTANCE_TYPE"
PARAMS+=("Zones=$ZONES")
[[ -n "$WORKSPACE" ]] && PARAMS+=("RunnerWorkspace=$WORKSPACE")
[[ -n "$AGENTS" ]] && PARAMS+=("RunnerAgents=$AGENTS" "AgentSlugs=$AGENTS")
[[ -n "$PROJECTS" ]] && PARAMS+=("RunnerProjects=$PROJECTS")
[[ -n "$RUNNERS" ]] && PARAMS+=("Runners=$RUNNERS")
[[ -n "$VOLUME_SIZE" ]] && PARAMS+=("VolumeSize=$VOLUME_SIZE")
[[ -n "$RUNNERS" && -z "$WORKSPACE" ]] && PARAMS+=("RunnerWorkspace=$HOME_WS")
deploy_group() {  # <min members> <warm pool size>
  "${AWS[@]}" cloudformation deploy --stack-name "$STACK" --template-file fleet.rendered.cfn.yaml \
    --capabilities CAPABILITY_NAMED_IAM --parameter-overrides "${PARAMS[@]}" \
    "MinMembers=$1" "WarmPoolSize=$2" --no-fail-on-empty-changeset
}
if [[ -z "$FLEET_ID" ]]; then
  # A new fleet's group starts EMPTY. An instance reports ready (the group's launch
  # hook, which the stack waits on) only after it has joined, and it can join only
  # once canopy-web knows the fleet and you have approved it — so the group is
  # sized after that, below.
  echo ">> deploying $STACK (an empty group, until the fleet is approved)"
  deploy_group 0 0
else
  echo ">> deploying $STACK"
  deploy_group "$MIN" "$WARM"
fi
fi  # up only
ROLE_ARN=$("${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='RoleArn'].OutputValue" --output text)

# Each other tree's runner has a KMS key of its own (a slot of ecdh-kms.cfn.yaml), PINNED
# to its slot: a slot's value names the key the tree's vault copies are wrapped to, so a
# re-run never moves a tree to another slot or blanks one, except for --remove-tree, and
# a slot freed in this run is never another tree's in this run (fleet_slots.py).
# A failed read stops the run; only "no -ecdh stack yet" means "no slots".
if "${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}-ecdh" >/dev/null 2>"$TMPC/ecdh.err"; then
  EXISTING_SLOTS=$("${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}-ecdh" \
    --query "Stacks[0].Parameters[?starts_with(ParameterKey, 'Runner') && ParameterKey != 'RunnerRoleArn'].[ParameterKey,ParameterValue]" \
    --output text | tr '\t' '=') || die "could not read ${STACK}-ecdh's key slots — nothing was changed; re-run"
elif grep -q "does not exist" "$TMPC/ecdh.err"; then
  # `keys` never makes a key stack: a new one would be new ECDH keys, not RSA beside the old.
  [[ "$CMD" == "keys" ]] && die "${STACK}-ecdh does not exist: keys only adds RSA keys to a fleet's key stack"
  EXISTING_SLOTS=""
else
  die "could not read ${STACK}-ecdh: $(cat "$TMPC/ecdh.err")"
fi
SLOTS=$(EXISTING="$EXISTING_SLOTS" WANT="$EXTRA_TREES" GIVEN="${RUNNERS:+1}" REMOVE="$REMOVE_TREES" \
        python3 fleet_slots.py) || exit 1
KEYS_PARAM=""
if [[ "$CMD" == "keys" ]]; then
  # The trees are the ones the stack already holds a key slot for (unchanged above).
  EXTRA_TREES=$(echo "$SLOTS" | tr ' ' '\n' | awk -F= 'NF == 2 && $2 != "" {print $2}' | paste -sd' ' -)
  KEYS_PARAM="RsaKeys=true"
fi
echo ">> ECDH key stack ${STACK}-ecdh (only $ROLE_ARN may derive; tree key slots: $SLOTS)"
# shellcheck disable=SC2086
"${AWS[@]}" cloudformation deploy --stack-name "${STACK}-ecdh" --template-file ecdh-kms.cfn.yaml \
  --parameter-overrides "RunnerRoleArn=$ROLE_ARN" $SLOTS $KEYS_PARAM --no-fail-on-empty-changeset
ECDH_ARN=$("${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}-ecdh" \
  --query "Stacks[0].Outputs[?OutputKey=='EcdhKeyArn'].OutputValue" --output text)
ECDH_DER=$("${AWS[@]}" kms get-public-key --key-id "$ECDH_ARN" --query PublicKey --output text)

jwk_of_der() {  # <base64 DER> — a P-256 SubjectPublicKeyInfo as a public JWK (as up.sh)
  DER="$1" python3 -c 'import base64, json, os
der = base64.b64decode(os.environ["DER"].strip())
assert len(der) >= 65 and der[-65] == 4, "not a P-256 key"
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
print(json.dumps({"kty": "EC", "crv": "P-256", "x": b64u(der[-64:-32]), "y": b64u(der[-32:])}))'
}
fingerprint_of_der() {  # <base64 DER> — the key's fingerprint as the fleet page shows it
  # RFC 7638 thumbprint of the public JWK, alphanumerics upper-cased, 8 groups of four
  # (fleet_charters.fingerprint, vault/zk.ts fingerprint). Read from KMS with YOUR AWS
  # login, so compare it with the fleet page before approving the fleet for your vaults.
  DER="$1" python3 -c 'import base64, hashlib, json, os
der = base64.b64decode(os.environ["DER"].strip())
assert len(der) >= 65 and der[-65] == 4, "not a P-256 key"
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
jwk = {"crv": "P-256", "kty": "EC", "x": b64u(der[-64:-32]), "y": b64u(der[-32:])}
jkt = b64u(hashlib.sha256(json.dumps(jwk, separators=(",", ":"), sort_keys=True).encode()).digest())
flat = "".join(c for c in jkt if c.isalnum()).upper()[:32]
print(" ".join(flat[i:i + 4] for i in range(0, len(flat), 4)))'
}
echo ">> fleet key fingerprint (from KMS): $(fingerprint_of_der "$ECDH_DER")"
echo "   compare it with the fleet page's before approving the fleet for your organisation's vaults"

# The RSA-4096 key the -ecdh stack makes beside each ECDH key (RsaKeys, default on;
# docs/runbooks/runner-rsa-keys.md). Read from KMS with YOUR AWS login, as the ECDH key is.
# None (a stack from before RSA keys, or RsaKeys=false) is fine: the fleet runs as before.
rsa_jwk_of() {  # <key id> — its RSA-4096 public JWK, or nothing when KMS has no such key
  local der
  der=$("${AWS[@]}" kms get-public-key --key-id "$1" --query PublicKey --output text 2>/dev/null) || return 0
  [[ -n "$der" && "$der" != "None" ]] || return 0
  # kms_broker.py's own stdlib parse (refuses anything but RSA-4096, e = 65537).
  DER="$der" python3 -c 'import base64, json, os, sys
sys.path.insert(0, ".")
import kms_broker
print(json.dumps(kms_broker.rsa_spki_to_jwk(base64.b64decode(os.environ["DER"].strip()))))'
}
rsa_fingerprint_of() {  # <public JWK> — its fingerprint as the fleet page shows it (RFC 7638 kid)
  JWK="$1" python3 -c 'import base64, hashlib, json, os
jwk = json.loads(os.environ["JWK"])
canon = json.dumps({"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}, separators=(",", ":"), sort_keys=True)
kid = base64.urlsafe_b64encode(hashlib.sha256(canon.encode()).digest()).rstrip(b"=").decode()
flat = "".join(c for c in kid if c.isalnum()).upper()[:32]
print(" ".join(flat[i:i + 4] for i in range(0, len(flat), 4)))'
}
RSA_ARN=$("${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}-ecdh" \
  --query "Stacks[0].Outputs[?OutputKey=='RsaKeyArn'].OutputValue" --output text 2>/dev/null || true)
RSA_JWK=""
[[ -n "$RSA_ARN" && "$RSA_ARN" != "None" ]] && RSA_JWK=$(rsa_jwk_of "$RSA_ARN")
if [[ -n "$RSA_JWK" ]]; then
  echo ">> fleet RSA key fingerprint (from KMS): $(rsa_fingerprint_of "$RSA_JWK")"
else
  [[ "$CMD" == "keys" ]] && die "${STACK}-ecdh made no RSA key (RsaKeyArn is missing): nothing was sent to canopy-web"
  echo ">> no RSA key in ${STACK}-ecdh yet (a stack from before RSA keys, or RsaKeys=false): the fleet runs on its ECDH key"
fi
offer_trees() {  # every other tree: offered to canopy-web, its approve link printed
  local ws der body tree_id rsa
  for ws in ${REMOVE_TREES//,/ }; do
    tree_id=$(tree_id_of "$ws")
    if [[ -n "$tree_id" ]]; then
      canopy POST "/api/harness/runner-fleets/trees/${tree_id}/retire?accept_loss=${ACCEPT_LOSS}" > "$TMPC/retire.json"
      [[ "$(cat "$TMPC/code")" == "200" ]] \
        || die "canopy-web did not retire tree $ws (HTTP $(cat "$TMPC/code")): $(cat "$TMPC/retire.json")"
      echo ">> tree $ws retired in canopy-web (HTTP $(cat "$TMPC/code")): its runners are retired"
    fi
  done
  for ws in $EXTRA_TREES; do
    der=$("${AWS[@]}" kms get-public-key --key-id "alias/canopy-runner-ecdh/${STACK}/${ws}" --query PublicKey --output text) \
      || die "no KMS key for tree $ws (alias/canopy-runner-ecdh/${STACK}/${ws})"
    rsa=$(rsa_jwk_of "alias/canopy-runner-rsa/${STACK}/${ws}")
    body=$(WS="$ws" JWK="$(jwk_of_der "$der")" RSA="$rsa" python3 -c 'import json,os
body = {"workspace": os.environ["WS"], "ecdh_public_jwk": json.loads(os.environ["JWK"])}
if os.environ["RSA"]:
    body["rsa_public_jwk"] = json.loads(os.environ["RSA"])
print(json.dumps(body))')
    echo "   tree $ws key fingerprint (from KMS): $(fingerprint_of_der "$der")"
    [[ -n "$rsa" ]] && echo "   tree $ws RSA key fingerprint (from KMS): $(rsa_fingerprint_of "$rsa")"
    canopy POST "/api/harness/runner-fleets/${FLEET_ID}/trees" "$body" > "$TMPC/tree.json"
    [[ "$(cat "$TMPC/code")" == "201" ]] \
      || die "canopy-web refused tree $ws (HTTP $(cat "$TMPC/code")): $(cat "$TMPC/tree.json")"
    if [[ "$(json "$TMPC/tree.json" 'd["status"]')" == "active" ]]; then
      echo "   tree $ws: approved by $(json "$TMPC/tree.json" 'd["owner_email"]')"
      if [[ "$(json "$TMPC/tree.json" 'd.get("rsa_waiting")')" == "True" ]]; then
        echo "   tree $ws: its RSA key waits for an admin of $ws's root (one passkey touch, after comparing the fingerprint):"
        echo "     $(json "$TMPC/tree.json" 'd["approve_url"]')"
      fi
    else
      echo "   tree $ws: waiting for an admin of $ws's root workspace to approve (one passkey touch):"
      echo "     $(json "$TMPC/tree.json" 'd["approve_url"]')"
      echo "     (you, if you are one; else send them this link — its runners wait, the fleet's own run)"
    fi
  done
}

add_rsa_key() {  # an approved fleet whose stack has made its RSA key since: it waits for your approval
  [[ -n "$RSA_JWK" ]] || return 0
  canopy POST "/api/harness/runner-fleets/${FLEET_ID}/rsa-key" "{\"rsa_public_jwk\": $RSA_JWK}" > "$TMPC/rsa.json"
  [[ "$(cat "$TMPC/code")" == "200" ]] \
    || die "canopy-web refused the fleet's RSA key (HTTP $(cat "$TMPC/code")): $(cat "$TMPC/rsa.json")"
  if [[ "$(json "$TMPC/rsa.json" 'd.get("rsa_waiting")')" == "True" ]]; then
    echo ">> the fleet's RSA key waits for your approval (one passkey touch, after comparing the fingerprint):"
    echo "     ${BASE_URL}/w/${HOME_WS:-$WORKSPACE}/settings/topology/fleets/${FLEET_ID}"
  fi
}

if [[ -n "$FLEET_ID" ]]; then
  canopy GET "/api/harness/runner-fleets/${FLEET_ID}" > "$TMPC/fleet.json"
  add_rsa_key
  offer_trees
  if [[ "$CMD" == "keys" ]]; then
    echo "==> KEYS. fleet $NAME ($FLEET_ID): its RSA keys are in canopy-web. Approve each where printed above,"
    echo "    after checking its fingerprint matches the one printed here from KMS. Nothing else was changed."
    exit 0
  fi
  canopy PUT "/api/harness/runner-fleets/${FLEET_ID}/size" "{\"min_members\": $MIN, \"max_members\": $MAX}" > /dev/null
  [[ "$(cat "$TMPC/code")" == "200" ]] || die "canopy-web refused the fleet's bounds (HTTP $(cat "$TMPC/code"))"
  echo "==> UP. fleet $NAME ($FLEET_ID), ${MIN}–${MAX} members of $INSTANCE_TYPE, $MEMBER_TURNS turns each"
  exit 0
fi

SET_ID=""
if [[ -n "$ACCOUNT_LIST" ]]; then
  canopy GET /api/harness/runner-account-lists/ > "$TMPC/sets.json"
  [[ "$(cat "$TMPC/code")" == "200" ]] || die "could not list your account lists (HTTP $(cat "$TMPC/code"))"
  SET_ID=$(WANT="$ACCOUNT_LIST" python3 -c 'import json,os,sys
want = os.environ["WANT"]
print(next((s["id"] for s in json.load(open(sys.argv[1])) if want in (s["id"], s["name"])), ""))' "$TMPC/sets.json")
  [[ -n "$SET_ID" ]] || die "no account list of yours is called '$ACCOUNT_LIST'"
fi

BODY=$(NAME="$NAME" WS="$WORKSPACE" ROLE="$ROLE_ARN" DER="$ECDH_DER" REGION="$REGION" GROUP="$STACK" \
       MIN="$MIN" MAX="$MAX" TURNS="$MEMBER_TURNS" SET_ID="$SET_ID" RSA="$RSA_JWK" python3 - <<'PY'
import base64, json, os
der = base64.b64decode(os.environ["DER"].strip())
# A P-256 SubjectPublicKeyInfo ends in the uncompressed point 04 || X || Y (as up.sh).
assert len(der) >= 65 and der[-65] == 4, "the fleet's KMS key is not P-256"
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
rsa = json.loads(os.environ["RSA"]) if os.environ.get("RSA") else None
print(json.dumps({
    "name": os.environ["NAME"], "workspace": os.environ["WS"], "role_arn": os.environ["ROLE"],
    "ecdh_public_jwk": {"kty": "EC", "crv": "P-256", "x": b64u(der[-64:-32]), "y": b64u(der[-32:])},
    "region": os.environ["REGION"], "group_name": os.environ["GROUP"],
    "min_members": int(os.environ["MIN"]), "max_members": int(os.environ["MAX"]),
    "member_turns": int(os.environ["TURNS"]),
    "account_list": os.environ["SET_ID"] or None,
    # Its RSA-4096 key beside the ECDH key, approved with the fleet; omitted when none.
    **({"rsa_public_jwk": rsa} if rsa else {}),
}))
PY
)
canopy POST /api/harness/runner-fleets/ "$BODY" > "$TMPC/invitation.json"
[[ "$(cat "$TMPC/code")" == "201" ]] \
  || die "canopy-web refused the fleet (HTTP $(cat "$TMPC/code")): $(cat "$TMPC/invitation.json")"
APPROVE_URL=$(json "$TMPC/invitation.json" 'd["approve_url"]')
FLEET_ID=$(json "$TMPC/invitation.json" 'd["fleet"]["id"]')
echo ""
echo ">> fleet $NAME in $WORKSPACE (role $ROLE_ARN, group $STACK)"
echo "   approve: $APPROVE_URL"
echo "   (one passkey touch, once for the whole fleet; also emailed to you. Waiting up to ${APPROVE_MINUTES} min…)"
for _ in $(seq 1 $(( APPROVE_MINUTES * 6 ))); do
  canopy GET "/api/harness/runner-fleets/${FLEET_ID}" > "$TMPC/fleet.json"
  [[ "$(json "$TMPC/fleet.json" 'd.get("status")' 2>/dev/null)" == "active" ]] && break
  sleep 10
done
[[ "$(json "$TMPC/fleet.json" 'd.get("status")' 2>/dev/null)" == "active" ]] \
  || die "the fleet was not approved within ${APPROVE_MINUTES} min — approve it at $APPROVE_URL, then run this same ./fleet.sh up again: its group stays empty until then"
echo ">> approved: sizing $STACK to $MIN member(s) and a warm pool of $WARM"
offer_trees
# The group's update ends only when its members report ready (the launch hook), and the
# first one can be ready only once a person has made its credentials' key, or (a shared
# set, whose vault has one) given the member a copy. So the link for that is printed as soon as the member has joined, while the update waits — never after.
key_step() {
  local rid
  for _ in $(seq 1 360); do
    canopy GET "/api/harness/runner-fleets/${FLEET_ID}" > "$TMPC/joined.json" || true
    rid=$(json "$TMPC/joined.json" '(d.get("members") or [{}])[0].get("id", "")' 2>/dev/null || true)
    if [[ -n "$rid" ]]; then
      echo ">> the first member has joined and WAITS for the key to its Claude credentials (one passkey touch):"
      echo "     ${BASE_URL}/w/${WORKSPACE}/runners/${rid}/credentials"
      echo "     a new list: Make its key, then + Token. A shared set that has a key: Give the one waiting a copy"
      return 0
    fi
    sleep 10
  done
}
key_step &
KEY_STEP_PID=$!
GROUP_OK=1
deploy_group "$MIN" "$WARM" || GROUP_OK=""
kill "$KEY_STEP_PID" 2>/dev/null || true
wait "$KEY_STEP_PID" 2>/dev/null || true
[[ -n "$GROUP_OK" ]] || die "$STACK did not finish updating. If its first member still waits for its credentials' key, make it or give it a copy (its Credentials tab); AWS goes on by itself after an hour. Then run this same ./fleet.sh up again"
echo "==> UP. fleet $NAME ($FLEET_ID), ${MIN}–${MAX} members of $INSTANCE_TYPE, $MEMBER_TURNS turns each"
echo "    next, if you have not yet:"
echo "      its first member's Credentials tab: Make its key (one passkey touch), then + Token for each Claude account"
echo "      (a shared set that already has a key: Give the one waiting a copy, and no token is needed)"
echo "      (on a shared set: Get a token on each entry with no value in this tree yet) —"
echo "      every member reads that one list, and every later member is given the key by canopy-web."
echo "      route agents to it: add its member to the workspace runner order or an agent's runners —"
echo "      every later member is routed the same."
