# TrustForge docs/

## 🚩 現行生產架構與文件閱讀指引（2026-12-11）

- **正式產品＝Hermes Dashboard 完整應用**（非 manual demo），定義見 [PRODUCTION-TARGET.md](PRODUCTION-TARGET.md)。
- **現行生產只在 GCP**：Cloud Run `trustforge-web-production`（Service，公開）＋ `trustforge-api-production`（Service，私有）＋ `trustforge-worker-production`（Job，one-shot），儲存全為 Cloud SQL PostgreSQL（`trustforge_db`）。架構圖見 [architecture/PRODUCTION-ARCHITECTURE-GCP.md](architecture/PRODUCTION-ARCHITECTURE-GCP.md)。
- **AWS 已停用（2026-12-09，#1488）**：EC2／SSM／DynamoDB／S3／Lambda 與 `hourly_release_train.py --execute` 生產部署皆已退役，舊 EC2 不是回退目標。`architecture/AWS-ARCHITECTURE.md`、`../deploy/README.md`、`CURRENT-PRIORITIES.md` 及 `competition/` 內的 AWS 部署文件均為**歷史存檔**，禁止再作為部署依據。
- **現行未接項目**：LLM 目前 `llm_mode=off`（#863 待決策）；尚無 TrustForge Cloud Scheduler 排程（source `Dockerfile.worker` 已含 `fetch_scheduler`，但 production image 尚未重建、排程尚未建立；one-shot Job 不呼叫 `write_trust_snapshots()`）；Whale Alert／CMC Admin 金鑰管理在 GCP 尚未打通（#1565；Etherscan 僅有 SSM 模組、無 Admin 端點）。

Governance index:

- [governance/PRE_PUSH_RELEASE_GATES.md](governance/PRE_PUSH_RELEASE_GATES.md) - Canonical pre-push-only policy: disabled GitHub Actions, mandatory `.githooks/pre-push`, PR evidence, reviewer `/codex-review`, security/cost review, and release boundary.

> 本目錄為 TrustForge 的規劃、技術與交付文件索引。文件依生命週期/用途分區：
> `competition/`（命題與交付規範）、`technical-docs/`（Markdown 技術文件；`html/` 另存 HTML 版）、
> `architecture/`（架構決策）、`plans/`（進行中的活計劃）、`qa/`（測試與研究發現）、
> `design/`（既有設計資產）、`archive/plans/`（已執行完/被取代的一次性工作單，索引見該目錄 README）。
>
> **規矩**：`PLAN-*` 工作單執行完畢或被取代，當輪移入 `archive/plans/`，並在
> 該目錄的 `README.md` 索引補一行（檔名 + 當初任務 + 結局：已上線版本/被誰取代）。

開發、合併、release 與 production deployment 的權威門控規則見
[RELEASE-DEPLOY-GOVERNANCE.md](RELEASE-DEPLOY-GOVERNANCE.md)。

AIMS 改善治理草案見 [aims/README.md](aims/README.md)；該文件集未經核准，亦不代表
ISO/IEC 42001 認證或符合性聲明。

EN 18286／EU AI Act 初步適用性與差距分析見
[plans/ANALYSIS-EN-18286-EU-AI-ACT-GAP-2026-08-01.md](plans/ANALYSIS-EN-18286-EU-AI-ACT-GAP-2026-08-01.md)；
EN 18286 bibliographic／publication／official status 及合法標準全文均待 authoritative source；
目前沒有 Official Journal citation 或 presumption of conformity 主張。該 overlay 尚待 Compliance
Counsel 核准，不代表 EU AI Act conformity、CE marking 或 EN certification。

---

## competition/ — 命題與交付規範

| 文件 | 說明 |
|------|------|
| [competition/COMPETITION.md](competition/COMPETITION.md) | 命題規格（權威）、評分標準、時程、反作弊鐵則 |
| [competition/COMPETITION-OFFICIAL.md](competition/COMPETITION-OFFICIAL.md) | 官方附件全文歸檔 + 官方文件間衝突標記（如 AWS 模型約束，待 7/13 向窗口 Mars Li 確認） |
| [competition/COMPLIANCE-CHECK.md](competition/COMPLIANCE-CHECK.md) | 合規性對照（vs 官方命題文件）：5 能力/交付件/執行限制逐條核對 + 待決策 flag |
| [competition/SUBMISSION-CHECKLIST.md](competition/SUBMISSION-CHECKLIST.md) | 決賽交付清單 |
| [competition/AWS-LAMBDA-DEPLOYMENT.md](competition/AWS-LAMBDA-DEPLOYMENT.md) | 比賽帳號 Lambda 離線部署契約、Live 啟用門檻與 token rotation SOP |
| [competition/PROPOSAL.md](competition/PROPOSAL.md) | 競賽企劃書：產品定位、Demo 敘事腳本、評審價值故事 |
| [competition/TEAM.md](competition/TEAM.md) | 團隊/角色分工 |

## technical-docs/ — 技術文件（Markdown 主版 + HTML 另存）

| 文件 | 說明 |
|------|------|
| [technical-docs/README.md](technical-docs/README.md) | 技術文件 Markdown 主索引（⚠️ 多為競賽時期 AWS 快照，如 `02-architecture.md`、`03-deployment.md`；現行架構以 `architecture/PRODUCTION-ARCHITECTURE-GCP.md` 為準） |
| [technical-docs/index.md](technical-docs/index.md) | 技術文件首頁（Markdown 版） |
| [technical-docs/00-evidence-map.md](technical-docs/00-evidence-map.md) | 真實佐證矩陣，方便評審或交接者快速查核技術主張 |
| [technical-docs/16-competition-submission.md](technical-docs/16-competition-submission.md) | 比賽投稿與交付口徑 |
| [technical-docs/html/index.html](technical-docs/html/index.html) | HTML 靜態版另存入口；保留原 devlog 視覺版與舊編號 redirect |

## architecture/ — 架構決策

| 文件 | 說明 |
|------|------|
| [architecture/architecture-overview.html](architecture/architecture-overview.html) | ⚠️ v0.17.2 競賽時期架構頁（含已退役 AWS Lambda／Bedrock 綠色節點）：系統總覽、Kernel 邊界、升級控制、跨專案 Agent Platform 抽取邊界 |
| [architecture/ARCHITECTURE-OVERVIEW.md](architecture/ARCHITECTURE-OVERVIEW.md) | ⚠️ v0.17.2 競賽時期架構圖技術註記與 PlantUML/SVG/PNG 來源索引（現行生產以 `PRODUCTION-ARCHITECTURE-GCP.md` 為準） |
| [architecture/AGENT-PLATFORM-EXTRACTION-FEASIBILITY-2026-07-22.md](architecture/AGENT-PLATFORM-EXTRACTION-FEASIBILITY-2026-07-22.md) | AgentCore／Bedrock 定位、三套件拆分可行性、Gyre 第二 consumer 與 Brain Cloud shared runtime gate、現況耦合與風險評估 |
| [architecture/ARCHITECTURE.md](architecture/ARCHITECTURE.md) | 三層管線與信任演算法設計 |
| [PRODUCTION-TARGET.md](PRODUCTION-TARGET.md) | **現行權威**：正式產品定義（Hermes Dashboard vs 已棄用 manual demo）與 GCP 三資源拓樸 |
| [architecture/PRODUCTION-ARCHITECTURE-GCP.md](architecture/PRODUCTION-ARCHITECTURE-GCP.md) | **現行權威**：GCP Cloud Run＋Cloud SQL PostgreSQL 生產架構圖、資料流與未接項目 |
| [architecture/AWS-ARCHITECTURE.md](architecture/AWS-ARCHITECTURE.md) | ⛔ 已退役（2026-12-09）：舊 AWS 服務架構（決賽簡報用），僅供歷史查閱 |
| [architecture/BACKFILL-SYSTEM.md](architecture/BACKFILL-SYSTEM.md) | 歷史回填系統：5年 OHLCV 逐日 replay，三層啟停控制 |
| [architecture/RAG-GOLD-SET-PROVENANCE.md](architecture/RAG-GOLD-SET-PROVENANCE.md) | #511 RAG gold set：gray-cpo provenance、tenant/PIT/history isolation、citation/abstention 與 non-Evidence 邊界 |
| [architecture/TRUSTFORGE-THREE-TRACK-LEARNING-SYSTEM-ANALYSIS-2026-07-23.md](architecture/TRUSTFORGE-THREE-TRACK-LEARNING-SYSTEM-ANALYSIS-2026-07-23.md) | 三軌統一學習架構：Question RAG、分析品質、外框受控升級的資料、標籤、ModelHub 與啟用邊界 |
| [architecture/OBSERVABILITY-API.md](architecture/OBSERVABILITY-API.md) | 觀測層 API 端點文件：budget-governance / improvement / alerts / backfill |
| [architecture/PLAN-frontend-backend-split.md](architecture/PLAN-frontend-backend-split.md) | 前後端分離架構＋遷移計劃：SSR零-JS → React+Vite+TS+Tailwind。**方案 B 已定案（Issue #81，2026-07-06）並上線 v0.6.1**：web.py 降為純 `/api/*` API，React SPA 獨立部署，SSR 凍結新功能僅保留 `cutover_switch.sh legacy` 緊急回滾路徑 |
| [architecture/TRUTH-DISCOVERY-EVALUATION-2026-07-13.md](architecture/TRUTH-DISCOVERY-EVALUATION-2026-07-13.md) | Truth-discovery 統計收斂法補強評估（#179）：CRH/Dawid-Skene/CATD/LTM 四方法對照表，結論 Dawid-Skene EM 最適合當 Bedrock 離線 fallback |
| [architecture/CONFIDENCE-CONVERGENCE-REPORT-2026-07-13.md](architecture/CONFIDENCE-CONVERGENCE-REPORT-2026-07-13.md) | 信心值收斂技術報告：現況 `_dynamic_reputation` 架構＋離線 no-op 問題（#178）＋ Dawid-Skene EM 平行 fallback 解法＋邊界聲明（不涉及 conformal/預測力，#167 範圍） |
| [decisions/OUTCOME-SEMANTICS-2026-07-23.md](decisions/OUTCOME-SEMANTICS-2026-07-23.md) | #501 T+1/T+7/T+14 outcome 語意 disposition、D7/D8 revision/late-data 安全與權限前置契約；semantic approval 不代表 implementation authorization，production scope 為 EMPTY |
| [decisions/BYOK-PER-USER-STORAGE-DECISION-2026-12-16.md](decisions/BYOK-PER-USER-STORAGE-DECISION-2026-12-16.md) | BYOK WP03 per-user/multi-tenant 持久儲存 blocked／NO-GO：只保留 #102 設計決策，不改 DB／secret／production；列出未來必要的身分、加密、隔離、稽核與審批 gate |

## plans/ — 進行中的活計劃

| 文件 | 說明 |
|------|------|
| [plans/UI-UX-DEVELOPMENT-PLAN-2026-12-14.md](plans/UI-UX-DEVELOPMENT-PLAN-2026-12-14.md) | #25：已推送分析後的UI/UX實作計劃；13包每包≤24h、19項trace、硬依賴與共享排程分離；[JSON DAG](plans/UI-UX-DEVELOPMENT-PLAN-2026-12-14.json) |
| [plans/UI-UX-ISSUE-INDEX-2026-12-14.md](plans/UI-UX-ISSUE-INDEX-2026-12-14.md) | 已建立WP01–13對應Gitea#27–#39、milestone13、13條原生硬依賴及root active Goal核實；WP01已開工 |
| [plans/BYOK-OWN-KEY-DEVELOPMENT-PLAN-2026-12-16.md](plans/BYOK-OWN-KEY-DEVELOPMENT-PLAN-2026-12-16.md) | BYOK 使用者自選／自填 key：Option B 本機雙模式（installer key + per-request own key）；WP01 6h／WP02 4h／WP03 8h 設計 blocked、真硬依賴與非目標 |
| [plans/COMMERCIAL-MVP-ONCHAIN-RISK-SCOPE-2026-08-05.md](plans/COMMERCIAL-MVP-ONCHAIN-RISK-SCOPE-2026-08-05.md) | #1423 第一個商用 MVP 邊界：鏈上風險信任校準的輸入、輸出、非目標與 3 分鐘 buyer demo path |
| [plans/PLAN-POST-COMPETITION-COMMERCIALIZATION-2026-08-04.md](plans/PLAN-POST-COMPETITION-COMMERCIALIZATION-2026-08-04.md) | 賽後商用化開發計劃：鏈上風控 MVP、trust-first 工程底座、POC 交付包與 ≤12h issue 拆解／相依性 |
| [plans/WORLD-FIRST-MASTER-PLAN.md](plans/WORLD-FIRST-MASTER-PLAN.md) | **三軸+Axis D master 世界第一開發計劃（總綱，唯一權威，v3 2026-07-03 精簡權威版）**：最終標準宣言（多護城核心疊起來）+ A LIVE 現況表（grep/curl/pytest 逐項實證）+ B 三軸現況＋新 Axis D 多核心擴充 + C 誠實資料卡/gated 清單 + D 下一步連環疊核心序。仍有未執行項（商業級 UI 4 項狀態需覆核、Axis D #3/#4 等），持續更新中 |
| [plans/DEV-PLAN.md](plans/DEV-PLAN.md) | 開發計劃：分階段 Backlog、必做 vs 加分、里程碑。**仍有未執行 backlog**：P0-4 HOYA BIT 企業數據連接器，等 7/13 工作坊取得 API 規格後才能接 |
| [plans/CEO-ISSUE-PR-DEVELOPMENT-SWEEP-2026-07-17.md](plans/CEO-ISSUE-PR-DEVELOPMENT-SWEEP-2026-07-17.md) | CEO issue/PR 處理計劃：#218 release gate、#207/#209/#215 evidence 同步；每小時 sweep 只產生待互動式 CEO 審查的建議，不自行派工、merge 或 deploy |
| [plans/OPTIMIZATION-PLAN-weakness.md](plans/OPTIMIZATION-PLAN-weakness.md) | CEO 兩路批判彙整（核心弱點分析 + UI code-grounded 審查）：Phase1 商業級 UI 快修清單（**注意：清單所列 4 項已在前後端分離 React 重寫中獨立解決，這部分內容已過時，見 `PLAN-next-worldfirst-depth.md` §6 housekeeping 記錄**）+ Phase2 核心戰略抉擇（效度定位/資料密度/niche）——**Phase2 仍待老闆拍板，本文件未關閉** |
| [plans/PLAN-next-worldfirst-depth.md](plans/PLAN-next-worldfirst-depth.md) | 下一步世界第一深度優化計劃（非-gated 專案）：#13 分歧來源去重、#20 主題切換已執行；**仍有未執行項**：#3 跨幣操縱排行、#15 burst 偵測重新設計（僅排資料探索驗證，未排實作）；§6 記錄 `fix/ui-commercial` 分支已過時、UXUI-ROUND-01.md 稽核項目多數已被 React 重寫吸收等 housekeeping 發現 |
| [plans/DAWID-SKENE-CONFIDENCE-PLAN-2026-07-13.md](plans/DAWID-SKENE-CONFIDENCE-PLAN-2026-07-13.md) | Dawid-Skene EM 信心收斂開發擴充計劃：資料結構/介面整合（`stance_fn is None` 分支）/測試策略/分階段工時（約 5 天）；明確排除 conformal/預測力範圍 |
| [plans/AGENT-PLATFORM-EXTRACTION-PLAN-2026-07-22.md](plans/AGENT-PLATFORM-EXTRACTION-PLAN-2026-07-22.md) | Agent Platform／Trust Kernel／TrustForge App 漸進拆分計畫：工作流依賴、驗收條件、測試與 12–22 PR 里程碑 |
| [plans/PLAN-2026-07-21-ui-optimization.md](plans/PLAN-2026-07-21-ui-optimization.md) | UI/UX 優化現況版：#356–#360 完成／更正、#539–#542 與 #361/#362 剩餘工作、≤12h 相依性與驗收標準 |
| [plans/PLAN-TRUSTFORGE-THREE-TRACK-LEARNING-SYSTEM-2026-07-23.md](plans/PLAN-TRUSTFORGE-THREE-TRACK-LEARNING-SYSTEM-2026-07-23.md) | 三軌統一學習架構開發計劃：#501 replacement semantic disposition 已完成；implementation authorization 與 production scope 仍維持未授權／EMPTY |
| [plans/PLAN-next-competition-readiness-2026-07-24.md](plans/PLAN-next-competition-readiness-2026-07-24.md) | 競賽就緒衝刺排序（剩約 8 天）：首選 #636 telemetry 安全修（harper 必審）；次選 Demo 敘事整合入口（三模組被評審看見）；模組③真實資料源本輪不建議動工；#633/#634/#637 技術債延後 |
| [plans/PLAN-demo-narrative-entry-2026-07-24.md](plans/PLAN-demo-narrative-entry-2026-07-24.md) | Demo 敘事整合入口執行計劃：首選方案 B（HermesDashboard 首屏新增「新手 3 步」敘事卡片，導向資產脈絡查詢/名詞解釋/同層生態），不做主導覽升級或獨立整合頁；PR1-3 拆解（≤12h）、reviewer、CEO 裁示點 |
| [plans/PLAN-HERMES-LEVEL-MEMORY-SKILL-CAPABILITY-2026-07-29.md](plans/PLAN-HERMES-LEVEL-MEMORY-SKILL-CAPABILITY-2026-07-29.md) | Hermes 等級 Memory / Skill 能力開發計劃：依 gap report 拆出 Memory OS、Skill Registry / Loader、Context Builder、Tool Capability Registry、Agent OS UI 的 issue / PR 路線、schema 草案與驗收 gate |

## qa/ — 測試與研究發現

| 文件 | 說明 |
|------|------|
| [qa/UI-UX-DELIVERY-2026-12-14.md](qa/UI-UX-DELIVERY-2026-12-14.md) | WP13：12包來源PR／19項處置與本機驗收固定收據；[v0.30.0 notes](RELEASE-NOTES-v0.30.0.md)為canonical單次minor升版準備；原生／HTTP／fixture與release仍待驗，不將來源測試當產品PASS |
| [qa/QA-PLAN.md](qa/QA-PLAN.md) | P-2026 生產 CTA 死互動事故根因分析 + 連結/CTA/表單旅程測試補強計劃（現有測試全綠仍漏抓真實 UX bug 的教訓） |
| [qa/STRESS-TEST.md](qa/STRESS-TEST.md) | P0-5 壓測結果（5 幣 × 3 題型矩陣，`scripts/stress_test.py` 產出） |
| [qa/CONFORMAL-FINDING.md](qa/CONFORMAL-FINDING.md) | W4 Split Conformal Prediction 研究發現：數學實作完成、JOINT coverage 達標，但代理訊號 pseudo-AUC≈0.49（等同隨機）——誠實負結果，不接進 production |
| [qa/modelhub-integration-351.md](qa/modelhub-integration-351.md) | ModelHub client／候選編排 #351 的驗證、審查證據與未執行邊界 |

## audit/ — 安全審查與 disposition

| 文件 | 說明 |
|------|------|
| [audit/AGOS-SECURITY-DISPOSITION.md](audit/AGOS-SECURITY-DISPOSITION.md) | Agent OS #914/#925 安全控制、測試證據與已知限制；authenticated HTTP E2E 已通過，目前仍待 exact-HEAD CISO/CPO、`/codex-review` 與人工 UI Eye scan |


## reports/ — 事故與調查報告

| 文件 | 說明 |
|------|------|
| [reports/UI-UX-ANALYSIS-2026-12-14.md](reports/UI-UX-ANALYSIS-2026-12-14.md) | #25：0.29.6兩份優化建議去重19項；核對來源數、能力模式、BYOK與安全成本邊界；開發計劃前置分析 |
| [reports/BYOK-OWN-KEY-ANALYSIS-2026-12-16.md](reports/BYOK-OWN-KEY-ANALYSIS-2026-12-16.md) | BYOK 自選／自填缺口分析：browser per-request 實作、local installer mode 遮擋程式碼證據、選項與 Option B 建議 |
| [HERMES-CAPABILITIES-REVIEW.md](HERMES-CAPABILITIES-REVIEW.md) | ⚠️ 2026-07-30 AWS 時代歷史快照（EC2＋Bedrock，非現行 GCP 狀態）：Hermes Agent 能力與當時生產證據 |
| [plans/AI-AGENT-CONTEXT-GAP-AUDIT-2026-07-27.md](plans/AI-AGENT-CONTEXT-GAP-AUDIT-2026-07-27.md) | AI Agent 新手脈絡三模組缺口稽核：已落地證據、未達標項、P0/P1/P2 改善順序與驗證紀錄 |
| [reports/OUTER-FRAMEWORK-UPGRADE-GOVERNANCE-2026-07-27.md](reports/OUTER-FRAMEWORK-UPGRADE-GOVERNANCE-2026-07-27.md) | 外框模組與升級治理：31 個控制面模組、5 個 policy family、sandbox、人審 gate、active pointer 與 rollback 邊界 |
| [reports/FIRST-PRINCIPLES-REVIEW-2026-07-27.md](reports/FIRST-PRINCIPLES-REVIEW-2026-07-27.md) | 第一性原理審視報告：Evidence-first 閉環、真正護城河、主要風險、不可變原則與 P0/P1/P2 建議路線 |
| [reports/POST-COMPETITION-COMMERCIALIZATION-ANALYSIS-2026-08-04.md](reports/POST-COMPETITION-COMMERCIALIZATION-ANALYSIS-2026-08-04.md) | 賽後商用化分析：信任校準層定位、鏈上風控 MVP、顧問＋POC 導入路線與 trust-first 產品化風險 |
| [reports/HERMES-LEVEL-MEMORY-SKILL-CAPABILITY-GAP-2026-07-29.md](reports/HERMES-LEVEL-MEMORY-SKILL-CAPABILITY-GAP-2026-07-29.md) | Hermes 等級 Memory / Skill 能力缺口報告：Memory OS、Skill Registry、Context Builder、Tool Capability Registry 與 Agent OS UI 路線圖 |
| [reports/REPORT-2026-07-23-hardcoded-paths-portability.md](reports/REPORT-2026-07-23-hardcoded-paths-portability.md) | 本機排程硬編碼路徑事故：#518／PR #536 根治、審查證據、未執行真機驗收與剩餘 freshness 告警風險 |

## handoff/ — 交接文件

| 文件 | 說明 |
|------|------|
| [handoff/2026-07-22-modelhub-integration-handoff.md](handoff/2026-07-22-modelhub-integration-handoff.md) | ModelHub #351 七段式現況、操作契約與剩餘工作 |

## skills/ — 執行與審查教學

| 文件 | 說明 |
|------|------|
| [skills/LUNA-ADVERSARIAL-PR-REVIEW-GUIDE.md](skills/LUNA-ADVERSARIAL-PR-REVIEW-GUIDE.md) | Luna GitHub PR 對抗式審查指南：固定 SHA、負向測試、PIT leakage、安全 activation、stacked PR 與 PASS／FAIL 模板 |

## design/

既有設計資產子目錄，原地不動（見 [design/](design/)）。

## archive/plans/ — 已歸檔工作單

已執行完畢或被取代的一次性 `PLAN-*`/研究文件，索引見 [archive/plans/README.md](archive/plans/README.md)。

## 2026-07-20 additions

- [External Sources And Evidence Independence Plan](plans/EXTERNAL-SOURCES-EVIDENCE-INDEPENDENCE-PLAN-2026-07-20.md)
- [RAG Model Gate Decision](decisions/RAG-MODEL-GATE-DECISION-2026-07-20.md)

- [BYOK 三通道 LLM 解讀](business/trustforge-byok.md)：使用者自付、單次解讀、政策與金鑰生命週期。
