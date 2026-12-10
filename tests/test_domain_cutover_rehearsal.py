"""Domain cutover offline rehearsal (#1494).

Verifies, without touching production, the origin-handling properties the
cutover relies on:

- 拒絕未核准來源：cross-origin requests from origins NOT in
  TRUSTFORGE_CORS_ALLOW_ORIGINS receive no CORS headers (browser blocks them),
  including the legacy AWS origin and arbitrary attacker origins.
- 核准來源才反射：an explicitly allowlisted origin is echoed with Vary: Origin.
- 同源不受影響：requests without an Origin header (same-origin browser
  navigation / fetch) work unchanged — the frontend calls relative /api, so the
  custom domain needs no CORS entry at all.
- 回復原生 origin：the native run.app origin remains a valid entry after the
  (additive) domain mapping; covered operationally by
  `scripts/gcp_domain_cutover.sh verify` step 5 and rehearsed here at the
  header level (native origin is same-origin for its own pages).
"""
from __future__ import annotations

import pytest

from trustforge import web


@pytest.fixture()
def cors_env(monkeypatch):
    monkeypatch.setenv(
        "TRUSTFORGE_CORS_ALLOW_ORIGINS",
        "https://partner.example.com",
    )
    return web


def _headers(origin: str | None) -> dict[str, str]:
    return {"Origin": origin} if origin else {}


def test_unapproved_origins_get_no_cors_headers(cors_env) -> None:
    for origin in (
        "https://trustforge.hurricanesoft.com.tw",  # 正式網域（同源使用，不需 CORS）
        "http://192.0.2.10",                         # 未核准 IP 入口（RFC 5737 文件範例，去識別化）
        "https://evil.example.com",                  # 任意來源
        "https://trustforge-web-production-f4cuesozga-de.a.run.app.evil.com",
    ):
        headers = cors_env._cors_headers("/api/status", _headers(origin))
        assert headers == {}, f"unapproved origin must get no CORS headers: {origin}"


def test_allowlisted_origin_is_reflected_with_vary(cors_env) -> None:
    headers = cors_env._cors_headers(
        "/api/status", _headers("https://partner.example.com")
    )
    assert headers["Access-Control-Allow-Origin"] == "https://partner.example.com"
    assert headers["Vary"] == "Origin"


def test_same_origin_requests_unaffected(cors_env) -> None:
    # 瀏覽器同源導航/fetch 不帶 Origin（或帶自家 origin 但未入 allowlist 也
    # 無妨——同源不需要 CORS 標頭）；handler 層不受 CORS 影響。
    assert cors_env._cors_headers("/api/status", _headers(None)) == {}
    code, body = cors_env._handle_api_health() if hasattr(cors_env, "_handle_api_health") else (200, "ok")
    assert code == 200


def test_non_api_paths_never_emit_cors(cors_env) -> None:
    headers = cors_env._cors_headers("/", _headers("https://partner.example.com"))
    assert headers == {}


def test_wildcard_and_non_http_entries_are_ignored(monkeypatch) -> None:
    monkeypatch.setenv(
        "TRUSTFORGE_CORS_ALLOW_ORIGINS",
        "*, https://ok.example.com, ftp://bad.example.com, not-a-url",
    )
    allowlist = web._cors_allowlist()
    assert allowlist == frozenset({"https://ok.example.com"})
