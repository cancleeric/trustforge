# TrustForge 完整產品 GCP 部署 — 儲存決策與剩餘工作（2026-12-09）

## ✅ 儲存決策（已定）：PostgreSQL（Cloud SQL）

Eric 2026-12-09 拍板：完整產品在 GCP 用 **PostgreSQL**（`squid-postgres-prod` 的 `trustforge_db`），與 manual 子集一致、符合集團 DB 政策（Cloud SQL 一指令備份、禁 Redis）。

### 為何需要迁移工作
完整後端 `trustforge.web` 的儲存層原生只支援 `CACHE_BACKEND = dynamodb | json | sqlite`，**無 postgres**。且 worker（寫快照）＋ api（讀快照）需共享狀態，Cloud Run 多服務無法共享本地檔 → 必須用共享 DB（postgres）。

### Postgres 迁移範圍（待實作，後續 PR）
完整 app 需新增 postgres backend（比照 manual 的 `manual_postgres.py` 模式），涵蓋：
1. **CacheBackend**（`ingestion/cache.py`，ABC：get/put/delete…）→ `PostgresCacheBackend`
2. **成本帳本**（`ledger.py` / `authenticated_ledger.py`）→ postgres 表
3. **快照儲存**（`config_snapshot.py` / snapshot store）→ postgres 表
4. schema migration（比照 `docs/db-steps/gcp-1475/` 六步流程，新增表）
5. 三層權限沿用（app/readonly/owner）

> 這是「完整產品上 GCP」的主要工程量（數日）。完成前，完整產品無法在 Cloud Run 多服務下正確共享狀態。

## 三服務拓樸（待 Eric 確認名稱）
- `trustforge-web`：完整前端 App.tsx（`frontend/Dockerfile.gcp.full`，已建、build 通過）
- `trustforge-api`：`python -m trustforge.web`（根 `Dockerfile`）
- `trustforge-worker`：`run_analysis_flow.py --daemon`（`Dockerfile.worker`，已建；建議 Cloud Run Job＋Scheduler）

## 已完成（本次）
- ✅ 3 個 hAuth 設計缺口 issue（hAuth #1387/#1388/#1389）
- ✅ 完整前端 Dockerfile＋full proxy server（build 通過）
- ✅ worker Dockerfile 骨架（build 通過）
- ✅ SkillHub skill 更新為完整產品視角
- ✅ Wiki 架構頁 `hurricanesoft/trustforge/gcp-production-architecture`
- ✅ docs 權威定義（PR #1511）、password-only secret（PR #1510）、部署 Dockerfile（PR #1512）

## 待 Eric
1. 三服務正式名稱
2. 目前 GCP 上跑錯的 manual 子集（trustforge-web/api-production）：保留 / 下架 / 改名
3. PR #1510/#1511/#1512 審查合併
4. postgres 迁移排程（主要工程）
