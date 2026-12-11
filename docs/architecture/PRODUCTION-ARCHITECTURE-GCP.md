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

  subgraph ING["② Ingestion 層（fetch_scheduler）"]
    NORM["連接器標準化 → Document"]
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
    SNAP["每日信任快照 snapshots（analysis_flow）"]
    LEDGER["成本帳本 cost_ledger"]
    CACHE[("connector_cache<br/>CACHE_BACKEND=postgres")]
  end

  subgraph RUN["⑥ GCP Cloud Run 三資源（squid-com-hurricanesoft / asia-east1）"]
    WEB["trustforge-web-production（Service，公開）<br/>Hermes Dashboard（App.tsx）"]
    API["trustforge-api-production（Service，私有）<br/>python -m trustforge.web（僅 web SA invoker）"]
    WORKER["trustforge-worker-production（Job，one-shot）<br/>run_analysis_flow.py；可掛 Cloud Scheduler"]
  end

  LLM["LLM（目前關閉 llm_mode=off；路線待 #863 拍板）"]
  USER(["使用者：Web 儀表板 / CLI"])

  SRC --> ING --> TRUST --> AGENT
  AGENT -.-> LLM
  AGENT --> SNAP
  TRUST --> CACHE
  WORKER -->|"一次性批次分析 5 幣、建快照"| TRUST
  WORKER --> SNAP
  WORKER --> LEDGER
  API -->|"讀快照／成本／狀態"| STORE
  WEB -->|"ID token 呼叫（私有）"| API
  USER --> WEB

  style TRUST fill:#1a3a5c,stroke:#4a9eff,color:#fff
  style WORKER fill:#3a2a1a,stroke:#ffb84a,color:#fff
```

## 三層管線（核心邏輯）

```
query
  → ingestion.collect(query)        # List[Document]（5 類來源標準化）
  → trust.extract_claims(docs)      # List[Claim]
  → trust.score(claims)             # ★ 來源信譽＋交叉佐證＋時效−操縱
  → trust.aggregate(scored, query)  # TrustedBrief（附反方證據＋溯源）
  → agent.analyze(brief)            # Analysis（目前 llm_mode=off 規則式輸出；LLM 路線待 #863）
  → Hermes Dashboard 呈現
```

信任分數公式：`TrustScore = w_src·來源信譽 + w_corr·交叉佐證 + w_rec·時效衰減 − w_manip·操縱懲罰`（`trust/scoring.py::DEFAULT_WEIGHTS`）。

## GCP 三資源職責（min=0 max=1，名稱已登記 Wiki `shared/runbooks/gcp-cloud-run-naming`）

| 資源 | 型態與進程 | 對外 | 職責 |
|---|---|---|---|
| **trustforge-web-production** | Cloud Run Service：前端靜態＋同源 proxy（`frontend/Dockerfile.gcp.full`，**非 manual** 模式建 `App.tsx`）| 公開（正式網域 `https://trustforge.hurricanesoft.com.tw`）| Hermes Dashboard UI；以自身 SA 取 ID token 呼叫私有 API |
| **trustforge-api-production** | Cloud Run Service：`python -m trustforge.web`（根 `Dockerfile`）| 私有（僅 web SA 為 invoker，匿名 403）| 服務儀表板所有資料：分析、快照、成本、狀態、歷史、admin |
| **trustforge-worker-production** | Cloud Run **Job**：`Dockerfile.worker`（`python scripts/run_analysis_flow.py`，one-shot，無 `--daemon`）| 無（內部）| 分析 5 幣、建每日信任快照、寫成本帳本；週期排程走 Cloud Scheduler → Job（非常駐 daemon）|

## 現行未接項目（2026-12-11 實查，勿誤報為已上線）

- **LLM 關閉中（#863）**：GCP 生產目前 `llm_mode=off`（規則式信任管線），Cloud Run 未設定 AWS 憑證／Bedrock，也未接 Brain／Anemone。啟用 LLM 須由 Eric 決策走跨雲 Bedrock 或集團 Brain／Anemone Gateway。
- **連接器 Admin 密鑰寫入無 GCP 後端（#1565）**：`whale_alert_secret.py`／`cmc_secret.py`／`etherscan_secret.py` 的 `put_api_key()`／`clear_api_key()` 僅支援寫入 AWS SSM。Cloud Run 未設定任何 `TRUSTFORGE_*_SSM_PARAMETER`（Whale Alert 目前為 `unconfigured`）；#1170（PR #1562）的 SSM `-epoch` 撤銷邏輯在 GCP 為**休眠程式碼**。

## 關鍵邊界

- **LLM 現況與邊界**：舊文件「AWS Bedrock 是唯一 LLM 入口」為競賽時期硬規則，**不適用現行 GCP 生產**。未來若啟用 LLM，統一經 `agent_platform_kit` 的 `ModelProvider` port 接入；Trust Kernel 維持零外部依賴（禁 IO/LLM/cache/env，可純記憶體重現）。
- **密碼才進 Secret**：DB 密碼走 GCP Secret Manager（`trustforge_app` 純密碼掛 `/var/run/hauth-app/dsn`），連線參數（`TRUSTFORGE_DATABASE_HOST=/cloudsql/<conn>` 等）走 env。
- **AWS 舊部署路徑已退役**：`deploy/deploy_ec2.sh`、`deploy/deploy_lambda.sh`、`deploy/setup_*_ssm.sh` 與 `scripts/hourly_release_train.py --execute` 的 AWS 生產部署用途不再使用；本機 pre-push gate 仍會檢查其打包完整性，不代表它是現行部署目標。
- **一切可溯源（provenance-first）**：每個結論可追回支撐來源與分數。

## 與 manual 子集的區別

manual 子集（`manual_web` + manual 前端）只是「人工評分」精簡 demo，**沒有**上圖的 Ingestion／Trust pipeline／Hermes 持續分析／多頁儀表板。兩者差異見 [`docs/PRODUCTION-TARGET.md`](../PRODUCTION-TARGET.md) 與 [`docs/DEPRECATED-manual-subset.md`](../DEPRECATED-manual-subset.md)。
