# TrustForge 首次商用 POC — Release Gate Checklist

> 對應 #1436。第一個商用 POC 交付前的最終 readiness gate。每項需有證據才可勾選。

## A. 信任與可稽核（Trust-first）
- [ ] 每個報告結論可展開追溯全部原始 claim_id 與來源
- [ ] 同輸入 deterministic 重跑結果一致（有回歸測試佐證）
- [ ] evidence content hash 驗證生效（#1428）
- [ ] scoring version 與 run lineage 契約齊備（#1426）
- [ ] snapshot isolation 強化（#1427）

## B. 資料源與連接器
- [ ] connector contract 定義完成，資料源狀態可見
- [ ] credential boundary 狀態在 runtime status 可見（#1429）
- [ ] 僅使用客戶授權的資料源；無未授權外部呼叫
- [ ] 秘密只存於 secret store，不落 log／argv／receipt

## C. 可靠度與維運
- [ ] 分析 package 的 retry 與 DLQ 可觀測（#1430）
- [ ] 上一份完整結果在新結果完成前保留（不 blank、不顯示半成品）（#1433）
- [ ] 稽核軌跡（audit log）完整且不可竄改
- [ ] 雲端備份＋可還原驗證（Cloud SQL backup receipt）

## D. 安全
- [ ] 服務安全標頭齊備（CSP/Permissions-Policy/X-Frame/nosniff/Referrer-Policy）
- [ ] API 私有（僅授權身分可呼叫）、Web 公開面最小化
- [ ] 最小權限 IAM；密碼才進 secret

## E. 產品與文件
- [ ] Dashboard 為決策支援畫面（非工程監控）（#1432）
- [ ] POC 一頁式說明＋提案範本（#1434）
- [ ] sample report 範本（#1431）
- [ ] 前端 transition 測試涵蓋完整結果保留（#1433）

## F. 商用合規邊界
- [ ] **不宣稱**任何未經核准的法規符合性（ISO/IEC 42001、EU AI Act conformity、CE）
- [ ] 商務文件、技術文件與驗收條件一致
- [ ] POC proposal 經雙方確認範圍與成功指標

## Gate 判定
全部 A–F 勾選且有證據 → POC 可交付。任一未過 → 記錄缺口、不得交付。
