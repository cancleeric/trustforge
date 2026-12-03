# GCP 手動驗證切片

此入口重用 TrustForge 的 deterministic Trust Kernel，僅評分**人工提供且未獨立驗證**的證據。分數不是價格預測準確率、投資建議或事實查核結論。LLM、抓取、排程、背景分析、升級與既有 Hermes 工作流程均不啟動；本切片不代表 AWS 存量已搬遷。

## 三個入口

- 前端：以 `VITE_TRUSTFORGE_MODE=manual` 建置專用頁，僅按下按鈕才提交。
- API：`python -m trustforge.manual_web`。只載入 kernel、manual service 與 PostgreSQL repository，不載入 legacy web/pipeline/store。
- CLI：`python -m trustforge.manual_client --url https://<manual-origin> health`，或 `submit input.json`、`get <run-id>`。CLI只透過API，不取得DB憑證。

## API 契約

- `GET /health`：含 version、mode、PostgreSQL readiness；DB／必要資料結構未就緒回503，不自動初始化。
- `GET /api/capabilities`：誠實回傳 manual scoring 開啟、LLM／background work／legacy analysis 關閉。
- `POST /api/manual/runs`：`application/json`、body最大128KiB，資料持久化成功後才回201及 `persisted=true`。
- `GET /api/manual/runs/<UUID>`：讀回同一結果，不提供公開全庫listing。結果ID是存取能力連結，請勿公開包含敏感資料的輸入或ID。
- 未開放路由回404，不轉交舊系統；跨來源POST拒絕，不開放CORS。

輸入概念：`{coin, query, claims:[{text, document:{kind, source, text, timestamp, url}, independent_sources:[]}]}`。來源URL只記錄，**不抓取**。輸入驗證與上限由共用manual service執行。

## 容器與設定

Backend候選：`deploy/Dockerfile.gcp`，由repo根目錄作build context，只包含kernel與manual模組，使用非root帳號。依賴固定為官方PyPI已有的 `psycopg[binary]==3.2.13`；不安裝完整舊應用與AWS SDK。Frontend以獨立映像提供同源proxy。

Backend `PORT` 預設8080。`TRUSTFORGE_PUBLIC_ORIGIN` 必須設定為前端的精確HTTPS origin（無尾端斜線或路徑）；proxy保留Origin，不能信任來自客戶端的Forwarded header來繞過檢查。CLI的無Origin請求仍可使用。DSN只由部署的SecretRef供repository讀取，不寫入映像、CLI、前端bundle或一般日誌。

Web 容器的 `BACKEND_URL` 使用私有 API 的 Cloud Run 服務 HTTPS origin（無尾端斜線或路徑）。部署使用專用 Web service account，僅對該 API 服務授予 Cloud Run Invoker。Web 以該帳號向 Cloud Run metadata 取得短效 ID token，audience 為 API origin。公開的 Web 只代理上述四個 API 操作，CLI 也以 Web HTTPS origin 呼叫。部署後從 Web 和 CLI 驗證手動流程，並確認未授權的直接 API 請求被拒絕。[Cloud Run 服務間認證](https://docs.cloud.google.com/run/docs/authenticating/service-to-service)

API缺少DB設定、DB中斷、schema未就緒或commit失敗均fail closed，**不fallback SQLite／JSONL／記憶體**。API與CLI不可使用owner角色；DB建庫、三層權限與migration不由此入口執行。

首版公開准入固定上限：整個DB最多1000筆、每分鐘最多30筆，每筆JSON最多256KiB；以同一PostgreSQL交易中的advisory lock序列化跨instance的准入。達上限回429，不自動刪除舊資料或擴容。這是有界手動驗證服務，不是無限儲存。啟動亦拒絕app擁有DB／schema／table或繼承其owner角色，拒絕CREATE／TEMP及高權旗標；仍須正式DB驗收證實三層負向權限。

結果同時保存scoring policy預設權重／來源信譽／時效快照及服務版本；`kernel_version`代表核心契約版本，不代表市場預測模型。來源別名先正規化，同一原來源不計入獨立佐證。

## 發布前驗收（尚待執行，不是上線證據）

1. 經正式授權與備份驗還原，確認共用PostgreSQL instance內的獨立DB與owner/app/readonly分離。
2. API/CLI同一輸入評分一致；commit成功後讀回，換instance後仍能取得結果。
3. DB斷線回503、app拒DDL、readonly拒寫、跨DB拒絕。
4. 真實桌面／手機檢查輸入、錯誤、結果、限制標示；啟動與操作都不呼叫LLM或啟動背景工作。
5. 原生GCP入口驗證後才切DNS/TLS；保留舊AWS資料與回退點。依repo正常三分支與審查gate發布。
