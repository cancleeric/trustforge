# Investigation Mode 操作手冊（Operator Guide）

適用版本：Investigation Mode I1–I7（Issue #1458–#1464）。
本手冊提供值班 operator 與 release reviewer 操作 `trustforge.cli investigate`、
判讀 Recovery ladder / 證據等級 / `unknowns`、重跑 golden-set QA，以及執行
release checklist 的標準程序。

## 1. 安全邊界與核心原則

1. **全程離線、不連網**：I6 CLI 目前**沒有註冊任何 live network connector**。
   所有來源皆來自 `--fixtures` 指定的本地 I2 fixture bundle（經
   `load_fixture_bundle` 逐一驗證 payload SHA-256 與逐字 excerpt）。
   省略 `--fixtures` 時，系統絕不連網補抓，而是誠實輸出 `unresolved`。
2. **不捏造來源、不越權定論**：無證據、僅 E0 推論、僅單一 E1 來源、或來源互相
   矛盾時，報告不得輸出肯定結論（`Verified` / `Corroborated`）。
3. **鏡像與存檔不得冒充原始來源**：`is_original_source=True` 僅允許出現在
   獨立 `live_original` 的單一快照 E3 證據上（詳見第 4 節）。
4. **禁止放入機敏資訊**：`--url` 與 fixture URL 禁止攜帶帳密（`user:pass@`）
   或常見憑證 query/fragment 參數（如 `access_token`、`api_key`、`X-Amz-Signature`、
   `token`、`password` 等）。CLI `--url` 含 secret 回傳 exit code `2`；fixture
   內含 secret URL 則屬合約錯誤，回傳 exit code `1`。錯誤診斷均會自動遮蔽 token/私鑰。
5. **Market Analysis Mode 互不影響**：`trustforge.cli analyze` 行為不因
   Investigation Mode 改變；兩者共用 I1 合約但不共用結論。

## 2. CLI 使用方式

進入 repository 根目錄並確認使用本 checkout 的套件：

```bash
export PYTHONPATH=src:.
python -c "import trustforge; print(trustforge.__file__)"
```

亦可使用已安裝的 console script `trustforge investigate ...`，參數完全相同。

### 2.1 參數總表

| 參數 | 必填 | 說明 |
| --- | --- | --- |
| `--claim TEXT` | 條件必填 | 待調查的原子 claim 文字，可重複傳入（上限 100 筆；不可空白、重複或含控制字元）。後續 `--url` 僅綁定至本 claim。 |
| `--url URL` | 條件必填 | 目標來源絕對 `http(s)` URL（總上限 100 個），**綁定至其前方最近的 `--claim`**；禁止內嵌憑證或 secret 參數。 |
| `--request PATH` | 否 | I1 `InvestigationRequest` JSON 檔（外層若有 `request` key 必須是唯一的 key；上限 1 MiB，拒絕 symlink / 重複 key / NaN）。 |
| `--subject TEXT` | 否 | 調查主題；未提供時由第一個 claim 或 URL 推導。**不可與 `--request` 並用**。 |
| `--fixtures PATH` | 否 | 離線 I2 fixture bundle JSON；所有 payload 必須通過 SHA-256 驗證。省略時輸出 `unresolved`。 |
| `--as-of ISO_UTC` | 否 | 評估時間，嚴格格式 `YYYY-MM-DDTHH:MM:SSZ`；省略時取本機目前 UTC（整秒）。重現報告時務必固定。 |
| `--format {markdown,json,both}` | 否 | 匯出格式，預設 `both`。 |
| `--out DIR` | 否 | 輸出目錄（預設 `out/`），產出 `investigation_report.md` 與 `investigation_report.json`。與 `--output` 互斥。 |
| `--output FILE` | 否 | 單一輸出檔路徑；僅限 `--format markdown`（`.md`/`.markdown`）或 `--format json`（`.json`）。 |
| `--fail-on-unresolved` | 否 | 報告寫出後，若任一 claim 為 `unresolved`，回傳 exit code `3`（預設仍回傳 `0`）。 |
| `--quiet` | 否 | 不印出 stdout 摘要；錯誤訊息仍輸出至 stderr。 |

程式化呼叫使用 `InvestigationSpec(cases=(ClaimTarget(text=..., target_urls=(...)), ...), ...)`
搭配 `run_investigation(spec)` 或純函式 `build_report(spec, bundle=load_bundle(path))`
（`build_report` 不會自動從 `spec.fixtures_path` 讀檔；`bundle=None` 一律輸出 `unresolved`）。

### 2.2 Claim–URL 交錯配對與 URL 正規化規則

1. **就近綁定、絕不廣播**：每個 `--url` 只綁定到它**前方最近的 `--claim`**。
   多 claim 必須交錯書寫 `--claim A --url UA --claim B --url UB`；URL **不會**跨 claim 共用。
2. **未綁定 URL 的 claim**：該 claim 的 scope 為空，即使 `--fixtures` 內有相同主題的來源，
   也**絕不掃描整包 bundle**，一律誠實輸出 `unresolved`（`target_urls=[]`）。
3. **拒絕模糊配對（exit `2`）**：`--url` 出現在第一個 `--claim` 之前會回傳 exit code `2`；
   而 `--claim A --claim B --url UB` 中 `UB` 只綁定到 `B`（`A` 視為未綁定）。程式化
   `InvestigationSpec(claims=(...), target_urls=(...))` 若同時給多個 claims 與 URLs
   會拒絕廣播並拋錯，必須改用 `cases=(ClaimTarget(...), ...)` 明確配對。
4. **純 URL 模式**：完全不提供 `--claim` 時，所有 `--url` 組成單一 URL 調查 claim。
5. **URL 正規化**：比對前會剝除 `#fragment`、將 scheme/host 轉小寫（path/query 保留）；
   userinfo（`user:pass@`）與巢狀編碼、全形／零寬字元偽裝的 secret query 參數一律拒絕。

### 2.3 Exit codes

| Exit code | 常數 | 含義 | Operator 處置 |
| --- | --- | --- | --- |
| `0` | `EXIT_OK` | 執行成功（包含 `verified`、`corroborated`、`unverified`，以及未加 `--fail-on-unresolved` 的 `unresolved`）。 | 檢查報告內各 claim 的 `status` 與 `unknowns`，勿僅看 exit code 就視為已證實。 |
| `1` | `EXIT_EXECUTION_ERROR` | 執行期／合約／IO 錯誤：fixture payload SHA-256 不符或竄改、bundle schema 錯誤、fixture 內含 secret URL、匯出路徑為 symlink 或不可寫、I3/I5 合約違規。 | 停止流程，檢查 stderr 的 `error:` 訊息與 bundle 完整性，禁止繞過雜湊檢查。 |
| `2` | `EXIT_INPUT_ERROR` | CLI 輸入驗證失敗：`--url` 置於首個 `--claim` 前、`--url` 含憑證/控制字元、`--fixtures` 或 `--request` 路徑不存在或為 symlink、輸出檔覆蓋輸入檔、`--subject` 與 `--request` 並用、參數超限。 | 修正指令參數或檔案路徑後重跑；此時不會寫出報告。 |
| `3` | `EXIT_UNRESOLVED` | 已加上 `--fail-on-unresolved` 且至少一個 claim 為 `unresolved`；報告**已正常寫出**。 | 開啟 Markdown/JSON 檢視矛盾來源或 recovery failures，轉人工查證，不得當成肯定結論引用。 |

### 2.4 五個固定案例指令（可複製執行）

以下五組指令與 `tests/test_investigation_golden_qa.py` 綁定，每次回歸皆會實際執行。

**固定案例 1：Live original → `verified` E3（exit `0`，`is_original_source=True`）**

```bash
# fixed-case:1
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z at block 8,400,000." \
  --url "https://aurora.fixture.invalid/announcements/2026-09-25-upgrade" \
  --fixtures tests/fixtures/investigation/source_fixtures_v1.json \
  --as-of 2026-09-26T02:00:00Z \
  --out out/investigation-guide/case-1
```

**固定案例 2：原始頁面 410 → official mirror / archive E3（exit `0`，`is_original_source=False`）**

```bash
# fixed-case:2
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Aurora Protocol legacy v1.9 maintenance window starts on 2026-08-15T02:00:00Z." \
  --url "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice" \
  --fixtures tests/fixtures/investigation/recovery_fixtures_v1.json \
  --as-of 2026-09-26T02:00:00Z \
  --out out/investigation-guide/case-2
```

**固定案例 3：重複報導／同 hash 轉載去重（exit `0`，`corroborated` E2，`same_origin_copy_count >= 1`）**

```bash
# fixed-case:3
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Independent telemetry confirms Aurora Protocol v2.4 activation on 2026-10-15." \
  --url "https://aurora.fixture.invalid/announcements/2026-09-25-upgrade" \
  --url "https://validators.fixture.invalid/reports/aurora-independent-audit" \
  --url "https://aggregator.fixture.invalid/aurora-independent-audit" \
  --fixtures tests/fixtures/investigation/golden_set_v1/bundles/dup-01/bundle.json \
  --as-of 2026-12-11T01:00:00Z \
  --out out/investigation-guide/case-3
```

預期在 `recovery.attempts` 看到 `deduplicated_same_origin:snap-g-dup01-audit`，
獨立群組數維持 `independent_group_count=2`，轉載不重複計分。

**固定案例 4：互相矛盾來源 → `unresolved`（加上 `--fail-on-unresolved` 時 exit `3`）**

```bash
# fixed-case:4
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Aurora draft schedule activates on 2026-10-15." \
  --url "https://aurora.fixture.invalid/announcements/2026-09-10-draft" \
  --url "https://critique.fixture.invalid/articles/aurora-draft-nov" \
  --fixtures tests/fixtures/investigation/recovery_fixtures_v1.json \
  --as-of 2026-09-26T02:00:00Z \
  --fail-on-unresolved \
  --out out/investigation-guide/case-4
```

報告中 `Supporting evidence (corroborating)` 與 `Contradicting evidence` 並列，
`unknowns` 含 `unresolved_contradiction`，`conclusion.is_affirmative=false`。

**固定案例 5a：證據不足（`unverified`，exit `0`）**

```bash
# fixed-case:5a
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Aurora v2.4 activation is confirmed." \
  --url "https://validators.fixture.invalid/reports/aurora-independent-audit" \
  --fixtures tests/fixtures/investigation/recovery_fixtures_v1.json \
  --as-of 2026-09-26T02:00:00Z \
  --fail-on-unresolved \
  --out out/investigation-guide/case-5a-insufficient
```

**固定案例 5b：完全無來源（`unresolved`，exit `3`）**

```bash
# fixed-case:5b
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Aurora secret unannounced feature exists." \
  --url "https://unannounced.fixture.invalid/2099-feature" \
  --as-of 2026-09-26T02:00:00Z \
  --fail-on-unresolved \
  --out out/investigation-guide/case-5b-unresolved
```

5a 僅有單一 E1 二手引述，狀態為 `unverified`（`insufficient_evidence`），
`--fail-on-unresolved` 不會對 `unverified` 回傳 `3`；5b 未提供 `--fixtures`，
狀態為 `unresolved`（`no_evidence`, `unresolved_source`），回傳 exit code `3`。

### 2.5 多 claim 交錯配對範例

同一 claim 綁定多個不同 `canonical_url` 的來源（含矛盾來源），未綁定 URL 的第三個 claim 保持 `unresolved`：

```bash
# multi-claim-example
export PYTHONPATH=src:.
.venv/bin/python -m trustforge.cli investigate \
  --claim "Aurora draft schedule activates on 2026-10-15." \
  --url "https://aurora.fixture.invalid/announcements/2026-09-10-draft" \
  --url "https://critique.fixture.invalid/articles/aurora-draft-nov" \
  --claim "Aurora Protocol legacy v1.9 maintenance window starts on 2026-08-15T02:00:00Z." \
  --url "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice" \
  --claim "Unbound claim without any URL." \
  --fixtures tests/fixtures/investigation/recovery_fixtures_v1.json \
  --as-of 2026-12-11T01:00:00Z \
  --fail-on-unresolved \
  --out out/investigation-guide/multi-claim
```

### 2.6 Timeline 縮窄與原子寫入

- **Timeline 僅含引用快照＋同源閉包**：報告 `timeline` 與 report-level `summary`
  只保留實際被證據引用的快照，以及與其同源（共用正規化 URL、`content_hash`、
  `source_id`，或顯式 `same_source_group` / `derives_from` / `same_entity`）的快照；
  bundle 內無關快照不會混入。注意 claim 內的 `group_summary` 只統計該 claim **實際引用**
  的快照（例如 mirror 已定論時，skipped 的 toolbar archive 會出現在 `timeline`
  同源閉包中，但不計入該 claim 的 `group_summary.article_count`）。
- **原子寫入與輸入保護**：`--request` 與 `--fixtures` 透過 `read_regular_file`
  以 pinned fd 限量讀取；報告匯出前先對所有目標做 preflight（拒絕 symlink、
  非一般檔案、覆蓋輸入檔），再經 `safe_fs.write_atomic` 寫入，避免中途失敗留下新舊混合的報告。

## 3. Recovery Ladder 七階說明

I3 `recover_claim` 嚴格依照固定順序檢索；所有已註冊 provider 都會被查詢後才進行
單次純函式裁決，避免高階來源提前短路而漏掉低階矛盾來源。

| 順序 | Rung | 對應 I2 category | 結果與證據等級 | 是否停止後續階段 |
| --- | --- | --- | --- | --- |
| 1 | `live` | `live_original` | `selected` → 獨立 E3（`verified`），唯一可標 `is_original_source=True` 的階段。無候選或命中 404/410/timeout anchor 時記為 `failed`。 | 是（除非低階存在矛盾來源）。 |
| 2 | `official_mirror` | `official_mirror` | `selected` → 權威鏡像 E3（`verified`），必須與 live 同 hash 或錨定於 `unresolved_source`，`is_original_source=False`。 | 是（`settled_by:official_mirror`）。 |
| 3 | `index_cache` | `index_metadata`（RSS / search） | `partial` → 僅 metadata/snippet E1；**絕不定論**，繼續往 archive / 二手來源查找。 | 否。 |
| 4 | `archive` | `archive_snapshot` | `kind=primary` → `selected` E3（`verified`，`is_original_source=False`）；`kind=secondary`（如 toolbar 注入或修改過的存檔）→ 降級 `partial` E1。 | primary E3 會停止；secondary E1 繼續。 |
| 5 | `secondary_quote` | `secondary_quotation` | 單一來源 → `partial` E1；>=2 個互不矛盾且獨立的 origin group → `selected` E2（`corroborated`）。同 group 多餘副本記 `skipped`（`deduplicated_same_origin:<sid>`）；與已選群組矛盾者記 `partial` E1。 | 形成 E2 時停止（仍檢查矛盾）。 |
| 6 | `inference` | 無（呼叫端顯式傳入 `InferenceInput`） | 僅在完全無捕獲來源時啟用 → `selected` E0（`unverified`，`snapshot_ids=()`）。 | 是（`evidence_recovered:E0`）。 |
| 7 | `unresolved` | `unresolved_source` | 無捕獲來源且無推論時：若有 terminal fixture（404/410/timeout）→ 記錄 E0 失敗標記；否則無證據，狀態皆為 `unresolved`。 | 終止。 |

額外可選階段 `reproduction`（E4）：在 `archive` 之後、`inference` 之前，依呼叫端
提供的 `ReproductionInput` 對已驗證且在 scope 內的快照鑄造 E4。

最終裁決優先序：**已知矛盾（`contested`）優先於一切**，強制 `unresolved`；
其後依序為 E3 → `verified`、E4 → `verified`、E2 → `corroborated`、
E1 或 inference → `unverified`、其餘 → `unresolved`。

## 4. E0–E4 證據等級與 `is_original_source` 邊界

| Level | 定義 | 結構門檻 | 可支持的肯定結論 |
| --- | --- | --- | --- |
| `E0` | 無捕獲來源的斷言／推論或 terminal 失敗標記 | `snapshot_ids` 必須為空 | 不可（`unverified` 或 `unresolved`） |
| `E1` | 單一捕獲快照，未經獨立交叉查證（二手引述、索引摘要、secondary archive） | >=1 個已驗證快照 | 不可（`unverified`） |
| `E2` | >=2 個獨立 origin group 的二手來源互相印證 | >=2 個不同快照、`independence="independent"`、跨不同 origin group、無矛盾 | `corroborated`（需 `independent_group_count >= 2` 且 `contradicting_group_count == 0`） |
| `E3` | 主要／權威來源快照（live original、official mirror、primary archive） | >=1 個 `kind="primary"` 且 payload 雜湊驗證通過的快照 | `verified`（需 `contradicting_group_count == 0`） |
| `E4` | 從原始輸入獨立重現的可重現產物 | `reproduced_from="sha256:<64 hex>"` + >=1 個已驗證快照 + 重現方法 `note` | `verified`（需 `contradicting_group_count == 0`） |

**`is_original_source` 嚴格邊界（QA 誤標容忍值 = 0）：**

- 只有 `rung="live"`、`outcome="selected"`、指向 `category="live_original"`、
  `kind="primary"`、`availability="available"` 的**單一快照獨立 E3 證據**可為 `True`。
- `official_mirror`、`archive_snapshot`（含 primary E3）、`secondary_quotation`、
  `index_metadata`、E2、E4（即使引用 live 快照）、`unresolved_source` 一律為 `False`。
- 同一 live 快照若同時被 E3 與 E4 引用，只有該筆 E3 證據為 `True`，E4 仍為 `False`。
- QA runner 會同時檢查 `evidences`、`recovery.attempts`、`recovery.is_original_source`
  與 `timeline` 四個層面，任何鏡像／存檔／轉載／E2／E4 誤標都會使 gate 失敗。

## 5. `unknowns` 原因對照表

I5 報告對未 settled 或存在不確定性的 claim 輸出結構化 `UnknownItem`：

| Reason | 觸發條件 | 含義與建議處置 |
| --- | --- | --- |
| `no_evidence` | claim 完全沒有任何證據項目 | 尚未收集到任何證據（常見於未提供 `--fixtures`）；不得下任何結論。 |
| `no_captured_source` | 有證據項目，但沒有已連結的捕獲來源證據（僅 E0 推論／E0 失敗標記） | 只有推論或失敗紀錄；需取得實際來源快照才能升級。 |
| `insufficient_evidence` | 狀態為 `unverified` 且有捕獲來源，但最高僅 E1（或 E0 混合） | 單一來源或同來源轉載不足以構成 E2/E3；需補獨立第二來源或原始/權威快照。 |
| `unresolved_contradiction` | 狀態為 `unresolved` 且引用群組間存在 `contradicts` 關係 | 支持與反證並列，必須人工查證時序、版本或來源可信度，不得自動選邊。 |
| `unresolved_source` | 狀態為 `unresolved` 且非矛盾所致 | 原始來源無法恢復（404/410/timeout 且無可用副本），詳見 `recovery.failures`。 |
| `unknown_relation` | 某 origin group 相對於 anchor 的獨立性／血緣不明（`role="unknown"`） | 該群組不計入 `independent_group_count`；需補充明確 `SourceRelation` 或 URL/hash 證據。 |
| `mixed_stance` | 單一證據項目橫跨角色不同的多個 origin group | 該證據立場視為 `unknown`，不計入支持或反證。 |

## 6. Known limitations（已知限制）

1. **離線 fixture 邊界**：CLI 不會即時連網查證。報告中的「live」是指 bundle 內
   `category="live_original"` 的離線捕獲紀錄；其新鮮度取決於 `retrieved_at`/`captured_at`
   與呼叫端給定的 `--as-of`。要接入真實 connector，須透過 `RecoveryProvider`
   介面另行註冊並審查。
2. **URL scope 需在同一 claim 下綁定全部矛盾來源 URL**：每個 claim 以正規化後的
   `requested_url` + `canonical_url` 傳遞閉包過濾 fixture；`corroborates` / `contradicts`
   關係**不會**自動擴大 URL scope。若矛盾報導位於不同 URL component（例如
   `critique.fixture.invalid/...`），必須把該 URL 放在**同一個 `--claim` 之後**一併綁定，
   否則會被 scope 過濾而不參與裁決（可能從 `unresolved` 變成單方面 `verified`）。
   多 claim 批次調查請使用 CLI 交錯配對或 Python API `cases=(ClaimTarget(...), ...)`。
3. **E0 / E4 目前僅能經 Python API 傳入**：CLI 沒有 `--inference` 或 `--reproduction`
   參數。E0 須由呼叫端顯式傳入 `inferences={claim_id: InferenceInput(...)}`；
   E4 須傳入 `reproductions_by_claim={claim_id: (ReproductionInput(...),)}`，
   且 E4 產物本體存放於報告之外，消費者須自行核對 `artifact_digests`。
4. **無複雜 ML clustering**：來源分群完全依賴確定性規則（canonical URL key、
   `content_sha256`、`source_id`、顯式 `SourceRelation`、逐字引用比對），不做語意
   embedding 或機率聚類。意見不同但無 `contradicts` 關係的文本不會被自動判為矛盾；
   逐字引用掃描設有 `MAX_QUOTE_SCAN_PAIRS=50,000` 與 `MAX_QUOTE_COMPARISONS=1,000,000`
   上限，超過即 fail closed 拋錯。
5. **其他邊界**：`refuted` 狀態在 I1 合約中保留，但 I3 自動 ladder 目前不會主動
   判定 `refuted`（矛盾一律輸出 `unresolved`）；省略 `--as-of` 會引入本機時鐘，
   做跨機器重現比對時務必顯式固定 `--as-of`。

## 7. Golden-set QA 重跑與證據判讀

Golden set 位於 `tests/fixtures/investigation/golden_set_v1/`（`manifest.json` +
20 個隔離的 `bundles/<case_id>/`），案例分佈鎖定為：

| 類別 | 案例數 | Case IDs | 預期重點 |
| --- | --- | --- | --- |
| `live_source` | 5 | `live-01` ~ `live-05` | Live original E3（含 canonical URL、request JSON、同來源更新、E4 重現） |
| `deleted_archive_source` | 5 | `arch-01` ~ `arch-05` | 410/404 → mirror/archive E3、toolbar secondary archive 降級 E1 |
| `duplicated_coverage` | 3 | `dup-01` ~ `dup-03` | 同 hash 轉載／鏡像去重，`same_origin_copy_count >= 1`，不重複計分 |
| `contradictory` | 3 | `contra-01` ~ `contra-03` | 矛盾來源強制 `unresolved`，支持與反證並列 |
| `insufficient_evidence` | 2 | `insuf-01` ~ `insuf-02` | 單一 E1／E0 inference → `unverified`，無肯定結論 |
| `unresolved` | 2 | `unres-01` ~ `unres-02` | 無 bundle 無來源／404 無副本 → `unresolved`（exit `3`） |

### 7.1 一鍵重跑 QA

```bash
ln -sfn /path/to/main/trustforge/.venv .venv  # 若 worktree 尚未連結 venv，請替換為主 checkout 路徑
PYTHONPATH=src:. .venv/bin/python scripts/run_investigation_golden_qa.py \
  --out out/investigation-golden-qa
```

亦可直接執行模組：`PYTHONPATH=src:. .venv/bin/python -m trustforge.investigation_golden_qa`。
Exit code：`0` = 所有 gate 通過；`1` = 案例斷言、引用有效性、誤標、無證據肯定結論或
digest 不符（或 QA 證據寫入失敗）；`2` = manifest 路徑/格式錯誤，或 fixture 合約／
payload 雜湊／時序錯誤。`default_as_of` 與每案 `spec.as_of` 都必須不早於該案 bundle 快照的擷取時間。

產出證據（以 `safe_fs.write_atomic` 原子覆寫並預檢 symlink，屬可重跑產物，不進版控）：

- `out/investigation-golden-qa/golden_qa_report.json`：機器可讀完整明細，含
  每類統計、每案 `status`/`evidence_level`/`group_summary`/`unknown_reasons`、
  每筆 citation 檢核（`exists_in_bundle`、`exists_in_timeline`、`hash_verified`、
  `uri_traceable`、`timestamp_valid`、`claim_relevant`，且每筆引用必須列名於
  `required_citations` 並附非空 `excerpt_contains`、相符 URI 與 `captured_at`）、
  `latency_ms`、`expected_timeline` 同源閉包檢核、per-case `report_digest`
  與整體 `golden_set_digest`（QA 對 CLI 與 Python API 路徑皆執行 `audit_timeline_closure`）。
- `out/investigation-golden-qa/golden_qa_report.md`：人類可讀摘要（Release Gates、
  分類統計表、每案結果表、每案 citation 與失敗明細）。

驗收門檻：**20/20 通過**、**citation validity >= 95%（目標 100%）**、
**原始來源誤標 = 0**、**無證據肯定結論 = 0**、**per-case 與整體 digest 完全一致**。

### 7.2 跨 `PYTHONHASHSEED` 與 pytest 回歸

```bash
for seed in 0 1 42 random; do
  PYTHONHASHSEED=$seed PYTHONPATH=src:. .venv/bin/python \
    scripts/run_investigation_golden_qa.py --print-digests --quiet
done

PYTHONPATH=src:. .venv/bin/python -m pytest -o addopts="" --no-cov -q \
  tests/test_investigation_golden_qa.py \
  tests/test_investigation_cli.py \
  tests/test_package_inventory.py \
  tests/test_package_test_selection.py
```

四次 `--print-digests` 輸出（僅含 digest，不含 `latency_ms`）必須逐位元相同。
`latency_ms` 僅出現在 `golden_qa_report.json` / `.md` 與 stdout 摘要中，屬執行期遙測；
跨機比對請以 `report_digest`、`golden_set_digest` 或 `GoldenQAReport.to_canonical_bytes()`
（已排除 `latency_ms`）為準。維護案例時使用 `--print-digests` 取得新 digest，
**禁止**在未人工核對語意預期值前直接覆寫 `manifest.json`。

## 8. Release checklist

提交 PR 或進入 release 流程前，operator 與 reviewer 須逐項確認：

- [ ] 變更位於受控 worktree 與專用分支，未在 bare 主目錄改檔，未使用 `--no-verify`。
- [ ] 單檔變更 < 2000 行、總變更 < 4000 行；未修改 I1–I6 既有模組與既有 golden fixture（若修 bug 已附獨立回歸測試）。
- [ ] `PYTHONPATH=src:. .venv/bin/python scripts/run_investigation_golden_qa.py --out out/investigation-golden-qa` 通過（20/20、citation validity >= 95%、誤標 0、無證據肯定 0）。
- [ ] 跨 `PYTHONHASHSEED=0,1,42,random` 的 `--print-digests` 輸出一致。
- [ ] 指定 pytest 回歸（`test_investigation_golden_qa.py`、`test_investigation_cli.py`、`test_package_inventory.py`、`test_package_test_selection.py`）全數通過。
- [ ] `PYTHONPATH=src:. .venv/bin/python scripts/scan_source_stubs.py --out out/pre-push/stub-scan.json` 通過。
- [ ] `PYTHONPATH=src:. .venv/bin/python scripts/check_package_boundaries.py` 與 `git diff --check` 通過。
- [ ] Commit 後執行 `eye breaking-changes --from <base> --to HEAD --severity critical` 無未處理的 critical 項目。
- [ ] `.githooks/pre-push` 完整本機 gate（安全掃描、後端覆蓋率 >= 75%、資料合約、前端測試/build、NF2/NF3）通過。
- [ ] 完成對抗式 `/codex-review`、指定 reviewer attestation，並將 QA JSON/Markdown 摘要與 digest 附於 PR。
- [ ] 生產部署僅走受控本機 release workflow；本手冊與 golden QA 不自動觸發部署或 DB migration。
