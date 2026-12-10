# Agent Platform 匯入邊界（Phase 1 / Extraction Gate 1）

> 對應 #1445。由 `tests/test_import_boundaries.py` 自動強制。

## 三個套件與相依方向

```
trustforge-app  (src/trustforge)        ← composition root：唯一同時知道 core 與 kit
   │  depends on ↓ ↓
   ├── trustforge-core  (src/trustforge_core)   純計算核心
   └── agent-platform-kit (src/agent_platform_kit)  通用 agent 平台介面

agent-platform-kit  ✗ 不得依賴 →  trustforge-core
trustforge-core     ✗ 不得依賴 →  agent-platform-kit
```

## 邊界規則（測試強制）

1. **trustforge-core 必須純**：不得 import AWS（boto3）、HTTP（requests/httpx）、
   DB（psycopg/sqlite3）、web（flask/fastapi）、app（trustforge）、kit（agent_platform_kit）。
2. **agent-platform-kit 不得依賴 core 或 app**，且**不得含 domain type**
   （幣種、證據／報告 schema、信任權重、agent workflow 節點、金融方向規則、部署授權）。
3. **trustforge-core 不得依賴 agent-platform-kit**（兩者互不依賴）。

## Composition root 規則

`trustforge-app`（`src/trustforge`）是**唯一**允許同時 import `trustforge-core` 與
`agent-platform-kit` 的層。具體 adapter（Bedrock、postgres cache、analysis_flow 等）
在 app 層注入 kit 定義的介面（ports/policy/skill/budget/security）。

## Phase 1 交付

- `src/agent_platform_kit/`：通用介面骨架（ports、policy、skill、budget、security），
  全部 runtime-checkable Protocol，無 domain type。
- `tests/test_import_boundaries.py`：AST 靜態掃描強制上述邊界。

## Phase 2 交付（#1446 / Extraction Gate 2）

- **`ModelProvider` vs `AgentRuntime` 分離**（`src/agent_platform_kit/ports.py`）：
  - `ModelProvider`（`BaseModelProvider`）：`complete()` / `structured_output()` /
    `usage()`，只承載文字與結構化補全及 token/cost 用量。敘事行文（Step 3）、
    限制複審（Step 4）、語意方向判定（`_direction`）只依賴此介面。
  - `AgentRuntime`（`BaseAgentRuntime` / `NullAgentRuntime`）：`start_session()` /
    `start_run()`（含 `RuntimeToolCall`）/ `cancel_run()` / `trace()`，以及
    `open_session()` / `run()` / `invoke_tool()` / `emit_trace()` 便利方法。
- **Composition root 單一接線點**（`trustforge/ports.py::resolve_providers()`）：
  - `ProviderSet` 同時攜帶 `llm`（Phase 3 前的 legacy bridge）、`model`
    （`ModelProvider`）與 `runtime`（`AgentRuntime`），三者共享同一份底層
    client/transport，確保 resolved provider identity 一致驅動所有 consumer。
  - `pipeline.run()` / `run_comparison()` 與 `agent/orchestrator.py` 不再 import
    或硬構造 `BedrockClient`；每次 run 的實際解析身分（`bedrock` / `agentcore` /
    `null`）皆記錄於 `provider.resolve` 事件。
- **AgentCore 可用适配器**：`AgentCoreLLMAdapter`、`AgentCoreModelProvider`、
  `AgentCoreRuntime`（`TRUSTFORGE_AGENTCORE=1` + `TRUSTFORGE_AGENTCORE_RUNTIME_ARN`，
  缺 ARN 時 fail-closed；測試注入 invoker/mock client，零真實 AWS 呼叫）。
- **回歸證明**：`tests/test_provider_runtime_wiring_1446.py` 驗證預設路徑與注入
  `ModelProvider` 路徑的 Report / Evidence / 成本事件 / Step log 完全一致。

## Phase 3 交付（#1447 / Extraction Gate 3）

- **通用合約零產品詞彙**：`agent_platform_kit` 不含 coin / stance / Evidence /
  Hermes / Gyre / Bedrock 等產品語意，由 `tests/test_domain_decoupling_1447.py`
  與 `tests/test_import_boundaries.py` 自動強制。
- **七項 domain decoupling**（kit 通用機制 ← app 注入實作）：
  1. **Completion vs Stance**：kit `LLMProvider` / `ModelProvider` 只保留通用補全；
     `classify_stance()` 與 `StanceClassifier` port 留在 `trustforge.ports`。
  2. **Source envelope**：kit `SourceConnector.fetch(SourceRequest) -> SourceResult`；
     app `SourceProvider.fetch(query, coin)` 透過 `as_source_connector()` 轉譯
     （`coin` 放 `parameters`，`Document` dict 放 `records`）。
  3. **Event log vs Projector**：通用 `ExecutionEventLog` / `ExecutionEventRecord` /
     `ExecutionStepRecord` / `ExecutionRunRecord` / `redact_secrets` 移至
     `agent_platform_kit.events`（含 `EventProjector` port）；Hermes 節點映射
     （`execlog.py`）與公開 allowlist 投影（`HermesEventProjector`）留在 app，
     `trustforge.execution_event_log` re-export 保持向後相容。
  4. **Skill registry**：kit `SkillCatalog` / `SkillFamilySpec` / `CatalogSkillRegistry`
     無固定 families；app `TRUSTFORGE_SKILL_CATALOG`（`skills.py`）注入五個 outer families。
  5. **Policy compiler**：kit `compile_typed_policy(schemas=...)`；app
     `policy/compiler.py` 注入 `FAMILY_SCHEMA` 與 fail-closed guards。
  6. **Upgrade control**：純 state machine 移至 `agent_platform_kit.upgrade`（含
     `ModuleDescriptor` / `ModuleCatalog` / `StaticModuleCatalog`）；app
     `upgrade_control.py` 注入 `TRUSTFORGE_MODULE_CATALOG`（31 個模組）。
  7. **Budget & Security**：kit `budget.py` 提供 `QuotaReservationProvider` /
     `ProviderPricing`（自 `trustforge/quota.py` 收斂並 re-export）與
     `MicrosReservation` / `InMemoryQuotaGuard` / `PricingAdapter`
     （Bedrock 定價表與 fail-closed `BedrockPricingAdapter` 留在 app
     `budget_guard.py` / `ledger.py`）；kit `security.py` 提供 `PolicyRequest` /
     `PolicyDecision`（通用審計主欄位為 `details`；舊 `evidence` 保留唯讀 property
     與建構子關鍵字別名，遷移方式為直接改讀／傳 `details`，單點允許清單見
     `tests/test_import_boundaries.py::KIT_DOMAIN_TERM_ALLOWLIST`）/
     `SecurityDecisionProvider` / `evaluate_security_decision`（產品 Web/API
     規則留在 app）。
- **接線債收斂**：`analysis_flow.py` 3 處 `BedrockClient(...)` 硬構造改走
  `_resolve_analysis_client()` → `resolve_providers()`，保留
  `analysis_flow.BedrockClient` patch 相容接縫，預設 Bedrock／離線／AgentCore
  路徑輸出、成本計量與日誌事件結構零漂移。
- **三審強化**：子類別（`OrderedDict` / `defaultdict`）秘密遮罩不可繞過；
  `narrate_synthesis` / `as_model_provider` 保留 provider 權威成本；純 regex
  Step 1 免 live 預留；Step 3 wrapper/provider offline 狀態一致；定價、配額
  uncertain 結算/釋放與 policy guard 均 fail-closed。

## 留待後續 Phase

- **Runtime port 注入消費**：Phase 3 交付通用契約與 app 注入目錄／adapter；
  將 `SkillRegistry` / `PolicyResolver` / `ModuleCatalog` /
  `QuotaReservationProvider` / `EventProjector` 全面接入 live pipeline 與
  Brain Cloud runtime 的消費端接線留待 Phase 4（#1442）／Phase 5（#1443）。
- Phase 4（#1442）：`run_kernel()` 成為 application-to-core 唯一入口。
- Phase 5（#1443）：Brain Cloud adapter + Gyre 第二消費者驗證。
- Phase 6（#1444）：版本相容矩陣與 rollback plan。

後續 Phase 4-6 見 #1442 epic。
