# TrustForge Hermes — 正式產品系統架構（GCP 生產）

> 2026-12-09。對應 [`docs/PRODUCTION-TARGET.md`](../PRODUCTION-TARGET.md)。本圖描述**正式產品（Hermes Dashboard 完整應用）**，不是 manual 人工評分子集。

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
    AN["Bedrock agent 分析 → Analysis（強制引用 claim id，帶 provenance）"]
  end

  subgraph STORE["⑤ 儲存"]
    SNAP["每日信任快照 snapshots"]
    LEDGER["成本帳本 cost ledger"]
    CACHE[("Cache / DB<br/>AWS: DynamoDB<br/>GCP: Cloud SQL PostgreSQL")]
    S3["S3（訓練資料／模型）"]
  end

  subgraph RUN["⑥ GCP Cloud Run 三服務（正式產品）"]
    WEB["trustforge-web<br/>Hermes Dashboard（App.tsx）<br/>公開"]
    API["trustforge-api<br/>python -m trustforge.web（53 API）<br/>私有"]
    WORKER["trustforge-worker<br/>formal_run_worker / Hermes 持續分析<br/>常駐背景"]
  end

  BEDROCK["AWS Bedrock（唯一 LLM 入口，bedrock.py）"]
  USER(["使用者：Web 儀表板 / CLI"])

  SRC --> ING --> TRUST --> AGENT
  AGENT <--> BEDROCK
  AGENT --> SNAP
  TRUST --> CACHE
  WORKER -->|"持續分析 5 幣、建快照"| TRUST
  WORKER --> SNAP
  WORKER --> LEDGER
  API -->|"讀快照／成本／狀態"| STORE
  API <--> BEDROCK
  WEB -->|"ID token 呼叫（私有）"| API
  USER --> WEB
  SNAP --> S3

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
  → agent.analyze(brief)            # Analysis（Bedrock，強制引用 claim id）
  → Hermes Dashboard 呈現
```

信任分數公式：`TrustScore = w_src·來源信譽 + w_corr·交叉佐證 + w_rec·時效衰減 − w_manip·操縱懲罰`（`trust/scoring.py::DEFAULT_WEIGHTS`）。

## GCP 三服務職責

| 服務 | 進程 | 對外 | 職責 |
|---|---|---|---|
| **trustforge-web** | 前端靜態＋同源 proxy（`frontend`，**非 manual** 模式建）| 公開 | Hermes Dashboard UI；以自身 SA 取 ID token 呼叫私有 API |
| **trustforge-api** | `python -m trustforge.web`（53 API handler）| 私有（僅 web SA invoker）| 服務儀表板所有資料：分析、快照、成本、狀態、歷史、admin |
| **trustforge-worker** | `formal_run_worker` / Hermes 持續分析 | 無（內部）| 背景持續分析 5 幣、建每日信任快照、寫成本帳本（Cloud Run request-driven，背景工作需獨立常駐服務）|

> ⚠️ 三服務的**正式名稱與 worker 範圍以 Eric 拍板為準**。

## 關鍵邊界

- **AWS Bedrock 是唯一 LLM 入口**（全部集中 `bedrock.py`），Trust Kernel 零外部依賴（禁 IO/LLM/cache/env）。
- **密碼才進 Secret**：DB 密碼走 Secret Manager，連線參數（host/db/user）走 env／設定（見 `docs/runbooks/gcp-production-deploy.md`）。
- 一切可溯源（provenance-first）：每個結論可追回支撐來源與分數。

## 與 manual 子集的區別

manual 子集（`manual_web` + manual 前端）只是「人工評分」精簡 demo，**沒有**上圖的 Ingestion／Trust pipeline／Hermes 持續分析／多頁儀表板。兩者差異見 [`docs/PRODUCTION-TARGET.md`](../PRODUCTION-TARGET.md)。
