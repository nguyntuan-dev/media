-- ============================================================
--  MediaFlow — mediaflow_database.sql
--  PostgreSQL Database Setup
--
--  Cách chạy (lần đầu):
--    psql -U postgres -f mediaflow_database.sql
--
--  Railway: tạo PostgreSQL plugin → Railway tự inject DATABASE_URL
--  Server tự tạo bảng qua SQLAlchemy (Base.metadata.create_all)
--  File này chỉ cần chạy thủ công nếu muốn seed data mẫu
-- ============================================================


-- ============================================================
--  1. TẠO DATABASE (bỏ qua nếu đã có hoặc dùng Railway)
-- ============================================================
-- CREATE DATABASE mediaflow
--     WITH OWNER = postgres ENCODING = 'UTF8' TEMPLATE = template0;
-- \c mediaflow;


-- ============================================================
--  2. BẢNG LỊCH SỬ TẢI XUỐNG
-- ============================================================
CREATE TABLE IF NOT EXISTS download_history (
    id          SERIAL              PRIMARY KEY,
    platform    VARCHAR(20)         NOT NULL,
    title       VARCHAR(500)        NOT NULL,
    quality     VARCHAR(20)         NOT NULL,
    format      VARCHAR(20)         NOT NULL,
    size        VARCHAR(30)         DEFAULT '~0 MB',
    source_url  TEXT,
    ip_address  VARCHAR(50),
    created_at  TIMESTAMPTZ         DEFAULT NOW()   -- timezone-aware
);

-- Indexes (IF NOT EXISTS để chạy lại không lỗi)
CREATE INDEX IF NOT EXISTS idx_history_platform   ON download_history(platform);
CREATE INDEX IF NOT EXISTS idx_history_created_at ON download_history(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_history_ip         ON download_history(ip_address);


-- ============================================================
--  3. BẢNG FILE ĐÃ TẢI
-- ============================================================
CREATE TABLE IF NOT EXISTS files (
    id           SERIAL              PRIMARY KEY,
    filename     VARCHAR(300)        NOT NULL,
    file_size    BIGINT              DEFAULT 0,
    download_url TEXT,               -- format: /files/<filename>
    platform     VARCHAR(20),
    format       VARCHAR(20),
    quality      VARCHAR(20),
    created_at   TIMESTAMPTZ         DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_files_platform   ON files(platform);
CREATE INDEX IF NOT EXISTS idx_files_created_at ON files(created_at DESC);


-- ============================================================
--  4. VIEW TIỆN ÍCH
-- ============================================================

-- Thống kê theo nền tảng
CREATE OR REPLACE VIEW stats_by_platform AS
SELECT
    platform,
    COUNT(*)                                AS total_downloads,
    ROUND(SUM(file_size) / (1024.0*1024), 1) AS total_mb,
    MAX(created_at)                         AS last_download
FROM files
GROUP BY platform
ORDER BY total_downloads DESC;

-- 50 lịch sử gần nhất
CREATE OR REPLACE VIEW recent_history AS
SELECT
    id, platform, title, quality, format, size, created_at
FROM download_history
ORDER BY created_at DESC
LIMIT 50;


-- ============================================================
--  5. DỮ LIỆU MẪU (optional — xóa nếu không cần)
-- ============================================================
-- INSERT INTO download_history (platform, title, quality, format, size, source_url, ip_address)
-- VALUES
--     ('tiktok',   'TikTok Video — @creator_vn',   '1080p', 'MP4',  '24 MB', 'https://tiktok.com/...', '127.0.0.1'),
--     ('youtube',  'YouTube — Top Trending 2025',  'Audio', 'MP3',  '8 MB',  'https://youtube.com/watch?v=abc', '127.0.0.1'),
--     ('facebook', 'Facebook — summer_clip',        '720p',  'MP4',  '15 MB', 'https://facebook.com/watch?v=xyz', '127.0.0.1');


-- ============================================================
--  6. KIỂM TRA KẾT QUẢ
-- ============================================================
SELECT table_name, pg_size_pretty(pg_total_relation_size(quote_ident(table_name))) AS size
FROM information_schema.tables
WHERE table_schema = 'public'
ORDER BY table_name;
