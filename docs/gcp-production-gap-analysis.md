# TrustForge GCP 生產部署缺件分析

> ⚠️ **範圍澄清（2026-12-09）**：本文描述的是「manual 人工評分子集」的階段性發布，**不是 TrustForge 正式產品**。正式產品是 Hermes Dashboard 完整應用（見 [`docs/PRODUCTION-TARGET.md`](PRODUCTION-TARGET.md)）。照本文部署＝部署 manual demo，非產品上線。

盤點日期 2026-12-04。GCP 生產首輪限 Cloud Run 首建，以原生 HTTPS 驗收人工證據評分、結果持久化及 Web／CLI 查詢，API 維持私有。LLM、抓取、排程和背景分析維持關閉。AWS 存量盤點、既有業務資料搬遷與切換、正式網域 DNS／TLS 排入後續切換。 [產品母工單 #1475](https://github.com/cancleeric/trustforge/issues/1475)

## 已備妥

| 項目 | 已查得的證據 |
| --- | --- |
| 來源與版本 | v0.27.52、commit `e1b313fe3a3db4f05c2dc33190a15c64aa567103`，已由 [PR #1484](https://github.com/cancleeric/trustforge/pull/1484) 合併至 `main`。本機品質檢查通過。 |
| 獨立映像 | API 與 Web 已凍結最新本機 OCI 候選。兩份均通過原始 SLSA v1 證據、完整 Git commit、`linux/amd64` 及 `org.opencontainers.image.revision` 標籤核對。正式受託入口仍須查驗同版建置收據，並於精確核准後執行 Registry 發布及摘要讀回。 [映像來源工單 #1485](https://github.com/cancleeric/trustforge/issues/1485#issuecomment-7410547997) |
| 促升候選 | [PR #1478](https://github.com/cancleeric/trustforge/pull/1478) 為 `main → release` 草稿，GitHub 回報可合併。當時 `release` 為 `ba10bfbdd9566f19eb9c409984b4e724362a8d38`，發卡前須重取兩端的精確 SHA。 |
| 還原查核程式 | hAuth 內部 PR #1155 的隔離還原查核已合入部署入口草稿，156 項定向測試通過。程式在第一個發布寫入前核對備份、還原操作及目標隔離狀態。 |
| 服務名稱 | 唯讀預檢已有兩服務的命名及無碰撞證據。執行時須同時核對 Service 與 Job，保留該次查核收據。 |

## GCP 原生 HTTPS 發布缺件

| 缺件 | 目前狀態 | 放行證據 |
| --- | --- | --- |
| hAuth 正式執行元件及安裝 | 正式入口回傳 `unknown action: cloudrun.release`。hAuth #1109 的草稿 PR #1111 已定義 Telegram 核准與發布順序，仍缺正式 provider 與受控安裝。 | 已審查安裝的執行版本、實際 catalog 動作與原生唯讀準備檢查。固定 provider 需能驗建置及還原收據、執行精確 GitHub 促升，並用核准 Google 身分驗私有 API 和公開 Web。 |
| Cloud SQL 備份及隔離還原 | 尚缺本版採用的原生按需備份、同一份備份的隔離還原與 CDO 收據。 | Cloud SQL 原生按需備份成功，還原到專用隔離環境，操作、稽核、資料對帳與隔離證據對得起來。原生備份入口為 `gcloud sql backups create`。 |
| 生產 migration 與執行角色 | 資料庫使用者由 Eric 建立。尚缺與發布版本綁定的 migration 套用及驗收收據。 | CDO 受控 migration 確認版本與獨立 DB、三層角色及應用 API 的持久化驗收。 |
| Cloud Run profile、服務身分與 SecretRef | 生產 profile 仍是草稿，尚無該次核准的 Secret 版本綁定。 | 已核准的 Cloud Run profile、專用執行身分、Cloud SQL attachment、數字 Secret 版本與 API 掛載契約。應用使用 CDO 驗收的既有登入角色，密碼由 Secret Manager 提供。 |
| GCP 首建回退證據 | 名稱預檢已有歷史紀錄。仍須取得同版本首建的回退證據。 | 留存無同名 Service／Job 的當次查核，以及驗收失敗時暫停公開或停止導流的核准路徑。若目標已有服務，停止首建，既有服務更新由另案受控流程執行。 |
| 本次 NeiNei 核准 | PR #1478 仍是草稿。 | 正式 provider、核准 profile、Cloud SQL 備份及隔離還原、核准 migration、GCP 首建回退證據與精確來源和映像收齊後，取得與同一發布範圍綁定的 NeiNei 核准及稽核回執。 |

資料庫工作使用原生備份、受控 migration 及應用 API，禁止直接 SQL 存取。依公司政策採軟刪或封存，服務禁用 Redis。對外文件及工單只放已去敏的收據摘要。詳細雲端設定與憑證由受控內部來源保存。

## 發布的關鍵順序

1. 由 hAuth 完成正式 provider 與受控安裝。CDO 可並行準備備份、隔離還原與受控 migration。部署端並行備齊 profile、執行身分及映像證據，正式 profile 的核准登記排在執行器安裝後。
2. 在 #1492 收齊 #1490 的正式 provider、#1489 的 Cloud SQL 備份與同備份隔離還原及核准 migration、#1491 的核准 profile，以及同版 GCP 首建回退證據。凍結來源、映像、PR 與不可變版本標籤，通過原生唯讀準備檢查後由 hAuth 發卡。
3. 在 #1493 取得 Eric 對原請求的有效核准，重驗同版證據後，以同一範圍執行 Registry 發布、`release` 合併、版本標籤及 Cloud Run 首建。先驗私有 API 的匿名拒絕與 Web 服務帳號連通，再以原生 HTTPS 驗 Web／CLI 的提交、讀回及持久化，保存流量、映像與回退收據。
4. 在 #1495 之前完成 #1488 的 AWS 存量與回退盤點，以及核准資料範圍的搬遷與對帳。取得正式切換的精確授權後，透過核准的 API revision 更新正式 origin，依核准窗口切換 DNS／TLS 與業務流量。核對正式網址的手動流程並保留原生入口及舊 AWS 回退點。

## 判定

這次仍未上生產。工程最先要解的是 hAuth 固定 provider 與受控安裝，同時收齊 CDO 實際收據及 profile 的核准材料。未取得真實授權卡之前，`release` 維持現況。詳細操作契約見 [手動版 GCP 說明](manual-gcp.md)。
