# Agent Platform — Exclusive `run_kernel()` Entry & Golden Vectors（Phase 4）

> Issue: #1442 | Gate: Extraction Gate 4（TrustForge side）
> Base: Phase 1–3（#1445 / #1446 / #1447）

## 1. 唯一 app → core 判斷入口

生產路徑的信任評分、交叉佐證計分、信心校準、棄權（abstain）與三態決策，
**只能**透過 `trustforge_core.run_kernel()` 進入核心：

```
trustforge-app (composition root)
  pipeline.run() / analysis_flow / agent.orchestrator.run_agent_pipeline()
    │
    ├─ Step 1（app adapter）：agent.claim_adapter.extract_claims / LLM 抽取
    ├─ Stance wiring（app adapter）：agent.claim_adapter.build_stance_fn
    │     （預算上限 + 剩餘時間守門 + 持久化快取，Phase 3 決議留 app）
    ├─ Direction resolution（app）：direction_resolution.resolve_direction
    │
    ▼
  agent.authoritative_kernel_mapper.run_authoritative_judgment()
    ├─ to_kernel_input()
    │     ├─ resolve_kernel_run_resolution()  ← app 端完成 stance / DS EM /
    │     │                                    動態信譽 / info_flags / 校準規格
    │     └─ kernel_mapper.to_kernel_claim()  ← app Document/Claim → 純值 DTO
    │
    ▼  唯一計算入口（fail-closed，無 in-process fallback）
  trustforge_core.run_kernel(KernelInput) → KernelOutput
    │
    ├─ kernel_mapper.to_legacy_scoring()      ← 投影為 ScoredClaim / TrustedBrief
    └─ kernel_projection.project()            ← 投影為 KernelJudgment / Evidence
```

### 邊界規則（由 `tests/test_kernel_exclusive_entry_1442.py` 自動強制）

1. `agent/orchestrator.py`、`pipeline.py`、`analysis_flow.py`、`manual_service.py`
   **不得** import 祖套件 `trustforge.trust` 本身、`trustforge.trust.scoring` /
   `trustforge.trust.kernel`（含 `from ..trust import scoring` 等相對或別名形式），
   也**不得** import 或呼叫 `trustforge_core.scoring` / `.aggregation` /
   `.corroboration` / `.pure_scoring` 內部函式（含 `from trustforge_core import
   score_claim`）或 `_core_*` 私有別名；同時封鎖 `from ... import *`、
   對模組/套件物件的反射存取（`getattr` 禁用符號或動態名稱、`vars()`、
   `__dict__`）與動態匯入（`__import__` / `importlib.import_module` 指向禁用模組
   或含禁用前綴的動態拼接）。`agent/claim_adapter.py` 僅允許轉口 Step 1 抽取 /
   stance / DTO，禁止轉口評分或 wildcard import。
2. Step 1 claim extraction 與 stance 建構統一走 app adapter
   `agent/claim_adapter.py`（測試若要 monkeypatch 這兩個接縫，請 patch
   `trustforge.agent.claim_adapter`，而非 `trustforge.trust.scoring`）；
   來源去重統一走 `trustforge_core.source_identity.canonical_source`。
3. `manual_service.score_run()` 同樣改走 `run_kernel()`（攜帶顯式
   `KernelRunResolution`），不再直接呼叫 `score_claim()`。
4. `trustforge/trust/kernel.py` 是 #381 的 **legacy v1.0.0 facade**
   （`KERNEL_SCHEMA_VERSION="1.0.0"`），僅為既有測試/呼叫端向後相容保留；
   正式生產判斷一律使用 `trustforge_core.run_kernel()`（contract `2.2.0`）。
5. `agent/shadow_runtime.py` 為非權威觀察用途，同樣只呼叫 `run_kernel()`，
   不得回寫或覆蓋正式結果。

## 2. Golden test vectors（`tests/fixtures/kernel/*.json`）

每個向量為單行 canonical strict JSON（`sort_keys=True`、緊湊分隔符、
`allow_nan=False`），格式：

```json
{"case_id": "...", "description": "...", "input": { ...KernelInput... }, "expected_output": { ...KernelOutput... }}
```

| Case ID | 覆蓋分支 |
|---------|----------|
| `support` | 4 個多元高信譽來源、**靜態先驗**（`dynamic_reputation=False`）→ `normal`、`abstain=false` |
| `contradiction` | 反方以 `neutral` 方向通過 overlap/方向閘進入 `stance_fn` 判矛盾 → 排除佐證並計入 `contradict_n >= 1` |
| `abstain` | 單一低信譽操縱社群主張 → `low_calibrated_confidence` + `insufficient_independent_sources` |
| `low_confidence` | 2 個獨立來源、校準信心落於 `[0.35, 0.5)` → `below_normal_confidence` |
| `sparse_empty` | 空主張集 → `trust_score=0`、`abstain=true` |
| `manipulation` | 中英文操縱關鍵詞、否定守門（「不會暴漲」不扣分）、trust 下限 clamp 0.0 |
| `pit_boundary` | 時效邊界：0h→1.0、12h 半衰期→0.5、24h→0.25、未來戳→0.5、`ts=0`→0.5 |
| `dynamic_reputation_entailment` | 同 `support` 主張開啟動態信譽，真語意 entailment 調整來源信譽（`mode="entailment"`，`final != prior`） |
| `ds_em_offline` | 4 個日級時間窗 × 異質先驗（social/news/onchain/regulatory）多數一致 → `mode="ds_em"`，`social` 0.35→0.6425（`final > prior`、`iterations_run=2`） |
| `isotonic_calibration` | 顯式 `isotonic-v1` 校準表經 `KernelRunResolution` 傳入核心（附獨立內插計算與 `KernelJudgment` 投影驗證） |
| `coordination_info_flags` | ≥3 社群來源 Jaccard ≥ 0.8 → informational `info_flags`（不扣信任分） |
| `unresolved_compat` | `resolution=None` 相容路徑（靜態先驗 + 核心推斷中文方向） |

此外修復 `tests/test_parity_matrix.py` 將 `ts` 誤傳入 `Document.schema_version`
位置參數的問題，並將 parity 断言由 `pytest.approx` 收緊為精確相等。

## 3. 舊/新路徑零漂移驗證

`test_old_vs_new_scoring_path_produces_identical_results` 對每個分支逐位元組
（IEEE-754 `struct.pack` + 全欄位 `==`）比對：

- `output.trust_score == legacy_brief.confidence`
- `output.confidence == legacy_brief.calibrated_confidence`
- `output.supporting` / `contrarian` 的有序 claim ID 完全一致
- 每筆 `trust`、`components`、`manip_flags`、`info_flags` 完全一致
- `reputation_trace` 的 `mode` / `agree_n` / `contradict_n` / `iterations_run`
  完全一致；`prior` / `final` 在 legacy 顯示用 4 位小數 rounding 後一致
  （核心保留完整精度，實際計分使用同一份 `dynamic_map`，分數逐位元組相同）。
- `run_authoritative_judgment()` 投影出的 `KernelJudgment` direction /
  confidence / abstain / decision_state 與 `KernelOutput` 完全一致。

## 4. 獨立可測性（無 app / runtime 依賴）

`trustforge_core/golden.py` 提供零 I/O、純 stdlib 的 strict-JSON 編解碼器
（經 `from trustforge_core.golden import ...` 使用；**不更動任何既有
`trustforge_core` 檔案**，因此 CISO 釘住的
`data/contracts/reviewed-shadow-candidate.v1.json` 所有受審檔案 hash
逐位元組不變，無需重釘）：

- `kernel_input_from_dict(payload) -> KernelInput`
- `kernel_input_to_dict(inp) -> dict`
- `kernel_output_to_dict(output) -> dict`
- `run_golden_vector(vector) -> dict`

`test_core_golden_vectors_pass_in_clean_subprocess_without_app` 會把
`src/trustforge_core` 單獨複製到暫存目錄，以 `python -P -S` + 最小環境變數
（無 `trustforge`、`agent_platform_kit`、`boto3`、`pytest`）在兩組不同
`PYTHONHASHSEED` 下跑完全部 12 個向量，並驗證輸出雜湊跨行程一致。

## 5. 給 Phase 6（#1444 版本相容與 rollback）的介面說明

- **版本常數**：
  - `trustforge_core.KERNEL_CONTRACT_VERSION == "2.2.0"`（`KernelInput` / `KernelOutput`）
  - `trustforge_core.KERNEL_RESOLUTION_VERSION == "1.0.0"`（`KernelRunResolution`）
  - 校準模型版本：`fixed-heuristic-v1`（預設，不接受自訂表）、`isotonic-v1`
    （必須附帶嚴格遞增 x、單調不減 y 的 immutable table）。
  - App 方向解析：`trustforge.direction_resolution.DIRECTION_POLICY_VERSION == "direction-v1"`。
- **Fail-closed 行為**：未知/舊版 `contract_version` 或 `resolution_version`
  會拋出 `UnsupportedKernelContractVersion` / `ValueError`，絕不靜默降級或
  在行程內切換評分政策；正式環境的 rollback 單位是 release artifact A/B。
- **跨語言/跨套件消費**：Brain Cloud 或 Gyre 可直接以 JSON 呼叫
  `kernel_input_from_dict` → `run_kernel` → `kernel_output_to_dict`，
  並用 `tests/fixtures/kernel/` 作為共用 contract 測試向量；無需依賴任何
  TrustForge app schema 或 Python runtime 套件。
- **序列化格式與穩定性**：
  - 巢狀 `Document.metadata` 在 JSON 中表示為 **`[[key, value], ...]`**（鍵唯一、
    保持插入順序，巢狀 JSON array 在 DTO 內轉為 immutable `tuple`）；同理由
    `components`、`score_weights`、`reputations`、`half_lives` 亦序列化為
    `[[key, value], ...]`，`calibration_table` 為 `[[x, y], ...]`。
  - 所有數值皆為有限值、整數受 `STRICT_JSON_MAX_INTEGER`（`2^53 - 1`）約束；
    trace 計數欄位（`agree_n` / `contradict_n` / `iterations_run`）必須為非負
    exact `int`（拒收 `1.0` / `bool`）。
  - 巢狀深度上限 **32 層**（自文件根 `depth=0` 起算），超限統一拋 `ValueError`
    （不洩漏 `RecursionError`）；metadata value 在 `KernelOutput` 中位於
    `scored_claims[i].claim.document.metadata[j][1]`（`depth=7`），codec 統一以
    `_METADATA_VALUE_DEPTH = 7` 起算，因此 metadata value 最多可含 **25 層**
    巢狀 list（`7 + 25 = 32`），26 層以上在 decode 與 `run_golden_vector` 一致拒收。
    `run_golden_vector` 在 canonical `json.dumps` 前會先驗證 `expected_output`
    為 strict JSON（拒收混合鍵 dict、`set`、`bytes`、`tuple`、NaN/Inf），
    並檢查非空且唯一的 claim ID 與唯一 metadata key，確保通過 codec 的輸入
    必能完整走完 `run_kernel()` → `kernel_output_to_dict()` → `run_golden_vector()`。
  - `kernel_input_to_dict` / `kernel_output_to_dict` 在輸出前會重新驗證完整
    物件圖（防 `object.__setattr__` 竄改），可直接做 canonical JSON 雜湊與
    release attestation 比對。
