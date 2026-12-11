from pathlib import Path


def test_dockerfile_declares_non_root_runtime_user():
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

    assert "useradd --system" in dockerfile
    assert "trustforge" in dockerfile

    user_index = dockerfile.index("USER trustforge")
    cmd_index = dockerfile.index('CMD ["python", "-m", "trustforge.web"]')
    assert user_index < cmd_index


def test_worker_dockerfile_packages_atomic_batch_gate_scripts():
    dockerfile = Path("Dockerfile.worker").read_text(encoding="utf-8")
    for script in (
        "run_analysis_flow.py",
        "run_delayed_outcomes.py",
        "run_delayed_outcomes_gcp.py",
        "check_atomic_batch_pg_readiness.py",
        "verify_atomic_batch_pg_consistency.py",
    ):
        assert (Path("scripts") / script).is_file()
        assert f"COPY scripts/{script} ./scripts/{script}" in dockerfile
    assert "COPY scripts/fetch_scheduler.py" not in dockerfile
    assert dockerfile.index("USER trustforge") < dockerfile.index(
        'CMD ["python", "scripts/run_analysis_flow.py", "--daemon"]'
    )
