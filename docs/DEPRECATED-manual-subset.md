# ⛔ DEPRECATED：manual 子集（人工評分 demo）

> 2026-12-09 定案。**這不是 TrustForge 產品**，是競賽時期的「人工評分」精簡 demo。
> 正式產品是 **Hermes Dashboard 完整應用**（見 [`PRODUCTION-TARGET.md`](PRODUCTION-TARGET.md)）。
> 本文件列出 manual 子集的所有 artifact 與處置，避免再次被誤當產品部署。

## 為什麼會搞錯（歷史教訓）

repo 同時存在兩套實作。舊的 `gcp-production-development-plan.md`／hAuth profile（issue 1109）
把 **manual 子集**標成「GCP 生產部署」，導致多次把 demo 誤部署上生產。**2026-12-09 已把正式產品
（Hermes Dashboard）部署到 `trustforge-web/api-production`，manual 子集不再部署於生產。**

## manual 子集 artifacts（全部＝demo，非產品）

| Artifact | 是什麼 | 處置 |
|---|---|---|
| `src/trustforge/manual_web.py` | demo 後端（只人工評分）| 保留供 demo/測試，**勿部署為產品** |
| `src/trustforge/manual_postgres.py` | demo 後端的 postgres repository | 同上 |
| `src/trustforge/manual_service.py` | demo 評分服務 | 同上 |
| `src/trustforge/manual_client.py` | demo CLI client | 同上 |
| `frontend/src/manual-entry.tsx` + `frontend/src/manual/*` | demo 前端（`VITE_TRUSTFORGE_MODE=manual`）| 同上 |
| `deploy/Dockerfile.gcp` | **demo 後端 image**（跑 manual_web）| ⛔ 勿用於生產；生產用根 `Dockerfile` |
| `frontend/Dockerfile.gcp` | **demo 前端 image**（MODE=manual）| ⛔ 勿用於生產；生產用 `frontend/Dockerfile.gcp.full` |
| `docs/manual-gcp.md` | demo GCP 部署文件 | 已標 DEPRECATED |
| `tests/test_manual_*.py` | demo 測試 | 保留（測 demo 碼）|

> 注意：`docs/technical-docs/15-user-manual.md` 是**使用者手冊**（文件），與 manual 子集無關，勿混淆。

## 正式產品對照（要部署的）

| | manual demo（勿部署）| 正式產品（部署這個）|
|---|---|---|
| 後端 | `manual_web.py` | `python -m trustforge.web`（根 `Dockerfile`）|
| 前端 | `frontend/Dockerfile.gcp`（manual）| `frontend/Dockerfile.gcp.full`（App.tsx）|
| Worker | 無 | `Dockerfile.worker`（`run_analysis_flow`）|
| 儲存 | manual_runs | postgres（cache＋ledger＋analysis_flow 快照）|

## 處置決策（Eric 2026-12-09）

- **棄用為產品**：manual 子集不再作為 GCP 生產部署目標。
- **保留為 demo**：程式保留（可離線示範人工評分），但所有部署文件/Dockerfile 明確標示「demo、非產品」。
- **生產名稱**：`trustforge-web/api-production` 現在跑的是完整產品，不再是 manual。

任何部署／發版前，先讀 [`PRODUCTION-TARGET.md`](PRODUCTION-TARGET.md) 與
[`architecture/PRODUCTION-ARCHITECTURE-GCP.md`](architecture/PRODUCTION-ARCHITECTURE-GCP.md)。
