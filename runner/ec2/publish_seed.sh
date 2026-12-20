#!/usr/bin/env bash
# Publish the cloud runner's first-boot seed: the cloud_runner.py every NEW box and fleet
# member starts from (runner.cfn.yaml / fleet.cfn.yaml read it once, at first boot).
#
#   publish_seed.sh <code-sha> <committed-at>
#
# Run by up.sh and by deploy-labs.yml after every deploy that passed its watch. Until it
# ran on deploy, only up.sh published it: the seed fell 300 commits behind main, and a
# fleet spare first-booted 12-day-old code that had no way to repair itself.
#
# AWS comes from the environment (AWS_PROFILE / AWS_REGION, or a CI role). Secrets
# Manager caps a value at 65536 bytes, so the file goes as parts plus a manifest
# (seed.py): parts first, manifest last; the box verifies the sha256 either way. The
# legacy single-value canopy/cloud-runner/runner-code is deliberately NOT touched:
# stacks created before this format still read it.
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck source=_lib.sh
. ./_lib.sh

CODE_SHA="${1:-}"
CODE_AT="${2:-0}"
[[ "$CODE_SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "!! publish_seed.sh: a full commit sha is required" >&2; exit 2; }
AWS=(aws --region "${AWS_REGION:-us-east-1}")
[[ -n "${AWS_PROFILE:-}" ]] && AWS+=(--profile "$AWS_PROFILE")

put_secret() {  # <id> <file> <description>
  if "${AWS[@]}" secretsmanager describe-secret --secret-id "$1" >/dev/null 2>&1; then
    "${AWS[@]}" secretsmanager put-secret-value --secret-id "$1" \
      --secret-string "file://$2" >/dev/null
  else
    "${AWS[@]}" secretsmanager create-secret --name "$1" --description "$3" \
      --secret-string "file://$2" >/dev/null
  fi
}

SEED_DIR="$(mktemp -d)"
trap 'rm -rf "$SEED_DIR"' EXIT
PARTS=$(python3 seed.py build cloud_runner.py "$SEED_DIR" --sha "$CODE_SHA" --committed-at "${CODE_AT:-0}")
echo ">> publishing cloud_runner.py seed ${CODE_SHA:0:12} -> $SEED_SECRET ($PARTS part(s))"
for (( i = 0; i < PARTS; i++ )); do
  put_secret "${SEED_PART_PREFIX}$i" "$SEED_DIR/part-$i" "cloud_runner.py seed part $i"
done
put_secret "$SEED_SECRET" "$SEED_DIR/manifest.json" "cloud_runner.py seed manifest"
# Parts past the new count belong to an older, larger publish: remove them so the
# set in Secrets Manager is exactly what the manifest names. By name, the next ones
# up, not ListSecrets: that action cannot be scoped, and the deploy role may touch the
# seed's names only (deploy/aws/deploy_roles.py `PublishRunnerSeedOnly`).
for (( i = PARTS; i < PARTS + 64; i++ )); do
  old="${SEED_PART_PREFIX}$i"
  "${AWS[@]}" secretsmanager describe-secret --secret-id "$old" >/dev/null 2>&1 || break
  echo "   removing stale $old"
  "${AWS[@]}" secretsmanager delete-secret --secret-id "$old" --force-delete-without-recovery >/dev/null
done
