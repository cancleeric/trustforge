# BYOK 使用者自選／自填 API key — 本機開發計劃（2026-12-16）

Base: local main `9a6c38cee2d210415da3615b90aded0f24e92d6f`（0.30.1）。前置分析：[BYOK 缺口分析](../reports/BYOK-OWN-KEY-ANALYSIS-2026-12-16.md)。

## 決策與範圍

- **採用 分析報告的 Option B**：保留 installer key，新增本機「使用自己的 API key」per-request 模式；不改反 installer 預設行為。
- **只做本機**：不改 DB/schema/migration、不改正式分析、不改 Trust Kernel、不改 production、不建立或輪替真實 secret。
- **不做 per-user 持久保存**：那是 Option D／多租戶設計，另開 blocked 設計 issue；本輪不實作。
- **付費邊界**：不使用未經提供的真實 key 做自動付費呼叫；UI／API 回歸以既有 transport 測試與 synthetic key 為主。真實 provider 驗收若要跑，需 Eric 明確提供／指定 key，並保存用量與費用證據。

## 工作包

| WP | 交付 | 估時 | 真硬依賴 | 驗收 |
|---|---|---:|---|---|
| **BYOK-WP01** | 本機雙模式 UI：installer key 與「使用自己的 API key」可切換；provider select／key input／當次 header 模式接線、i18n、狀態重置與回歸測試 | 6h | 無（以 #16 為 parent epic） | installer mode 預設且不回歸；自己的 key mode 可選三 provider、可輸入／驗證 key；installer mode 不帶 browser key；自己的 key mode 不退回 installer；切換取消舊請求並清除 key／model／consent／result；key 不進 storage／log／DB／URL |
| **BYOK-WP02** | WP01 的本機 QA、full gate、local deploy 與 UI 實際驗收；保存 receipt | 4h | **BYOK-WP01（硬依賴）** | 目標測試與 production build 通過；local UI 可切換模式，installer mode 仍顯示既有模型；自己的 key mode 欄位與 header 契約正確；無 key 洩漏；local web/API 健康；不宣稱未做的 provider 付費驗收 |
| **BYOK-WP03** | Per-user／multi-tenant 金鑰持久儲存之設計評估與決策 request（不實作） | 8h | 無程式硬依賴；被產品／安全決策 blocked | 文件列出身分、租戶隔離、加密、KEK／Secret Manager、輪替、審計、刪除、配額、備份還原與 production gate；在 Eric 精確決策前不寫程式、不改 DB／secret／production |

### 相依性

```
#16 (parent epic)
  ├─ BYOK-WP01 ──> BYOK-WP02
  └─ BYOK-WP03 (decision/design; blocked, independent of WP01/02)
```

- **唯一程式硬依賴**：WP02 依賴 WP01 合併與可用 UI；其餘是 parent／排程，不登記為硬依賴。
- WP03 不阻塞本輪本機交付；不得因 WP03 未決而停在 WP01/02，也不得用 WP01 的 browser per-request 誤稱 WP03 已完成。
- 本機 UI 本輪只一條實作樹，避免 ByokPanel／i18n／tests 並行衝突。

## 安全與產品不變量

1. 三個 provider 與官方 HTTPS endpoints 維持不變；沒有自訂 Base URL、redirect、環境 fallback key 或跨 provider 換 key。
2. Installer key 只在 development；自己的 key 只在當次瀏覽器記憶體；兩者不得混用。
3. 自己的 key 出錯（401／429／timeout）時，**只能回報該次錯誤**，不得退回 installer key 或另一個 provider。
4. 切換模式／provider、頁面隱藏或卸載時要 abort in-flight request，清除 key、models、model、consent、result 與 status；晚到回應不得寫入新狀態。
5. 不在 console、log、report、URL、localStorage、sessionStorage、IndexedDB、DB 或 Snackbar 儲存或回顯 key。
6. UI 要清楚標示目前是「使用安裝者金鑰」或「使用自己的 API key」；installer key 存在時仍預設 installer mode。
7. 不改 formal run、trust scoring、正式授權或缺席的 #863 路線。

## 執行順序

1. 出版本分析與計劃到 main（已完成於本次文件提交；以 remote refs 讀回為準）。
2. 建立 Gitea issues：WP01、WP02、WP03；WP02 以原生 dependency 依賴 WP01；記錄在 #16。
3. 建立本機 Goal（只承諾 WP01/WP02；WP03 仍是 blocked design）。
4. 開始 WP01：受控 worktree／branch，先寫能揭露目前 installer-gated 行為的測試，再實作 toggle 與狀態重置。
5. WP01 正常 full pre-push gate、PR develop → main、三端 sync、local deploy；WP02 驗收後關閉。
6. WP03 只做文件／決策；沒有 Eric 的 multi-tenant／secret 授權前不實作。

## WP01 介面草案

- 在 installer key 可用時顯示模式選擇：
  - 預設 `installer`：provider 固定 installer provider；沒有 key input；請求不帶 browser key header；清除只清本頁狀態。
  - `own`：provider 可選三個；顯示 password key input；請求帶當次 key header；key 僅 component state；清除清 key 與本頁解讀。
- 切換模式是明確動作；切換時取消 active request、清 models/model/consent/result/status/key。
- UI 文案需 zh-TW／EN 雙語；不把 installer mode 說成「使用者自己的 key」。
- 後端增加回歸測試：當 installer 存在且同時有 browser key header 時，使用 header、不呼叫 installer fallback；無 header 才使用 installer。

## WP02 驗收清單

- 相關 Vitest／pytest、frontend lint／build、full pre-push gate；記錄 exact commit、指令、exit code。
- 本機部署 0.30.1 的新 release；檢查 local web API 8799 與 UI 4174。
- UI 實際觀察：
  - installer mode 仍預設，provider 鎖定，不出現 key input；
  - 切到 own-key mode 後 provider 可選、key input 可見；
  - 切回 installer mode 後 key 被清、header 不送；
  - 用 mock/transport 或 synthetic key 驗證 header 契約，無真實付費 provider 呼叫；
  - 現有 installer key 仍可載入 models（既有 provider 驗證維持可用；不列印／不快取 key）。
- 收據保存：測試、build、full gate、local deploy、local API／UI 觀察、未跑付費真 key 驗收的原因。

## 本次不做

- 每位使用者永久保存自己的 key、租戶隔離、Secret Manager、key 輪替（WP03）。
- 正式分析 LLM 路線 #863、AgentCore、formal authority、production release。
- 對 installer key 的移除或替換方案變更（現有 set/replace/clear CLI 不變）。

## Goal 草案

> 依已出版的 BYOK 分析與本計劃，先完成 BYOK-WP01 的本機雙模式（installer key 與使用者自己的 per-request key 並存），再完成 BYOK-WP02 的 full gate、本機部署與 QA；保持 installer mode 預設、key 不持久化、不啟用付費真 key 驗收；WP03 per-user／multi-tenant 設計保持 blocked；production 不改動。

## Issue 草案

- `[LOCAL][BYOK] Add own-API-key mode alongside installer key (BYOK-WP01)` — 6h；parent #16；執行中不卡外部決策。
- `[LOCAL][BYOK] Verify and deploy own-key mode locally (BYOK-WP02)` — 4h；原生硬依賴 BYOK-WP01。
- `[DESIGN][BYOK] Per-user/multi-tenant key storage decision (BYOK-WP03)` — 8h；決策 blocked，無程式硬依賴。

Issue 建立後，於 #16 補 links／狀態；若 Gitea 原生 dependency API 可用，WP02 必須讀回為依賴 WP01，且無循環。
