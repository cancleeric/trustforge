# Agent Platform 版號、相容性矩陣與回退手冊（Phase 6 / Extraction Gate 6）

> 對應 Issue：#1444
> 依據：[`AGENT-PLATFORM-EXTRACTION-FEASIBILITY-2026-07-22.md`](./AGENT-PLATFORM-EXTRACTION-FEASIBILITY-2026-07-22.md) § "Revised extraction gate"（Gate 6）與 § "Feasibility decision"
> 可執行契約測試：`tests/test_agent_platform_versioning.py`
> 公共 API 表面快照：`tests/fixtures/agent_platform/kit_contract_surface_v1.json`

## 0. 權威性原則（Authority Invariant）

**在 Extraction Gate 1–6 全部通過之前，TrustForge 仍是唯一的 source implementation；
Brain Cloud 只是 target，尚未具備權威性（not authoritative）。**

- 本階段只在 monorepo 內建立版號、相容性契約與回退機制，**不發布套件、不拆分 repo、
  不變更生產部署流程、不啟用 GitHub Actions production deployment**。
- 任何 runtime 切換都必須可逆；無法通過回退演練或狀態對帳時，禁止切往 Brain Cloud。

---

## 1. Kit 版號機制（獨立於 App 版號）

`agent-platform-kit` 的契約版號**獨立於** TrustForge 應用程式版號，定義於
`src/agent_platform_kit/_version.py`，並由 `agent_platform_kit/__init__.py` 公開匯出
`VERSION`、`__version__`、`CONTRACT_MAJOR`、`parse_semver`、`is_version_compatible`、
`is_contract_compatible`。

| 項目 | `trustforge-app` / `trustforge-core` | `agent-platform-kit` |
|---|---|---|
| 版號來源 | App：`src/trustforge/_version.py`（目前 `0.29.0`）；Core：`src/trustforge_core/contracts.py` | `src/agent_platform_kit/_version.py`（`VERSION = "1.0.0"`） |
| 契約主版號 | 正式核心入口 `trustforge_core.run_kernel()`：`KERNEL_CONTRACT_VERSION = "2.2.0"`、`KERNEL_RESOLUTION_VERSION = "1.0.0"`（`trustforge.trust.kernel` 的 `"1.0.0"` 僅為 legacy facade） | `CONTRACT_MAJOR = 1` |
| 版號推進工具 | App：`scripts/release_version.py`（綁定 `v*` tag、前端 npm、CHANGELOG）；Core：隨核心契約變更獨立升版 | 手動依本文件 SemVer 規則推進，**不隨 app release 自動變更** |
| 發布狀態 | 應用程式持續交付 | Monorepo 內部契約；G5 第二消費者驗證前不得對外發布 |

### 1.1 常數定義（`agent_platform_kit/_version.py`）

```python
VERSION = "1.0.0"
CONTRACT_MAJOR = 1
COMPATIBILITY_WINDOW_MINORS = 1
CONTRACT_SURFACE_SCHEMA = "agent-platform-kit/contract-surface/v1"
```

### 1.2 SemVer 變更分級規則

版號格式為嚴格 `MAJOR.MINOR.PATCH`：**允許前後空白**（`.strip()`）；不接受 `v` 前綴、
前導零、pre-release 後綴、build metadata（`+...`）或非 ASCII 數字（如全形／阿拉伯數字）。
`parse_semver()` 對格式錯誤直接拋出 `ValueError`，避免錯誤規格被靜默放行。

| 級別 | 判定條件（由 `classify_surface_change()` 強制） | 範例 |
|---|---|---|
| **MAJOR**（`X+1.0.0`） | 任何破壞向後相容的公共契約變更 | 移除/重新命名 `__all__` 匯出；移除 dataclass 欄位；新增**無預設值**的必填欄位或必填參數；變更型別註記或既有預設值；插入 positional 參數（含在 `*args` 前插入）或調整順序；移除常數或 `Literal` 成員；**為既有 `Protocol` 新增方法、新增屬性註記、為既有方法新增任何參數（含選填 kw-only）、或為 property 新增 setter**；移除 property setter；為原本無自訂 `__init__` 的類別新增含必填參數的 `__init__`；移除 `**kwargs` / `*args` |
| **MINOR**（`X.Y+1.0`） | 同一 `CONTRACT_MAJOR` 內向後相容的新增 | 新增 Protocol / DTO / 函式匯出；在 dataclass 尾端新增**有預設值**的選填欄位；為**一般具體函式／方法**（非 Protocol）新增具預設值的參數；為具體類別新增全選填 `__init__` 或 property setter；在具體基類新增具實作的方法；新增 `Literal` 成員（消費者須能忽略未知值） |
| **PATCH**（`X.Y.Z+1`） | 公共表面零差異的內部修正 | 實作 bug fix、效能改善、私有（`_` 前綴）輔助方法調整、文件字串更新 |

> **Protocol 演進紀律**：若需為既有 Protocol 增加能力（方法、屬性註記或方法參數），
> 請新增獨立 Protocol（例如 `StreamingModelProvider`）或以 MAJOR 版號升級；
> 新呼叫端若傳入新增參數，舊實作會直接拋出 `TypeError`，絕不可視為選填相容。

---

## 2. 公共 API 表面鎖定（Contract Surface Lock）

`tests/fixtures/agent_platform/kit_contract_surface_v1.json` 以「每個公共符號一行」的
確定性 JSON 鎖定 `agent_platform_kit.__all__`（共 85 個匯出，含版本判定函式）：

- **dataclass**：`frozen`、欄位名稱、型別註記、是否必填、`init`、`kw_only`、預設值與 `default_factory`（支援 `functools.partial` 等無 `__qualname__` 工廠）。
- **Protocol / 類別 / 例外**：繼承基底、`runtime_checkable`、`own_init`（是否有自訂建構子）、
  類別註記（以 `inspect.get_annotations(..., format=Format.FORWARDREF)` 相容 Python 3.14 PEP 649，
  泛型／聯合／`Literal` 保留完整結構不塌縮）、類別屬性、`__init__` 與所有公共方法簽名
  （含 `__call__` / `__enter__` / `__exit__` / `__iter__` / `__getitem__` 等公共協定 dunder 白名單；
  參數名稱、kind、型別、預設值、回傳型別）及 property 型別與 `writable`。
- **函式**：完整參數與回傳簽名（含向後相容保留的參數）。
- **`Literal` 型別別名與常數**：完整取值集合；`Mapping` 預設值遞迴排序序列化。

### 2.1 變更與快照更新流程

1. 修改 kit 後執行 `tests/test_agent_platform_versioning.py`。
2. 若判定為 `minor`：將 `VERSION` 的 MINOR +1、PATCH 歸零，並重新產生同一份 `v{CONTRACT_MAJOR}` 快照。
3. 若判定為 `patch`（公共表面零差異）：將 `VERSION` 的 PATCH +1，並**重新產生快照以更新 `baseline_version`**。
4. 若判定為 `major`：將 `VERSION` 升為 `{N+1}.0.0`、`CONTRACT_MAJOR` 改為 `N+1`，並同步更新
   `CONTRACT_SURFACE_SCHEMA = "agent-platform-kit/contract-surface/v{N+1}"`，
   **新建** `kit_contract_surface_v{N+1}.json`，保留舊版快照以供舊消費者驗證，
   並在 PR 中提出消費者遷移與回退計畫。
5. 重新產生快照指令（於 repo 根目錄）：

```bash
PYTHONPATH=src:. .venv/bin/python -c "
from pathlib import Path
from tests.test_agent_platform_versioning import extract_public_surface, render_contract_surface_fixture
import agent_platform_kit as kit
Path(f'tests/fixtures/agent_platform/kit_contract_surface_v{kit.CONTRACT_MAJOR}.json').write_text(
    render_contract_surface_fixture(extract_public_surface(), baseline_version=kit.VERSION),
    encoding='utf-8',
)
"
```

---

## 3. 相容窗口與相容性測試矩陣（Compatibility Matrix）

### 3.1 Kit 版本相容窗口

- `CONTRACT_MAJOR` 必須完全相等（`is_contract_compatible()`，拒絕 `bool` / `0` / 字串）。
- `>= 1.0.0`：當消費者要求 `required`、實際安裝 `actual` 時，須滿足：
  1. `actual >= required`（kit 不得比消費者要求的版本更舊）；
  2. `actual.minor - required.minor <= COMPATIBILITY_WINDOW_MINORS`（目前為 `1`，即支援當前 minor `N` 與前一個 minor `N-1`）。
- `0.x`（1.0 前的開發期）：僅**完全相同**的版號相容。

**Kit 相容窗口矩陣**（由 `test_compatibility_matrix_documented_in_runbook_matches_code` 逐列驗證）：

| Consumer 要求 (`required`) | 實際 Kit (`actual`) | 相容 |
|---|---|---|
| `1.0.0` | `1.0.0` | Yes |
| `1.0.0` | `1.0.5` | Yes |
| `1.0.0` | `1.1.0` | Yes |
| `1.0.0` | `1.2.0` | No |
| `1.1.0` | `1.2.0` | Yes |
| `1.1.0` | `1.0.9` | No |
| `1.0.0` | `2.0.0` | No |

### 3.2 Kit × App × Core 契約相容矩陣

| `agent-platform-kit` | `trustforge-app` | `KERNEL_CONTRACT_VERSION` / `KERNEL_RESOLUTION_VERSION` | App shim 層 | 狀態 |
|---|---|---|---|---|
| `1.0.x`（contract v1） | `>= 0.29.0, < 1.0.0`（含 #1445 / #1446 / #1447） | `"2.2.0"` / `"1.0.0"` | `ports`、`execution_event_log`、`quota`、`upgrade_state_machine`、`budget_guard`、`upgrade_control`、`skills`、`policy.compiler` | 目前基線（in-monorepo） |
| `1.(N+1).0`（未來 additive minor） | `>= 0.29.0, < 1.0.0` | `"2.2.0"` / `"1.0.0"`（或向後相容的核心版號） | 同上；舊 app 可繼續使用，新 app 可使用新增契約 | 須通過 v1 表面測試與本矩陣 |
| `2.0.0`（未來 breaking major） | 需明確遷移的 app 版本 | 依 core 獨立版號 | 需同步遷移 shim 與 adapter | 禁止與 v1 混用；需雙版本並存或原子切換 |

> Kit 與 `trustforge-core` **互不依賴**（由 `tests/test_import_boundaries.py` 強制）。
> Core 正式入口 `trustforge_core.run_kernel()` 的契約版號為
> **`KERNEL_CONTRACT_VERSION = "2.2.0"`** 與 **`KERNEL_RESOLUTION_VERSION = "1.0.0"`**
> （定義於 `trustforge_core.contracts`；`trustforge.trust.kernel` 的 `"1.0.0"` 僅為
> Phase-1 legacy facade，**不是**正式核心契約版號）。
> 切換前後由 composition root 直接讀取 `trustforge_core.contracts` 常數核對（無需載入
> 重型 app），並以 `require_supported_contract_version()` 驗證：版號不符時 **fail closed**
> 拒絕切往 Brain Cloud；若切換後發現 app 與 core artifact 版號不一致，則以既有 release
> artifact A/B（`deployment_control` rollback-a）整包回退至前一組 app+core artifact，
> 禁止單獨降版 core 或放行舊版 facade 契約。

### 3.3 App Re-export Shim 一致性矩陣

以下 shim 的每個 re-export 符號都由測試斷言 `app_obj is kit_obj`，且簽名／欄位快照完全一致：

| App 模組 | Kit 子模組 | Re-export 符號數 | 留在 App 的產品契約（不進 kit） |
|---|---|---|---|
| `trustforge.ports` | `agent_platform_kit.ports` | 22 | `LLMProvider`（含 `classify_stance` 的舊版橋接）、`StanceClassifier`、`SourceProvider`、`CacheProvider`、`BudgetProvider`、`ProviderSet`、Bedrock/AgentCore adapters、`resolve_providers()` |
| `trustforge.ports` | `agent_platform_kit.security` | 6 | Web/API/role 授權規則 |
| `trustforge.execution_event_log` | `agent_platform_kit.events` | 10 | `HermesEventProjector`、`PUBLIC_EVENT_FIELDS`、`to_public_events` |
| `trustforge.quota` | `agent_platform_kit.budget` | 10 | 產品請求模式與路由配額鍵 |
| `trustforge.budget_guard` | `agent_platform_kit.budget` | 5 | `BedrockPricingAdapter`、`PRICING` 定價表、每日成本上限 |
| `trustforge.upgrade_state_machine` | `agent_platform_kit.upgrade` | 8 | 操作員授權與 durable queue |
| `trustforge.upgrade_control` | `agent_platform_kit.upgrade` | 3 | `TRUSTFORGE_MODULE_CATALOG`、Hermes 控制台投影 |
| `trustforge.skills` | `agent_platform_kit.skill` | 2 | `TRUSTFORGE_SKILL_CATALOG`（五個 outer families）與守衛規則 |
| `trustforge.policy.compiler` | `agent_platform_kit.policy` | 1 | `FAMILY_SCHEMA` 與 `check_artifact` fail-closed guard |

**特別注意**：`trustforge.ports.AgentRuntimeProvider is kit.AgentRuntime`；
但 `trustforge.ports.LLMProvider is not kit.LLMProvider`（前者為 app 舊版雙參數
`complete(system, prompt)` 加 stance 分類，後者為 Phase 1 單輪文字補全協定）。

### 3.4 第二消費者最小契約證明（Second-Consumer Proof）

`test_second_consumer_minimal_contract_runs_without_trustforge_or_core` 在獨立子行程中
透過 `sys.meta_path` **硬性阻擋** `trustforge` 與 `trustforge_core` 的任何 import，
以通用營運／頻道發布情境驗證八項最小契約：

1. `compile_typed_policy`（消費者自備 dataclass schema；`approved=False` 與缺 guard 均拒絕）；
2. `SkillCatalog.validate_artifact` / `CatalogSkillRegistry`（已知免核准、已知需核准與未知 skill 預設 `requires_approval=True` 對照）；
3. `evaluate_security_decision` / `redact_policy_context`（例外 fail-closed 為 `deny`）；
4. `FakeQuotaReservationProvider` / `StaticProviderPricing`；
5. `BaseModelProvider.structured_output` / `usage` 與 `AgentRuntime` session/run/tool/trace；
6. `SourceConnector.fetch` envelope 實際呼叫與 `ExecutionEventLog` 扁平 JSONL + 秘密遮罩；
7. Upgrade 生命週期 `draft → llm_reviewed → sandbox_passed → approved → activated → rolled_back` 及非法轉移拒絕；
8. `IdempotencyStore` 結構型 Protocol 冪等寫入檢查。

---

## 4. Rollback Plan：從 Brain Cloud Runtime 回退至 In-App Runtime

### 4.1 切換邊界（Composition Root Injection）

所有 runtime 選擇只允許發生在 **composition root**（`trustforge/ports.py::resolve_providers()`、
`trustforge/composition_root.py::AppContext`、`trustforge/backend_registry.py`）：

- 上游 orchestrator、pipeline、`trustforge-core` 只依賴 kit ports
  （`AgentRuntime`、`ModelProvider`、`QuotaReservationProvider`、`ProviderPricing`、
  `SecurityDecisionProvider`、`EventProjector`、`SkillRegistry`、`PolicyResolver`、
  `ModuleCatalog`、`IdempotencyStore`），**不感知**底層是 in-app 還是 Brain Cloud。
- 回退 = 在 composition root 將 Brain Cloud adapter 換回 in-app adapter
  （例如 `NullAgentRuntime` / `AgentCoreRuntime`、本地 `ExecutionEventLog`、
  本地 quota/security adapter），**不需要修改任何領域程式碼或 DB schema**。

### 4.2 Feature Flag 與 Fail-Closed 優先序

Phase 5（#1443）接入 Brain Cloud adapter 時，composition root 必須實作下列旗標契約
（本階段不改動 orchestrator，僅以 `test_rollback_from_remote_runtime_to_in_app_preserves_state_and_events`
鎖定切換與 fail-closed 行為）：

| 設定 | 取值 | 預設 | 說明 |
|---|---|---|---|
| `TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK` | `1` / 未設定 | 未設定 | **緊急熔斷開關（kill switch）**；設為 `1` 時無條件強制 `in_app`（覆蓋顯式 remote 注入） |
| `TRUSTFORGE_AGENT_RUNTIME_BACKEND` | `in_app` / `brain_cloud` | `in_app` | Runtime 後端選擇；任何未知字串視為 `in_app` |
| `TRUSTFORGE_RUNTIME_MODE` | `offline` / `live` / `staging` | `offline` | 既有 `AppContext.from_env()`；未知值 fail-safe 落回 `offline` |
| `backend_registry` | `builtin` / `agentcore` | `builtin` | 既有模組後端註冊表；檔案遺失/損毀回 `builtin`，拒絕寫入未知 provider |

**解析優先序（由高至低）**：

1. `TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK=1` → 強制 `in_app`（**最高優先，覆蓋顯式 remote 注入**）。
2. 程式碼顯式注入（`resolve_providers(runtime=...)`）。
3. `TRUSTFORGE_AGENT_RUNTIME_BACKEND=brain_cloud` **且**通過前置檢查：
   kit `is_contract_compatible()` 相符、`trustforge_core.contracts` 的
   `KERNEL_CONTRACT_VERSION == "2.2.0"` 與 `KERNEL_RESOLUTION_VERSION == "1.0.0"` 相符、
   Brain Cloud endpoint/憑證就緒、遠端健康檢查通過。
4. 其他情況（含缺設定、未知字串、遠端不健康、kit/kernel 契約版號不符）→ **fail closed 落回 `in_app`**；
   若 in-app live 依賴亦不可用，則落入 `offline` / `NullAgentRuntime`，絕不繞過
   budget、security 或 idempotency 閘門；若本地 app+core artifact 版號亦不一致，
   拒絕上線並以 release artifact A/B 回退至已知一致的前一版組合。

### 4.3 資料與狀態相容性檢查（Data / State Compatibility）

| 狀態類別 | 相容性保證 | 回退時處理 |
|---|---|---|
| **In-flight runs / sessions** | `RuntimeSession.session_id` 與 `RuntimeRun.run_id` 為 opaque handle，不假設可跨 runtime 恢復 | 先停止新的 Brain Cloud 流量；對進行中的遠端 run 呼叫 `cancel_run()`；在 in-app runtime 建立新 run 並記錄 `resumed_from` lineage，禁止盲目續跑遠端 session |
| **Execution events** | 雙邊共用 `ExecutionEventLog.to_jsonl()` 扁平五欄位 `{ts, elapsed_sec, tool, params, summary}`；`run_id` 關聯載體為各 runtime 依 `run_id` 分檔的事件檔／run manifest，且每筆 JSONL `params` 顯式攜帶 `run_id`（續跑步驟另帶 `resumed_from`） | 切換前 flush 遠端緩衝事件；經 `redact_secrets` 與 app `EventProjector` 投影；以 `params.run_id` / `params.resumed_from` 串接切換前後 lineage |
| **Quota / Budget** | `start_run` **之前**先 reserve；`MicrosReservation` 僅允許 `0 <= actual <= reserved` 結算；`released`/`settled` 不可重複結算 | 對 `uncertain` reservation 依實際結果分流：已完成且實耗明確者 `settle(0 <= actual <= reserved)`；已取消或狀態不明者 `release`；回退後須為 0 筆未決 uncertain |
| **Idempotency** | `IdempotencyStore.put_if_absent` 跨切換保持冪等鍵 | 重跑任務沿用原冪等鍵，防止重複扣款或重複副作用 |
| **Skill / Policy / Module 狀態** | Catalog 與 schema 由 app 注入，artifact 以內容雜湊定址 | 直接沿用 app 內 active/approved revision；升級狀態機以 `rollback_transition("activated") → "rolled_back"` 記錄，不竄改歷史 |
| **資料庫** | Runtime 切換不涉及任何資料表結構 | **禁止**在回退流程執行 DB schema 變更或 migration |

### 4.4 Rollback Gates（觸發、SOP 與驗收 SLO）

**Gate R0 — 切換前置閘門（未通過禁止啟用 Brain Cloud）**：
- `tests/test_agent_platform_versioning.py` 全綠（表面鎖定、shim 一致性、核心版號對帳、第二消費者契約、回退契約）。
- G1–G5 已通過；`eye breaking-changes --from origin/develop --to HEAD --severity critical` 無未處理的 critical 項。
- 已在 hermetic 環境完成**涵蓋 §4.4 六步 SOP 的 runtime 切換回退演練**並留存證據。
  （註：既有 `scripts/run_rollback_drill.py` 為 release-router A/B 演練，本計畫僅借用其
  300s/30s SLO 數值基準，**不能取代** Brain Cloud ↔ in-app runtime 切換演練。）

**自動／手動觸發條件（任一成立即回退）**：
1. Brain Cloud 健康檢查連續失敗或 5xx/逾時率超過 canary 閾值。
2. 偵測到 kit `CONTRACT_MAJOR`、shim 簽名，或核心 `KERNEL_CONTRACT_VERSION` / `KERNEL_RESOLUTION_VERSION` 不一致。
3. Quota / Security backend 進入 `uncertain` 或持續 fail-closed 拒絕。
4. 操作員下達緊急停止（設定 `TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK=1`）。

**六步回退 SOP**：
1. **熔斷**：設定 `TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK=1`，停止新的 Brain Cloud run 進件。
2. **排空／取消**：對進行中的遠端 run 執行 `cancel_run()`，記錄已取消與待重跑的 `run_id` 清單。
3. **對帳**：結算或釋放所有 `reserved` / `uncertain` quota reservation；確認冪等鍵狀態。
4. **事件落盤**：flush 遠端事件至共用 JSONL 契約並完成秘密遮罩。
5. **切回**：將 `TRUSTFORGE_AGENT_RUNTIME_BACKEND` 設為 `in_app`，由 composition root 重新解析為 in-app adapters，以原冪等鍵重跑必要任務。
6. **驗證**：檢查 resolved provider 身分、健康端點、事件連續性與成本帳本。

**驗收 SLO（數值基準借用 `scripts/run_rollback_drill.py` 的 300s/30s 門檻）**：
- 回退狀態收斂時間 **≤ 300 秒**；in-app runtime 健康恢復 **≤ 30 秒**。
- 切回後 Brain Cloud 新增 run 數 **= 0**；未決 uncertain reservation **= 0**。
- JSONL 事件五欄位 schema 完全一致、無未遮罩秘密、無事件遺失；确定性核心輸出零漂移。

---

## 5. Migration Runbook（分階段遷移手冊）

| 階段 | 前置 Gate | 動作 | 驗證與回退點 |
|---|---|---|---|
| **Stage 0：Monorepo 邊界與解耦** | G1–G3 | 建立三包邊界、provider 解析接線、通用契約去領域化 | `test_import_boundaries.py`、`test_provider_runtime_wiring_1446.py`、`test_domain_decoupling_1447.py`；全部留在 app 內，無需回退 |
| **Stage 1：版號與回退契約鎖定（本 PR）** | G1–G3 | 建立 `_version.py`、v1 表面快照、相容矩陣、shim 一致性、第二消費者契約與回退契約測試 | `test_agent_platform_versioning.py`；隨時可還原 commit，不影響生產路徑 |
| **Stage 2：Kernel 獨佔入口 + Brain Cloud / Gyre 驗證** | G4（#1442）、G5（#1443） | `run_kernel()` 成為唯一 core 入口；Brain Cloud adapter 以影子／canary 模式接在 composition root 之後，Gyre 以真實消費者身分跑同一套契約測試 | PIT / golden vectors 比對；未通過前旗標維持 `in_app` |
| **Stage 3：受控切換評估** | G1–G6 全數通過 + 明確人工授權 | 先跑 hermetic 回退演練並簽發 gate receipt，再依 canary → 全量節奏切換； kit 套件發布或 repo 搬遷須另案核准 | 觸發 §4.4 任一條件即執行六步回退 SOP；TrustForge 保留隨時接管的 in-app runtime |
| **Stage 4：權威轉移（未來）** | Stage 3 穩定運行且審計通過 | 才評估將 Brain Cloud 設為 authoritative runtime | 即使轉移後，仍須保留 ≥ `COMPATIBILITY_WINDOW_MINORS` 的 in-app 回退能力 |

---

## 6. 本階段自檢指令

```bash
PYTHONPATH=src:. .venv/bin/python -m pytest -o addopts="" --no-cov tests/test_agent_platform_versioning.py
PYTHONPATH=src:. .venv/bin/python -m pytest -o addopts="" -n 4 -q
PYTHONPATH=src:. .venv/bin/python scripts/scan_source_stubs.py
PYTHONPATH=src:. .venv/bin/python scripts/check_data_contracts.py
PYTHONPATH=src:. .venv/bin/python scripts/check_package_boundaries.py
git diff --check
eye breaking-changes --from origin/develop --to HEAD --severity critical
```
