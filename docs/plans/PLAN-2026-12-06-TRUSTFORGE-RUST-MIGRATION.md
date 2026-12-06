# TrustForge Rust 移植計畫

本文件為 Eric 於 2026-12-06 確認「維持 Rust，先規劃移植」後的來源基線與交付順序。基線為 `develop` `33181557cd0196237172ac062074f31409d0a430`，含相同 Git tree 的 `main` `91eddff9cee7b3d9b56f172cc4cf1b4a3fb0e9fd`。本文件交付計畫。各工單仍須按以下產品入口取得驗收證據。

| 工單 | 程式所有權與候選順序 | 交付觸發點 |
| --- | --- | --- |
| [PR #1502／工單 #1343](https://github.com/cancleeric/trustforge/pull/1502) | 手動版 Web／API 維護者先凍結 HTTP 行為，接續 Rust 私有入口 | 同一公開代理、私有 API、Web 和 CLI 均可驗收 |
| [#947](https://github.com/cancleeric/trustforge/issues/947) | Web shell 維護者重用 #938 的導覽契約，以 Rust/Wasm 接實際 Hermes 工作區 | 使用者可以直接從原工作區完成手機導覽 |
| [#960](https://github.com/cancleeric/trustforge/issues/960) | 報告與回放維護者先固定 #959 黃金向量，接續 Rust 報告身分單一簽發點 | Report、Evidence、快照及讀取路徑共用同一份識別資料 |
| [#966](https://github.com/cancleeric/trustforge/issues/966) | 正式接單與 Hermes worker 維護者完成版本化落地及回放，再開放 v2 | 正常 HTTP 接單經同一權威與 Hermes worker 產生結果 |

#1502 和 #947 可各自驗收。#960 的身分契約供 #966 的報告與 Evidence 交界使用。#966 的 HTTP、權威儲存及 worker 相容性可分別取證，對外開放必須驗同一條流程。產品與安全審查分別由 Gray、Harper 依同版證據執行。工單的 runtime 驗收及正式釋出依各自的發布流程。

## 1. 手動版 HTTP 入口

**現行入口。** [私有 Python transport](../../src/trustforge/manual_web.py) 處理手動請求並交由 [手動服務](../../src/trustforge/manual_service.py) 計算。 [公開 Web 代理](../../frontend/scripts/gcp-server.mjs) 提供靜態資產，只把允許的方法與路徑轉送私有 API。既有 Web 和 CLI 沿用 [手動版契約](../manual-gcp.md)。#1502 的現有提交 `4ea6e137` 對未知私有 `HEAD` 回 405 並帶空 `Allow`，已知路由的 405 有對應 `Allow`。兩版公開代理都在送往上游前拒絕 API `HEAD`。

**移植。** 先由 [transport 測試](../../tests/test_manual_transport.py) 與 [代理測試](../../frontend/scripts/gcp-server.test.mjs) 固定本輪契約，包括 #1502 的 Web 標頭。Rust 私有 HTTP 入口沿用原服務監聽位址，接手路由、HTTP framing、Origin 檢查、請求上限、有界併發與錯誤格式。先驗證 Rust 如何經既有服務邊界保留一次計算、一次寫入的行為。若第一階段保留舊計算服務，其監聽位置須只讓同一受控服務內的入口存取，並驗證來源、授權、上游時限及失敗時的重送控制。產品代理仍連原私有位址，API 路徑及 CLI 介面沿用。公開 Web 的安全標頭由 Rust 回應層承接，涵蓋靜態頁、代理回應與錯誤。

**驗收與回退。** 精確候選以真實 HTTP 驗未知私有 `HEAD` 回 404 且無本文與 `Allow`，已知 `HEAD` 回 405、正確 `Allow`、無本文與 `Content-Length`。公開 API `HEAD` 回 404 且 upstream 零次，公開靜態 `HEAD` 保留快取與對應長度。續驗既有 `OPTIONS`、`GET /health`、Web 同源提交 201、CLI 讀回 200、過載空 503，以及審查過的 CSP、Permissions-Policy 與字型。用同一份 Linux amd64 產物測試資源上限與同源互動。保留舊私有入口及 Web 產物作回退，使用合成資料確認候選產生的結果仍可由舊版讀回。此次移植的驗收證據另行推進，Cloud Run 首版以 [#1478](https://github.com/cancleeric/trustforge/pull/1478) 的獨立候選範圍為準。#1502 的舊提交留作測試與審查依據。

## 2. Hermes 手機 shell

**現行入口。** [Web entry](../../frontend/src/main.tsx) 與 [App 路由](../../frontend/src/App.tsx) 掛載 [HermesDashboard](../../frontend/src/pages/HermesDashboard.tsx)，導覽由 [HermesLeftRail](../../frontend/src/hermes/HermesLeftRail.tsx) 及 [workspaceNavigation](../../frontend/src/lib/workspaceNavigation.ts) 提供。沿用 [#938](ISSUE-938-SHARED-NAVIGATION-IA.md) 的功能分組、活動路由及說明，保持直接連結可用。本輪既有 [Playwright 幾何流程](../../frontend/scripts/verify-mobile-geometry.mjs) 在現行版遇到 onboarding 遮罩擋住點擊。封存版 `ba7ca082` 在啟動畫面等候超時，且與現行 `develop` 合併預覽有兩個相關 TSX 衝突。這兩組結果尚不足以核收手機驗收。

**移植。** 先把實際工作區的路由、語言、鍵盤操作及 onboarding 狀態固為 fixture。技術預驗須從正常 Web build 產物在既有 Hermes route 掛載 Rust/Wasm shell，驗證直接連結及回復入口後再選擇框架與 build 接法。以 Rust 實作手機頂欄、可折疊核心導覽、focus 進出與排隊的 onboarding 模態。沿既有路由、導航事件與 URL 暫保相鄰工作區及桌面行為，API 契約與 composer／報告功能維持。保留同版可重新啟用的原 shell 產物以及路由對照。

**驗收與回退。** 用實際瀏覽器跑 320×568、390×844、768×1024、1440×900 的 zh-TW／en。手機版隱藏純裝飾的 rails、hologram 與常駐 engine deck，各核心功能仍能操作，主要觸控目標至少 44×44 CSS px。在窄高視窗開啟及關閉導覽、經過首次 onboarding 並重訪已完成 onboarding 的頁面後，分別用觸控捲動與鍵盤抵達 composer 和底部 CTA。確認頁面無橫向溢出、巢狀捲動陷阱或阻擋操作的遮罩，並實測 tab 順序、Escape 收合與回焦、換路由及重開導覽。補齊既有測試只覆蓋部分 viewport 和 24px 門檻的差距。出現深連結、焦點、語言或 UI 障礙時，以同版相容路由切回舊 shell，重開首頁、工作區直連及鍵盤旅程後完成回退驗證。

## 3. 報告、Evidence 與歷史快照身分

**現行入口。** [報告組裝器](../../src/trustforge/agent/orchestrator.py) 是 #959 指定的 claim 簽發點。 [schema](../../src/trustforge/schema.py)、[核心 contracts](../../src/trustforge_core/contracts.py)、[API 規格](../api/openapi.yaml) 及 [歷史回放](../../src/trustforge/historical_replay.py) 是既有消費邊界。 [#959 合約](ISSUE-959-CANONICAL-CLAIM-IDENTITY-CONTRACT-2026-07-31.md) 定義 run scope、完整 registry 與舊快照相容規則，並以 #957 接有權威的 run identity。本輪將舊分支 `23ca075e` 與現行基線做本機合併預覽，測試 [claim identity](../../tests/test_claim_identity.py)、[跨源訊號](../../tests/test_tier2_divergence.py) 與 [回放](../../tests/test_historical_replay.py)。基線 87 項通過，預覽 90 項通過。這三項增量可供黃金向量與期待輸出對照。

**移植。** 先用 Rust 對照 #959 的編碼、canonical source、碰撞處置與相容讀回，確認使用正式 job 的 run scope、歷史 snapshot scope 和明確的離線呼叫 scope。Rust 接手報告與 Evidence 投影的單一簽發、解析及引用映射邊界。技術預驗要證明這個接點被正常報告組裝與回放入口呼叫，再以相同輸出切換所有消費者。共用 registry 覆蓋 admitted、truncated 及 deduplicated alias，供 key basis、insights、跨源訊號與 narrative 共用。Report、Evidence、JSON/API 及後續 #949 CSV 遵守同一 authoritative run；UI 或 exporter 都從相同資料讀取。歷史資料透過相容 reader 讀回，保留既有 `evidence_idx`／`related_claim` 對舊快照的語義。

**驗收與回退。** 在正常報告、Evidence、既有 API 序列化及公開回放入口，測同 run 的唯一性與穩定、重排或分組後引用仍解析、dedup alias 和 truncated registry 無懸空、比較兩側 scope 各自獨立、同 snapshot 重播一致、新執行 scope 互斥。使用舊快照與 golden fixtures 驗回讀及出口一致性。影子比對達成輸出契約後再換正式簽發點。回退時沿同一相容 reader 保留已產生輸出的可讀性，回復舊組裝器並重跑與新舊資料各自的公開讀取；現有儲存資料保持原樣。

## 4. Formal v2 HTTP 接單與 Hermes worker

**現行入口。** [Web](../../src/trustforge/web.py) 的 `POST /api/analysis-question`、[coordinator](../../src/trustforge/formal_run_coordinator.py)、[runtime](../../src/trustforge/formal_run_runtime.py) 與 [AnalysisFlow](../../src/trustforge/analysis_flow.py) 以 v1 `coin`／`mode` 接單和派工。現有 SQLite 工作投影把兩欄設為必要。[SQLite receipt reader](../../src/trustforge/formal_run_idempotency_sqlite.py) 和 [DynamoDB receipt reader](../../src/trustforge/formal_run_idempotency_dynamodb.py) 都走目前只接受 v1 的 [收據模型](../../src/trustforge/formal_run_idempotency.py)。[Phase A compiler](../../src/trustforge/analysis_intent.py) 有 typed capability 入口，仍須接同一 Hermes worker 派工權威。當前 native workspace 沒有可直接使用的既有應用橋接。

**移植順序。**

1. **入口及契約。** 以 [#965](ISSUE-965-OPEN-INTENT-FORMAL-ROUTING.md) 和 [#957](ISSUE-957-FORMAL-RUN-IDEMPOTENCY-CONTRACT-2026-07-30.md) 的 wire fixtures 驗 Rust ingress 在原 HTTP 路由處理 v2。從原始 JSON bytes 驗證、拒絕重複 key 與未知 discriminator，保留 16 KiB、精確 locale、1–1000 Unicode code point、原題與有序 hints。Rust 產生 #957 所需的規範 bytes，既有權威保留 scope、金鑰和 HMAC。無 discriminator 的 v1、排程及比較持續走相容入口。失敗保留固定錯誤碼與 replay headers，v2 客戶端重試沿同版本及 key。
2. **持久權威與讀回。** 由 CDO 提供版本化工作投影、收據及相容 reader 的核對與受控執行。接受 v2 新工作的前置是同一套 trusted caller、持久 lease、dispatch、成本及併發權威能完整核對。正式接單前綁定工作與 reservation。私有跨 key 重用維持同一可信呼叫者、版本與可見範圍，不同 caller 分別准入；公開不可變產物依 #957 的獨立授權使用。遇 authority 不可用、執行所有權不明或無合法 executor，保留受控 replay 並拒絕新工作。
3. **正式 worker 與 Web 客戶端。** 用 Rust 接現有 Hermes 執行入口，依帶版本的 durable work 取得原題、hints 和工作所有權。預驗 Phase A 能力規劃接點及 worker 的 server-side 能力檢查，移植所需派工與工作狀態讀回，以同一成本 authority 對帳及重試。舊 `coin`／`mode` worker 只接自己的版本。Web 出口接上同一個 Rust 正常請求入口，並維持既有 [endpoints](../../frontend/src/lib/endpoints.ts) 與 [收據 reader](../../frontend/src/lib/formalRun.ts) 的舊客戶端行為，直到 Rust 前段的實際接單與輪詢驗收通過。用 #960 的 run identity 交付 Report/Evidence、日誌與出口。

**驗收與回退。** 跑 #965 的 38 項契約案例，並以正常 HTTP 與實際受理的 Hermes worker 做離線可重現端到端驗收：官方三題、任意混合題、多資產、未知題與未知資產、同一 key 重播零新增成本、同租戶不同 caller 隔離、各工作狀態、失敗重啟後 reconcile、v1 舊 jobs 和指紋相容、公開 Web／私有手動 API 各自回約定的 404。以工作狀態、Report/Evidence 識別及來源回讀證明派工成功。先證明回退後仍能讀回 v2 收據、停止新 v2 接單並排空或 reconcile 同版工作，才能開 v2 admission。正式資料異動、部署、ACL 或成本授權以各自的受控驗收為準。

## 來源與發布門檻

將計畫和各切片 PR 綁到各自的工單與完整候選 SHA。Eye、來源雙審及對抗審、完整本機門檻與實際入口的驗收分開留證。業務驗收後依 `develop → main → release` 推進。第一個可執行切片的判準是 Rust 產物能由指定產品入口呼叫、可觀察對約定輸出的影響，且原版可按同一套相容契約回復。授權規則以[正式政策](http://localhost:8933/hurricanesoft/policies/ai-agent-authorization-policy)為準。
