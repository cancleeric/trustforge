from __future__ import annotations

import json
import os
import subprocess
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


def test_policy_is_limited_to_exact_whale_alert_parameter_and_epoch():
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
