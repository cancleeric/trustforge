# TrustForge offline browser E2E matrix — issue #57

Fixed scope: 12 critical user journeys. Baseline is product commit `9fd262978d03a04c905d0eba77f63fe551d7f626` (0.30.0). The source audit found 1 fully implemented, 2 partial and 9 absent browser journeys. That inventory is not an executed pass rate or a line-coverage percentage. The unchanged BYOK baseline was actually executed once: one Node test, exit 0.

## Run

Reuse the installed frontend dependencies and existing Chromium. From `frontend`, run `npm run test:e2e`. The command retains the ordinary `test` script and existing guards, uses Node's test runner with concurrency 1, and includes the original BYOK browser assertions. No `@playwright/test`, new dependency, browser installation, Docker or backend is required.

The critical suite uses the real React App in headless Chromium at 1280×800 and 390×844, with both zh-TW and en. The existing three-provider BYOK journey runs at both widths in English. Viewports simulate layout; they are not physical-device, native IME or browser-engine coverage. The composition-Enter test supplies a synthetic `isComposing` event, not an operating-system IME session.

| ID | Before | Executable browser contract |
| --- | --- | --- |
| J01 | Full | Original BYOK drawer and Settings journeys for DeepSeek/OpenAI/OpenRouter; per-attempt consent, manual recovery after 502, key in header/memory only, storage and rendered-content checks, Close/Escape focus. |
| J02 | Partial | Home alias, actual shell Analyze/compare navigation, active state and URL, peer contextual route, Back/Forward, independent ETH seven-day history deep link; no formal write. |
| J03 | Absent | One Home task composer, example only fills, composition Enter does not submit, real FormalRunConfirm, no POST before confirmation, Escape/Cancel meaningful focus return, cancelled q removed, reload stays unsubmitted. |
| J04 | Absent | BTC cell-level fresh/stale/missing versus ETH true zero/all-missing, missing is not a provider failure, failed later poll retains last successful counts/time, tracked-pool coin with no entries and invalid duplicate entries stay unknown. |
| J05 | Absent | One initial empty card after its ancillary read settles; accepted receipt, queued then running then partial report; double confirmation click creates one registration and busy submit stays disabled. |
| J06 | Absent | Failed registration manual transport retry reuses intent; explicit reruns change key; prior A remains during held registration and 502, no automatic non-busy retry, explicit recovery adopts B. |
| J07 | Absent | Existing matching job reconnect/reload is GET-only, URL/job mismatch fails closed, held old BTC poll cannot overwrite newly selected ETH after actual navigation. |
| J08 | Absent | Empty admin value sends no config request; keyboard Show is not submit; unsubmitted draft leaves masked, trimmed fake key is header-only, fetch cache:'no-store', session reuse, Lock clears, new tab empty; synthetic CAS save excludes key from payload/URL/local storage/rendered body. |
| J09 | Absent | Admin 401, JSON 404, HTML 404, 429, 502, network error and real client deadline show neutral categories, never raw detail; no automatic retry and no failed credential persisted. |
| J10 | Absent | Real report capability card: synthetic positive, current conservative unknown, legacy absent, invalid version/enum, same-run mismatch; comparison sides remain paired without splitting shared identifiers or rejecting equality with a composite ID. |
| J11 | Absent | Actual browser Blob downloads: exact filenames, nonempty Markdown and parsed evidence/run-log bodies match displayed fixture run; execution details really expand; no analysis/write side effect. |
| J12 | Partial | Source card below top bar, unobstructed language-button center actually switches locale, independent helper dialog/Escape focus, Tab reaches task submit and scrolls it into view. |

Implementation, execution and outcome are separate. This matrix defines assertions; the exact-SHA author receipt and immutable run JSON supply observed PASS/FAIL and pending defects. A red journey stays red until its product or test cause is resolved. Adding more assertions or viewport variants does not increase the denominator beyond 12.

## Isolation and evidence

`offline-app.mjs` starts its own loopback Vite on an ephemeral port with `configFile:false`, the real React/Tailwind plugins, an explicitly empty proxy, and a second API-deny middleware. Every context blocks service workers and intercepts HTTP/WebSocket requests before its first page. API fixtures use exact method/path allowlists; unlisted calls are recorded, blocked and fail the case. External HTTP and all WebSockets are denied. Known Google-font HTTP and Vite development socket attempts are recorded as denied framework resources; unexpected origins/sockets fail the case. There is no provider call, real admin secret, paid model or live backend acceptance in these tests.

This proves intercepted application HTTP/WS and API proxy isolation. It does not claim OS-wide DNS/TCP capture or zero browser background packets. Actual backend receipts, paid provider behavior and production-service acceptance remain outside this synthetic suite.

Each suite has a private prebundle directory inside its own `out/e2e/<run>/` artifact directory. Teardown removes only that newly created cache and records bytes; it does not remove shared `node_modules/.vite`, dependencies or Chromium. A transparent browser fetch observer records only path/method/cache and delegates to native fetch unchanged; no key or header values are recorded. It checks actual GET/PUT `cache:'no-store'` options rather than inferring them from HTTP cache headers. Run JSON includes starting and ending consumed-source hashes (checked for drift), product HEAD, API ledger, blocked resources, runtime errors and cache accounting. Failed cases retain text and a viewport screenshot. J12 keeps one representative screenshot per viewport/locale. No per-step trace archive is generated.

`negative-control.test.mjs` expects three deliberate failures: unknown API must fail the allowlist, a request intentionally bypassing browser interception must be denied by the test listener, and a changed cell fixture must fail the ordinary visible-count assertion. Each control verifies the specific assertion error; an unexpected green or unrelated error fails the control. The ledger labels these expected rejections separately from positive journeys.

Historical failures and the baseline remain in the author evidence; they must not be overwritten by a later successful run. The immutable author evidence retains the diagnostic program bytes and hashes for the original 9fd focus and development-session reproductions and the existing compiled local artifact counterexample. Those forensic snapshots are outside the normal test glob; they did not build or contact a production service.

## Review-A sub-obligations (same #57 scope)

The original d0d2046 receipt remains immutable: its 60 passing Node tests establish the earlier bounded contracts, not every audit sub-obligation. The supplement adds explicit assertions below. Execution status belongs to the new exact-SHA receipt; the table is an assertion inventory and does not predeclare a pass or whole-product percentage.

| ID | Added executable obligation | Representative selection |
| --- | --- | --- |
| J02 | Space opens real mobile menus, Tab enters only when expanded, Escape closes and restores trigger, collapsed links/buttons cannot take keyboard or programmatic focus. | Home and standalone Header menus, existing two mobile locales. |
| J03 | Confirm→Tab wraps to Cancel and Shift+Tab wraps to Confirm; cancelled clean history returns with no dialog/q/formal write. | Existing viewport/locale journeys; synchronization observes actual dialog initial focus. |
| J05 | Completed report clears loading, re-enables submit and retains the exact original limits list through real disclosure/risk-tab interaction. | Existing accepted→queued→running→partial report case. |
| J07 | Mode and question mismatch each fail closed in addition to the existing coin mismatch. | New variants only at English desktop; no all-axis Cartesian expansion. |
| J08 | Show's aria-controls/type/pressed state, visible credential disappearing on successful submit and masked again after Lock, console contains no synthetic credential canary. | Existing admin journey; failures separately assert masking. |
| J09 | Every tested neutral failure remains masked; a second request appears only after explicit manual submission, and remains unpersisted. | Existing failure cases, browser virtual clock for timeout. |
| J10 | Requested Bedrock is labelled as request, call details explicitly disclaim adoption/success/score updates, conservative unknown does not become positive, raw score and exact limits remain unchanged. | Existing projection cases plus one English-desktop called-but-adoption-unverified fixture. |
| J12 | System no-preference and reduce each reach real Home, match the real media/HTML preference and CSS transition, and retain functional menu/helper keyboard behavior. | English mobile pair on normal Home URL without qa/reducedMotion query flags. |

These are synthetic application/browser contracts. Remaining external limits still include BYOK zh-TW and the complete Settings-generation path, real provider/key/usage, native IME/physical devices, all browser engines, full-site WCAG/zoom and production/backend provenance. Invocation does not establish adoption. A cancelled old poll can be aborted before delivery; that path proves the observable new result remains intact, not that an aborted response was accepted by the browser.
