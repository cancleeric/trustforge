from __future__ import annotations

import json
import os
import stat
import subprocess
import urllib.parse
from pathlib import Path

from trustforge import whale_alert_secret


SCRIPT = (
    Path(__file__).resolve().parents[1] / "deploy" / "setup_whale_alert_ssm.sh"
)


def _print_policy(parameter: str | None = None) -> dict:
    env = dict(os.environ)
    if parameter is not None:
        env["TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER"] = parameter
    result = subprocess.run(
        ["bash", str(SCRIPT), "--print-policy"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_policy_is_limited_to_exact_whale_alert_parameter():
    """IAM policy 鎖在 secret + 共享撤銷 epoch (#1170) 兩個 exact SSM ARN、
    6 個最小 ssm op，resource/action 皆不可含 wildcard。"""
    policy = _print_policy()
    assert len(policy["Statement"]) == 1
    statement = policy["Statement"][0]

    assert set(statement["Resource"]) == {
        "arn:aws:ssm:ap-southeast-2:123456789012:parameter/trustforge/production/whale-alert-api-key",
        "arn:aws:ssm:ap-southeast-2:123456789012:parameter/trustforge/production/whale-alert-api-key-epoch",
    }
    assert set(statement["Action"]) == {
        "ssm:GetParameter",
        "ssm:PutParameter",
        "ssm:DeleteParameter",
        "ssm:AddTagsToResource",
        "ssm:RemoveTagsFromResource",
        "ssm:ListTagsForResource",
    }
    assert all("*" not in resource for resource in statement["Resource"])
    assert all("*" not in action for action in statement["Action"])


def test_policy_epoch_arn_matches_python_derivation_for_max_length_parameter():
    """自訂 255 字元上限的 SSM 參數名時，bash 與 Python 派生的 epoch 參數必須一致，
    否則部署後 IAM 會擋下 epoch 讀寫而 fail-closed 斷料。"""
    parameter = f"/trustforge/{'b' * 240}/cc"
    assert len(parameter) == 255
    epoch_parameter = whale_alert_secret._epoch_parameter_name(parameter)
    assert len(epoch_parameter) <= 255

    policy = _print_policy(parameter)
    resources = set(policy["Statement"][0]["Resource"])
    expected_epoch_arn = (
        f"arn:aws:ssm:ap-southeast-2:123456789012:parameter{epoch_parameter}"
    )
    assert expected_epoch_arn in resources


def test_policy_rejects_dotdot_segments_like_python_validator():
    for parameter in ("/trustforge/production/..", "/foo/../bar"):
        result = subprocess.run(
            ["bash", str(SCRIPT), "--print-policy"],
            env={**os.environ, "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER": parameter},
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "invalid" in result.stderr.lower()


def _run_check_policy(
    tmp_path: Path, policy_payload: object, *, fail_aws: bool = False
) -> subprocess.CompletedProcess:
    """Run setup_whale_alert_ssm.sh --check-policy against a mock aws CLI."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        policy_payload
        if isinstance(policy_payload, str)
        else json.dumps(policy_payload),
        encoding="utf-8",
    )
    mock_aws = bin_dir / "aws"
    mock_aws.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [[ "$1 $2" == "sts get-caller-identity" ]]; then\n'
        '  echo "123456789012"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1 $2" == "iam get-role-policy" ]]; then\n'
        '  if [[ "${MOCK_AWS_FAIL:-0}" == "1" ]]; then\n'
        '    echo "AccessDenied" >&2\n'
        "    exit 254\n"
        "  fi\n"
        '  cat "$MOCK_AWS_POLICY_FILE"\n'
        "  exit 0\n"
        "fi\n"
        'echo "unexpected aws call: $*" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    mock_aws.chmod(mock_aws.stat().st_mode | stat.S_IXUSR)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "MOCK_AWS_POLICY_FILE": str(policy_file),
        "MOCK_AWS_FAIL": "1" if fail_aws else "0",
    }
    return subprocess.run(
        ["bash", str(SCRIPT), "--check-policy"],
        env=env,
        capture_output=True,
        text=True,
    )


def test_check_policy_accepts_reconciled_policy_and_urlencoded_form(tmp_path):
    """--check-policy 驗證 inline policy 同時涵蓋 secret + epoch ARN（含 CLI v1
    URL-encoded PolicyDocument 形式）時通過。"""
    policy = _print_policy()
    assert _run_check_policy(tmp_path, policy).returncode == 0

    encoded = urllib.parse.quote(json.dumps(policy))
    result = _run_check_policy(tmp_path, json.dumps(encoded))
    assert result.returncode == 0
    assert "verified" in result.stdout


def test_check_policy_rejects_stale_policy_missing_epoch_arn(tmp_path):
    """舊版只含 secret ARN 的 policy 必須在部署前置檢查被擋下並提示手動修復。"""
    stale_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "WhaleAlertExactSecureString",
                "Effect": "Allow",
                "Action": ["ssm:GetParameter", "ssm:PutParameter", "ssm:DeleteParameter"],
                "Resource": (
                    "arn:aws:ssm:ap-southeast-2:123456789012:"
                    "parameter/trustforge/production/whale-alert-api-key"
                ),
            }
        ],
    }
    result = _run_check_policy(tmp_path, stale_policy)
    assert result.returncode != 0
    assert "deploy/setup_whale_alert_ssm.sh" in result.stderr
    assert "epoch" in result.stderr


def test_check_policy_fails_closed_when_get_role_policy_denied(tmp_path):
    """release role 無 iam:GetRolePolicy 權限時明確報錯，提示手動執行設定腳本。"""
    result = _run_check_policy(tmp_path, {}, fail_aws=True)
    assert result.returncode != 0
    assert "iam:GetRolePolicy" in result.stderr
    assert "deploy/setup_whale_alert_ssm.sh" in result.stderr
