# 完整產品儲存 migration（gcp-fullapp-storage）

前置：gcp-1475（trustforge schema + 三層角色）已套用。
內容：`trustforge.connector_cache`（cache backend）+ `trustforge.cost_ledger`（成本帳本）+ 三層授權。
對應程式：`PostgresCacheBackend`（ingestion/cache.py）、`PostgresLedger`（ledger.py），
`CACHE_BACKEND=postgres` / `COST_LEDGER_BACKEND=postgres` 啟用。
以 DBA 經 cloud-sql-proxy 跑；單一交易、可重跑。
後續：analysis_flow（20 表快照/jobs 子系統）postgres 迁移另案。
