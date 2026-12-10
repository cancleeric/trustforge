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

## 留待後續 Phase

- Phase 3（#1447）：`LLMProvider.classify_stance()`、claim extraction 與
  `SourceProvider.fetch(query, coin)` 等 domain-shaped 合約解耦。
- Phase 4（#1442）：`run_kernel()` 成為 application-to-core 唯一入口。
- `analysis_flow.py` 內部 multi-angle daemon 的 **3 處 `BedrockClient(...)` 硬構造**
  （`_complete_claimed_synthesis`、`_stage_claim_extraction` 的 blocked／live 兩分支）
  遷移至 `resolve_providers()`（Phase 3 / #1447，連同既有測試的 patch 點一併遷移）。

後續 Phase 3-6 見 #1442 epic。
