# 使用自己的 API key 進行 LLM 解讀

適用版本：v0.29.5。支援 DeepSeek、OpenAI、OpenRouter；模型清單由該次供應商回應探索，不內建固定型號或價格。這是獨立同步解讀，不能取代正式分析、正式執行權限或信任評分。

## 使用方式

在 Hermes 左側選單開啟「LLM 解讀」，或進入設定的 API 分頁。只有操作者明確啟用 BYOK 後才顯示金鑰輸入欄位。

選擇供應商、輸入自己的 key，再主動按「驗證金鑰並載入模型」。選好模型後可按「測試連線（不生成）」。這兩項只檢查 authenticated metadata；不保證餘額、聊天能力、生成權限或未來可用性。OpenRouter 先驗證 `/api/v1/key`，其公開 catalog 本身不證明 key 有效；OpenAI catalog 也可能包含無法聊天的模型。

輸入問題，可選擇附上目前頁面已有的公開證據摘錄。沒有證據也可問一般問題；不會因此擷取新資料。摘錄來自使用者頁面，是未另行核實的 user-supplied input，不是伺服器已認證的權威證據。

每次生成前都需勾選同意：問題與選定摘錄將送至所選第三方，費用由自己的 key 帳號負擔。OpenRouter 可能轉交下游供應商。按「送出一次解讀」只送一次 completion，最多 1,024 output tokens；不自動重試或改用另一模型／供應商。取消或逾時可能仍產生費用，重新送出是新的付費動作。用量未知會明示未知，不填零。

回覆以不可信純文字顯示，不執行 HTML、不跟隨連結、不執行工具。解讀不儲存、不加入匯出、不建立 job／operation／正式 receipt，不改寫信任分數、正式報告或 worker 狀態。正式分析的權限缺失仍會阻擋正式執行；BYOK 成功不表示正式分析已完成。

## 金鑰生命週期

瀏覽器輸入的金鑰僅存在目前元件記憶體及單次請求；不寫入檔案、DB、queue、環境變數、URL、localStorage、sessionStorage、IndexedDB、報告、快取或遙測。刷新、導頁、關閉面板、切換供應商或清除會解除引用並取消舊請求；晚到的舊回應不能更新新設定。編輯 key／模型／問題／摘錄會撤銷當次同意。單機安裝者金鑰是下面明列的 development-only 例外，不是瀏覽器輸入流程。

Python／JavaScript 字串無法保證物理記憶體覆寫。此承諾是縮短引用生命週期、不持久化及不回顯。請勿把 key 貼入問題或證據摘錄。

## 單機安裝者金鑰（development only）

單機 local deployment 可由安裝者準備一個供應商金鑰，儲存在**加密 SQLite**：AES-256-GCM，DB 與 32-byte KEK 檔都是 0600，KEK 不在 DB 內。API 只回報 `installer_key.available/provider`，不回傳金鑰；back end 僅在 `TRUSTFORGE_ENV=development` 使用它。它不是多租戶儲存，也不能作為正式分析 key。

需要 `TRUSTFORGE_BYOK_INSTALLER_DB` 與 `TRUSTFORGE_BYOK_INSTALLER_KEK_FILE` 指向 local 私有路徑，且 `TRUSTFORGE_ENV=development`。設定、更換或清除（金鑰由隱藏輸入讀取，不出現在 argv 或輸出）：

```bash
python scripts/set_byok_installer_key.py deepseek
python scripts/set_byok_installer_key.py --clear
```

`local-deploy` 會重建本機 web 的 launchd env；DB/KEK、formal-env 與 BYOK 設定必須在部署後重套，否則金鑰雖存在但 API 會回 `installer_key.available=false`。不要把金鑰值放進 shell history、檔案、Wiki、memory、Skill 或 Git；測試只用 synthetic key。

### 與使用者自己的 key 模式共存

當 development 的 installer key 可用時，BYOK 面板預設使用 installer mode（provider 鎖定在 installer provider、沒有手動 key 欄）。面板另提供明確的「使用自己的 API key」切換：切到該模式後可選 DeepSeek／OpenAI／OpenRouter 並輸入當次 key，請求才帶使用者自己的 key；切回 installer mode 會清除頁面上的 key、models、model、consent 與 result。這是 **per-request** 隔離，不是每位使用者永久儲存的 multi-tenant key store。

## 操作者政策與 HTTP 邊界

`TRUSTFORGE_BYOK_ENABLED=1` 加上完整有效的 `TRUSTFORGE_BYOK_ALLOWED_ORIGINS` 才啟用；缺值、壞值、OFF 或讀取失敗一律停用。允許清單是逗號分隔的精確 Origin（scheme、host、port）；不能使用 wildcard、credentials、path、query、fragment。HTTP 僅限 loopback 開發，其餘使用 HTTPS。HTTP 請求的 TCP peer 也必須是 loopback；HTTPS 必須為實際 TLS socket，或受控 managed ingress 同時設既有 `TRUSTFORGE_TRUST_PROXY=1` 與 `TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1`、並傳入唯一且精確的 `X-Forwarded-Proto: https`。缺旗標、重複／混合協定都拒絕。不得從請求 Host／forwarded host 猜測可信 Origin。這兩個設定不含秘密，也不改變公司 Bedrock cap 或正式分析 guards。

| 端點 | 契約 |
| --- | --- |
| `GET /api/byok/providers` | 靜態三通道 registry、當前政策及限制；零 provider call，不收 key。 |
| `POST /api/byok/models` | JSON `{provider}`；authenticated metadata discovery。 |
| `POST /api/byok/test` | JSON `{provider,model}`；authenticated metadata，無生成。 |
| `POST /api/byok/narrative` | JSON `{provider,model,question,confirm_paid:true,evidence_context?}`；一次自付生成。 |

三個 POST 必須有單一 `X-TrustForge-Provider-Key`、單一精確允許 Origin、`Content-Type: application/json` 與明確 Content-Length；拒絕 query、未知欄位、重複 JSON/header、CRLF／control key、NaN 與錯誤型別。key ≤4,096 ASCII bytes，body ≤64 KiB，問題 ≤2,000 字；摘錄最多20段、每段 claim ≤1,000字，總 context ≤12,000字。

固定出站目的地僅 `https://api.deepseek.com`、`https://api.openai.com`、`https://openrouter.ai` 的指定 models/key/chat 路徑。沒有自訂 URL、ambient proxy、環境 fallback key、redirect 或 retry。DeepSeek 生成明確關閉 thinking；OpenAI 使用 `max_completion_tokens`；OpenRouter 固定 model 並關閉 provider fallback，拒絕 auto routing／online model modifier。

單 process 同時最多兩個 BYOK 外送操作；面板最多一個。總 deadline 30秒（含 body/header 慢讀），connect最多5秒，metadata response ≤1 MiB／500筆、completion response ≤256 KiB。系統 DNS 解析無法由 Python 硬中斷；獨立 resolver worker 僅持有官方 hostname 與非秘密 result queue，不持有 key、prompt 或 HTTP connection。DNS 最多等待5秒且服從總 deadline，逾時主請求即可退出；尚未退出的 resolver 保留獨立名額（最多2個）直到退出，晚到的解析結果不建立連線或送出 credential。此時服務可能暫時忙碌，不會擴張背景解析工作。process-local cap 不代表跨實例配額；多實例部署前須另行設計共享限流。本版不宣稱 authenticated per-user quota。

回應 no-store、不開 CORS、不轉送原始 provider body／exception。回應任何欄位含本次 key、明定 URL/base64/JSON 編碼或常見 secret pattern 即拒絕整份內容。此防線不能辨識所有任意轉碼。反向代理僅三個精確 POST 轉送 key，其他 API 一律剝除；不得在代理、APM、trace 收錄此 header 或請求內容。無法確認日誌遮蔽的部署維持停用。

## 驗證狀態

來源、mock 驗測、真實供應商驗收與正式分析能力分開記錄。開發測試只用 synthetic key 與 fake transport。三通道真實認證、餘額、模型生成、計費與部署日誌遮蔽均需使用者日後於已核准 runtime 自行輸入 key 驗收；開發代理不取用真 key、不執行付費呼叫。本輪 runtime 啟用與生產發布不在此來源實作範圍。
