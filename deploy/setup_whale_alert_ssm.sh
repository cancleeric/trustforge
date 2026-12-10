#!/usr/bin/env bash
# Provision exact-parameter IAM for the Admin-managed Whale Alert SecureString.
# This script never receives, prints, or writes the secret value.
set -euo pipefail

REGION="${REGION:-ap-southeast-2}"
ROLE="${TRUSTFORGE_EC2_ROLE:-trustforge-ec2}"
PARAMETER="${TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER:-/trustforge/production/whale-alert-api-key}"
PRINT_POLICY_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --print-policy) PRINT_POLICY_ONLY=1 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

# Reject any `..` path segment so IAM provisioning matches _parameter_name().
_has_dotdot_segment=0
IFS='/' read -ra _segments <<< "$PARAMETER"
for _seg in "${_segments[@]}"; do
  if [[ "$_seg" == ".." ]]; then
    _has_dotdot_segment=1
    break
  fi
done
if ! [[ "$PARAMETER" =~ ^/[A-Za-z0-9_./-]{1,255}$ ]] || [[ "$_has_dotdot_segment" -eq 1 ]]; then
  echo "invalid TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER" >&2
  exit 2
fi

# Derive the sibling revocation epoch parameter (#1170); must match
# whale_alert_secret.py::_epoch_parameter_name().
EPOCH_PARAMETER="${PARAMETER}-epoch"
if [[ "${#EPOCH_PARAMETER}" -gt 255 ]]; then
  PARAMETER_DIGEST="$(printf '%s' "$PARAMETER" | sha256sum | cut -c1-16)"
  EPOCH_SUFFIX="/epoch-${PARAMETER_DIGEST}"
  PARAMETER_PREFIX="${PARAMETER%/*}"
  PARAMETER_PREFIX="${PARAMETER_PREFIX:0:$((255 - ${#EPOCH_SUFFIX}))}"
  while [[ "$PARAMETER_PREFIX" == */ ]]; do
    PARAMETER_PREFIX="${PARAMETER_PREFIX%/}"
  done
  EPOCH_PARAMETER="${PARAMETER_PREFIX}${EPOCH_SUFFIX}"
fi

if [[ "$PRINT_POLICY_ONLY" -eq 1 ]]; then
  ACCOUNT=123456789012
else
  ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
fi
PARAMETER_PATH="${PARAMETER#/}"
PARAMETER_ARN="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PARAMETER_PATH}"
EPOCH_PARAMETER_PATH="${EPOCH_PARAMETER#/}"
EPOCH_PARAMETER_ARN="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${EPOCH_PARAMETER_PATH}"
POLICY=$(cat <<JSON
{"Version":"2012-10-17","Statement":[{"Sid":"WhaleAlertExactSecureString","Effect":"Allow","Action":["ssm:GetParameter","ssm:PutParameter","ssm:DeleteParameter","ssm:AddTagsToResource","ssm:RemoveTagsFromResource","ssm:ListTagsForResource"],"Resource":["${PARAMETER_ARN}","${EPOCH_PARAMETER_ARN}"]}]}
JSON
)

if [[ "$PRINT_POLICY_ONLY" -eq 1 ]]; then
  printf '%s\n' "$POLICY"
  exit 0
fi

aws iam put-role-policy \
  --role-name "$ROLE" \
  --policy-name trustforge-whale-alert-secret \
  --policy-document "$POLICY" >/dev/null
echo "Whale Alert exact-parameter IAM policy ready: $PARAMETER_ARN $EPOCH_PARAMETER_ARN"
