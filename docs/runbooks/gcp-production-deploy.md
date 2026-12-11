# TrustForge GCP 生產部署 Runbook

> ⛔ **DEPRECATED／MANUAL-ONLY（2026-12-11 補標，#1566）**：本 runbook 部署的是已棄用的 **manual 人工評分子集**（`manual_web`＋manual 前端），**不是正式產品**。雖使用同名 `trustforge-web-production`／`trustforge-api-production`，現行線上資源已改為完整 Hermes Dashboard（根 `Dockerfile`＋`frontend/Dockerfile.gcp.full`）。**禁止**再依本文件部署或發版；請改讀 [`../PRODUCTION-TARGET.md`](../PRODUCTION-TARGET.md) 與 [`../architecture/PRODUCTION-ARCHITECTURE-GCP.md`](../architecture/PRODUCTION-ARCHITECTURE-GCP.md)。


> 首次上線：2026-12-09（v0.27.53）。本文記錄架構、前置、部署與驗收流程，供後續發版沿用。
> 母工單 GitHub #1475；DB migration 為 #1489（D2）。

## 架構

| 元件 | 值 |
|---|---|
| GCP project / region | `squid-com-hurricanesoft` / `asia-east1` |
| Web（公開） | `trustforge-web-production` → `https://trustforge-web-production-990786197222.asia-east1.run.app` |
| API（私有） | `trustforge-api-production`（僅 Web SA 為 invoker，匿名 403） |
| DB | Cloud SQL `squid-postgres-prod`（PG15）的 `trustforge_db` |
| 服務帳號 | API `trustforge-api-runtime@`、Web `trustforge-web-runtime@` |
| Secret | `trustforge_app`＝**純密碼**（掛為 `/var/run/hauth-app/dsn`） |
| 映像 | `asia-east1-docker.pkg.dev/squid-com-hurricanesoft/trustforge/{api,web}` |

服務間認證：Web 以自身 SA 向 metadata 取 ID token（audience＝API origin），经 `X-Serverless-Authorization` 呼叫私有 API。

## 資料庫連線契約（密碼才進 Secret）

- Secret 只放**密碼**；連線參數走 env：
  - `TRUSTFORGE_DATABASE_PASSWORD_FILE`＝secret 掛載路徑
  - `TRUSTFORGE_DATABASE_HOST`＝`/cloudsql/<connection-name>`（Cloud SQL socket）
  - `TRUSTFORGE_DATABASE_PORT`＝選填，預設 5432
- dbname／user 由 runtime 身分契約固定 `trustforge_db`／`trustforge_app`（`_identity` 強制：app 無 DDL、無 TEMP、非 owner 鏈、屬性全限制）。
- ⚠️ 歷史教訓：舊版曾把完整 DSN 塞進 secret，但 secret 實際只有密碼，導致反覆 "Manual runtime not ready"。2026-12-09 重構（`fix/password-only-secret`）改正。

## DB migration（六步，受控）

材料：`docs/db-steps/gcp-1475/`（pre-check／snapshot／migration／import-verify／data-check）。
內容：alembic `20261203_1475`（`trustforge.manual_runs`＋版本表）＋三層群組角色（owner/app/readonly）＋授權鏈。
以 DBA（postgres）經 cloud-sql-proxy 執行；單一交易、失敗全回滾。

## 部署步驟（Eric 親執腳本）

1. `bash Work/migrations/trustforge/run-d2-migration-manual.sh`（首次或 schema 變更時）
2. `bash Work/migrations/trustforge/deploy-production.sh`
   - 建 API（私有、Cloud SQL、純密碼 secret）→ 等 Ready（＝DB 合約通過）→ 驗匿名 403
   - 授 Web SA `run.invoker` → 建 Web → 公開（allUsers invoker）
   - 驗 Web 公開 200、API 仍私有
3. ⚠️ 授 IAM 後 Web→API 需等 1–2 分鐘 IAM 傳播，期間 Web /health 可能 502，屬正常。

## 驗收（E2E）

```bash
W=https://trustforge-web-production-990786197222.asia-east1.run.app
# 提交（寫入 DB）
curl -s -X POST "$W/api/manual/runs" -H "Content-Type: application/json" \
  -d '{"coin":"BTC","query":"...","claims":[{"text":"...","document":{"kind":"news","source":"x.com","text":"...","timestamp":"2026-12-09T04:00:00Z"},"independent_sources":[]}]}'
# 讀回（run_id 走 header，不是 query string）
curl -s -H "X-TrustForge-Run-Id: <run_id>" "$W/api/manual/runs/result"
```

預期：`persisted:true`、run_id 一致、claim 含真實 trust 分數與組件。

## 已知 hAuth 限制（待改進）

- `cloudrun.release` 的 uncertain 失敗無人工對帳路徑（`hauth.completion.manual-reconcile` 不支援該 action）。
- 失敗卡若已促升 release，readiness 要求「open 待促升 PR」會失败，發不出新卡。
- `db.migration.step` 備份 >100KB 門檻對全新空庫必然 false positive。
