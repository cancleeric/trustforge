# TrustForge UI/UX 工單、依賴與Goal索引 — 2026-12-14

本索引記錄已存在的工單與出版狀態，不改[開發計劃](UI-UX-DEVELOPMENT-PLAN-2026-12-14.md)的scope、估時、19項trace或DAG；機讀真實issue refs見[計劃JSON](UI-UX-DEVELOPMENT-PLAN-2026-12-14.json)。

## 出版與建立順序

1. 分析`30484196991bf9a6039050be5d8f9c2fd9c477ab`正常gate／push後，Gitea PR26、GitHub PR1593合併。
2. 原計劃`3f55ef8aef8a732d3868b92abaee6a75b8a6b602`正常gate／push並讀回後，才建立13單與milestone13；建立收據時間`2026-12-13T17:31:05.577503+00:00`。
3. WP09文件候選UXPLAN-A1依正式投票確認後，僅在原文件單#25修正為`acc1edcf60dfd218f76e131ed382fe92e8d0d1a0`；新SHA獨立審查及正常gate／push通過，Gitea PR40／GitHub PR1594合併，三端develop讀回acc一致。
4. root active Goal已核實；WP01已直接開工。WP09原文件HOLD已解除，但依原前端共享檔案lane尚未開工，不把該排程當新增硬依賴。

root操作收據：`reports/trustforge-ux-issue-batch-20261214.json`，API建立及原生依賴讀回共13單／13邊；這是本索引的核對來源，非新增單或直接SQL。該收據的open狀態與milestone計數是建立當下快照，不能拿來推定目前進度；執行狀態以工單的最新狀態留言為準。

## 實際工單

[Milestone 13：UI真值與可用性本機交付 2026-12-14](http://localhost:3030/hurricanesoft/trustforge/milestone/13)。估時含實作、獨立審查修正、驗收與gate；13包共154規劃人時，每包8–18h，皆<=24h。

| WP | Gitea工單 | 估時 | API硬前置工單 |
|---|---|---:|---|
| WP01 | [#27 移除來源／掃描計數的視覺公式冒用](http://localhost:3030/hurricanesoft/trustforge/issues/27) | 8h | 無 |
| WP02 | [#28 前置選中幣種的來源快照健康摘要](http://localhost:3030/hurricanesoft/trustforge/issues/28) | 10h | 無 |
| WP03 | [#29 協調一般與五角度分析的空／等待狀態](http://localhost:3030/hurricanesoft/trustforge/issues/29) | 10h | 無 |
| WP04 | [#30 首頁唯一主入口與新手漸進揭露](http://localhost:3030/hurricanesoft/trustforge/issues/30) | 16h | 無 |
| WP05 | [#31 星系、空閒管線與工程資訊降層](http://localhost:3030/hurricanesoft/trustforge/issues/31) | 14h | 無 |
| WP06 | [#32 共用導覽語意及比較入口命名](http://localhost:3030/hurricanesoft/trustforge/issues/32) | 10h | 無 |
| WP07 | [#33 既有分數區間與真歷史基準前置](http://localhost:3030/hurricanesoft/trustforge/issues/33) | 14h | 無 |
| WP08 | [#34 管理Token門頁遮罩切換與契約錯誤文案](http://localhost:3030/hurricanesoft/trustforge/issues/34) | 8h | 無 |
| WP09 | [#35 相對工作量與BYOK自付邊界文案](http://localhost:3030/hurricanesoft/trustforge/issues/35) | 8h | 無 |
| WP10 | [#36 同run能力的最小公開JSON投影](http://localhost:3030/hurricanesoft/trustforge/issues/36) | 18h | 無 |
| WP11 | [#37 逐次報告能力與降級呈現](http://localhost:3030/hurricanesoft/trustforge/issues/37) | 10h | [#36](http://localhost:3030/hurricanesoft/trustforge/issues/36) |
| WP12 | [#38 正文、按鈕與低動態的共用樣式收斂](http://localhost:3030/hurricanesoft/trustforge/issues/38) | 14h | 無 |
| WP13 | [#39 整合驗收、develop→main本機交付與知識收尾](http://localhost:3030/hurricanesoft/trustforge/issues/39) | 14h | [#27](http://localhost:3030/hurricanesoft/trustforge/issues/27)、[#28](http://localhost:3030/hurricanesoft/trustforge/issues/28)、[#29](http://localhost:3030/hurricanesoft/trustforge/issues/29)、[#30](http://localhost:3030/hurricanesoft/trustforge/issues/30)、[#31](http://localhost:3030/hurricanesoft/trustforge/issues/31)、[#32](http://localhost:3030/hurricanesoft/trustforge/issues/32)、[#33](http://localhost:3030/hurricanesoft/trustforge/issues/33)、[#34](http://localhost:3030/hurricanesoft/trustforge/issues/34)、[#35](http://localhost:3030/hurricanesoft/trustforge/issues/35)、[#36](http://localhost:3030/hurricanesoft/trustforge/issues/36)、[#37](http://localhost:3030/hurricanesoft/trustforge/issues/37)、[#38](http://localhost:3030/hurricanesoft/trustforge/issues/38) |

## 原生硬依賴與共享排程

原生硬邊：**#36→#37**，以及**#27–#38各自→#39**，共13條；箭頭由前置單指向依賴單。已將API讀回的每個數字issue ID與計劃WP硬依賴逐項比對、無循環。

前端共享寫入順序仍是WP01→WP02→WP03→WP04→WP05→WP06→WP07→WP08→WP09→WP11→WP12；此為Dashboard／rails／CSS／i18n的單一writer排程，**未**新增成原生硬邊。WP10可在前端lane外並行，但共用型別檔變更先交接。

WP01 [#27](http://localhost:3030/hurricanesoft/trustforge/issues/27) owner `/root/ux_wp01_author`已開工，初步source commit `740d11bf620c25b054220dff1d9828fca33d9897`尚未由本索引宣稱已合併／部署。此索引commit預計保留原SHA，交WP01未推source rebase接續，一併正常push與獨立source審查；本文件不另啟完整gate。

## 已核實的active Goal

root thread ID：`01a26a4b-e5e7-7dc2-a3bf-c933b51f764a`；狀態：**active**；核實時間：`2026-12-13 17:42:46 UTC`。

實際objective（原樣記錄）：

> 依2026-12-14兩份TrustForge優化建議與已出版分析3048419／開發計劃，逐單完成Gitea milestone13的WP01–WP13（issues27–39，每單<=24h、真硬依賴已API讀回），落實來源真值、首頁/空狀態/導覽/可讀性及同run能力揭露；作者自檢/Eye/獨立雙審與對抗後PR develop→main，以canonical工具單次自動升版、本機產品驗收與本地/Gitea/GitHub一致，完成知識保存及受控worktree收尾。WP09在acc1edc文件狹修正常推送/新SHA審查前不開工。保留既有GH863、生產release/formal authority及真key付費驗收外部依賴，不改DB/schema/migration/secret/hAuth、不啟用paid或生產、不新增刪除授權；這些不當本輪已完成。先直接實作無外部硬依賴WP01。

核實來源：root `goals.get_goal`讀回收據`reports/trustforge-ux-root-goal-receipt-20261214.json`。子代理thread的goal:null只代表其thread scope，不代表root沒有Goal，亦沒有在子thread重建Goal。

objective內WP09「在acc正常推送／新SHA審查前不開工」的條件已由上述acc正常推送與獨立審查滿足；這是歷史條件的進度註記，沒有改寫objective或新增scope。WP09目前仍未開工，依既有前端排程等待。

Goal仍active，不因已完成文件、開單或首包source commit就宣稱完成。交付條件仍是13包審查與產品驗收、canonical工具單次自動版號、develop→main本機驗收、三端同步及知識／worktree收尾。

## 保留邊界

GH#863外部LLM路線、既有release/formal authority缺口、Gitea#16／GH#1585真key付費驗收繼續保留；本索引不啟用paid／生產，不修改DB/schema/migration/Secret/hAuth，不產生Docker刪除授權。WP09正式run確認與BYOK自付獨立解讀的契約依acc修正版各自保留，不能用同一句話把兩種動作混同。
