# TrustForge GCP 生產部署缺件分析

盤點日期 2026-12-04。範圍為 [#1475 的 GCP 生產首版](https://github.com/cancleeric/trustforge/issues/1475)及其後的網域切換。首版提供人工證據評分、結果持久化及 Web／CLI 查詢。LLM、抓取、排程和背景分析維持關閉。AWS 存量的盤點、資料搬遷及切換收據各自驗收。

## 已備妥

| 項目 | 已查得的證據 |
| --- | --- |
| 來源與版本 | v0.27.52、commit `e1b313fe3a3db4f05c2dc33190a15c64aa567103`，已由 [PR #1484](https://github.com/cancleeric/trustforge/pull/1484) 合併至 `main`。本機品質檢查通過。 |
| 獨立映像 | 同一來源的 API 和 Web 已產出本機 OCI 映像。建置端已記錄 OCI 根摘要與 Linux amd64 manifest 對應。受控發布時仍需驗建置收據，並從 Registry 讀回相同摘要。 |
| 促升候選 | [PR #1478](https://github.com/cancleeric/trustforge/pull/1478) 為 `main → release` 草稿，GitHub 回報可合併。當時 `release` 為 `ba10bfbdd9566f19eb9c409984b4e724362a8d38`，發卡前須重取兩端的精確 SHA。 |
| 還原查核程式 | hAuth 內部 PR #1155 的隔離還原查核已合入部署入口草稿，156 項定向測試通過。程式在第一個發布寫入前核對備份、還原操作及目標隔離狀態。 |
| 服務名稱 | 唯讀預檢已有兩服務的命名及無碰撞證據。執行時須同時核對 Service 與 Job，保留該次查核收據。 |

## 阻擋部署的缺件

| 缺件 | 目前狀態 | 放行證據 |
| --- | --- | --- |
| hAuth 正式執行元件及安裝 | 正式入口回傳 `unknown action: cloudrun.release`。hAuth #1109 的草稿 PR #1111 已定義 Telegram 核准與發布順序，仍缺正式 provider 與受控安裝。 | 已審查安裝的執行版本、實際 catalog 動作與原生唯讀準備檢查。固定 provider 需能驗建置及還原收據、執行精確 GitHub 促升，並用核准 Google 身分驗私有 API 和公開 Web。 |
| Cloud SQL 備份及隔離還原 | 尚缺本版採用的原生按需備份、同一份備份的隔離還原與 CDO 收據。 | Cloud SQL 原生按需備份成功，還原到專用隔離環境，操作、稽核、資料對帳與隔離證據對得起來。原生備份入口為 `gcloud sql backups create`。 |
| 生產 migration 與執行角色 | 資料庫使用者由 Eric 建立。尚缺與發布版本綁定的 migration 套用及驗收收據。 | CDO 受控 migration 確認版本與獨立 DB、三層角色及應用 API 的持久化驗收。 |
| Cloud Run profile、服務身分與 SecretRef | 生產 profile 仍是草稿，尚無該次核准的 Secret 版本綁定。 | 已核准的 Cloud Run profile、專用執行身分、Cloud SQL attachment、數字 Secret 版本與 API 掛載契約。應用使用 CDO 驗收的既有登入角色，密碼由 Secret Manager 提供。 |
| 舊環境回退與正式網域 | 本機映像與草稿 PR 尚未產生 AWS 存量風險、回退或正式網域實機證據。 | AWS 存量與可還原範圍盤點、舊站保留與回退點、Cloud Run 原生 HTTPS 驗收、DNS／TLS 切換及讀回紀錄。現存資料的實質搬遷依 #1475 的資料移轉範圍驗收。 |

資料庫工作使用原生備份、受控 migration 及應用 API，禁止直接 SQL 存取。依公司政策採軟刪或封存，服務禁用 Redis。對外文件及工單只放已去敏的收據摘要。詳細雲端設定與憑證由受控內部來源保存。

## 發布的關鍵順序

1. 由 hAuth 完成固定執行元件與安裝。CDO 可並行準備備份、還原及受控 migration。部署端並行備齊 profile、執行身分及映像證據，正式 profile 的核准登記排在執行器安裝後。
2. 凍結同版來源、映像、證據摘要、回退材料、PR 及不可變版本標籤的來源，跑原生唯讀準備檢查。由 hAuth 發出精確 NeiNei 生產授權卡，由 Eric 核准後，在同一範圍執行 Registry 發布、`release` 合併、版本標籤與 Cloud Run 部署。
3. 先驗私有 API 的匿名拒絕與 Web 服務帳號連通，再驗公開 Web 與 CLI 可送出、取得並再次讀到實際結果。保存流量、映像與回退收據。
4. 原生 HTTPS 驗收後，透過核准的 API revision 更新正式 origin，再依核准窗口切換 DNS／TLS。核對正式網址手動流程並保留既有 API revision、流量及舊 AWS 資料供回退。

## 判定

這次仍未上生產。工程最先要解的是 hAuth 固定 provider 與受控安裝，同時收齊 CDO 實際收據及 profile 的核准材料。未取得真實授權卡之前，`release` 維持現況。詳細操作契約見 [手動版 GCP 說明](manual-gcp.md)。
