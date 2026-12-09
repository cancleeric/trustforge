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

## 正式產品（B）的 GCP 服務拓樸

> 完整系統架構圖與資料流見 [`docs/architecture/PRODUCTION-ARCHITECTURE-GCP.md`](architecture/PRODUCTION-ARCHITECTURE-GCP.md)。
> ⚠️ 三服務的**正式定義與名稱以 Eric 拍板為準**；下表為依 repo 架構推定，待確認後補上精確 image／env／IAM。

完整產品在 Cloud Run 為三服務：

1. **前端**：Hermes Dashboard（`frontend` 以**非 manual** 模式建 → `App.tsx`）
2. **後端 API**：`python -m trustforge.web`（服務儀表板所有資料請求）
3. **背景分析 worker**：`formal_run_worker` / Hermes 持續分析（產生儀表板即時遙測／信任分數／成本資料；Cloud Run 為 request-driven，背景分析需獨立常駐服務）

## 部署紀律

1. 部署前先確認目標是 **B（完整產品）**，不是 A（manual demo）。
2. 任何新的 GCP deploy profile／文件，標題與 scope 必須明寫「完整產品」或「manual demo」，不得混用「生產部署」泛指。
3. 驗收以 README 封面那個 Hermes Dashboard 畫面為準，不是人工評分頁。

## 關聯

- `docs/runbooks/gcp-production-deploy.md`（manual 子集部署 runbook，**僅適用 A**）
- README（產品＝Hermes Dashboard）
