# UI 真值與可用性：來源交付及本機驗收索引（2026-12-14）

本文件是 WP13／[Gitea #39](http://localhost:3030/hurricanesoft/trustforge/issues/39) 的來源準備索引。來源 PR 已整合不代表本機產品、真模型、付費或生產驗收通過。本文準備時，最終含升版來源的獨立審查、正常完整 pre-push gate、develop→main、受控本機部署及原生／HTTP／fixture 閱讀驗收仍待執行。

**本機產品驗收固定收據：[#39 comment145458](http://localhost:3030/hurricanesoft/trustforge/issues/39#issuecomment-145458)。** 此固定點建立時為 NOT_RUN；僅在該收據列出實際 exact SHA、版本、方法、時間、結果與限制時，才能引用對應的實測結果。後續收據更新不改動已驗收來源 SHA；不得用本文件的預期旅程、來源測試或靜態 fixture 代替真實應用驗收。

## 來源與版本準備

- [分析報告](../reports/UI-UX-ANALYSIS-2026-12-14.md) 先出版，再依 [開發計劃](../plans/UI-UX-DEVELOPMENT-PLAN-2026-12-14.md)／[JSON DAG](../plans/UI-UX-DEVELOPMENT-PLAN-2026-12-14.json) 建立 [13包 issue 索引](../plans/UI-UX-ISSUE-INDEX-2026-12-14.md)。每包估時不超過24小時；WP11依賴WP10，WP13在WP01–12整合後進行；共享檔案單寫者順序不冒稱產品硬依賴。
- 12包來源整合基底：`f1481f67a56912224517675a564ac0d53bad78ed`。下表 primary PR 已讀回 merged，提交皆是該基底祖先；作者／Eye／獨立雙審、對抗與各正常 gate 收據見各 PR。來源真值與 runtime 驗收分層記錄。
- WP13只執行一次既有 canonical 命令 `.venv/bin/python scripts/release_version.py --bump minor`：工具以 current `0.29.6` 與當時 local／origin release tags 最大值計算，實際輸出 `release version updated: v0.30.0 (from v0.29.6)`。最高 tag 當時為 `v0.29.2`。未手工改版號、未建立 release tag，亦不因推 main／鏡像／重試再升版。
- 工具產生 canonical `_version.py`、frontend package／lock、CHANGELOG 與 [v0.30.0 release notes](../RELEASE-NOTES-v0.30.0.md)。這是來源版本準備，不是已部署 runtime 版本宣告。最終版本、bundle／backend身份、三端 main refs、備份／還原與部署收據由固定驗收點記錄。

## 已整合的12包來源

| 包／工單 | 來源範圍 | PR／次級鏡像索引 | 已整合提交 |
|---|---|---|---|
| WP01／[#27](http://localhost:3030/hurricanesoft/trustforge/issues/27) | 來源計數保持證據真值／未知 | [Gitea 41](http://localhost:3030/hurricanesoft/trustforge/pulls/41)／[GitHub 1595](https://github.com/cancleeric/trustforge/pull/1595) | `270d3a1ab38bd036b75a34027d4c8e3d5481a8d3` |
| WP02／[#28](http://localhost:3030/hurricanesoft/trustforge/issues/28) | 選中幣種來源快照健康摘要 | [Gitea 43](http://localhost:3030/hurricanesoft/trustforge/pulls/43)／[GitHub 1597](https://github.com/cancleeric/trustforge/pull/1597) | `0623be5e124a0392b722fb9d1878a1d54e54b3f6` |
| WP03／[#29](http://localhost:3030/hurricanesoft/trustforge/issues/29) | 一般與五角度共用空／等待狀態 | [Gitea 44](http://localhost:3030/hurricanesoft/trustforge/pulls/44)／[GitHub 1598](https://github.com/cancleeric/trustforge/pull/1598) | `62b6160da6dd60c406b01e189d6c4b3b7d0ba408` |
| WP04／[#30](http://localhost:3030/hurricanesoft/trustforge/issues/30) | 首頁主入口與真報告漸進揭露 | [Gitea 45](http://localhost:3030/hurricanesoft/trustforge/pulls/45)／[GitHub 1599](https://github.com/cancleeric/trustforge/pull/1599) | `e03bf9e2800a813f1715bac100166660bf1b9c8f` |
| WP05／[#31](http://localhost:3030/hurricanesoft/trustforge/issues/31) | 星系／閒置管線及訓練資訊降層 | [Gitea 46](http://localhost:3030/hurricanesoft/trustforge/pulls/46)／[GitHub 1600](https://github.com/cancleeric/trustforge/pull/1600) | `ec39952e66411d86e164c3b73cf52c3d9599f66e` |
| WP06／[#32](http://localhost:3030/hurricanesoft/trustforge/issues/32) | 導覽名稱與不同目的比較入口 | [Gitea 47](http://localhost:3030/hurricanesoft/trustforge/pulls/47)／[GitHub 1601](https://github.com/cancleeric/trustforge/pull/1601) | `d2c6ac55789dde8526fef756324b1c32379d9f02` |
| WP07／[#33](http://localhost:3030/hurricanesoft/trustforge/issues/33) | 逐報告分數脈絡與獨立七日歷史 | [Gitea 48](http://localhost:3030/hurricanesoft/trustforge/pulls/48)／[GitHub 1602](https://github.com/cancleeric/trustforge/pull/1602) | `ce5685c0ec9be34ab75767456a9c53523ffa4aa0` |
| WP08／[#34](http://localhost:3030/hurricanesoft/trustforge/issues/34) | 管理門頁遮罩切換與契約錯誤 | [Gitea 49](http://localhost:3030/hurricanesoft/trustforge/pulls/49)／[GitHub 1603](https://github.com/cancleeric/trustforge/pull/1603) | `e56f8e1dd72c791311872b81f35075b9e7000fd9` |
| WP09／[#35](http://localhost:3030/hurricanesoft/trustforge/issues/35) | 多角度工作量與BYOK自付邊界 | [Gitea 50](http://localhost:3030/hurricanesoft/trustforge/pulls/50)／[GitHub 1604](https://github.com/cancleeric/trustforge/pull/1604) | `43875dff150671a5bfdcc3f74a0415157a471ad3` |
| WP10／[#36](http://localhost:3030/hurricanesoft/trustforge/issues/36) | 保守同run能力投影契約 | [Gitea 42](http://localhost:3030/hurricanesoft/trustforge/pulls/42)／[GitHub 1596](https://github.com/cancleeric/trustforge/pull/1596) | `28772f5e8358d23384f64ae385cc2abb9b244696` |
| WP11／[#37](http://localhost:3030/hurricanesoft/trustforge/issues/37) | 逐報告能力／降級／未知呈現 | [Gitea 51](http://localhost:3030/hurricanesoft/trustforge/pulls/51)／[GitHub 1605](https://github.com/cancleeric/trustforge/pull/1605) | `653ec4e4c492868ba02b825c6c0e75226fd6a627` |
| WP12／[#38](http://localhost:3030/hurricanesoft/trustforge/issues/38) | 正文／對比／操作角色與低動態呈現 | [Gitea 52](http://localhost:3030/hurricanesoft/trustforge/pulls/52)／[GitHub 1606](https://github.com/cancleeric/trustforge/pull/1606) | `f1481f67a56912224517675a564ac0d53bad78ed` |

Gitea為主要平台；本輪實際使用逐提交精確次級鏡像並讀回 GitHub，不將未設定的 push mirror 描述成自動同步。表中 PR 是來源證據入口；WP13 本包及 main／本機交付結果仍須各自留下最終 SHA 收據。

## 19項處置與產品驗收狀態

下表的「來源處置」僅指已整合來源或明確替代／外部依賴。原生應用、唯讀HTTP與fixture閱讀的實際結果均以固定驗收點逐項登記；本文不預填 PASS。

| Trace | 對應來源包 | 來源處置／邊界 | 產品驗收（本文準備時） |
|---|---|---|---|
| U-T01 | WP04 | 主行動、選中幣種、真報告摘要；缺報告不編結論 | NOT_RUN → 固定驗收收據 |
| U-T02 | WP05 | 星系與空閒管線降層，追溯入口保留 | NOT_RUN → 固定驗收收據 |
| U-T03 | WP03 | 一般／五角度空態協調；等待、錯誤、舊結果分開 | NOT_RUN → 固定驗收收據 |
| U-T04 | WP06 | 一致導覽與選中狀態；雙幣／同層資產比較分清 | NOT_RUN → 固定驗收收據 |
| U-T05 | WP04 | 新手／完整模式同run，術語漸進揭露 | NOT_RUN → 固定驗收收據 |
| U-T06 | WP07 | 沿用75／50既有UI桶；報告與獨立七日歷史不拼接，不造排名 | NOT_RUN → 固定驗收收據 |
| U-T07 | WP08 | Admin Token遮罩切換、空值與錯誤分流；不改接受格式或產生Token | NOT_RUN → 固定驗收收據 |
| U-T08 | WP04 | 切幣選中／任務／URL文字回饋，保留低動態 | NOT_RUN → 固定驗收收據 |
| U-T09 | WP05 | 頂欄狀態去重／降層，版本與語言入口保留 | NOT_RUN → 固定驗收收據 |
| U-T10 | WP04 | 範例只填題、同一composer確認；歷史免責保留 | NOT_RUN → 固定驗收收據 |
| U-T11 | WP05 | 訓練卡移至既有狀態頁，不新增admin診斷API | NOT_RUN → 固定驗收收據 |
| U-T12 | WP12 | 依文字角色改善字級與實際對比；全頁／各狀態原生量測另驗 | NOT_RUN → 固定驗收收據 |
| U-T13 | WP09 | 相對工作量不換算USD；共用預算與個人key帳單分清，未知報價明示 | NOT_RUN → 固定驗收收據 |
| U-T14 | WP12 | 沿用cyan／amber／red／green，主次危險／focus／disabled及低動態 | NOT_RUN → 固定驗收收據 |
| U-T15 | WP01、WP02 | 不由econ推算來源／掃描量，未知不變0或固定家數 | NOT_RUN → 固定驗收收據 |
| U-T16 | WP02 | 選中coin fresh／stale／missing快照格，格數不冒稱供應商數 | NOT_RUN → 固定驗收收據 |
| U-T17 | 無；既有外部依賴 | 原案本輪不採納：[GH863](https://github.com/cancleeric/trustforge/issues/863)路線與啟用決策未完成，不啟online-stance／付費／生產 | 外部HOLD／本輪不執行 |
| U-T18 | WP10、WP11 | 同run資料／抽取／分類／敘事／降級投影；缺投影unknown，不用現在旗標追認舊run | NOT_RUN → 固定驗收收據 |
| U-T19 | WP09、WP11 | BYOK三通道沿既有核心，只補入口／結果與個人自付、不更新正式分析邊界；真key仍沿既有#16／GH1585 | NOT_RUN → 固定驗收收據 |

## 實測分層與待驗旅程

| 層級 | 允許證明的內容 | 本文準備時狀態／限制 |
|---|---|---|
| 原始來源測試及獨立審查 | 各包契約、fixture與候選投票；索引至各PR | 各包已有來源收據；本WP13最終含升版SHA的正常gate／獨立審查仍待執行 |
| 最終main與本機runtime身份 | 前後端版本、bundle／source SHA、三端main、受控CLI備份還原及部署 | NOT_RUN；升版或健康200不能代替產品通過 |
| 真實應用原生／唯讀HTTP | 已部署主要旅程、真實空／舊／錯誤狀態、status與history讀回 | NOT_RUN；只走經來源確認的唯讀路徑，不猜job／seed資料，不重新分析或付費 |
| 明示fixture的原生閱讀 | 最終元件及已編譯CSS的合成完整／legacy／unknown／degraded閱讀、有限靜態幾何 | NOT_RUN；尚未產生artifact。若採script-free SSR，須標source/CSS/fixture身份，不hydrate、不跑effects、不讀真cookie／store／API；不是後端真實報告或模型成功 |
| 真key／付費／生產 | 已有外部驗收及正式授權流程限定範圍 | NOT_PERFORMED／HOLD；不納入本輪已完成聲明 |

待驗的真實應用旅程：首頁主提問入口／目前幣種／範例只填入；來源摘要與安全公開status GET；Analyze初始空態、正式確認開啟／取消／Escape與回焦（不確認送出）；既有比較及七日history入口／實際空或舊資料；DeepSeek／OpenAI／OpenRouter選單與自付說明開關閉（不輸真key、不測試或生成）；admin遮罩空值與假值顯示切換（不送出假Token、不改設定）；前後端runtime版本及SHA核對。

驗收目標維度是繁中／英文、1280×800與390×844的CSS viewport、100%／200%縮放、鍵盤、既有低動態設定。這些是待量測目標，不能從整窗截圖或JSDOM推稱實際尺寸與可用性通過。對比量測須記實際前景／疊色背景及文字／控制角色，不以token註解宣稱全頁符合WCAG。

原生fixture若採靜態SSR：React effects的history仍可能loading；lazy圖表、ResponsiveContainer尺寸、hover、JS分頁、下載／copy、modal焦點陷阱與回焦不由script-free HTML證明。需分開保留既有JSDOM／來源證據及真應用觀察，不手改原DOM冒作全報告、不開新服務／端點補fixture入口。

## 保留外部依賴與收尾門檻

- [GH863](https://github.com/cancleeric/trustforge/issues/863) 模型路線／online-stance與生產能力維持既有決策邊界；當前能力投影可保守顯示unknown，不能把UI合法正向enum fixture當成真producer成功。
- 三通道真key／生成／計費沿 [Gitea #16](http://localhost:3030/hurricanesoft/trustforge/issues/16)／[GH1585](https://github.com/cancleeric/trustforge/issues/1585)；BYOK獨立解讀不改正式分析、歷史或信任分數，不拿來替代正式run授權。
- release／production維持原HOLD與正式授權；本包不處理DB／migration／SQL／secret／Token輪替／hAuth接線，不啟付費或生產，不操作retired AWS hourly execute。
- 最終正常gate與獨立審查通過後才PR develop→main；本機部署／產品驗收由既有受控CLI與root另留收據。來源合併與工單完成分開，issue不因source PR合併而假結案。
- 工作樹以受控closer保存本案證據、hash與容量後收尾，shared依賴不複製；不新增Docker刪除授權、不刪跨專案產物。
