# TrustForge v0.30.1

準備日期：2026-12-14。由既有 canonical `release_version.py --bump patch` 單次自動產生版本，四個版本來源保持一致。

## 本版內容

- [#57](http://localhost:3030/hurricanesoft/trustforge/issues/57)：擴充離線 Chromium 的真 App 互動流程，保留三個 BYOK provider 既有斷言，加入首頁／確認門、來源格真值、導覽、分析生命週期、後台錯誤與儲存、同 run 能力揭露及真 Blob 下載。固定驗收矩陣見 [E2E 說明](qa/e2e-critical-journeys.md)。
- [#58](http://localhost:3030/hurricanesoft/trustforge/issues/58)：手機取消正式確認後，依明確元件 ref 回目前可見的任務按鈕或輸入欄；桌面保留原 opener，既有不搶焦、disabled/inert 及 StrictMode guard 保留。
- [#59](http://localhost:3030/hurricanesoft/trustforge/issues/59)：開發模式 StrictMode 的 session 驗證首次 abort 後允許存活 setup 完成讀取，過時結果仍不採用。原 0.30.0 compiled 本機產物正常的反例保留；不宣稱曾有生產服務故障。

## QA 與界線

作者已實跑相關 unit 及針對性瀏覽器回歸，原 RED、測試 fixture／同步修正失敗歷史均保留。完整 final-SHA E2E 與作者終檢結果另以 #57 的 immutable author receipt／raw log 為準；本文不預寫尚未執行的 PASS。

測試使用獨立 ephemeral loopback server、空 proxy、HTTP／WS 全攔與 service-worker block，只有合成 API fixture 和 fake key。未知 API fail closed；漏 browser route 仍由 server 拒絕；錯來源格會被原斷言拒絕。這是應用 HTTP／WS 邊界驗證，不是 OS 全 DNS／TCP 封包捕捉。測試快取逐 suite 獨立，結束只回收自己新建的快取。

## 發布狀態

原正常 pre-push、獨立終審、develop→main 整合、本機 runtime／產品驗收與鏡像同步待 root 後續受控流程完成；版號準備不代表已部署。release／生產、正式 authority、真 key 付費驗收維持 HOLD，既有外部依賴不變。本版未變更 DB/schema/migration、secret 或 hAuth，未啟用真實付費呼叫。
