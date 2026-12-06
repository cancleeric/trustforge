# Cloud Run 正式網域切換收據

TrustForge #1494 的 Rust 驗證工具。從本機檔案或標準輸入讀取 Cloud Run Admin REST v2 收據，檢查切換及回退的階段結果。

```sh
cargo run --locked --manifest-path tools/gcp-origin-receipt/Cargo.toml -- baseline local-receipt.json
cargo run --locked --manifest-path tools/gcp-origin-receipt/Cargo.toml -- canary local-receipt.json
cargo run --locked --manifest-path tools/gcp-origin-receipt/Cargo.toml -- cutover local-receipt.json
cargo run --locked --manifest-path tools/gcp-origin-receipt/Cargo.toml -- rollback local-receipt.json
```

每次在收據中加入當次階段的新快照。可用 `-` 讀取標準輸入。成功時顯示已驗證的階段，錯誤時回傳非零狀態及去敏訊息。

可直接用隨附的合成收據驗證安裝。

```sh
cargo run --locked --offline --manifest-path tools/gcp-origin-receipt/Cargo.toml -- baseline tools/gcp-origin-receipt/tests/fixtures/baseline.json
```

## 收據 JSON

| 頂層欄位 | 來源與內容 |
| --- | --- |
| `scope` | 核准作業範圍。填 `apiService`（完整 Service 資源名稱）、`apiUri`（私有 API 原生 HTTPS URI，也是固定的 ID token audience）、`nativeOrigin`（Web 原生 HTTPS origin）、`formalOrigin`（正式 HTTPS origin）、`nativeRevision`、`formalRevision`（兩個 revision 的短名稱）、`canaryTag`、`canaryUri`（核准的直接探針網址）、`image`（完整 Artifact Registry `@sha256:…` 參照）、`runtimeAccount`（API 服務帳號）。 |
| `baseline` | 切換前的 v2 Service GET。一般流量 100% 進入原生 revision。允許預設的 latest 規則，但 `trafficStatuses` 必須明確指向原生 revision。 |
| `nativeRevision` | 原生 revision 的 v2 Revision GET。 |
| `canary`、`formalRevision` | 建立正式 origin revision 後收集的 v2 Service GET 和該 revision 的 v2 Revision GET。一般流量仍 100% 進入原生 revision，唯一探針標籤的 0% 路由指向正式 revision。 |
| `cutover` | 切到正式 origin 後的 v2 Service GET。移除暫用探針標籤，一般流量 100% 進入已核准的正式 revision。 |
| `rollback` | 回退後的 v2 Service GET。移除暫用探針標籤，一般流量 100% 回到原生 revision。已成功驗證的 canary 可直接回退，`cutover` 欄位可省略。 |

切換與回退快照若有 `urls` 欄位，必須是字串陣列，而且不得再列出本次核准的探針網址。

用同一 Service UID 的真實 v2 GET 快照，保留服務名稱、template、`traffic`、`trafficStatuses`、generation 與 terminal condition 欄位。每個快照的 generation 必須遞增，且與自身 observed generation 一致。工具也會比對 Service 設定、兩份 revision 設定及 Service template，保留 image digest、runtime 身分、資源限制、掛載及其他設定，只接受 API 容器的 `TRUSTFORGE_PUBLIC_ORIGIN` 依階段更新。實際回退對象依 `trafficStatuses` 驗證，最新 ready revision 仍可顯示為正式 revision。 [Service 欄位](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services) · [Revision 欄位](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services.revisions) · [流量與標籤](https://docs.cloud.google.com/run/docs/rollouts-rollbacks-traffic-migration)

一般驗收可在 `baseline`、`canary` 或 `cutover` 結束。若 canary 尚未通過，回退時沿用受控發布入口的 operation 及原生入口查驗。這份工具的回退收據涵蓋已驗證 canary 的回退路徑。

在受控流程留存核准範圍、快照來源及 HTTP 驗收。並行保留私有 API 的匿名拒絕、經 Web 身分呼叫以及產品送出／讀回的實際結果。Service 與 Revision GET 可能含內部環境設定，只存於受控目錄，工單僅記去敏驗證結果。 [服務身分與 audience](https://docs.cloud.google.com/run/docs/authenticating/service-to-service)

## 本機測試

```sh
cargo test --locked --offline --manifest-path tools/gcp-origin-receipt/Cargo.toml
```
