#!/usr/bin/env bash
# Keep ONE issue true: open (or edited) while FILE says something, closed once it is empty or missing.
#   scripts/ci_keep_issue.sh LABEL TITLE FILE     (needs GH_TOKEN, GH_REPO and RUN_URL)
set -euo pipefail
label=$1 title=$2 file=$3
gh label create "$label" --color FBCA04 --description "$title (nightly CI)" 2>/dev/null || true
issue=$(gh issue list --label "$label" --state open --limit 1 --json number --jq '.[0].number // empty')
if [ -s "$file" ]; then
  if [ -n "$issue" ]; then
    gh issue edit "$issue" --body-file "$file"
  else
    gh issue create --label "$label" --title "$title" --body-file "$file"
  fi
elif [ -n "$issue" ]; then
  gh issue close "$issue" --comment "Fixed: $RUN_URL"
fi
