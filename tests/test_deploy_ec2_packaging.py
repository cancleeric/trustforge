"""Prevent EC2/Lambda deploy zips from omitting top-level packages under ``src/`` (#1563)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _src_packages() -> list[str]:
    return sorted(p.name for p in (ROOT / "src").iterdir() if (p / "__init__.py").is_file())


@pytest.mark.parametrize("script_name", ["deploy_ec2.sh", "deploy_lambda.sh"])
def test_deploy_scripts_stage_and_zip_every_src_package(script_name: str) -> None:
    text = (ROOT / "deploy" / script_name).read_text(encoding="utf-8")
    packages = _src_packages()
    assert {"trustforge", "trustforge_core", "agent_platform_kit"} <= set(packages)
    zip_lines = [line for line in text.splitlines() if "zip -qr" in line]
    assert len(zip_lines) == 1, f"{script_name} must have exactly one artifact zip command"
    zip_line = zip_lines[0]
    for pkg in packages:
        assert re.search(rf"cp -r src/{re.escape(pkg)}\b", text), f"{script_name} does not stage src/{pkg}"
        assert re.search(rf"\b{re.escape(pkg)}\b", zip_line), f"{script_name} zip omits {pkg}"


def test_deploy_ec2_shell_suite_is_hermetic_and_covers_clean_import() -> None:
    script = (ROOT / "deploy" / "test_deploy_ec2.sh").read_text(encoding="utf-8")
    assert "agent_platform_kit/__init__.py" in script
    assert "trustforge.web, trustforge.ports, trustforge.release_manifest" in script
    if os.getenv("TRUSTFORGE_RUN_DEPLOY_SHELL_TESTS") != "1":
        pytest.skip("set TRUSTFORGE_RUN_DEPLOY_SHELL_TESTS=1 to run the full hermetic shell suite")
    if shutil.which("zip") is None or shutil.which("unzip") is None:
        pytest.skip("zip/unzip required for deploy shell suite")
    result = subprocess.run(
        ["bash", "deploy/test_deploy_ec2.sh"], cwd=ROOT,
        capture_output=True, text=True, timeout=180, check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1000:]
