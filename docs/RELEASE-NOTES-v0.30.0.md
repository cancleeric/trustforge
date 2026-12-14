# TrustForge v0.30.0

Release date: 2026-12-14

## Highlights

- 來源計數與選中幣種的快照健康摘要保持真值：不再由視覺權重推算已掃描來源；缺資料明示未知，快照格不稱供應商家數。
- 首頁收斂主提問入口、真報告摘要與新手漸進揭露；一般／五角度空態協調，星系、閒置管線與訓練資訊降層，保留追溯入口。
- 導覽分清雙幣與同層資產比較；沿用既有75／50分數區間與報告自己的時間，七日歷史獨立標示，不拼接不同run或造排名。
- 管理門頁提供可操作的Admin Token顯示／隱藏與空值／契約錯誤提示，保持原本token接受及分頁儲存策略；本次不新增或執行token產生／輪替。
- 多角度工作量、正式run與個人key自付責任更清楚；DeepSeek、OpenAI、OpenRouter沿既有BYOK功能，不把獨立解讀寫回正式分析／分數。
- 新增保守同run能力投影及逐報告能力／降級／未知摘要；舊回應缺投影保持未知，不用現在的全域開關追認舊run或宣稱模型成功。
- 改善本輪正文、按鈕角色、focus／disabled與低動態呈現；全頁對比、窄版、鍵盤與200%縮放仍須原生產品驗收，未宣稱全站無障礙合規。

## Version preparation and verification

既有canonical工具單次 `--bump minor` 自動選得 `v0.30.0`（from `v0.29.6`），同步後端canonical、frontend package／lock及changelog／本notes。這是來源準備；未建立release tag，推送／鏡像／main推進不再另升版。

12包已整合來源PR、19項trace、替代／外部依賴、測試分層及限制見 [來源及本機驗收索引](qa/UI-UX-DELIVERY-2026-12-14.md)。各包來源證據不等於本機產品PASS。

本次含升版最終SHA的作者終檢、Eye、獨立雙審／對抗與正常完整pre-push gate仍待完成；develop→main、本機受控部署、前後端SHA／版本、原生／HTTP與fixture閱讀驗收目前 **NOT_RUN**。後續實測結果以 [WP13固定驗收收據](http://localhost:3030/hurricanesoft/trustforge/issues/39#issuecomment-145458) 的actual方法／身份／時間／限制為準，不因本文件版本標題推稱已部署。

## Retained boundaries

- 真key／生成／計費驗收未執行；既有 [Gitea #16](http://localhost:3030/hurricanesoft/trustforge/issues/16)／[GH1585](https://github.com/cancleeric/trustforge/issues/1585) 保留。UI選單、正向能力enum fixture或model_invoked不能作為模型採用／成功證明。
- [GH863](https://github.com/cancleeric/trustforge/issues/863) 路線／online-stance外部決策保留；未啟用paid或生產能力。
- release／production部署維持既有HOLD與正式授權；沒有DB／schema／migration／secret／hAuth異動，也沒有新的Docker刪除或退役AWS部署操作。
