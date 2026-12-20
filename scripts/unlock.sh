#!/usr/bin/env bash
# Unlocks the ALB once the patch is applied.
# Usage: scripts/unlock.sh [stack-name]     (requires AWS CLI v2 and jq)
set -euo pipefail

stack="${1:-rss-alb-lock}"
out="$(mktemp)"
trap 'rm -f "$out"' EXIT

fn="$(aws cloudformation describe-stacks --stack-name "$stack" \
  --query "Stacks[0].Outputs[?OutputKey=='UnlockFunctionName'].OutputValue" --output text)"

invoke() {
  local error
  error="$(aws lambda invoke --function-name "$fn" --cli-binary-format raw-in-base64-out \
    --payload "$1" --query FunctionError --output text "$out")"
  if [[ "$error" != "None" ]]; then
    echo "Function error:" >&2
    jq . "$out" >&2
    exit 1
  fi
}

invoke '{}'
count="$(jq '.pending | length' "$out")"
echo "Pending entries: $count"
jq -r '.pending[] | "  - \(.title)\n    \(.link)\n    detected at \(.at)"' "$out"
ids="$(jq -c '[.pending[].id]' "$out")"

echo
read -r -p "Reason (patch applied, ticket...): " reason
read -r -p "Are all these vulnerabilities fixed? Type UNLOCK: " answer
if [[ "$answer" != "UNLOCK" ]]; then
  echo "Cancelled, the ALB is left unchanged."
  exit 1
fi

operator="$(aws sts get-caller-identity --query Arn --output text)"
invoke "$(jq -nc --argjson ids "$ids" --arg op "$operator" --arg reason "$reason" \
  '{acknowledge: $ids, operator: $op, reason: $reason}')"
jq . "$out"
[[ "$(jq -r .status "$out")" == "UNLOCKED" ]]
