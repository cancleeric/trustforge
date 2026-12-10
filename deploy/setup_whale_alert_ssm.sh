#!/usr/bin/env bash
# Provision exact-parameter IAM for the Admin-managed Whale Alert SecureString.
# This script never receives, prints, or writes the secret value.
set -euo pipefail

REGION="${REGION:-ap-southeast-2}"
ROLE="${TRUSTFORGE_EC2_ROLE:-trustforge-ec2}"
PARAMETER="${TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER:-/trustforge/production/whale-alert-api-key}"
PRINT_POLICY_ONLY=0
CHECK_POLICY_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --print-policy) PRINT_POLICY_ONLY=1 ;;
    --check-policy) CHECK_POLICY_ONLY=1 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done
if [[ "$PRINT_POLICY_ONLY" -eq 1 && "$CHECK_POLICY_ONLY" -eq 1 ]]; then
  echo "cannot combine --print-policy and --check-policy" >&2
  exit 2
fi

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

if [[ "$CHECK_POLICY_ONLY" -eq 1 ]]; then
  # Read-only preflight for TRUSTFORGE_BOOTSTRAP=0 release trains (#1170 CPO F2):
  # fail before activating new code if the inline policy is absent, unreadable,
  # or not yet updated to cover the sibling epoch parameter.
  if ! POLICY_JSON="$(aws iam get-role-policy \
    --role-name "$ROLE" \
    --policy-name trustforge-whale-alert-secret \
    --query PolicyDocument \
    --output json 2>/dev/null)"; then
    echo "Whale Alert IAM preflight failed: cannot read inline policy trustforge-whale-alert-secret on role $ROLE (missing iam:GetRolePolicy or policy absent)." >&2
    echo "Run deploy/setup_whale_alert_ssm.sh with IAM privileges before deploying." >&2
    exit 1
  fi
  if ! python3 - "$PARAMETER_ARN" "$EPOCH_PARAMETER_ARN" "$POLICY_JSON" <<'PYEOF'
import json
import sys
import urllib.parse

secret_arn, epoch_arn, raw = sys.argv[1], sys.argv[2], sys.argv[3]
required = {
    "ssm:GetParameter",
    "ssm:PutParameter",
    "ssm:DeleteParameter",
    "ssm:AddTagsToResource",
    "ssm:RemoveTagsFromResource",
    "ssm:ListTagsForResource",
}
try:
    doc = json.loads(raw)
    if isinstance(doc, str):
        doc = json.loads(urllib.parse.unquote(doc))
except Exception:
    sys.exit(1)

def as_list(value):
    return value if isinstance(value, list) else [value]

covered = {secret_arn: set(), epoch_arn: set()}
denied = {secret_arn: set(), epoch_arn: set()}
for stmt in doc.get("Statement", []):
    actions = set(as_list(stmt.get("Action", [])))
    resources = set(as_list(stmt.get("Resource", [])))
    for arn in covered:
        if arn in resources or "*" in resources:
            if stmt.get("Effect") == "Allow":
                covered[arn].update(actions)
            elif stmt.get("Effect") == "Deny":
                denied[arn].update(actions)

sys.exit(0 if all(required <= covered[a] and not (required & denied[a]) for a in covered) else 1)
PYEOF
  then
    echo "Whale Alert IAM preflight failed: inline policy trustforge-whale-alert-secret on role $ROLE is stale or does not cover epoch parameter $EPOCH_PARAMETER_ARN." >&2
    echo "Run deploy/setup_whale_alert_ssm.sh with IAM privileges before deploying." >&2
    exit 1
  fi
  echo "Whale Alert IAM policy verified: $PARAMETER_ARN $EPOCH_PARAMETER_ARN"
  exit 0
fi

aws iam put-role-policy \
  --role-name "$ROLE" \
  --policy-name trustforge-whale-alert-secret \
  --policy-document "$POLICY" >/dev/null
echo "Whale Alert exact-parameter IAM policy ready: $PARAMETER_ARN $EPOCH_PARAMETER_ARN"
