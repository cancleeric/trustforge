# TrustForge GCP 生產部署開發計畫

2026-12-04。依據 [生產部署缺件分析](gcp-production-gap-analysis.md)，以 GitHub [#1475](https://github.com/cancleeric/trustforge/issues/1475) 作為母工單。產品來源候選為 v0.27.52。hAuth 的原始開發及部署紀錄繼續由內部 hAuth #1109 與草稿 PR #1111 管理。

## 交付範圍與順序

首版在 Cloud Run 提供人工評分的 Web、私有 API 及 CLI，結果保存於專用 PostgreSQL。既有 AWS 服務和資料保留到正式網址與回退驗收完成。AWS 存量由 #1475 管理；正式切換前須確定需要搬遷的範圍並完成相應證據。

估時以有效工時為準，每張不超過 24 小時。等待核准、雲端作業排隊與 DNS 傳播另在工單記錄。表中的工作代號也用於 GitHub 子工單，供追溯本計畫。

| 代號 | 交付 | 主責 | 工時 | 直接相依 |
| --- | --- | --- | ---: | --- |
| H1 | 固定 GitHub 促升與映像來源證據 | hAuth／發布工程 | 20 小時 | 無 |
| H2 | 接上 Cloud Run 執行身分與 Web／API／CLI 探針 | hAuth／發布工程 | 16 小時 | 無 |
| D1 | 取得 Cloud SQL 按需備份與隔離還原收據 | CDO | 10 小時 | 無 |
| A1 | 完成 AWS 存量與生產回退盤點 | 發布工程／資料維運 | 10 小時 | 無 |
| D2 | 完成 TrustForge 受控 migration 及同版收據 | CDO | 14 小時 | D1 |
| H3 | 整合與受控安裝 hAuth 生產發布執行器 | hAuth／發布工程 | 16 小時 | H1、H2 |
| I1 | 登記核准 Cloud Run profile 與 Secret Manager 版本 | GCP 部署維運 | 8 小時 | H3 |
| R1 | 凍結生產候選並送出 NeiNei 授權卡 | 發布工程 | 6 小時 | H3、D2、I1、A1 |
| R2 | 依 NeiNei 核准部署 TrustForge 首版並驗收 | 發布工程／QA | 8 小時 | R1 |
| T1 | 交付正式網域 origin 更新與 revision 回退路徑 | 發布工程 | 14 小時 | H2 |
| R3 | 切換正式 DNS／TLS 及驗收正式網址 | 發布工程／QA | 6 小時 | R2、T1 |

H1、H2、D1、A1 可並行開工。R1 收齊 hAuth、備份與 migration、核准 profile 和回退證據後才能送卡。R2 要有 Eric 對原請求的有效核准。R3 另須原生 HTTPS 實機驗收、正式 origin 更新與回退路徑，以及適用切換授權。

## 工單範圍與驗收

### H1 固定 GitHub 促升與映像來源證據

在 hAuth #1109 交付固定的 GitHub 促升和映像來源驗證。將預建 PR、main 的來源與 tree、release 基底、兩映像根摘要及 Linux amd64 manifest 綁到同一次發布。 納入以同版已驗證來源及核准範圍建立不可變 annotated version tag 的能力。

**驗收標準**

從原生受託來源查證同版建置收據。測試錯誤 PR、base 漂移、來源摘要不符與 Registry 讀回不一致均拒絕。只有已核准的同一次請求能促升精確來源，重跑留存對帳。 版本標籤讀回時須指向已驗證的來源 commit，已存在且不一致即停止。

### H2 接上 Cloud Run 執行身分與 Web／API／CLI 探針

實作核准 Google 發布身分，以及使用專用 Web 身分呼叫私有 API、經 Web 同源提交並讀回結果的探針。探針使用固定目標與去敏結果。

**驗收標準**

以離線契約測試驗證目標、身分、audience、匿名拒絕、私有及公開入口的流程。正式發布後由 R2 驗實際連通和持久化。

### D1 取得 Cloud SQL 按需備份與隔離還原收據

在受控流程中使用 Cloud SQL 原生按需備份，還原同一備份到專用隔離環境，保存操作稽核與資料對帳。資料存取使用核准流程與應用 API。

**驗收標準**

備份與還原均成功，收據可確認來源、備份、還原目標、資料比對及讀回時的網路隔離。既有來源實例維持可用。

### A1 完成 AWS 存量與生產回退盤點

盤點首版涉及的舊服務及資料位置、可還原備份、AWS 保留範圍與正式網域回退目標。將已驗收的資料搬遷範圍與剩餘項記入 #1475。

**驗收標準**

繳交去敏的存量摘要、可核對的還原證據及回退手冊。尚未對帳的存量保留來源，正式切換前依 #1475 完成必要搬遷或取得明確首版範圍決定。

### D2 完成 TrustForge 受控 migration 及同版收據

沿用 Eric 已建立的三個登入帳號。由 CDO 走正式授權的 migration 流程，將指定版本套到 TrustForge 專用資料庫並確認三層有效權限。若 schema 有變，更換為反映上線狀態的備份與隔離還原收據。

**驗收標準**

留存指定 DB、schema revision、精確 migration 材料與流程收據。由 CDO 受控驗收留存 app 拒 DDL、readonly 拒寫、禁止跨資料庫擴權的證據，透過應用 API 驗寫入與讀回。禁止直接 SQL、重建帳號或輪替密碼。

### H3 整合與受控安裝 hAuth 生產發布執行器

整合 hAuth #1109／#1111 的固定 provider，以受信任來源查驗 CDO／回退收據，接上受控安裝以及原生發卡預檢。沿用已合入草稿的 Cloud SQL 隔離查核。

**驗收標準**

精確來源通過 Eye、獨立雙審及對抗審。受控安裝後正式 catalog 可查到 Telegram-only 的 cloudrun.release。離線正反例可辨識材料缺失與證據漂移，不送生產卡做安裝驗收。

### I1 登記核准 Cloud Run profile 與 Secret Manager 版本

註冊 TrustForge 生產 profile，固定 API／Web 服務身分、Cloud SQL attachment、應用角色 SecretRef 數字版本，以及服務名稱和資源規格。

**驗收標準**

讀回已核准的 profile 摘要、API 使用 app role 的 SecretRef 綁定及專用 Web 身分的目標範圍。元資料佐證完成，無密碼讀取、輪替或人員資料庫登入。

### R1 凍結生產候選並送出 NeiNei 授權卡

重查 PR #1478 的 head／base，完成必要的本機品質證據並將 PR 標為可審查。將映像、profile、備份／migration 及回退收據綁定精確 scope。 核對應建立的版本標籤及指向，並綁定精確授權範圍。

**驗收標準**

正式唯讀預檢通過，收到 NeiNei 送達回執並可查詢對應的 request。此工單交付可以核准的正式卡片；實際核准等待時間不計入。

### R2 依 NeiNei 核准部署 TrustForge 首版並驗收

在 Eric 核准且原請求有效後，沿同一範圍發佈兩映像、促升 release、建立正式版本標籤及部署 Cloud Run API 與 Web。先驗私有 API 及專用 Web 連通，再公開 Web。

**驗收標準**

讀回精確 image digest、來源 commit、release commit、不可變 annotated tag、流量及匿名 API 拒絕。原生 HTTPS 上 Web／CLI 能完成提交、讀回與持久化驗證，並留存執行和回退收據。

### T1 交付正式網域 origin 更新與 revision 回退路徑

Cloud Run 首建後，應用 API 仍只接受首建的原生 HTTPS origin。為正式網域的變更窗口準備受控 API revision 更新、驗證正式 origin 和流量回復的執行路徑。

**驗收標準**

以離線或核准的非生產環境測試候選正式 origin、拒絕未核准來源與回復原生 origin。記錄 revision 及流量的核對與回退步驟。生產效果由 R3 一併執行。

### R3 切換正式 DNS／TLS 及驗收正式網址

在 #1475 所需的資料搬遷與對帳收據齊備，或 Eric 已確認首版資料範圍後，取得適用的精確授權。依核准變更窗口發佈正式 origin 的 API revision 與 DNS／TLS；保留原生入口及舊 AWS 回退點。

**驗收標準**

讀回 API revision、流量、DNS 和 TLS；由 Eric 及 QA 驗正式網址的 Web／CLI 工作流程，保存可回復原生 origin 或舊入口的方式及切換紀錄。

## 發布與回退紀錄

- 開發在工作分支驗證後進入 `develop`，再到 `main`。維修期間採本機等價檢查與手動佈版。`main → release` 合併前取得這次精確的 NeiNei 生產授權。保留同版測試、審查、執行、版本標籤和流量收據。參照 [發布管制](RELEASE-DEPLOY-GOVERNANCE.md)。
- 資料庫只走 Cloud SQL 原生備份、隔離還原、受控 migration 及應用 API。資料採軟刪或封存，服務禁用 Redis。面向公開 GitHub 的工單記摘要，受保護細節留在內部收據。
- 若效應尚未開始，保留失敗階段並處理缺件。已開始的效應若結果不明，先讀回 Registry、GitHub 與 Cloud Run 真實狀態，再依原核准的回退流程處理。切換後以正式網址驗 Web／CLI，保留舊 AWS 資源與資料。
