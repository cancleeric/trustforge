# Trust Kernel Boundary（信任核心邊界）

![Trust Kernel runtime boundary](RUNTIME-BOUNDARY.svg)

> Issue: #381 | Spec: `.kiro/specs/trust-kernel-381.md`

## 概述

Trust Kernel 是 TrustForge 信任評分的**純計算核心**，封裝所有信任分數公式、
來源信譽、交叉佐證、時效衰減、操縱扣分的確定性邏輯。

核心設計原則：**零外部依賴邊界**——Kernel 禁止 IO、LLM、cache、網路、
環境變數存取，確保可重現、可測試、可審查。

## 目前狀態（Phase 4 / Extraction Gate 4 — #1442）

```
src/trustforge_core/                    ← 獨立純計算核心（run_kernel，contract 2.2.0）
src/trustforge/agent/claim_adapter.py   ← app 專屬 Step 1 claim 抽取 / stance 建構 adapter
src/trustforge/agent/authoritative_kernel_mapper.py ← 生產唯一 app → core 入口
src/trustforge/trust/kernel.py          ← legacy v1.0.0 facade（僅向後相容保留）
src/trustforge/trust/scoring.py         ← app DTO + pre-kernel resolution / legacy adapter
src/trustforge/trust/dawid_skene.py     ← re-export trustforge_core.dawid_skene
```

生產編排（`orchestrator.py` / `pipeline.py` / `analysis_flow.py` /
`manual_service.py`）不再 import `trust.scoring`；核心評分一律經
`run_authoritative_judgment()` → `trustforge_core.run_kernel()` 完成，
並由 `tests/fixtures/kernel/` golden vectors 與新舊路徑逐位元組回歸鎖定。
完整邊界、向量清單與 Phase 6 介面見
[`AGENT-PLATFORM-KERNEL-ENTRY.md`](./AGENT-PLATFORM-KERNEL-ENTRY.md)。

## 歷史狀態（Phase 1 — Facade）

Phase 1 時 `trust/kernel.py` 僅為 re-export facade；#418/#453/#734 起純計算
已實體移至 `src/trustforge_core/`，`trust/kernel.py` 保留 v1.0.0 契約向後相容。

## Immutable Core（禁止 outer skill/policy 修改）

| 項目 | 位置 | 說明 |
|------|------|------|
| Trust 權重 | `DEFAULT_WEIGHTS` | src=0.5, corr=0.25, rec=0.15, manip=0.40 |
| PIT 時間邊界 | `now_ts` 參數 | 由外層注入，Kernel 不自行取 `time.time()` |
| 來源基礎信譽 | `KIND_REPUTATION` | 各 kind 的先驗信譽，只在此定義 |
| 評分公式 | `TrustScore = w·rep + w·corr + w·rec − w·manip` | 四維加權公式 |
| 操縱模式 | `_MANIP_PATTERNS` | 正則表達式清單 |
| 時效半衰期 | `KIND_HALFLIFE_HOURS` / 預設 12h | 指數衰減函式參數 |
| Evidence 綁定 | claim_id → source → Document | 溯源鏈不可後改 |
| Dawid-Skene EM | `em_source_reliability()` | 確定性收斂、禁用 random |

## Outer Policy（可由 PolicyExecutor / 呼叫端調整）

| 項目 | 位置 | 說明 |
|------|------|------|
| stance_fn 實作 | `stance_cache.py` → `build_stance_fn()` | 快取/線上/mock 切換 |
| stance 配對預算 | `DEFAULT_STANCE_PAIR_BUDGET` | 真呼叫硬上限 |
| stance 時間保留 | `STANCE_TIME_RESERVE_SEC` | 15 分鐘窗口裕量 |
| DS EM 迭代上限 | `n_iter` 參數 | 呼叫端可覆寫 |
| source alias 擴充 | `_SOURCE_ALIASES` | 新來源正規化映射 |

## 禁止 Import 清單（R2）

Trust Kernel 模組（`kernel.py` 及未來 `kernel/` 下所有檔案）禁止 import：

- `trustforge.bedrock` — LLM
- `trustforge.ingestion.*` — IO / 連接器
- `trustforge.web` — UI
- `trustforge.skills` — Skill registry
- `trustforge.budget_guard` — 部署控制
- `trustforge.ledger` — 成本帳本
- `trustforge.agent.*` — Agent 編排
- `boto3` / `botocore` — AWS SDK
- `os.environ` / `os.getenv` — 環境變數
- `urllib` / `http` / `socket` — 網路
- `open()` / `pathlib.Path().read_*` — 檔案 IO

CI 由 `tests/test_trust_kernel.py::test_kernel_boundary_no_prohibited_imports` 強制。

## Aggregate calibration migration（#452）

`trustforge_core.aggregate_scored_claims()` 現在要求 calibration provenance
明確且 fail-closed。舊呼叫若完全省略 calibration 參數，或沿用 canonical
`DEFAULT_CALIBRATION_TABLE`，會走內建 `fixed-heuristic-v1` 相容路徑：

```python
aggregate_scored_claims(scored, query="BTC")
aggregate_scored_claims(
    scored,
    query="BTC",
    calibration_table=DEFAULT_CALIBRATION_TABLE,
)
```

新呼叫應明示版本。固定 heuristic 可省略 table，或傳 canonical default；
自訂 table 必須明示 `ISOTONIC_VERSION`：

```python
aggregate_scored_claims(
    scored,
    query="BTC",
    calibration_model_version=FIXED_HEURISTIC_VERSION,
)

aggregate_scored_claims(
    scored,
    query="BTC",
    calibration_model_version=ISOTONIC_VERSION,
    calibration_table=((0.0, 0.1), (1.0, 0.9)),
)
```

安全邊界如下：

- 未提供版本卻傳入自訂 table：拒絕。
- 顯式傳入 `None` 或未知版本：拒絕。
- `FIXED_HEURISTIC_VERSION` 搭配自訂 table：拒絕。
- isotonic table 必須是 immutable exact tuple，且 x 嚴格遞增、y 單調不減。

`resolved_direction` 顯式 exact string 會原值透傳。省略時暫時保留舊
`run_kernel` 的 deterministic inference，直到 #453 接手 production direction
routing。#452 不修改 orchestrator、report、pipeline 或 production routing。

## 呼叫端 Adapter 模式（Phase 4 生產路徑）

```python
from trustforge.agent.claim_adapter import build_stance_fn, extract_claims
from trustforge.agent.authoritative_kernel_mapper import run_authoritative_judgment
from trustforge.direction_resolution import resolve_direction
from trustforge.agent.kernel_mapper import to_kernel_claim

# Step 1（app adapter）+ stance 正規化在進入核心前完成
claims = extract_claims(docs)
stance_fn = build_stance_fn(stance_client, stance_remaining_time_fn=log.remaining)
direction = resolve_direction(
    tuple(to_kernel_claim(c) for c in claims), coin=coin, pit_epoch=now_ts,
)

# 唯一核心計算入口：trustforge_core.run_kernel()
output, scored, brief, judgment = run_authoritative_judgment(
    claims, pit_epoch=now_ts, coin=coin, query=query,
    direction=direction, stance_fn=stance_fn, offline=offline,
)
```

## 測試矩陣

| 層級 | 測試檔 | 依賴 |
|------|--------|------|
| Core 純記憶體 / 契約 | `test_kernel_contracts.py`、`test_run_kernel_resolved_v1_oracle.py` | 無 AWS / 無 IO |
| Core 獨立子行程 + Golden | `test_kernel_exclusive_entry_1442.py` | 乾淨子行程僅載入 `trustforge_core` |
| Legacy v1 Facade 邊界 | `test_trust_kernel.py`、`test_trust_kernel_v2.py` | AST 掃描 |
| 新舊路徑零漂移 | `test_kernel_exclusive_entry_1442.py`、`test_parity_matrix.py` | mock stance_fn |
| Pipeline E2E | `test_formal_run_kernel_entry.py`、`test_analysis_flow.py` | 離線模式 |

## 邊界圖

```
┌─────────────────────────────────────────────────────────────────────┐
│ Outer Layer（允許 IO/LLM/env/network）                               │
│  pipeline.py │ agent/orchestrator.py │ bedrock.py │ ingestion/*      │
│  agent/claim_adapter.py │ stance_cache.py │ budget_guard.py │ ledger.py│
└──────────────────────────────┬──────────────────────────────────────┘
                               │ normalize → KernelInput + KernelRunResolution
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ trustforge_core.run_kernel()（純計算，零外部依賴，contract 2.2.0）      │
│  contracts.py + scoring.py + corroboration.py + aggregation.py        │
│  公式：TrustScore = w·rep + w·corr + w·rec − w·manip               │
└─────────────────────────────────────────────────────────────────────┘
```
