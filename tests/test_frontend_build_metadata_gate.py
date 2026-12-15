from pathlib import Path
import os
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "frontend" / "scripts" / "validate-build-metadata.sh"
DOCKERFILE = Path(__file__).resolve().parents[1] / "frontend" / "Dockerfile.gcp.full"


def _run(sha: str | None, version: str | None, monkeypatch):
    monkeypatch.delenv("VITE_GIT_SHA", raising=False)
    monkeypatch.delenv("VITE_BUNDLE_GIT_SHA", raising=False)
    monkeypatch.delenv("VITE_FRONTEND_VERSION", raising=False)
    if sha is not None:
        monkeypatch.setenv("VITE_GIT_SHA", sha)
    if version is not None:
        monkeypatch.setenv("VITE_FRONTEND_VERSION", version)
    return subprocess.run(
        ["sh", str(SCRIPT)], env=os.environ.copy(), capture_output=True, text=True
    )


def test_release_web_build_gate_uses_metadata_validator():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "RUN sh scripts/validate-build-metadata.sh" in text
    assert "RUN test -n \"${VITE_GIT_SHA}${VITE_BUNDLE_GIT_SHA}\"" not in text


@pytest.mark.parametrize(
    ("sha", "version"),
    [
        ("a" * 40, "v0.30.1"),
        ("abc1234", "0.30.1"),
        ("abc1234", "v0.30.1-rc.1"),
    ],
)
def test_release_web_build_gate_accepts_real_metadata(sha, version, monkeypatch):
    result = _run(sha, version, monkeypatch)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("sha", "version"),
    [
        ("dev", "v0.30.1"),
        ("", "v0.30.1"),
        ("abc123", "v0.30.1"),
        ("g" * 40, "v0.30.1"),
        ("a" * 40, "dev"),
        ("a" * 40, "v0.30"),
        ("a" * 40, ""),
    ],
)
def test_release_web_build_gate_rejects_placeholder_metadata(sha, version, monkeypatch):
    result = _run(sha, version, monkeypatch)
    assert result.returncode != 0
