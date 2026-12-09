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

後續 Phase 2-6（provider/runtime wiring、run_kernel() 唯一入口、domain 解耦、
Brain Cloud adapter、versioning）見 #1442 epic。
