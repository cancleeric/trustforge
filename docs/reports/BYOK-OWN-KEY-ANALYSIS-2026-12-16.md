# BYOK：使用者自行選擇與輸入 API key 的缺口分析（2026-12-16）

Base: local main `9a6c38cee2d210415da3615b90aded0f24e92d6f`（0.30.1）。本分析僅處理本機可驗收範圍；production 未改動。

## 結論

**目前沒有達到「每位使用者可在 UI 自己選 provider、自己輸入自己的 API key」的完整狀態。**

- 瀏覽器 **per-request BYOK**（DeepSeek / OpenAI / OpenRouter、當次記憶體 key、models/test/narrative）功能已在程式碼中。
- 但本機目前有 installer key（`deepseek`），`ByokPanel` 因此鎖定 provider 並隱藏手動 key 欄；實際操作是使用安裝者金鑰，不是使用者自填。
- Per-user／multi-tenant 的 key 儲存也需要另外的身分、加密與隔離設計；目前沒有實作，#16 仍 open。

根因不是 provider transport 不見，而是 **UI 的 installer mode 與原有使用者輸入模式沒有共存切換**；其次才是「跨使用者永久保存各自 key」尚未設計。

## 目前實作證據

### 1. 前端：installer key 會遮住使用者輸入模式

- `ByokPanel.tsx:24`：`installerUsable` 只在 provider 等於 installer provider 且沒有手動 key 時成立。
- `ByokPanel.tsx:88`：provider `<select>` 在 `installerProvider` 存在時 `disabled`。
- `ByokPanel.tsx:92`：有 installer provider 時只顯示「使用安裝伺服器的金鑰」提示，不渲染 key `<input type="password">`。
- `ByokPanel.tsx:104`：清除按鈕在 installer 模式只清除本頁解讀，不清除安裝者金鑰。
- `ByokPanel.test.tsx:242-263`：現有測試明確驗證 installer 模式下 provider 被鎖定、沒有 key 欄、且 `/models` 請求不帶 `X-TrustForge-Provider-Key`。

### 2. 後端：per-request key 與 installer fallback 已有優先順序

- `byok_http.py:60-90`：有 `X-TrustForge-Provider-Key` 時使用該當次 key；只有在沒有該 header 時才呼叫 `installer_key_for(provider)`。
- 因此，**Option B 不必改資料庫或 provider transport**；只需要讓 UI 能明確切換到自己的 key 模式，並在該模式下把當次 key header 送出。
- 目前 `byok` metadata 在 local 回報 `enabled=true`、`installer_key.available=true`、`provider=deepseek`；這是目前 UI 被鎖定的原因。

### 3. 文件與 issue 原本的邊界

- `docs/business/trustforge-byok.md` 描述瀏覽器 key 只保存在當次元件記憶體；installer key 是 development-only 的例外。
- Gitea **#16**（user-owned LLM channels）原始 scope 是「使用者自行輸入、當次頁面／工作階段記憶體、不進 DB／localStorage／log」，與 **per-user 永久儲存** 是不同需求。#16 仍 open；目前 local 的 installer key 是先前選定的單機安裝者模式，不是 #16 的完整使用者自選模式。
- 目前 local 的 installer key 並非 per-user：同一台 local 安裝上的使用者共用它。

## 使用者目前實際看到什麼

| 模式 | Provider 選擇 | 輸入自己的 key | 實際計費／使用 key | 目前是否可用 |
|---|---|---|---|---|
| 本機目前 installer mode | 鎖定 DeepSeek | 不顯示輸入欄 | 伺服器安裝者 key | 是 |
| 瀏覽器個人 per-request 模式 | 可選三者 | 有 password 欄 | 當次 key header | 程式存在，但目前被 installer mode 隱藏 |
| 每位使用者持久保存自己的 key | 可選三者 | 有輸入／管理介面 | 各自的加密儲存 | 否，尚未設計／實作 |

## 方案比較

### A. 維持 installer-only（現狀）
- 優點：零改動；單機安裝者一把 key，最省事。
- 缺點：使用者不能選 provider、不能使用自己的 key；與本次要求不符；所有 local 使用者共用同一把。
- 結論：不採用。

### B. 保留 installer key，新增「使用自己的 API key」切換（推薦，限本機）
- 當 installer key 存在時，預設仍是 installer mode；新增清楚可見的切換。
- 切到自己的 key 模式後：
  - provider selector 可選 DeepSeek / OpenAI / OpenRouter；
  - 顯示 key 欄；
  - `/models`、`/test`、`/narrative` 使用當次 header key；
  - 不回退到 installer key、不跨 provider 換 key；
  - key 只在元件記憶體，不寫 localStorage、sessionStorage、DB、log、URL、report。
- 切回 installer mode 時，provider 重新鎖定，key 欄隱藏，送出的請求不帶 browser key header。
- 切換模式時取消 in-flight 請求，清除 key、models、model、consent、result、status；避免舊 mode 的 key 被新 mode 請求帶出。
- 後端目前已有 header 優先於 installer 的順序；實作重點是 UI 狀態機、i18n 與回歸測試。可補一個後端測試保證「有 browser key header 時不呼叫 installer_key_for」。

### C. 移除 installer key，只保留瀏覽器自填
- 優點：回到純 per-request 模式。
- 缺點：失去先前選定的單機安裝者便利性；已有 installer key 的 local 部署要改設定；不是 additive。
- 結論：不作為本輪主方案。

### D. Per-user／multi-tenancy 持久保存
- 需要登入身分、tenant／user 邊界、AES-GCM 或其他加密、KEK／Secret Manager、輪替、審計、刪除、配額與備份還原。
- 影響 DB／schema、部署環境與 production 安全模型；不是本機 24 小時內可安全完成的改動。
- 結論：另開設計 issue；production HOLD，不在本輪動工。

## 建議與範圍

**本輪採 B：本機 additive 的 per-request 自填模式，保留 installer key。**

驗收邊界：
1. installer key 存在時，預設仍是 installer mode，既有行為與測試不回歸。
2. 使用者可明確切到自己的 key mode；三個 provider 可選，key 欄可見；key 驗證規則沿用既有 `1..4096` printable ASCII。
3. installer mode 請求不帶 browser key；自己的 key mode 帶當次 key，且不會因 provider 不同而退回 installer key。
4. 模式切換與頁面關閉都取消舊請求並清除 key；不進任何 browser storage、DB、log、report、URL。
5. 不改正式分析、Trust Kernel、schema、migration 或 production。
6. 不自動進行付費 provider 呼叫；真實 provider 驗收仍需使用者提供自己的 key 或既有受控 QA 安排。

## 未完成／外部 blocker

- **Per-user／multi-tenant 儲存**：尚未設計；由 #16／後續設計 issue 追蹤。
- **Production**：所有 production 變更仍須 Eric 精確授權；本輪不改。
- **真正的外部 provider 付費驗收**：需要使用者提供自己的 key；不會為了 QA 自動花費。
- AgentCore／#863 formal LLM 路線與本案無關，不因本功能改變。

## 決策

建議核准 **Option B**，並以兩個本機工作包（實作、QA／部署）交付；Option D 只開設計 issue，不進入本輪實作。若 Eric 要的是每位使用者永久保存自己的 key，則應改以 Option D 為目標，且需先完成身分與加密設計。
