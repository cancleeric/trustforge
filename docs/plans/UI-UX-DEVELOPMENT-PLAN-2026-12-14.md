# TrustForge UI/UX 開發計劃 — 2026-12-14

文件工單：[Gitea #25](http://localhost:3030/hurricanesoft/trustforge/issues/25)。依據：[已出版分析](../reports/UI-UX-ANALYSIS-2026-12-14.md)，分析commit `30484196991bf9a6039050be5d8f9c2fd9c477ab`；root已確認正常push exit0及Gitea exact ref讀回後，才撰寫本計劃。原始source baseline為0.29.6 `abb83b6649618cdf820820bd23cf7c8f75042cd8`。

本計劃與[可機讀工作包／DAG](UI-UX-DEVELOPMENT-PLAN-2026-12-14.json)已按「先分析、再計劃、再工單／Goal」順序出版。原計劃`3f55ef8aef8a732d3868b92abaee6a75b8a6b602`正常推送後，主代理建立13單與13條Gitea原生硬依賴；WP09文件狹修`acc1edcf60dfd218f76e131ed382fe92e8d0d1a0`亦已正常推送、三審後合併Gitea PR40／GitHub PR1594，三端develop讀回一致。實際工單、active Goal及出版狀態見[issue索引](UI-UX-ISSUE-INDEX-2026-12-14.md)；WP IDs、scope、估時與DAG不變。

## 產品目標與交付範圍

讓使用者找到唯一主要任務入口，分辨真實來源／快照格、資料缺口、規則／cache／實際模型能力與個人BYOK解讀；降低裝飾與術語干擾，保留HERMES品牌、既有路由、分數規則及正式確認。先完成可直接修改程式的來源真值包，再逐項改善介面，不把本輪全部轉為研究文件。

Goal已由主代理建立並以root thread讀回為**active**：**TrustForge 0.29.6後UI真值與可用性本機交付**；實際objective與核實來源見[issue索引](UI-UX-ISSUE-INDEX-2026-12-14.md)。完成判定仍為WP01–13驗收與審查通過、19項全有處置、develop→main本機產品旅程與自動版本一致、本地／Gitea／GitHub讀回，以及知識更新有成功或精確受阻紀錄。release／生產、真key付費驗收不在本Goal成功條件中，不冒稱它們已完成。

## 工作包、人時與owner

估時是CPO規劃人時，非實測工時或日期承諾；每包已包含實作、獨立審查修正、驗收與正常gate。每單最多24小時，超出必須在開工前再拆，不以一個大單承接未界定擴張。總計 **154人時**；共享檔案採單一writer，總人時不能直接當可平行壓縮的日曆時間。

| WP | 交付 | Owner角色 | 實作／審查修正／驗收gate | 合計 | 真硬依賴 |
|---|---|---|---|---:|---|
| WP01 | 移除來源／掃描計數的視覺公式冒用 | CTO／前端實作者 | 4／2／2h | 8h | 無 |
| WP02 | 前置選中幣種的來源快照健康摘要 | CTO／前端實作者 | 5／2／3h | 10h | 無 |
| WP03 | 協調一般與五角度分析的空／等待狀態 | CTO／前端實作者 | 5／2／3h | 10h | 無 |
| WP04 | 首頁唯一主入口與新手漸進揭露 | CTO／前端實作者；CPO驗收 | 9／3／4h | 16h | 無 |
| WP05 | 星系、空閒管線與工程資訊降層 | CTO／前端實作者；CPO驗收 | 7／3／4h | 14h | 無 |
| WP06 | 共用導覽語意及比較入口命名 | CTO／前端實作者 | 5／2／3h | 10h | 無 |
| WP07 | 既有分數區間與真歷史基準前置 | CTO／前端實作者；CPO驗收 | 7／3／4h | 14h | 無 |
| WP08 | 管理Token門頁遮罩切換與契約錯誤文案 | CTO／前端實作者；CISO審查 | 4／2／2h | 8h | 無 |
| WP09 | 相對工作量與BYOK自付邊界文案 | CTO／前端實作者；CPO/CISO審查 | 4／2／2h | 8h | 無 |
| WP10 | 同run能力的最小公開JSON投影 | CTO／後端實作者；CISO審查 | 10／4／4h | 18h | 無 |
| WP11 | 逐次報告能力與降級呈現 | CTO／前端實作者；CPO/CISO審查 | 5／2／3h | 10h | WP10 |
| WP12 | 正文、按鈕與低動態的共用樣式收斂 | CTO／前端實作者；CPO/QA驗收 | 7／3／4h | 14h | 無 |
| WP13 | 整合驗收、develop→main本機交付與知識收尾 | QA/CPO驗收；CTO合併與本機部署；CoS知識收尾 | 4／4／6h | 14h | WP01, WP02, WP03, WP04, WP05, WP06, WP07, WP08, WP09, WP10, WP11, WP12 |

所有實作者實際agent owner、issue及exact branch/base由主代理派工時綁定；每owner同時一個實作樹，透過現有start-task/close-task流程，不讓角色名稱冒充已派工真人。

## 硬依賴與共享檔案排程

硬依賴只有WP10→WP11（先有同run公開投影才標肯定能力），以及WP01–12→WP13（整合驗收）。其餘UI包已可用現有契約或unknown策略獨立完成，不依賴#863、付費模型、DB或新憑證。

```mermaid
graph LR
  WP10[WP10 同run公開投影] --> WP11[WP11 能力呈現]
  UI[WP01–09與WP12 各自完成] --> WP13[WP13 整合本機驗收]
  WP10 --> WP13
  WP11 --> WP13
```

共享檔案寫入排程依序：**WP01 → WP02 → WP03 → WP04 → WP05 → WP06 → WP07 → WP08 → WP09 → WP11 → WP12**。原因是Dashboard、LeftRail、RightRail、hermes.css、i18n等共用；這些順序不登記為Gitea硬依賴，不把排程方便誤作產品阻塞。WP10只負責後端公開投影與必要response型別，可在前端lane之外並行；若需同一型別檔寫入，先明確交接，勿還原其他人。WP11排到時仍須WP10已合併或用exact已審契約。

第一個實作包**WP01 [#27](http://localhost:3030/hurricanesoft/trustforge/issues/27)**已由`/root/ux_wp01_author`開工，直接改計數渲染與回歸測試；尚未由此宣稱來源已合併或本機已部署，沒有先做更多研究文件或等付費LLM的依賴。

## 每包範圍與可重複驗收

### WP01 移除來源／掃描計數的視覺公式冒用

對應：U-T15。Owner：CTO／前端實作者；總8h。

檔案責任：`frontend/src/hermes/CurrencyGalaxy.tsx`；`frontend/src/lib/hermesData.ts`；`frontend/src/pages/HermesDashboard.tsx`；`對應tests`。

實作：

- 直接修改可用來源、掃描量與同類來源計數的渲染路徑：econ仍可作圖形視覺權重，不再當實際掃描來源數。
- 現有run/source metadata不足時顯示未取得／尚無來源快照，不把0或固定29／37／150冒稱實際量。
- 沿用原幣種、分數、任務與URL契約；不調評分公式、fallback分數或造供應商清單。

驗收：

- 即使BTC econ=100也不再宣稱150來源；切幣不會由econ改寫實際來源數。
- 真實量只有明確欄位、單位、範圍與時間才可呈現；未取到資料明示未知。
- StageBar／對話文字不再把同一設計衍生掃描量講成已執行事件。

重複驗證：

- Vitest：econ變化不影響實際來源數；真值／未知／空快照／錯誤，BTC→ETH與URL保持。
- 原生瀏覽器觀察首頁及stage drilldown的數字名稱，記exact build，無付費請求。

### WP02 前置選中幣種的來源快照健康摘要

對應：U-T16, U-T15。Owner：CTO／前端實作者；總10h。

檔案責任：`frontend/src/pages/HermesDashboard.tsx`；`frontend/src/hermes/HermesRightRail.tsx或新純呈現component`；`frontend/src/lib/status相關純函式與tests`。

實作：

- 重用既有/api/status，將entries依選中coin過濾，彙總fresh／stale／missing來源快照格。
- 清楚標示TTL追蹤格範圍與更新時間；不稱獨立供應商數、不推論credential ready或已啟用。
- 不新增API，不啟動fetch scheduler；無矩陣或不支援coin時明示未追蹤／未知。

驗收：

- 選中coin摘要與該coin entries吻合；所有幣174格僅在全範圍時顯示，不能標成174家。
- 無快照、stale、missing、API錯誤可分辨；失敗不改成0／正常。

重複驗證：

- Vitest：六幣fixture、切幣、fresh／stale／missing加總、空／錯誤、非支援coin。
- 現有本機唯讀status與畫面比對，記時間；不要求造真快照。

### WP03 協調一般與五角度分析的空／等待狀態

對應：U-T03。Owner：CTO／前端實作者；總10h。

檔案責任：`frontend/src/pages/AnalyzePage.tsx`；`frontend/src/hermes/MultiAngleOverview.tsx`；`frontend/src/hermes/hermesI18n.tsx`；`對應tests`。

實作：

- 由結果區協調一個主要空狀態，區分初始未執行、等待、錯誤與保留舊結果。
- 保留正式送出確認及五角度入口；文案提供可行下一步，不把無資料寫故障。
- 有既存可展示快照才提供帶時間／來源的預覽；本包不建新示範資料或一鍵付費執行。

驗收：

- 無結果頁不疊兩張同義空卡；載入及錯誤不被空態遮蔽。
- 有舊結果再執行仍保留舊資料標記與新任務狀態，取消／重試不多送。

重複驗證：

- Vitest／既有AnalyzePage測試：初始、loading、error、partial、完成、保留結果。
- 瀏覽器使用fixture或現有唯讀資料驗空態及鍵盤；不提交付費正式run。

### WP04 首頁唯一主入口與新手漸進揭露

對應：U-T01, U-T05, U-T08, U-T10。Owner：CTO／前端實作者；CPO驗收；總16h。

檔案責任：`frontend/src/pages/HermesDashboard.tsx`；`frontend/src/hermes/HermesLeftRail.tsx`；`frontend/src/hermes/HermesRightRail.tsx`；`frontend/src/components/HermesBeginnerNarrative.tsx`；`相關hermes.css／i18n／tests`。

實作：

- 把現有任務composer設為首頁唯一主行動，範例／歷史填題收斂到其周邊；保留自由問題與明確送出。
- 新手先見真實結果摘要、理由／限制及展開入口；缺真報告則顯未有結果，不從score編造因果。
- 完整術語及分數拆解漸進展開，進階模式仍可用；保留子分數不可相加提示。
- 切幣使用清楚選中及非閃爍文字回饋；低動態不做滾動／閃邊。

驗收：

- 使用者能在首屏找到任務、目前coin與送出；不重複composer或跳過正式確認。
- 範例只填入，不自動送；URL／任務／選中coin一致，歷史相似性免責保留。
- 新手／進階對同run不矛盾；缺數據不產生假結論。

重複驗證：

- Vitest：coin／q／type／mode、範例不送出、模式切換、unknown／真報告、reduced-motion。
- 1280×800及390×844、繁中／英文、鍵盤主路徑與200%放大，留before／after觀察；實機首屏可用性驗收。

### WP05 星系、空閒管線與工程資訊降層

對應：U-T02, U-T09, U-T11。Owner：CTO／前端實作者；CPO驗收；總14h。

檔案責任：`frontend/src/pages/HermesDashboard.tsx`；`frontend/src/hermes/StageBar.tsx`；`frontend/src/hermes/HermesTopBar.tsx`；`frontend/src/pages/StatusPage.tsx`；`frontend/src/hermes/hermes.css`；`相關tests`。

實作：

- 星系縮為品牌背景／輔助資訊，空閒管線為可展開摘要；執行中與完成可查run／snapshot及節點。
- 保留穩定quick-selector，不把旋轉行星重做互動目標。
- 合併重複狀態，版號仍可快速查看，語言保留右上。
- 將既有TrainingStatusCard移至既有Status頁折疊的系統學習資訊，沿用相同公開資料，不新增診斷API或權限。

驗收：

- 主要內容不被常駐管線擠壓；執行狀態、錯誤與追溯資訊不消失。
- 訓練進度離開主要決策區且可在次層找到，不稱信任成功率。
- 語言／版本、快速選幣及鍵盤焦點保留，沒有重複控制。

重複驗證：

- Vitest：idle／running／completed／failed狀態，折疊與焦點、TrainingStatusCard只在目的頁。
- 桌機／手機／英文／低動態實際量測，記主要區可見範圍；不宣稱精確提升百分比。

### WP06 共用導覽語意及比較入口命名

對應：U-T04。Owner：CTO／前端實作者；總10h。

檔案責任：`frontend/src/lib/workspaceNavigation.ts`；`frontend/src/components/Header.tsx`；`frontend/src/hermes/HermesLeftRail.tsx`；`相關i18n／tests`。

實作：

- 基於現有共用navigation model統一名稱、分組與當前位置。
- 比較清楚標雙幣比較與同層資產比較，保留現有compare／peer-metrics路由及語意。
- 保留首頁工作區與直接URL；本包不重造全站router或改成必需頂欄的全新殼。

驗收：

- 同一目的地名稱一致，可看名稱選到正確比較。
- 返回／前進／deep link／selected state正常，手機無隱藏但可聚焦的重複入口。

重複驗證：

- Vitest：navigation model與Header／LeftRail一致，路由及aria-current。
- 瀏覽器/home redirect、首頁→分析→兩種比較→返回與鍵盤。

### WP07 既有分數區間與真歷史基準前置

對應：U-T06。Owner：CTO／前端實作者；CPO驗收；總14h。

檔案責任：`frontend/src/hermes/HermesRightRail.tsx或新分數脈絡component`；`frontend/src/components/TrustTrendSection.tsx`；`frontend/src/lib/trustTrend.ts`；`frontend/src/lib/hermesData.ts僅既有tier重用`；`相關tests`。

實作：

- 在分數旁說明既有UI區間>=75／>=50／其餘及資料時間，不修改評分或解讀為風險機率。
- 重用/api/history與既有delta／無基準／少樣本策略，呈現最近七日內實際點；標實際範圍，缺日期不補造點。
- 同口徑比較只來自同一序列；本輪不加無共同快照時間的五幣排名。

驗收：

- 無history或僅單點不顯昨日增減；少於三點保留代表性提示。
- 不把即時overview、歷史或設計fallback混為同一趨勢；無法確認主分數與序列同口徑時只列明歷史獨立入口。
- 現有75／50界線不被40／70範例改寫，不改#748評分問題。

重複驗證：

- Vitest：0／1／2／3+點、時間缺口、舊／未知／跨日範圍、門檻邊界。
- 瀏覽器fixture驗真歷史及無資料兩條路，不生成假生產序列。

### WP08 管理Token門頁遮罩切換與契約錯誤文案

對應：U-T07。Owner：CTO／前端實作者；CISO審查；總8h。

檔案責任：`frontend/src/pages/AdminPage.tsx`；`frontend/src/lib/adminConsole.ts僅既有儲存契約重用`；`frontend/src/hermes/hermesI18n.tsx`；`相關tests`。

實作：

- 加可鍵盤操作的顯示／隱藏與空值提示，預設／鎖定／離開時遮罩；收緊現有表單布局。
- 401認證未通過、429稍後再試、502／網路暫不可用；404只說入口不可用或端點不存在並確認部署。
- 保留後端Token接受契約，不加JWT／64字限制，不改原始Token內部字元、不新增匿名診斷API。

驗收：

- 記憶體+sessionStorage策略不變，不新增localStorage／URL／日誌／自動複製。
- 六位數或opaque輸入依既有後端驗證；顯示切換不代表認證成功。
- 404不洩漏未啟用資訊，重試不背景暴力重送。

重複驗證：

- Vitest：遮罩與切換、空值、原字串保留、401／404／429／502／timeout，使用非真實fixture Token。
- 瀏覽器鍵盤及關閉／重開gate；既有本機已登入狀態只讀，不輪替或寫admin設定。

### WP09 相對工作量與BYOK自付邊界文案

對應：U-T13, U-T19。Owner：CTO／前端實作者；CPO/CISO審查；總8h。

檔案責任：`frontend/src/hermes/MultiAngleOverview.tsx`；`frontend/src/components/FormalRunConfirm.tsx`；`frontend/src/lib/byokI18n.ts`；`frontend/src/hermes/HermesLeftRail.tsx僅LLM入口說明`；`相關tests`。

實作：

- 將5×改為五角度會執行多項工作、費用視模型／用量而定，沒有可信單次報價則明示未提供。
- 正式執行確認只確認即將送出的正式run，保留原責任、同意與正式提交契約。個人key自付、只獨立解讀且不更新正式分析／信任分數的說明，限定BYOK入口及結果；若正式確認提及BYOK替代途徑，須明示是不同動作，不把正式run也稱非正式解讀。
- 核心BYOK文案已存在，本包只補入口及前後文一致，不重做三供應商功能或付費驗收。
- 本輪不新增共用財務數字到新頁面、不做個人quota或X/Y；既有governance保持其共用Bedrock語意。

驗收：

- 不從5×算USD、不用公司remaining當個人餘額、不以cap0說所有第三方免費。
- BYOK生成仍逐次付費同意、模型清單不等於生成成功、unknown不變0、取消不自動重試；正式run維持其原有確認與責任契約。

重複驗證：

- Vitest：分別驗正式確認仍沿既有契約提交正式run，以及BYOK入口／結果保留個人key自付與不更新正式分析邊界；若出現替代入口，需辨識不同動作，不要求兩種流程文案相同。不讀admin或新增預算API，未知費用明示未知。
- 瀏覽器僅打開三供應商選單及關閉，不輸key或點測試／生成。真key仍沿Gitea#16／GH#1585。

### WP10 同run能力的最小公開JSON投影

對應：U-T18。Owner：CTO／後端實作者；CISO審查；總18h。

檔案責任：`src/trustforge內既有report公開投影／serializer／execution事件消費邊界`；`frontend/src/lib/types.ts僅共用response型別配合`；`對應report／HTTP／compatibility tests`。

實作：

- 在既有應用report JSON回應加入可選、版本化的最小execution_capabilities投影；僅使用同run已存在的結構化事件／結果。
- 分data_mode及抽取／立場分類／敘事實際能力；requested只作requested，缺可靠證據則unknown。允許只投影可證明步驟，其餘unknown。
- 只公開既有run_id／snapshot_id引用、各步驟狀態及allowlist降級碼；不輸出prompt／Token／全域config／帳戶資訊。
- 不修改DB schema、migration、存儲欄位或回填；不新增診斷endpoint，不觸發模型／分析，不因要known而補存儲。

驗收：

- 同一run的模式不受現在service旗標改變；cache命中不標新模型推理，off不直接標全部neutral。
- 舊報告／無事件／未知碼安全unknown；不存在事件不得補造已執行。
- 公開契約可選、向後相容；無法從既有結構化證據證明的欄位明示unknown，超範圍需求留獨立待議、不藉機DDL。

重複驗證：

- pytest：全unknown舊報告、rules、cached stance、真模型事件fixture、部分／cap／unpriced／rate-limit與mixed結果，均同run且無外部呼叫。
- HTTP serializer測試及白名單/敏感欄位負向檢查；由CISO覆核投影邊界。

### WP11 逐次報告能力與降級呈現

對應：U-T18, U-T19。Owner：CTO／前端實作者；CPO/CISO審查；總10h。

檔案責任：`frontend/src/components/AnalysisReportView.tsx`；`frontend/src/components新能力摘要component`；`frontend/src/lib/types.ts／i18n`；`相關tests`。

實作：

- 消費WP10的同run可選投影，分資料、抽取、分類、敘事與降級／未知，不用全域Bedrock開關蓋AI裁判章。
- 舊response沒有投影仍顯unknown與原limits，不解析自然語言猜模型成功。
- BYOK獨立結果清楚分區，不更改正式報告／歷史／分數。

驗收：

- 規則／cache／模型／部分降級／未知可區分，舊run重看不跟現在設定變標。
- 報告不宣稱投影未證明的步驟，既有下載／引用／limits不被隱藏。

重複驗證：

- Vitest：WP10 response fixtures、無投影、未知code、不同run切換與模式更新；禁止讀全域flag推定。
- 瀏覽器fixture查看完整／舊／降級報告，不重新分析、不付費。

### WP12 正文、按鈕與低動態的共用樣式收斂

對應：U-T12, U-T14。Owner：CTO／前端實作者；CPO/QA驗收；總14h。

檔案責任：`frontend/src/index.css`；`frontend/src/hermes/hermes.css`；`frontend/src/components/byok.css必要共用呈現`；`本輪已修改元件的字級／操作角色`；`相關style／a11y tests`。

實作：

- 沿用正式cyan／amber／red／green與IBM Plex，區分主／次／危險操作；亮cyan底配深字。
- 本輪主要任務、結果、來源摘要、管理gate的正文至少14px方向落地，輔助字測實際底色對比；裝飾與資料角色分清。
- 200%放大、窄版與低動態不裁切關鍵控制，不以新動畫當唯一變更回饋。

驗收：

- 一般正文對比>=4.5:1；非正文可視控制>=3:1，實際疊色量測，不只引用token註解。
- 主次／disabled／focus／危險按鈕一致可辨；不改全新紫色品牌。
- 繁中／英文、390×844與1280×800、200%縮放、鍵盤與reduced-motion覆蓋本輪受影響頁。

重複驗證：

- 既有Vitest/layout契約及必要可重複對比檢查；保存工具指令與色值。
- 原生瀏覽器對本輪頁面量測overflow／focus／裁切，失敗附重現步驟與expected/actual。

### WP13 整合驗收、develop→main本機交付與知識收尾

對應：U-T01, U-T02, U-T03, U-T04, U-T05, U-T06, U-T07, U-T08, U-T09, U-T10, U-T11, U-T12, U-T13, U-T14, U-T15, U-T16, U-T18, U-T19。Owner：QA/CPO驗收；CTO合併與本機部署；CoS知識收尾；總14h。

檔案責任：既有canonical工具生成的版本檔（僅整合單次更新，不改工具／hook）；`docs/qa本輪報告`；`docs/README.md`；`issue／PR驗收與同步紀錄`；`既有受控CLI的操作收據；不新增產品功能`。

實作：

- 在所有包通過各自審查後做跨頁真實主旅程與負向狀態驗收，fixture證據與本機讀回分開。
- 全部實作整合develop後，由CTO使用既有canonical版本CLI／工具依目前版本及語意選下一版並**單次自動bump**，記命令、前後值與生成檔；再對含bump最終SHA審查／gate、PR main。文件包及個別UI單不各自bump，推送重試／mirror／release亦不重複加版。
- 每個immutable SHA保留正常prepush完整gate，主代理獨立雙審及另派對抗、無blocker後PR develop→main；develop不啟CI。
- CTO用既有受控CLI及既有本機port部署，保留備份／回復收據，驗主畫面與admin只讀、真實前後端版本。
- 讀回本地／Gitea／GitHub同步，再更新memory／Wiki／SkillHub；遠端寫入若遭自動審核拒絕，保留精確阻礙，不繞過、不宣稱同步成功。
- release／生產維持既有HOLD與正式授權路徑；本包不解idempotency／DB／Secret／外部LLM／#863。

驗收：

- 19項都有本輪完成、替代、既有或受阻處置；未做真key/生產不得寫已通過。
- 目標main SHA、前後端自動版本及bundle身份一致；可見主要行動、來源摘要、空態、能力限制及admingate。
- 版本生成檔及正常gate／審查收據綁最終含bump的exact SHA；重試與三端同步不再次加版。
- QA報告列可重複指令與實際結果，失敗有步驟／expected/actual；產品交付與來源測試分開。
- 只收本案產物，量容量；out/coverage evidence先私有封存並hash，依正常closer收樹，不刪跨專案Docker／shared依賴。

重複驗證：

- 正常prepush全gate每個exact SHA只跑一份；workers<=2、CARGO_BUILD_JOBS=2，既有共享依賴不複製。
- 以真實瀏覽器與唯讀HTTP檢查主要旅程、route/coin/history/admin錯誤fixture、BYOK邊界；不讀真key、不發付費call。
- 讀回main refs、runtime frontend/backend version與git SHA；release外部依賴保持可追溯。

## 最小公開能力投影的約束

WP10只擴充既有應用response JSON，不動DB／migration／歷史存儲。建議可選`execution_capabilities`帶schema version，分別列data mode、extraction、stance、narration的實際狀態，及可公開的降級reason code；映射表須在該包程式與fixture中固定。狀態只接受結構化同run證據可證明的rules／cached／model／mixed／not_run；其餘unknown。不同步驟的合法狀態與聚合規則在映射表限制，不能把缺事件等同not_run。requested另列並明確不是actual。

保留既有run/snapshot識別，不發明ID，不從目前service flags、自由文字limits或新模型呼叫猜結果。若一個步驟的真值需要新增存儲才能知道，本輪先unknown，將超範圍需求交回另案，不以「顯示準確」為理由做DDL／回填。WP11必須能呈現全unknown舊報告，此相容策略不是UI等待生產啟用的理由。

## 19項trace與原案替代

| 原建議 | 工作包／處置 |
|---|---|
| U-T01 | WP04,WP13 |
| U-T02 | WP05,WP13 |
| U-T03 | WP03,WP13 |
| U-T04 | WP06,WP13 |
| U-T05 | WP04,WP13 |
| U-T06 | WP07,WP13；既有區間/真歷史；無同口徑資料不做五幣排名或新評分門檻。 |
| U-T07 | WP08,WP13 |
| U-T08 | WP04,WP13 |
| U-T09 | WP05,WP13 |
| U-T10 | WP04,WP13 |
| U-T11 | WP05,WP13；沿用公開TrainingStatusCard至既有Status折疊區，不新增admin diagnostic。 |
| U-T12 | WP12,WP13 |
| U-T13 | WP09,WP13；文字與付款責任先落地，不新增個人quota／單次報價／新公開財務數字。 |
| U-T14 | WP12,WP13 |
| U-T15 | WP01,WP02,WP13 |
| U-T16 | WP02,WP13 |
| U-T17 | 不列新實作包；沿既有GH#863 blocked-external；不在決策前啟用，不阻塞本輪安全UI |
| U-T18 | WP10,WP11,WP13 |
| U-T19 | WP09,WP11,WP13；核心已實作，僅入口/結果定位與保留邊界；真key沿Gitea#16/GH#1585。 |

U-T17原案不採納，既有#863有跨雲Bedrock或gateway路線依賴；不新開重複啟用單。U-T19不重做已有一句話與三供應商核心，真key仍沿Gitea#16／GH#1585。#1584、#1577、#1565、#748、#1475／#1495及release idempotency/authority缺口不在本輪順便修；新UI單不能宣稱關閉它們。

## 品質、發布與資料邊界

每包作者自檢、實際Eye，再由主代理派兩名獨立雙審及另名對抗審；新SHA重新綁審查。不得使用codex-review替代。Eye對Markdown不支援就如實記unsupported，不能說完成UI量測。正式push仍走原prepush hook；同SHA只保留一份可信完整gate，不重複啟相同重型程序，不修改hook或用歷史receipt跳過它。執行人若負責長程序，完成或明確交接前不可final中止。

測試依實際改檔選既有Vitest／pytest與必要狀態回歸；對可逆純文案不另造鏡像測試，重點驗證契約、真值、不多送、焦點、空錯狀態與保留結果。正常fullgate保存指令、環境、SHA及結果；pytest workers最多2、CARGO_BUILD_JOBS=2，禁止把本機runtime cap0套全部unit環境。重用已核對共享venv/node_modules，不複製巨大依賴。

產品驗收與來源測試分開：瀏覽器至少繁中／英文、1280×800與390×844、200%放大、鍵盤、低動態、無資料／錯誤／部分／舊報告／完成；fixture明確標示，不充作即時市場資料。admin錯誤使用非秘密fixture；本機既有登入只讀。BYOK只能看入口／選單／取消，不輸真key或提交test／generate；付費驗收另案。QA失敗附重現步驟、預期／實際及嚴重程度，不把原文P0自動轉安全P0。

PR依feature→develop→main，本地／Gitea／GitHub讀回；main部署本機後驗自動版號與實際bundle/後端身份，不因UI工作手改版本或跳生產。release／生產繼續正式授權、備份與可還原流程，既有HOLD未解不得推。Docker實刪仍需精確白紙黑字授權，本計劃不產生新刪除權限。腳本一律相關cmd/CLI repo，不放/tmp；本輪JSON是產品規劃資料，不是執行腳本。

明確凍結：DB schema/migration/SQL、Secret/Token產生或輪替、hAuth／外部接線、新diagnostic API、個人quota與單次報價系統、新付費模型／online-stance啟用及正式release缺口。若遇hook阻擋保留原因，走正常修正或回報，不繞過。

主代理已在原計劃正常推送後建立[#27–#39與milestone13](UI-UX-ISSUE-INDEX-2026-12-14.md)、active Goal及API原生硬依賴，讀回確認13邊與本DAG吻合、無循環；本issue-index為後續元資料提交。工單保留WP ID、<=24h估時、owner、範圍、驗收、依賴及狀態留言；狀態open→in_progress→pending_review→reviewed→completed按序留證。WP01已開工；WP09文件阻礙由acc正常推送與新SHA審查解除，仍依前端共享檔案排程等待，不代表已開工。
