# TrustForge UI/UX 優化建議分析 — 2026-12-14

文件工單：[Gitea #25](http://localhost:3030/hurricanesoft/trustforge/issues/25)。分析基準：`abb83b6649618cdf820820bd23cf7c8f75042cd8`，Frontend/Backend 0.29.6。作者：CPO；資料與能力核對：獨立 CTO；安全與成本界線核對：獨立 CISO。

本文件完成使用者指定的「先分析」。它是開發計劃的前置依據；尚未建立本輪實作分解、依賴工單或 Goal，也不代表已修改產品或啟用模型。分析報告先正常推送，才撰寫完整開發計劃，再開每單不超過24小時、具相依性的實作工單、設定 Goal 並開始作業。

## 結論

保留 HERMES 品牌，先把數據來源、能力限制與主要行動說清楚，再降低裝飾干擾。兩份建議共19項，U-T01～14重複，不能當33項重新開工。文件中的P0/P1/P2是產品優先序，不是安全問題嚴重度；作者的視覺估計與需求偏好亦不等於本輪新確認的故障。

三個前提必須校正：首頁150來自固定視覺權重公式，**不是**來源×幣種；LLM off不等於所有立場一律neutral，可能重放已有分類；BYOK不更新正式分析與分數的核心文案已實作。U-T17「決策前先開online-stance」不採納，繼續沿既有[#863](https://github.com/cancleeric/trustforge/issues/863)等待路線決策，不能用UI改善繞過模型、預算與發布條件。

## 輸入與查核方法

| 輸入 | SHA-256 |
|---|---|
| `UI-UX-優化建議-2026-12-14.md` | `b5f6b7d620a82c09cb4f15e87e2fac1b622ee13bd25d5197e831a5009ee917a4` |
| `TrustForge-優化建議-2026-12-14.md` | `15041f56f5b8b31c952fa917ae403575b355ce1dd945249280f212b9609ca125` |

兩份原文來自使用者Downloads。作者實測本機首頁切幣、tooltip、`/analyze`、`/compare`、`/status`，admin只到Token門；未送出實際分析，未測完整手機／淺色／鍵盤流程。本輪以exact SHA的Git objects查核程式，未把canonical bare hub的混合實體舊檔當main。

補充證據分成三種，不互相替代：

- **源碼**：下列檔案與行號均綁上述基準SHA。說明能做什麼，不證明當前生產已啟用。
- **本機唯讀狀態**：CTO於2026-12-14讀現有`/api/status`、`/api/byok/providers`、`/api/budget-governance`；未送分析或模型請求。當時前後端0.29.6，矩陣0新鮮、0過期、174缺席；BYOK metadata三家enabled；Bedrock未設定、online-stance未啟用、kill-switch啟用。這只描述本機。
- **既有原生驗收**：主代理於2026-12-14在Chrome重新載入既有已登入admin，讀到config v1、版本0.29.6、無upstream_error；另觀察升級/BYOK的Tab、Shift+Tab、Escape與焦點返回。未重新輸入／輪替Token，未驗admin寫入、真key、生成、計費或正式分析。原文「未進admin」是原作者範圍，不能沿用為本機後台仍不可用的結論。

本輪未探測即時生產、未讀Secrets、未查SQL、未改DB/schema、未改環境或付費開關，未接hAuth。源碼預設、本機觀察、2026-12-11工單說明與即時生產狀態是不同證據。

## 19項去重與處置

狀態「部分」表示有既有能力可重用；「需求」表示資訊層級或可用性改善；「校正」表示原文前提需修正。下列是分析處置與驗收方向，非提前建立的完整工作計劃。

| ID／輸入優先 | 目的與既有狀態 | 真缺口、採納與替代 | 驗收方向／未驗 |
|---|---|---|---|
| U-T01／P0 主行動 | 需求。已有固定任務composer、首次導引、右軌分數。 | 採納主次層級與結論前置；摘要只取真報告，不能憑59分編造原因。 | 幣種、主要行動、結果／無資料狀態可辨識；保留coin/type/q/mode與URL。首次使用者、手機首屏未完整量測。 |
| U-T02／P0 裝飾 | 需求。星系有quick-selector；StageBar有節點、run及snapshot資訊。 | 採納縮小／收合與空閒摘要；不直接把旋轉行星改回互動目標，不刪追溯入口。 | 執行中可展開、空閒不搶內容；不破壞命中區、鍵盤或低動態。原文「約四成」未獨立量測。 |
| U-T03／P0 空狀態 | 部分。Analyze同掛一般空卡及五角度空態；Status已區分無資料與故障。 | 合併主要空態，給可行下一步；既有資料預覽須標來源、時間及示範，不捏造快照、不自動付費。 | 於exact build重驗空、載入、錯誤、舊結果／新結果；作者的雙空觀察有源碼路徑支持，但非本輪新瀏覽器重現。 |
| U-T04／P1 導覽 | 部分。首頁與內頁已共享navigation model，呈現不同。 | 採一致命名／分組／位置；雙幣與同層資產比較保留不同契約，不因外觀合併功能。 | 名稱可區分目的，直接URL、返回與選中狀態保留；頂欄或左欄最終配置待布局驗證。 |
| U-T05／P1 術語 | 部分。已有新手敘事、BeginnerResult、理由／限制／下一步與tooltip。 | 首頁漸進揭露，進階再展開；保留「獨立子分數不可相加」，不把信任等級說成投資保證。 | 新手與進階同run結果一致；未完成新手完整結果的理解驗收。 |
| U-T06／P1 分數基準 | 部分。現有UI桶>=75高、>=50中；報告已有history趨勢、delta、無基準及少樣本提示。 | 重用真歷史；不採原文示例40/70門檻，不造昨日、七日或排名，不拼接不同時間／語意。 | 顯示母體、時間與同口徑範圍；不足資料明示不足。現有桶不是校準後風險機率；首頁history覆蓋未驗。 |
| U-T07／P1 admin門 | 部分。預設password、trim／非空、記憶體+sessionStorage，已觀察可登入。 | 採顯示／隱藏、空值及緊湊排版；不自訂JWT／64碼格式。404不可斷言未啟用，見下方契約。 | 預設遮罩、可鍵盤切換，鎖定回遮罩；錯誤分流未新測，不新增匿名診斷、不生成／輪替Token。 |
| U-T08／P1 切幣 | 需求。作者已確認分數、任務與URL同步；有選中狀態及reduced-motion。 | 採短暫非閃爍強調或明確文字；低動態不採「仍閃一下邊框」。 | coin／任務／URL／結果同步；低動態穩定可讀，輔具回饋待實測。 |
| U-T09／P2 頂欄 | 部分。遙測已膠囊化、窄版收裝飾代號；歷史要求版號可見、語言右上。 | 精簡重複狀態，不直接全站移走版號／語言；保留前後端版本驗收入口。 | 無橫向溢出、狀態可找；各斷點需重測。 |
| U-T10／P2 範例 | 部分。「我想做什麼」及歷史已預設折疊／限高；隨機題填既有自由問題。 | 收斂到同一composer周邊，不限制自由問題，不把歷史相似當已驗真。 | 範例只填入，由使用者確認送出；保留歷史免責與來源區別。 |
| U-T11／P2 訓練卡 | 需求。Dashboard確有TrainingStatusCard。 | 工程指標降層／移適當既有入口；不為搬卡新增admin diagnostic API。 | 主決策不混入訓練進度；適當目的頁與權限待定，不稱其為可信機率。 |
| U-T12／P2 字級 | 部分。存在8–13px字、已有對比色修正。 | 依正文／輔助／裝飾角色改善，沿用真實tokens與IBM Plex；不宣稱所有文字對比失敗。 | 正文以至少14px方向驗證、一般字對比>=4.5:1、200%放大不裁關鍵操作；實際疊色和全頁尚未量測。 |
| U-T13／P2 成本 | 校正。5×是相對提示；已有共用Bedrock日預算API及BYOK付費同意。 | 先說清相對工作量／共用預算／個人key帳單；不造X/Y或把公司remaining稱你的餘額。 | 無單次可信報價則明示未知；null不能變0，不新增財務曝光，見下方範圍。 |
| U-T14／P2 按鈕 | 校正。正式主色cyan、警告amber、危險red，非紫色主色。 | 採主／次／危險語意一致；沿用tokens，不硬改紫色。 | 亮cyan底配深字，focus／disabled可辨，危險不只靠顏色；需盤點真實狀態。 |
| U-T15／新增 來源數 | 校正。150是econ視覺公式，非29×5；也非實收來源。 | 採真值口徑；否決硬寫29，分provider／Source ID／快照格／當次有效來源。 | 值可追到欄位、幣種與時間；未知顯未知，不以設計衍生充掃描量。詳見來源核對。 |
| U-T16／新增 健康 | 部分。Status有矩陣，Dashboard會讀status在遙測彈層顯狀態燈。 | 可前置既有fresh/stale/missing，標母體；舊HomePage三數摘要未掛載，不當完成證據。 | 錯誤不能變0或正常；174是格數不是174家，缺席不等於全部供應商壞掉。 |
| U-T17／建議最先 開模型 | 原案不採納。#863路線待決、online-stance需真模型與成本閘。 | 保留外部依賴與能力驗收設計；不在決策前切生產，不以BYOK補正式權限。 | 未測付費／即時生產，不能宣稱已啟用或全部成本0；不阻塞獨立安全UI改善。 |
| U-T18／新增 模式 | 部分。已有limits、runtime與執行事件，完整typed逐步provenance尚不足。 | 按該run抽取／分類／敘事及fallback／unknown揭露；不用現在旗標追認舊報告、不解析自由文猜AI章。 | 先有最小安全公開投影與舊run unknown策略，再肯定「實際已執行」；不得觸發重分析。 |
| U-T19／新增 BYOK | 核心已實作。中英文已說自付、不更新正式分析／信任分，結果再標。 | 保留邊界，縮為入口可發現性與理解驗收，不重開一句話功能。 | 原生對話框流程已觀察；三通道真key／生成／計費未完成，沿既有Gitea#16／GH#1585。 |

## 來源數：公式、registry、供應商與快照格

[CurrencyGalaxy.tsx](../../frontend/src/hermes/CurrencyGalaxy.tsx)第203行顯示「可用來源」為`Math.round(60 + readoutC.econ * .9)`；[hermesData.ts](../../frontend/src/lib/hermesData.ts)第53行BTC的econ=100，所以顯示150。相同公式在第259行及Dashboard第303行產生掃描／對話文字。這些是市場權重設計衍生，不是實際來源統計；29×5亦只有145。後續應先去除對真值的暗示，而非把錯誤根因改成新標籤。

[ingestion/base.py](../../src/trustforge/ingestion/base.py)第447行組裝factories；靜態可建構37個Source ID，CryptoPanic符合token條件才再+1。組成為news11、onchain5、social2、SEC1、Taiwan8、CoinGecko3、HOYA1、whale2、DefiLlama2、CMC1、Etherscan1。HOYA ticker與8個台灣ID預設disabled；CMC／Etherscan會註冊但fetch才處理缺憑證。這是建構ID數，並非已啟用或可取得資料數；舊註解稱CMC無key不註冊，應採factory實作。原文人工合併29家缺共同provider去重契約，不能當權威總數。

本機status的174列來自[ingestion/cache.py](../../src/trustforge/ingestion/cache.py)第1471／1519行：29個TTL refresh-registry ID × `COIN_POOL`六幣（BTC／ETH／SOL／BNB／XRP／ARB）。與人工「29家×五幣」不同。矩陣會含未有憑證的CryptoPanic，不含預設disabled台灣源及HOYA；missing只表示這些格沒有快照。`cache_backend.connected`也只表示快取可讀，不證明市場資料即時。

[StatusPage.tsx](../../frontend/src/pages/StatusPage.tsx)已有三數及矩陣；[HermesDashboard.tsx](../../frontend/src/pages/HermesDashboard.tsx)第430行讀status，彈層呈empty／stale／error。原[HomePage.tsx](../../frontend/src/pages/HomePage.tsx)已有SourceHealth，但[App.tsx](../../frontend/src/App.tsx)第37行將`/`導向HermesDashboard、`/home`redirect，因此舊頁不能當現行首頁已具完整摘要的證據。前置既有status資料可獨立於啟用模型，毋須重造健康API。

## 能力模式：不能把off、cache、語意與BYOK混為一談

[pipeline.py](../../src/trustforge/pipeline.py)第192／292／367行分開資料sample/live、敘事off/bedrock、online-stance要求及成本閘。離線client可回neutral，但[trust/stance_cache.py](../../src/trustforge/trust/stance_cache.py)第133行先讀既有分類；cache命中可回entailment／contradiction，缺分類且無線上能力才保守neutral。因此應說「不執行新的線上分類、可能重放既有分類」，不能說off一律關閉所有矛盾辨識。評分公式固定，分類與證據覆蓋仍可能改變評分輸入。

[pipeline.py](../../src/trustforge/pipeline.py)第384／493行保留降級原因與limits；orchestrator另有抽取invoked及敘事llm_active事件。React `AnalysisReportView.mode`只是問題題型，不是LLM模式。目前typed Report沒有足以代表所有步驟的獨立完整契約；需要相同run的最小公開投影、舊報告unknown與測試，才能標已做語意檢查。現有limits可誠實呈現，但不能解析自由文字猜成功；不能把全域requested旗標當完成證據。

[#863](https://github.com/cancleeric/trustforge/issues/863)本輪讀回仍OPEN，2026-12-11說明Cloud Run未接AWS／Bedrock，跨雲Bedrock或Brain／Anemone待Eric決定，未定維持blocked-external。這是工單記錄，非即時生產探測。online-stance仍需模型存取、計價、原子預留、cap、限流與降級，並非免費中間檔；本輪不選供應商、不改Secret、不啟用。

[byokI18n.ts](../../frontend/src/lib/byokI18n.ts)第4／12／21行已明確自付、獨立解讀、不更新正式分析／分數。三家metadata enabled及1024 output-token／30秒上限不是認證、額度、生成或計費成功。真key驗收保留在[Gitea #16](http://localhost:3030/hurricanesoft/trustforge/issues/16)／[GitHub #1585](https://github.com/cancleeric/trustforge/issues/1585)，不由本次metadata或鍵盤觀察取代。

## 管理Token與預算契約

[AdminPage.tsx](../../frontend/src/pages/AdminPage.tsx)第316行只trim／非空，其餘交後端；[adminConsole.ts](../../frontend/src/lib/adminConsole.ts)採記憶體與sessionStorage，不進URL／localStorage。admin登入無固定64字、hex或JWT限制；web.py第8202行24–512字限制屬所設定的**live token**，不能套admin。

[web.py](../../src/trustforge/web.py)第9253行刻意讓未啟用admin與不存在端點回相同404，以隱藏入口。UI只能說「管理入口不可用或端點不存在，請確認部署設定」；不能判定是未啟用。401是認證未通過、429限流、502上游設定讀取異常；網路錯誤說暫時不可用。顯示切換需預設遮罩、可鍵盤操作、離開／鎖定回遮罩，不新增複製、憑證輪替或匿名enable／diagnostic端點。

[MultiAngleOverview.tsx](../../frontend/src/hermes/MultiAngleOverview.tsx)第233行的5×不是美元報價。[web.py](../../src/trustforge/web.py)第6273行既有公開`/api/budget-governance`回**服務共用Bedrock**日cap／spent／remaining／kill-switch，讀取失敗spent及remaining可null；這不是你的餘額，也不是BYOK帳戶餘額。`/api/costs`是歷史已記帳摘要，不能保證下次費用。

先校正相對工作量與付款責任；有同模式、模型及範圍的可信估價才顯單次X。沒有則明示未知／未提供，不用5×乘假美元、不把預留當實帳、不以cap0承諾所有第三方免費。若使用既有公開治理資訊，明示共用日上限、非單次報價；不擴張公開config／audit／秘密或跨租戶財務細節。新增個人配額／報價契約須另做產品及財務定義，不阻塞安全文字校正。

## 品牌與實作保存條件

實際[index.css](../../frontend/src/index.css) tokens：背景#050810、panel#0a1018、card#0d141e、正文#dce9f2、次文字#7f97ab、第三階#71859a；cyan#4dd8e0、amber#e8b34d、red#ff5f5f、green#46c98b，字體IBM Plex Sans／Mono。採操作語意一致，不依原文紫色建議另造品牌。cyan亮底的深色前景token需保留。HERMES surface是暗色優先，light偏好不代表完整淺色艦橋已提供。

[CurrencyGalaxy.tsx](../../frontend/src/hermes/CurrencyGalaxy.tsx)第87行記錄旋轉行星曾因命中區／遮擋／重複控制退為裝飾，quick-selector保留穩定入口；縮圖不能順手重引入其問題。[HermesTopBar.tsx](../../frontend/src/hermes/HermesTopBar.tsx)第124／218行記錄版號可見、語言右上的既有要求；降噪不直接撤掉這些驗收能力。註解是過往依據，不冒充本輪重新量測。

## 既有工單與邊界

沿用現有單避免重複：[#1584](https://github.com/cancleeric/trustforge/issues/1584)管理限流proxy識別、[#1577](https://github.com/cancleeric/trustforge/issues/1577)admin config／audit GCP、[#1565](https://github.com/cancleeric/trustforge/issues/1565)connector secrets、[#863](https://github.com/cancleeric/trustforge/issues/863)LLM路線、[#748](https://github.com/cancleeric/trustforge/issues/748)分數區分度、[#1475](https://github.com/cancleeric/trustforge/issues/1475)／[#1495](https://github.com/cancleeric/trustforge/issues/1495)生產驗收。本輪不順便解這些外部接線／生產問題，不以新UI單關閉原單。

分析可以支持獨立的資訊真實性與安全UI改善。完整計劃仍需在本分析確定正常推送後另寫，列不超過24小時的工作、依賴、可重複驗收及owner。模式投影先於肯定徽章、預算權屬先於X/Y、#863不阻塞安全離線驗證；這些是已識別的依賴方向，並非已建立實作工作或Goal。
