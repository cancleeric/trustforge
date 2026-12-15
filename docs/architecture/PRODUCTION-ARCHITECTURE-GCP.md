# TrustForge Hermes — 正式產品系統架構（GCP 生產）

> 2026-12-09 建立，2026-12-11 對齊實際線上設定（#1566）。對應 [`docs/PRODUCTION-TARGET.md`](../PRODUCTION-TARGET.md)。本圖描述**正式產品（Hermes Dashboard 完整應用）**，不是 manual 人工評分子集。
>
> ⛔ **AWS 已停用（2026-12-09 Eric 裁示，#1488）**：TrustForge 不再使用 AWS EC2／SSM／DynamoDB／S3／Lambda；舊 EC2 主機不再維運，**不是回退目標**（唯一回退入口＝GCP 原生 `run.app` origin）。Wiki 對應頁：`hurricanesoft/trustforge/gcp-production-architecture`。

## 系統架構圖

```mermaid
flowchart TB
  subgraph SRC["① 多源資料來源（5 類 · 14+ 連接器）"]
    direction LR
    NEWS["新聞 / RSS"]
    SOCIAL["社群 / X"]
    ONCHAIN["鏈上 on-chain"]
    HOYA["HOYA BIT 行情"]
    REG["監管 / 公告"]
  end

  subgraph ING["② Ingestion 層（尚未在 GCP 部署排程）"]
    NORM["fetch_scheduler 連接器標準化 → connector_cache<br/>（#64 source worker image 已含；production image 尚未更新，亦無 Cloud Scheduler）"]
  end

  subgraph TRUST["③ Trust Layer ★核心（Trust Kernel，零 IO 純計算）"]
    EX["extract_claims"]
    SC["score = 來源信譽 + 交叉佐證 + 時效衰減 − 操縱懲罰"]
    AG["aggregate → TrustedBrief（附反方證據＋溯源）"]
    EX --> SC --> AG
  end

  subgraph AGENT["④ Agent 編排（Hermes orchestrator）"]
    AN["規則式信任報告（目前 llm_mode=off；LLM 路線待 #863 決策）"]
  end

  subgraph STORE["⑤ 儲存（Cloud SQL PostgreSQL：trustforge_db）"]
    SNAP["analysis_flow 快照／任務／結果<br/>（analysis_snapshots / analysis_results）"]
    LEDGER["成本帳本 cost_ledger"]
    CACHE[("connector_cache<br/>CACHE_BACKEND=postgres")]
  end

  subgraph RUN["⑥ GCP Cloud Run 三資源（squid-com-hurricanesoft / asia-east1）"]
    WEB["trustforge-web-production（Service，公開）<br/>Hermes Dashboard（App.tsx）"]
    API["trustforge-api-production（Service，私有）<br/>python -m trustforge.web（僅 web SA invoker）"]
    WORKER["trustforge-worker-production（Job，one-shot）<br/>建議規格 command=[python]、args=[scripts/run_analysis_flow.py]<br/>（去掉 image 預設 --daemon；未掛 Cloud Scheduler）"]
  end

  LLM["LLM（目前關閉 llm_mode=off；路線待 #863 拍板）"]
  USER(["使用者：Web 儀表板 / CLI"])

  SRC -.->|"待部署刷新排程"| ING
  ING --> CACHE
  CACHE --> TRUST
  TRUST --> AGENT
  AGENT -.-> LLM
  AGENT --> SNAP
  WORKER -->|"one-shot enqueue_matrix（5 幣）"| TRUST
  WORKER --> SNAP
  WORKER -.->|"僅 LLM 計費或原子批次收據時寫入（現行不寫）"| LEDGER
  API -->|"讀 connector_cache／analysis_flow／成本"| STORE
  WEB -->|"ID token 呼叫（私有）"| API
  USER --> WEB

  style TRUST fill:#1a3a5c,stroke:#4a9eff,color:#fff
  style WORKER fill:#3a2a1a,stroke:#ffb84a,color:#fff
```

## 三層管線（核心邏輯）

```
query
  → ingestion.collect(query)        # List[Document]（CachedSource 只讀 connector_cache，miss/過期即 CacheMissError）
  → trust.extract_claims(docs)      # List[Claim]
  → trust.score(claims)             # ★ 來源信譽＋交叉佐證＋時效−操縱
  → trust.aggregate(scored, query)  # TrustedBrief（附反方證據＋溯源）
  → agent.analyze(brief)            # Analysis（目前 llm_mode=off 規則式輸出；LLM 路線待 #863）
  → Hermes Dashboard 呈現
```

信任分數公式：`TrustScore = w_src·來源信譽 + w_corr·交叉佐證 + w_rec·時效衰減 − w_manip·操縱懲罰`（`trust/scoring.py::DEFAULT_WEIGHTS`）。

## GCP 三資源職責（Service min=0 max=1；名稱已登記 Wiki `shared/runbooks/gcp-cloud-run-naming`）

| 資源 | 型態與進程 | 對外 | 實際職責與界線 |
|---|---|---|---|
| **trustforge-web-production** | Cloud Run Service：`frontend/Dockerfile.gcp.full`（`App.tsx`，**非 manual**）＋ `gcp-full-server.mjs` 同源 proxy | 公開（`https://trustforge.hurricanesoft.com.tw`）| Hermes Dashboard UI；以自身 SA 取 ID token 呼叫私有 API |
| **trustforge-api-production** | Cloud Run Service：根 `Dockerfile`（`python -m trustforge.web`）| 私有（僅 web SA 為 invoker，匿名 403）| 服務儀表板資料：分析、快照、成本、狀態、歷史、admin |
| **trustforge-worker-production** | Cloud Run **Job**（image `trustforge/worker:v0.29.0`，timeout 600s、`TRUSTFORGE_ALLOW_PRODUCTION_CONTINUOUS=1`）：**建議 Job 規格統一為 `command=["python"]`、`args=["scripts/run_analysis_flow.py"]`**（腳本路徑只放 `args`）。⚠️ `Dockerfile.worker` 預設 CMD 是 `["python","scripts/run_analysis_flow.py","--daemon"]`，直接跑預設值會進入常駐迴圈直到 Job 逾時。**CLI 契約**：`gcloud run jobs execute` **不支援 `--command`**（會 exit 2）；須先 `gcloud run jobs describe` 記錄原始 `command`/`args`，用 `gcloud run jobs update` 修改後再 `gcloud run jobs execute --wait`。若現有線上 Job 的 `command` 已含腳本路徑（`["python","scripts/run_analysis_flow.py"]`），`--args` 只能放旗標／參數（如 `["--coin","BTC"]`），**不可重複放腳本路徑** | 無（內部）| one-shot 分支對 5 幣執行 `enqueue_matrix(create_snapshot(coin))`，寫入 `analysis_snapshots`／`analysis_results`／`analysis_stage_runs`；現行 `llm_mode=off` 且非原子批次時 `should_persist=False`，**不寫 `cost_ledger`**（僅 LLM 計費 >0 或原子批次離線收據時才寫入）。**不會**呼叫 `write_trust_snapshots()`，且**尚未掛 Cloud Scheduler**（2026-12-11 實查 `gcloud scheduler jobs list` 無 TrustForge 項目）|

## 現行未接項目（2026-12-11 實查，勿誤報為已上線）

- **LLM 關閉中（#863）**：GCP 生產目前 `llm_mode=off`（規則式信任管線），Cloud Run 未設定 AWS 憑證／Bedrock，也未接 Brain／Anemone。啟用 LLM 須由 Eric 決策走跨雲 Bedrock 或集團 Brain／Anemone Gateway。
- **連接器快取刷新未排程**：`CachedSource.fetch()` 只讀 `connector_cache`（miss／過期即丟 `CacheMissError`，不直打外部 API）。source `Dockerfile.worker`（#64，2026-12-15）已含 `scripts/run_analysis_flow.py`、`scripts/run_delayed_outcomes.py`／`run_delayed_outcomes_gcp.py`、atomic-batch 閘門腳本與 `scripts/fetch_scheduler.py`；但**production image 尚未重建，GCP 上仍沒有刷新 `connector_cache` 的 Cloud Run Job 或 Cloud Scheduler**。根 `Dockerfile` 仍只給 API，不需複製 `scripts/`。
- **三軌學習（#1114）與延遲結案（#1115）程式已就緒、預設關閉待授權**：`PostgresLearningEventStore`（設 `ANALYSIS_BACKEND=postgres` 即接線）與 `PostgresDelayedOutcomeStore` 已完成；生產仍需 CDO 執行 `docs/db-steps/gcp-learning-events/` migration，並由 Eric／CEO／CPO 核准後才開啟 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED`／`TRUSTFORGE_DELAYED_OUTCOMES_ENABLED`（#1115 另需核准的生產 `MarketDataAuthorityPort`，見 `docs/runbooks/THREE-TRACK-GCP-ENABLEMENT.md`、`docs/runbooks/DELAYED-OUTCOMES-GCP-JOB.md`）。
- **儀表板每日信任快照未排程**：`/api/overview`（`__trust_snapshot__:{coin}`）與 `/api/history` 所需的 `write_trust_snapshots()` 只在 `run_analysis_flow.py --daemon` 分支內呼叫；線上 one-shot Job 不會執行它。source `Dockerfile.worker` 已含 `fetch_scheduler.py` 的 `--snapshot` 入口，待 production image 更新及建立獨立 Cloud Scheduler/Job 後才會產生這些快照。
- **Whale Alert／CMC Admin 金鑰管理在 GCP 尚未啟用（#1565，程式缺口已補、待受控上線）**：
  1. 前端 proxy `frontend/scripts/gcp-full-server.mjs` 已轉發 `X-Admin-Token`，並對 `X-Forwarded-Proto` 採 fail-closed 正規化（取最後非空值且全為 `https` 才轉發 `https`，缺省／多值混雜／非法值一律轉發 `http` 讓後端回 426），不轉發客戶端偽造的 `authorization`/`cookie`/`host`。
  2. 新增共用後端 `src/trustforge/connector_secret_store.py`：`TRUSTFORGE_CONNECTOR_SECRET_BACKEND=postgres` 時，`whale_alert_secret`／`cmc_secret`／`etherscan_secret` 改走 `trustforge.connector_secrets`（AES-256-GCM 加密，KEK 掛載自 `TRUSTFORGE_CREDENTIAL_KEK_FILE`；共享 `v1:revoked`／`v1:active:<version>` epoch，tombstone 先提交、跨程序立即驅逐快取，單句 MVCC row 讀取先驗 epoch 再解密；`clear` 不需 KEK 以便緊急撤銷）。預設 `ssm` 行為不變，未知 backend 一律 fail-closed。
  3. **生產尚未切換**：需 DBA 先執行 `docs/db-steps/gcp-connector-credentials/`（`pre-check` → `migration` → `import-verify` → `data-check`），掛載 KEK secret，並於 **API 後端服務**設定 `TRUSTFORGE_CONNECTOR_SECRET_BACKEND=postgres`、`TRUSTFORGE_TRUST_PROXY=1` 與 `TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1`（顯式 opt-in 且需 `K_SERVICE` 才綁 `0.0.0.0`），經 Eric 生產授權後於 Admin UI 重新輸入密鑰。
  4. `web.py` **沒有 `/api/admin/etherscan` 端點**，前端也無對應 Admin UI；Etherscan 模組雖已支援同一 PG 後端，寫入需由受控後端作業呼叫 `etherscan_secret.put_api_key()`。

## 關鍵邊界

- **LLM 現況與邊界**：舊文件「AWS Bedrock 是唯一 LLM 入口」為競賽時期硬規則，**不適用現行 GCP 生產**。未來若啟用 LLM，統一經 `agent_platform_kit` 的 `ModelProvider` port 接入；Trust Kernel 維持零外部依賴（禁 IO/LLM/cache/env，可純記憶體重現）。
- **密碼才進 Secret**：DB 密碼走 GCP Secret Manager（`trustforge_app` 純密碼掛 `/var/run/hauth-app/dsn`），連線參數（`TRUSTFORGE_DATABASE_HOST=/cloudsql/<conn>` 等）走 env。
- **AWS 舊部署路徑已退役**：`deploy/deploy_ec2.sh`、`deploy/deploy_lambda.sh`、`deploy/setup_*_ssm.sh` 與 `scripts/hourly_release_train.py --execute` 的 AWS 生產部署用途不再使用；本機 pre-push gate 仍會檢查其打包完整性，不代表它是現行部署目標。
- **一切可溯源（provenance-first）**：每個結論可追回支撐來源與分數。

## 與 manual 子集的區別

manual 子集（`manual_web` + manual 前端）只是「人工評分」精簡 demo，**沒有**上圖的 Ingestion／Trust pipeline／Hermes 持續分析／多頁儀表板。兩者差異見 [`docs/PRODUCTION-TARGET.md`](../PRODUCTION-TARGET.md) 與 [`docs/DEPRECATED-manual-subset.md`](../DEPRECATED-manual-subset.md)。
