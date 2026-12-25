#!/usr/bin/env bash
# Set up Azure Artifact Signing for the Windows installer, from Azure Cloud Shell
# (https://shell.azure.com, Bash), so the only thing left for the portal is Microsoft's
# identity check, which it offers nowhere else.
#
#   setup_azure_signing.sh prepare
#       Before the identity check: registers the service, creates the resource group and the
#       signing account, and gives you the role the identity form needs.
#   setup_azure_signing.sh finish IDENTITY_VALIDATION_ID
#       After the check says Completed: creates the certificate profile and the login CI signs
#       with, and sets the six secrets on dimagi-internal/canopy-web.
#
# Needs: Owner on a PAID subscription (Microsoft refuses free, trial and sponsored ones), and
# for `finish` the right to register an app in the tenant and `gh` signed in as a repo admin.
# Both steps are safe to run again: what exists is kept. Each run of `finish` adds a new
# one-year client secret, which is also how to renew it. No secret is printed or written to disk.
set -euo pipefail

REPO="${REPO:-dimagi-internal/canopy-web}"
GROUP="${GROUP:-canopy-signing}"
ACCOUNT="${ACCOUNT:-dimagi-canopy-signing}"
PROFILE="${PROFILE:-canopy-public}"
LOCATION="${LOCATION:-eastus}"
APP="${APP:-canopy-runner-signing-ci}"

die() { echo "setup_azure_signing: $*" >&2; exit 1; }
say() { echo "==> $*"; }

confirm() {
  local ok
  read -r -p "$1 [y/N] " ok
  [ "$ok" = "y" ] || die "stopped, nothing more was changed"
}

# A new role or login takes a little while to be known everywhere in Azure.
retry() {
  local n
  for n in 1 2 3 4 5 6; do
    if "$@"; then return 0; fi
    [ "$n" = 6 ] || { echo "    not ready yet, trying again"; sleep "${RETRY_SECONDS:-10}"; }
  done
  return 1
}

signing_account() {
  az artifact-signing show -g "$GROUP" -n "$ACCOUNT" --query "$1" -o tsv --only-show-errors 2>/dev/null
}

grant() { # role, object id, principal type, scope
  az role assignment create --role "$1" --assignee-object-id "$2" \
    --assignee-principal-type "$3" --scope "$4" --only-show-errors -o none
}

command -v az >/dev/null || die "az is not here: run this in https://shell.azure.com (Bash)"
SUB="$(az account show --query id -o tsv 2>/dev/null)" || die "not signed in to Azure (az login)"
TENANT="$(az account show --query tenantId -o tsv)"

prepare() {
  local offer me id
  say "Subscription: $(az account show --query name -o tsv) ($SUB), tenant $TENANT"
  offer="$(az rest --method get --query subscriptionPolicies.quotaId -o tsv \
    --url "https://management.azure.com/subscriptions/$SUB?api-version=2022-12-01")"
  case "$offer" in
    *Trial*|*Sponsored*) die "this subscription is '$offer'; Artifact Signing needs a paid one (upgrade it to pay-as-you-go, or pick another with: az account set -s ID)" ;;
  esac
  confirm "Create the signing account '$ACCOUNT' here (Basic, about \$10 a month, billed from today)?"

  say "Registering the service (a minute or two)"
  az provider register --namespace Microsoft.CodeSigning --wait
  az extension add --name artifact-signing --upgrade --only-show-errors
  az group create -n "$GROUP" -l "$LOCATION" -o none
  if signing_account id >/dev/null; then
    say "Signing account '$ACCOUNT' already exists"
  else
    say "Creating signing account '$ACCOUNT' in $LOCATION"
    az artifact-signing create -g "$GROUP" -n "$ACCOUNT" -l "$LOCATION" --sku Basic --only-show-errors -o none
  fi
  id="$(signing_account id)" || die "the signing account was not created"

  me="$(az ad signed-in-user show --query id -o tsv)"
  if ! retry grant "Artifact Signing Identity Verifier" "$me" User "$id"; then
    echo "Could not give you the 'Artifact Signing Identity Verifier' role. Add it by hand:"
    echo "  the account's page below > Access control (IAM) > Add > Add role assignment"
  fi
  echo
  echo "Next, in the portal: Identity validations > Organization > New identity > Public"
  echo "  https://portal.azure.com/#@$TENANT/resource$id/overview"
}

finish() {
  local validation="$1" id uri scope client sp secret
  [[ "$validation" =~ ^[0-9a-fA-F-]{36}$ ]] || die "the identity validation ID should be a 36-character ID, got: $validation"
  command -v gh >/dev/null || die "gh is not here: run this in https://shell.azure.com (Bash)"
  gh auth status >/dev/null 2>&1 || die "gh is not signed in: run 'gh auth login' first"
  [ "$(gh api "repos/$REPO" --jq .permissions.admin)" = "true" ] || die "your GitHub login is not an admin of $REPO"
  az extension add --name artifact-signing --upgrade --only-show-errors
  id="$(signing_account id)" || die "no signing account '$ACCOUNT' in this subscription: run 'prepare' first, or az account set -s ID"
  uri="$(signing_account accountUri)"
  [[ "$uri" == https://*.codesigning.azure.net* ]] || die "unexpected signing endpoint: '$uri'"
  scope="$id/certificateProfiles/$PROFILE"

  if az artifact-signing certificate-profile show -g "$GROUP" --account-name "$ACCOUNT" -n "$PROFILE" \
      --only-show-errors -o none 2>/dev/null; then
    say "Certificate profile '$PROFILE' already exists"
  else
    say "Creating certificate profile '$PROFILE'"
    az artifact-signing certificate-profile create -g "$GROUP" --account-name "$ACCOUNT" -n "$PROFILE" \
      --profile-type PublicTrust --identity-validation-id "$validation" --only-show-errors -o none
  fi

  client="$(az ad app list --filter "displayName eq '$APP'" --query '[0].appId' -o tsv)"
  if [ -z "$client" ]; then
    say "Creating the login CI signs with, '$APP'"
    client="$(az ad app create --display-name "$APP" --query appId -o tsv)"
  fi
  sp="$(az ad sp list --filter "appId eq '$client'" --query '[0].id' -o tsv)"
  [ -n "$sp" ] || sp="$(az ad sp create --id "$client" --query id -o tsv)"
  retry grant "Artifact Signing Certificate Profile Signer" "$sp" ServicePrincipal "$scope" \
    || die "could not let '$APP' sign with the profile"

  confirm "Set the six Windows signing secrets on $REPO?"
  secret="$(az ad app credential reset --id "$client" --append --years 1 \
    --display-name "canopy-web CI" --query password -o tsv --only-show-errors)"
  [ -n "$secret" ] || die "Azure returned no client secret"
  printf '%s' "$uri"     | gh secret set TRUSTED_SIGNING_ENDPOINT -R "$REPO"
  printf '%s' "$ACCOUNT" | gh secret set TRUSTED_SIGNING_ACCOUNT -R "$REPO"
  printf '%s' "$PROFILE" | gh secret set TRUSTED_SIGNING_PROFILE -R "$REPO"
  printf '%s' "$TENANT"  | gh secret set AZURE_TENANT_ID -R "$REPO"
  printf '%s' "$client"  | gh secret set AZURE_CLIENT_ID -R "$REPO"
  printf '%s' "$secret"  | gh secret set AZURE_CLIENT_SECRET -R "$REPO"
  echo "Done. The next Runner release builds a signed Windows installer."
  echo "The client secret lasts one year: run 'finish' again before then to renew it."
}

case "${1:-}" in
  prepare) [ $# -eq 1 ] || die "usage: $0 prepare"; prepare ;;
  finish)  [ $# -eq 2 ] || die "usage: $0 finish IDENTITY_VALIDATION_ID"; finish "$2" ;;
  *) die "usage: $0 prepare | finish IDENTITY_VALIDATION_ID" ;;
esac
