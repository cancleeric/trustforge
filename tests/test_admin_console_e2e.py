"""管理頁 E2E（#1582）：真 HTTP server + 真 PostgreSQL 的管理主旅程防迴歸。

Eric 2026-12-12 回報「管理頁進不去」——根因是生產 API 未設
`TRUSTFORGE_ADMIN_TOKEN`，`/api/admin/*` fail-closed 404（HTML 404 頁），
前端拿到非 JSON  body 顯示「資料格式異常 / parse_error」。本檔把
「管理頁可用」這件事變成可重跑的真端到端證據。

涵蓋旅程（與使用者在瀏覽器走的路一致）：
  1. token 未設（ADMIN_TOKEN=""）→ GET /api/admin/config 回 **HTML 404 頁**
     （byte 級 fail-closed，不暴露端點存在性）。
  2. 錯 token → 401（不區分未帶/帶錯）。
  3. 正確 token + `TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres`（#1577）：
     GET 空 config（exists=false）→ PUT 建立（CAS expected_version=0）→
     GET 回讀 → GET /api/admin/audit 有帳（token 全程遮罩）→
     whale-alert/cmc credential status 200。

⛔ 預設 skip：需 `TRUSTFORGE_E2E_PG_DSN`（形如
`postgresql://trustforge_app:<pw>@<host>:<port>/trustforge_db`，且該庫已套用
trustforge alembic 鏈——`run-pending-migrations.sh` LOCAL_DSN 同一目標）。
pre-push gate 環境無 PG → 整檔 skip；本機/CI 若要真跑，先起 scratch PG：

  docker run -d --name tf-e2e-pg -e POSTGRES_HOST_AUTH_METHOD=trust \
    -p 127.0.0.1:15439:5432 postgres:16
  # 建 trustforge_owner_role/trustforge_app_role(LOGIN)/trustforge_readonly_role
  # + trustforge_db，然後 LOCAL_DSN=postgresql://postgres@127.0.0.1:15439/trustforge_db
  # bash ~/Work/migrations/trustforge/run-pending-migrations.sh
  # TRUSTFORGE_E2E_PG_DSN=postgresql://trustforge_app:test@127.0.0.1:15439/trustforge_db \
  #   pytest tests/test_admin_console_e2e.py -v
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from trustforge import web

TEST_ADMIN_TOKEN = "e2e-admin-token-0a1b2c3d4e5f60718293a4b5c6d7e8f9"

_E2E_PG_DSN = os.environ.get("TRUSTFORGE_E2E_PG_DSN", "").strip()

pytestmark = pytest.mark.skipif(
    not _E2E_PG_DSN,
    reason="TRUSTFORGE_E2E_PG_DSN 未設定（需已套用 trustforge migration 鏈的真 PostgreSQL）",
)


def _http_json(base: str, path: str, token: str | None, method: str = "GET", body: dict | None = None):
    """回 (status, content_type, parsed_json_or_None)。"""
    req = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Accept": "application/json",
            **({"X-Admin-Token": token} if token else {}),
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            raw = res.read()
            return res.status, res.headers.get("Content-Type", ""), json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        return exc.code, exc.headers.get("Content-Type", ""), parsed


@pytest.fixture
def pg_env(tmp_path, monkeypatch):
    """把 E2E PG DSN 轉成 pg_connect 的 env 契約（host/port + 密碼檔）。"""
    from urllib.parse import urlparse

    parsed = urlparse(_E2E_PG_DSN)
    assert parsed.username == "trustforge_app", "E2E DSN user 須為 trustforge_app（runtime 身分契約）"
    assert parsed.path.lstrip("/") == "trustforge_db", "E2E DSN dbname 須為 trustforge_db"
    password_file = tmp_path / "pg-password"
    password_file.write_text(parsed.password or "", encoding="utf-8")
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", parsed.hostname or "")
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PORT", str(parsed.port or 5432))
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", str(password_file))
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", "postgres")
    monkeypatch.setenv("CACHE_BACKEND", "json")
    monkeypatch.setenv("COST_LEDGER_BACKEND", "json")
    monkeypatch.delenv("AWS_CONFIG_FILE", raising=False)
    # conftest `_isolate_admin_config_store` 會把 `_default_store_instance` 換成
    # in-memory 假表（不打真 AWS 的套件慣例）——E2E 要驗真 PostgreSQL 後端，
    # 必須重置 singleton，讓 `_default_store()` 依 env 建真 PgAdminConfigStore。
    from trustforge import admin_config

    monkeypatch.setattr(admin_config, "_default_store_instance", None)
    return parsed


def _start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


class TestAdminPageJourney:
    """管理主旅程（#1582）：token 閘 → config 讀寫 → audit → credential status。"""

    def test_wrong_token_401(self, pg_env, monkeypatch):
        monkeypatch.setattr(web, "ADMIN_TOKEN", TEST_ADMIN_TOKEN)
        server, base = _start_server()
        try:
            status, ctype, body = _http_json(base, "/api/admin/config", token="wrong-token")
            assert status == 401, f"錯 token 應 401，實得 {status} body={body!r}"
            assert body["ok"] is False and body["error"]["code"] == "unauthorized"
        finally:
            server.shutdown()

    def test_full_journey(self, pg_env, monkeypatch):
        monkeypatch.setattr(web, "ADMIN_TOKEN", TEST_ADMIN_TOKEN)
        server, base = _start_server()
        try:
            # 1. GET 目前 config（容忍庫內已有狀態——E2E 不假设全新庫）
            status, _, body = _http_json(base, "/api/admin/config", token=TEST_ADMIN_TOKEN)
            assert status == 200 and body["ok"] is True, f"GET config 失敗：{body!r}"
            current = body["data"]
            base_version = current["version"] or 0

            # 2. PUT 寫入（CAS expected_version=目前版本；全新庫傳 0）
            cap = 2.5 if (current["daily_cap_usd"]["config"] or 0) != 2.5 else 2.6
            status, _, body = _http_json(
                base, "/api/admin/config", token=TEST_ADMIN_TOKEN, method="PUT",
                body={"daily_cap_usd": cap, "expected_version": base_version},
            )
            assert status == 200 and body["ok"] is True, f"PUT 寫入失敗：{body!r}"
            assert body["data"]["exists"] is True
            assert body["data"]["version"] == base_version + 1
            assert body["data"]["daily_cap_usd"]["config"] == cap

            # 3. GET 回讀
            status, _, body = _http_json(base, "/api/admin/config", token=TEST_ADMIN_TOKEN)
            assert status == 200
            assert body["data"]["daily_cap_usd"]["config"] == cap
            assert body["data"]["version"] == base_version + 1

            # 4. audit 有帳且遮罩
            status, _, body = _http_json(base, "/api/admin/audit", token=TEST_ADMIN_TOKEN)
            assert status == 200 and body["ok"] is True, f"audit 失敗：{body!r}"
            entries = body["data"]["records"]
            assert len(entries) >= 1
            assert any("daily_cap_usd" in json.dumps(e) for e in entries)
            assert TEST_ADMIN_TOKEN not in json.dumps(entries)

            # 5. credential status 端點（同閘門保護）
            for path in ("/api/admin/whale-alert", "/api/admin/cmc"):
                status, _, body = _http_json(base, path, token=TEST_ADMIN_TOKEN)
                assert status == 200 and body["ok"] is True, f"{path} 失敗：{body!r}"
        finally:
            server.shutdown()

    def test_audit_write_reflected(self, pg_env, monkeypatch):
        """PUT 後 audit 恰好反映本次變更（遮罩 old/new）。"""
        monkeypatch.setattr(web, "ADMIN_TOKEN", TEST_ADMIN_TOKEN)
        server, base = _start_server()
        try:
            status, _, body = _http_json(base, "/api/admin/config", token=TEST_ADMIN_TOKEN)
            assert status == 200 and body["ok"] is True, f"GET config 失敗：{body!r}"
            current = body["data"]
            base_version = current["version"] or 0
            cap = 3.0 if current["daily_cap_usd"]["config"] != 3.0 else 3.1
            status, _, body = _http_json(
                base, "/api/admin/config", token=TEST_ADMIN_TOKEN, method="PUT",
                body={"daily_cap_usd": cap, "expected_version": base_version},
            )
            assert status == 200 and body["ok"] is True, f"PUT 寫入失敗：{body!r}"
            assert body["data"]["version"] == base_version + 1
            status, _, body = _http_json(base, "/api/admin/audit", token=TEST_ADMIN_TOKEN)
            assert status == 200 and body["ok"] is True, f"audit 失敗：{body!r}"
            entries = body["data"]["records"]
            assert len(entries) >= 1
            # sk 字典序＝時間序：最新在第一筆，且反映剛才的寫入
            latest = entries[0]
            serialized = json.dumps(latest, ensure_ascii=False)
            assert "daily_cap_usd" in serialized
            assert latest["version_to"] == base_version + 1
        finally:
            server.shutdown()


class TestAdminFailClosed:
    """token 未設 → 管理面全關（#1582 生產事故防迴歸）。"""

    def test_unset_token_returns_html_404(self, pg_env, monkeypatch):
        monkeypatch.setattr(web, "ADMIN_TOKEN", "")
        server, base = _start_server()
        try:
            req = urllib.request.Request(
                base + "/api/admin/config",
                headers={"Accept": "application/json", "X-Admin-Token": "any"},
            )
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                urllib.request.urlopen(req, timeout=15)
            assert excinfo.value.code == 404
            raw = excinfo.value.read()
            # fail-closed 語意：回的是 HTML 404 頁（與不存在路徑不可區分），不是 JSON envelope
            assert b"<html" in raw.lower() or b"<!doctype" in raw.lower()
            assert b'"ok"' not in raw
        finally:
            server.shutdown()
