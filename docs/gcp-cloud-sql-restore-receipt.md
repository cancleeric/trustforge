# TrustForge Cloud SQL 備份、隔離還原與對帳收據

CDO 使用本範本記錄 [D1 #1487](https://github.com/cancleeric/trustforge/issues/1487) 的一次備份還原演練，以及 [D2 #1489](https://github.com/cancleeric/trustforge/issues/1489) 完成後的同版對帳。流程見 [GCP 生產部署開發計畫](gcp-production-development-plan.md)。將完成的收據、稽核查詢及應用 API 證據存於受控內部位置。公開工單只記去敏結果及待辦。

## 範圍與授權

| 欄位 | 填寫 |
| --- | --- |
| 工單、收據版本與用途 | `<issue>`、`<receipt-id>`、`<migration 前基線／發布候選同版>` |
| 正式核准與作業時段 | `<scope／核准紀錄引用>`、`<UTC 起訖>` |
| 執行與覆核 | `<CDO 執行者引用>`、`<獨立覆核者引用>`、`<稽核紀錄引用>` |
| 來源範圍 | `<核准專案>`、`<來源 Cloud SQL 實例>`、`<地區>`、`<PostgreSQL 版本>`、`<TrustForge 專用 DB>` |
| 還原目標 | `<獨立演練實例>`、`<同專案、核准地區、相同 PostgreSQL 版本>`、`<預先讀回的目標與來源不同>` |
| 候選與 schema | `<精確來源 commit>`、`<schema 基線或 revision>`、`<受控 migration 收據引用，若適用>` |

Cloud SQL 按實例還原，所選目標的原有資料會被覆寫。只選核准的專用演練實例，先確認目標可以覆寫、與來源不同且不承載任何服務。共用來源上的其他資料庫與使用者也可能隨備份還原，因此演練環境不得供其他服務使用，應用驗證範圍僅限 TrustForge 專用 DB。[Cloud SQL 還原總覽](https://docs.cloud.google.com/sql/docs/postgres/backup-recovery/restore)

核准還原目標及開始覆寫前，CDO 須先確認同一專用目標可經核准的隔離路徑完成應用 API 對帳，且撤除該路徑後可符合第 2 節第 4 步的全部斷線條件。Private Services Access（PSA）一旦設定 `privateNetwork` 即無法移除該欄位，因此已設定該欄位的實例不得選用，對帳期間也不得新增此設定。若無符合條件的核准目標及路徑，將收據標為「待補」，並在覆寫前停下。 [Cloud SQL 私有網路欄位](https://docs.cloud.google.com/sql/docs/postgres/admin-api/rest/v1beta4/instances#IpConfiguration)

## 1. 按需備份與同一份備份的還原

1. 依核准範圍由 Cloud SQL 原生按需備份流程取得 `backupRunId`。在來源實例讀回該 ID、類型 `ON_DEMAND`、狀態 `SUCCESSFUL`、完成時間及無錯誤。記錄相對於 schema 基線的時間點。 [Cloud SQL 標準備份](https://docs.cloud.google.com/sql/docs/postgres/backup-recovery/manage-standard-backups)
2. 核對核准來源和專用演練目標，在受控還原流程指定同一 `backupRunId`。讀回 `restoreOperation`，核對目標專案與實例、`RESTORE_VOLUME`、`DONE` 及無錯誤。時間必須符合備份完成 ≤ 還原送出 ≤ 還原開始 ≤ 還原完成。 [Cloud SQL 備份還原](https://docs.cloud.google.com/sql/docs/postgres/backup-recovery/restoring)
3. 在 Cloud Audit Logs 的 Admin Activity 保留 `cloudsql.instances.restoreBackup` 的開始與完成紀錄。開始紀錄的回應操作名稱須與 `restoreOperation` 一致。以兩筆紀錄共用的 audit operation ID 銜接完成結果，並核對開始請求的備份來源實例、備份 ID、專案（若有）與目標資源。證據必須能唯一對到本次成功操作。 [Cloud SQL 稽核方法](https://docs.cloud.google.com/sql/docs/postgres/audit-logging)

| 讀回欄位 | 填寫 |
| --- | --- |
| `backupRunId`、來源實例、類型、結果與 `backupEndedAt` | `<雲端備份紀錄>` |
| `restoreOperation`、目標實例、類型、結果 | `<雲端還原紀錄>` |
| `restoreSubmittedAt`、開始時間、`restoreEndedAt` | `<時間；保留原始 RFC 3339 精度>` |
| Audit operation ID 與開始／完成兩筆引用 | `<受控稽核查詢與紀錄引用>` |
| `providerEvidenceDigest` | `<hAuth 收據收集器對同一來源、備份與操作計算的 SHA-256>` |

備份、操作與稽核三者任一缺少、來源或目標不一致、時間順序不符，或稽核無法唯一對到同一份備份時，收據標「待補」，待取得完整證據再覆核。歷史備份只有在同一份備份可還原且符合本次核准範圍和 schema 基線時才可引用。每次重新備份或再做還原都建立對應收據。

## 2. 演練網路隔離與應用 API 對帳

1. 還原與對帳各自記錄實例狀態、時間及可達路徑。對帳若需要連線，須經 CDO 核准的隔離驗證網段與最小權限專用應用身分，先核對實際連到還原實例。封閉生產應用、公開網路及其他服務的路徑，並保存當時的隔離讀回。若現有流程無法同時提供可驗證的隔離及應用 API 路徑，將對帳標「待補」，交由 CDO 完成核准路徑。
2. 依 [TrustForge 應用 API 契約](manual-gcp.md#api-契約)，記錄來源基線與還原目標的 `GET /health` 中適用的版本、模式與 PostgreSQL readiness。以備份完成時已持久化、資料範圍已核准的測試結果作為見證，對同一筆 `GET /api/manual/runs/result` 比較狀態與約定的業務欄位，保存來源及還原兩側的去敏比對摘要。見證必須在備份前就存在，並有可對帳的備份時點基線。讀回 ID 只透過 `X-TrustForge-Run-Id` 傳遞且限內部使用；保存不含讀回 ID、輸入正文和個資的證據摘要。
3. 首次初始化前若預期為空，請由 CDO 留存能證明空白基線的受控證據及適用的應用 API 預期狀態。健康檢查單獨成功或回 503 只能說明 readiness 狀態，無法證明資料已對帳。任何寫入型冒煙測試須在基線比對完成後，依另行適用的核准範圍走應用 API，單獨記錄並避免覆蓋基線。
4. 對帳結束後關閉演練連線，讓還原實例回到 hAuth 可重新核對的斷線狀態。實例須 `RUNNABLE`，並讀回無公開 IPv4、IPv6、IP 地址或授權網路、無 Private Network 或 Google Cloud 私有路徑。若使用 Private Service Connect，確認無已接受消費端、消費專案、網路附件及自動連線，並符合收集器的建立時間條件。保留斷線後讀回與摘要，供發布執行器再次驗證。
5. 由既有受控應用 API 或受控健康紀錄確認來源服務可用，留存前後對照。驗證期間只透過核准應用 API 存取資料。禁止直接 SQL、繞過應用或使用 DB owner 人工登入。

| 對帳欄位 | 填寫 |
| --- | --- |
| 還原目標建立時間與對帳時段 | `<目標建立 RFC 3339>`、`<UTC 起訖>` |
| 對帳期間的連線與隔離 | `<身分、目標與隔離讀回的內部引用>` |
| API 還原基線與結果 | `<備份時點的來源基線>`、`<還原讀回>`、`<比對欄位與結果>` |
| 來源可用性 | `<作業前後兩筆去敏紀錄>` |
| 斷線後網路讀回與 `networkEvidenceDigest` | `<讀回時間與內部引用>`、`<hAuth 收據收集器對同一目標計算的 SHA-256>` |

## 3. 核對與發布交接

- CDO 逐項核對授權、來源／目標、備份、還原、稽核、API 資料對帳與兩個時間點的隔離。填入 `<通過／待補／失敗>`、`<覆核時間>`、`<待處理項>`，並保留內部 `receiptDigest` 與證據引用。hAuth #1109 的發布候選會重新查驗 `providerEvidenceDigest` 與 `networkEvidenceDigest`。雲端操作成功、網路狀態與 CDO 資料對帳各需有證據。
- 將收據交給 [D2 #1489](https://github.com/cancleeric/trustforge/issues/1489)。若 migration 改變 schema，保留舊基線收據供稽核，並為發布版本重新執行按需備份、相同備份的隔離還原及對帳。R1 應綁定符合候選 commit、schema 及核准 profile 的 CDO 證據。
- 公開工單只記工單號、驗收結果、是否已完成隔離對帳、待辦和可公開的引用。將實際專案與實例識別、備份及稽核 ID、網路和帳號資訊留在受控內部紀錄。收據不收錄密碼、權杖、連線字串、資料原文或含個資的 API 回應。
