-- 002_line_events_quota.sql：LINE Bot 的 Webhook 事件（冪等與狀態）與每日 LLM 額度
--
-- 依據：docs/schema.md 第八節（LINE-2a）；設計文件 claude/youbike-notes-2026-11-29-line2-design.md 第二節。
-- 本檔是 Redis 方案與 PostgreSQL-only 方案共用的部分；PostgreSQL 版限流表另放 003（選用）。
--
-- 執行方式（在專案根目錄，001 之後）：
--   psql -v ON_ERROR_STOP=1 -h <host> -U <user> -d <database> -f migrations/002_line_events_quota.sql
-- 套用後再執行 deploy/api-db-role.sql，才會授權給 youbike_api（該檔會 GRANT 本檔的三張表）。
--
-- 重複執行策略（與 001 相同）：
--   - 整個檔案包在單一 transaction 中，任何一步失敗都會全部回滾，不會只建一半。
--   - 刻意不用 IF NOT EXISTS：重複執行時直接失敗（relation already exists），
--     不讓資料庫和規格悄悄不一致。
--
-- 個資（設計定版 v1.4 8.5）：不存原始 LINE userId，只存 HMAC-SHA256 的 64 碼小寫十六進位值。
-- 保存期限（由清理工作刪除，不在本檔）：事件 7 天、每日用量 30 天。

BEGIN;

-- Webhook 事件：以 LINE 的 webhookEventId（ULID，26 字元）為主鍵做冪等控制。
-- 狀態轉移只用條件式 UPDATE（見 docs/schema.md 第八節），done 與 failed 為終止狀態。
CREATE TABLE line_webhook_events (
  webhook_event_id text        PRIMARY KEY,
  user_hash        text,
  event_type       text        NOT NULL,
  is_redelivery    boolean     NOT NULL DEFAULT false,
  status           text        NOT NULL DEFAULT 'received',
  received_at      timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),

  -- ULID 為 26 字元；上限放寬到 64，只擋空白與異常長度，不綁定格式
  CONSTRAINT line_events_id_chk
    CHECK (btrim(webhook_event_id) <> '' AND char_length(webhook_event_id) <= 64),
  -- 沒有 userId 的事件（例如部分群組事件）為 NULL
  CONSTRAINT line_events_user_hash_chk
    CHECK (user_hash IS NULL OR user_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT line_events_type_chk
    CHECK (btrim(event_type) <> '' AND char_length(event_type) <= 32),
  CONSTRAINT line_events_status_chk
    CHECK (status IN ('received', 'processing', 'done', 'failed')),
  CONSTRAINT line_events_time_order_chk
    CHECK (updated_at >= received_at)
);

-- 清理（received_at 超過 7 天）
CREATE INDEX line_events_received_at_idx ON line_webhook_events (received_at);
-- 逾時處理只掃尚未結束的事件
CREATE INDEX line_events_open_idx ON line_webhook_events (updated_at)
  WHERE status IN ('received', 'processing');

-- 個人每日用量：usage_date 由程式以 Asia/Taipei 日期計算後傳入。
-- tokens_used 供 LLM 階段結算（8.6.4），本階段只建立欄位，不寫入。
CREATE TABLE line_user_daily_usage (
  usage_date  date    NOT NULL,
  user_hash   text    NOT NULL,
  llm_calls   integer NOT NULL DEFAULT 0,
  tokens_used bigint  NOT NULL DEFAULT 0,

  PRIMARY KEY (usage_date, user_hash),
  CONSTRAINT line_user_usage_hash_chk   CHECK (user_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT line_user_usage_calls_chk  CHECK (llm_calls >= 0),
  CONSTRAINT line_user_usage_tokens_chk CHECK (tokens_used >= 0)
);

-- 全站每日用量：每天一列。扣除時固定先鎖這張表、再鎖個人表（避免死結）。
CREATE TABLE line_global_daily_usage (
  usage_date  date    PRIMARY KEY,
  llm_calls   integer NOT NULL DEFAULT 0,
  tokens_used bigint  NOT NULL DEFAULT 0,

  CONSTRAINT line_global_usage_calls_chk  CHECK (llm_calls >= 0),
  CONSTRAINT line_global_usage_tokens_chk CHECK (tokens_used >= 0)
);

COMMIT;
