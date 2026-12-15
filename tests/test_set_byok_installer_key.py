from __future__ import annotations

import secrets

import pytest

from scripts import set_byok_installer_key as cli
from trustforge import byok_store


@pytest.fixture
def local_store(monkeypatch, tmp_path):
    kek = tmp_path / "byok-installer.kek"
    kek.write_text(secrets.token_hex(32), encoding="ascii")
    kek.chmod(0o600)
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv("TRUSTFORGE_BYOK_INSTALLER_DB", str(tmp_path / "byok-installer.sqlite3"))
    monkeypatch.setenv("TRUSTFORGE_BYOK_INSTALLER_KEK_FILE", str(kek))
    return tmp_path


def test_cli_sets_replaces_and_never_prints_the_key(local_store, monkeypatch, capsys):
    first = "sk-test-installer-first-123456789"
    second = "sk-test-installer-second-987654321"
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: first)

    assert cli.main(["deepseek"]) == 0
    output = capsys.readouterr()
    assert byok_store.load_installer_key() == ("deepseek", first)
    assert first not in output.out and first not in output.err
    assert "\"key_revealed\": false" in output.out

    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: second)
    assert cli.main(["deepseek"]) == 0
    output = capsys.readouterr()
    assert byok_store.load_installer_key() == ("deepseek", second)
    assert second not in output.out and second not in output.err


def test_cli_clears_the_installer_key(local_store, monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "sk-test-clear-123456789")
    assert cli.main(["deepseek"]) == 0
    assert cli.main(["--clear"]) == 0
    output = capsys.readouterr()
    assert byok_store.load_installer_key() is None
    assert "\"cleared\": true" in output.out


def test_cli_fails_closed_without_local_store(monkeypatch, capsys):
    monkeypatch.delenv("TRUSTFORGE_BYOK_INSTALLER_DB", raising=False)
    monkeypatch.delenv("TRUSTFORGE_BYOK_INSTALLER_KEK_FILE", raising=False)
    monkeypatch.setattr(
        cli.getpass,
        "getpass",
        lambda prompt: (_ for _ in ()).throw(AssertionError("must not prompt without a local store")),
    )

    assert cli.main(["deepseek"]) == 2
    assert "unavailable" in capsys.readouterr().err


def test_cli_rejects_unknown_provider(local_store, monkeypatch):
    monkeypatch.setattr(
        cli.getpass,
        "getpass",
        lambda prompt: (_ for _ in ()).throw(AssertionError("must not prompt for an unknown provider")),
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(["not-a-provider"])
    assert exc.value.code == 2
