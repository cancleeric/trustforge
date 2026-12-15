# TrustForge 正式產品目標（權威定義 · 部署前必讀）

> 2026-12-09 建立。目的：消除「manual 子集 vs 完整產品」的長期混淆——這個混淆已多次導致**把錯的東西部署上生產**。任何部署／發版／寫 profile 前，先讀這份。

## 一句話

**TrustForge 的正式產品是「Hermes Dashboard 完整應用」（README 封面那個），不是「manual 人工評分單頁」。**

![正式產品](assets/readme/trustforge-hermes-dashboard.jpg)

## 兩套實作並存（這就是混淆來源）

repo 同時有兩套可部署實作，**只有 B 是產品**：

| | A：manual 子集（精簡 demo） | B：完整產品（＝正式目標）|
|---|---|---|
| 是什麼 | 競賽「人工評分」最小可行發布 | Hermes Dashboard 完整應用（19 頁、星系圖、信任拆解、5 幣遙測、成本、訓練資料）|
| 後端 | `src/trustforge/manual_web.py`（只人工評分）| `python -m trustforge.web`（53 個 API、完整 pipeline）|
| 前端 | `frontend` 以 `VITE_TRUSTFORGE_MODE=manual` 建（`manual-entry.tsx`）| `frontend/src/App.tsx`（預設模式）|
| Dockerfile | `deploy/Dockerfile.gcp` | 根目錄 `Dockerfile` |
| 定位 | **reduced first-release demo，不是產品** | **正式產品** |

## ⛔ 已知會誤導的來源（照它們走就會佈錯）

以下是「manual-first」歷史文件／設定，把 **A（manual 子集）** 標成「GCP 生產部署」，**它們不是產品部署指南**：

- `docs/gcp-production-development-plan.md`（首輪限「人工評分」）
- `docs/gcp-production-gap-analysis.md`
- `docs/manual-gcp.md`
- hAuth project profile（issue 1109，2 服務 api=manual_web + web=manual 前端）

> 這些是「先上一個最小 manual 版本到 GCP」的階段性規劃，被誤當成產品上線依據。照它們部署＝部署 A＝錯。

## 正式產品（B）的 GCP 服務拓樸（已上線定案）

> 完整系統架構圖與資料流見 [architecture/PRODUCTION-ARCHITECTURE-GCP.md](architecture/PRODUCTION-ARCHITECTURE-GCP.md)。
> 以下三資源已於 2026-12-09 上線（v0.29.0），並登記於 Wiki `shared/runbooks/gcp-cloud-run-naming`（project `squid-com-hurricanesoft`、region `asia-east1`；兩個 Service 為 min=0 max=1）：

| 資源 | 型態 | 對外 | 建置來源與實際指令 |
|---|---|---|---|
| `trustforge-web-production` | Cloud Run Service | 公開（`https://trustforge.hurricanesoft.com.tw`）| `frontend/Dockerfile.gcp.full`（`App.tsx`，非 manual）|
| `trustforge-api-production` | Cloud Run Service | 私有（僅 web SA invoker，匿名 403）| 根目錄 `Dockerfile`（`python -m trustforge.web`）|
| `trustforge-worker-production` | Cloud Run **Job**（one-shot，非 Service）| 無（內部）| `Dockerfile.worker`（image 預設 CMD 為 `--daemon`；**建議 Job 規格統一為 `command=["python"]`、`args=["scripts/run_analysis_flow.py"]`** 去掉 `--daemon`，timeout 600s；若舊規格 `command` 已含腳本路徑，`--args` 只放旗標，勿重複腳本路徑）|

儲存全部使用 Cloud SQL `squid-postgres-prod` 的 `trustforge_db`（`CACHE_BACKEND=postgres`、`COST_LEDGER_BACKEND=postgres`、`ANALYSIS_BACKEND=postgres`）。

## ⛔ AWS 已停用（2026-12-09 Eric 裁示，#1488）

- **不使用 AWS、零資料搬遷**；舊 AWS EC2（`ap-southeast-2`）不再維運，**不是回退目標**。唯一回退入口＝GCP 原生 `run.app` origin。
- `docs/architecture/AWS-ARCHITECTURE.md`、`deploy/README.md` 的 AWS CD、`scripts/hourly_release_train.py --execute` 的生產部署用途皆已退役，禁止再作為部署依據。

## 現行未接項目（2026-12-11 實查線上 GCP）

- **LLM（#863）**：GCP 生產目前 `llm_mode=off`（規則式信任管線），未接 Bedrock 或 Brain/Anemone；路線待 Eric 決策。
- **週期排程尚未建立**：`asia-east1` 的 Cloud Scheduler 目前**沒有任何 TrustForge job**；`trustforge-worker-production` 僅手動觸發過 one-shot 驗收。
- **連接器快取刷新（`fetch_scheduler`）尚未在 production 部署**：source `Dockerfile.worker`（#64，2026-12-15）已加入 `scripts/fetch_scheduler.py`，可讓同一個 Cloud Run worker image 執行 fetch 與 `--snapshot`；但**線上 production image 尚未重建、Cloud Scheduler/Job 尚未建立**。線上 `CachedSource` 目前仍只讀 `connector_cache`，miss／過期即丟 `CacheMissError`。
- **三軌學習（#1114）與延遲結案（#1115）**：程式已就緒（`PostgresLearningEventStore`／`PostgresDelayedOutcomeStore`），**預設關閉待授權**；上線前需 CDO 完成 `gcp-learning-events` migration 及 Eric／CEO／CPO 核准（見 `docs/runbooks/THREE-TRACK-GCP-ENABLEMENT.md`、`docs/runbooks/DELAYED-OUTCOMES-GCP-JOB.md`）。
- **每日信任快照（`write_trust_snapshots()`）未由 one-shot Job 寫入**：該函式只在 `--daemon` 分支呼叫；one-shot 只寫 `analysis_snapshots`／`analysis_results`，不更新 `/api/overview` 與 `/api/history` 讀取的信任快照。source `Dockerfile.worker` 已含可執行 `fetch_scheduler.py --snapshot` 的腳本，待 production image 更新及建立 Cloud Scheduler/Job 後才會產生 `/api/overview` 與 `/api/history` 所需快照。
- **Whale Alert／CMC Admin 金鑰管理（#1565）**：程式已支援 PostgreSQL 密鑰後端（AES-256-GCM＋共享撤銷 epoch，見 `docs/db-steps/gcp-connector-credentials/`）與前端 proxy `X-Admin-Token`／fail-closed `X-Forwarded-Proto` 轉發（預設仍 `ssm`）；正式切換待 DBA 執行受控 migration、掛載 KEK、設定 API 後端 env（含 `TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1`）與 Eric 生產授權。Etherscan 模組已共用同一 PG 後端，但無 `/api/admin/etherscan` 端點或 Admin UI。

## 部署紀律

1. 部署前先確認目標是 **B（完整產品）**，不是 A（manual demo）。
2. 任何新的 GCP deploy profile／文件，標題與 scope 必須明寫「完整產品」或「manual demo」，不得混用「生產部署」泛指。
3. 驗收以 README 封面那個 Hermes Dashboard 畫面為準，不是人工評分頁。
4. Web image build 必須注入 release metadata：
   `--build-arg VITE_GIT_SHA=<commit sha>`（或 `VITE_BUNDLE_GIT_SHA=<commit sha>`）
   與 `--build-arg VITE_FRONTEND_VERSION=<package version>`。
   `frontend/Dockerfile.gcp.full` 會在建置時 fail-fast；缺少 metadata 不得產出
   可用 image，也不得以 `dev` 冒充版本或環境。

## 關聯

- `docs/runbooks/gcp-production-deploy.md`（manual 子集部署 runbook，**僅適用 A**）
- README（產品＝Hermes Dashboard）
