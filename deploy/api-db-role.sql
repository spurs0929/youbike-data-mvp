-- YouBike API-3：API 專用的資料庫角色 youbike_api（查詢資料唯讀；LINE-2a 起可寫 LINE 事件與額度三張表）
--
-- 執行方式（VM，以 postgres 超級使用者連到 youbike 資料庫）：
--   sudo -u postgres psql -d youbike -v ON_ERROR_STOP=1 -f /opt/youbike-api/deploy/api-db-role.sql
--
-- - 角色名稱與系統使用者 youbike_api 相同（底線），peer 驗證直接對應，不使用 pg_ident.conf。
-- - 沒有密碼：只允許本機 Unix socket（pg_hba 的 local … peer），postgresql-youbike.conf 不監聽 TCP。
-- - 只授予 API 查詢用到的三張表的 SELECT（src/repository.py：stations、station_snapshots、fetch_batches）。
--   station_hourly_stats 尚未使用，不授權。
-- - LINE-2a（migration 002）：LINE Bot 的事件與每日額度三張表，授予 SELECT、INSERT、UPDATE。
--   不授予 DELETE、TRUNCATE：保存期限到期的清理由資料表擁有者 youbike 執行，API 角色不刪資料。
--   因此本檔必須在 002 套用之後執行（表不存在時 GRANT 失敗，ON_ERROR_STOP 會停下）。
-- - default_transaction_read_only 維持 on：寫入 LINE 三張表時，程式以 BEGIN READ WRITE 明確開啟讀寫交易。
--   這只是預設值，不是安全邊界；真正擋住寫入既有資料表的是上面的資料表權限（見 api-db-role-check.sql）。
-- - 縱深防禦：預設唯讀交易、單一查詢逾時、連線數上限（連線池最多 4 條，留 2 條給手動檢查）。
-- - 可重複執行（角色已存在時只更新設定與權限）。

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'youbike_api') THEN
        CREATE ROLE youbike_api LOGIN;
    END IF;
END
$$;

ALTER ROLE youbike_api
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    CONNECTION LIMIT 6;

ALTER ROLE youbike_api SET default_transaction_read_only = on;
ALTER ROLE youbike_api SET statement_timeout = '5s';
ALTER ROLE youbike_api SET idle_in_transaction_session_timeout = '30s';

GRANT CONNECT ON DATABASE youbike TO youbike_api;
GRANT USAGE ON SCHEMA public TO youbike_api;
GRANT SELECT ON TABLE stations, station_snapshots, fetch_batches TO youbike_api;
GRANT SELECT, INSERT, UPDATE ON TABLE line_webhook_events, line_user_daily_usage, line_global_daily_usage TO youbike_api;
