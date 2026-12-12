-- PostgreSQL schema (docker-compose). Mirrors the SQLite tables in
-- app/store.py so local runs and deployed runs share one data model.
CREATE TABLE IF NOT EXISTS chunks (
    id         SERIAL PRIMARY KEY,
    file       TEXT NOT NULL,
    start_line INT  NOT NULL,
    end_line   INT  NOT NULL,
    symbol     TEXT NOT NULL DEFAULT '',
    text       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file);
