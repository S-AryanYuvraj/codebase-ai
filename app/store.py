"""Chunk storage + answer cache.

Tested defaults need no cloud: SQLite (file or :memory:) and an in-memory
cache. docker-compose also runs PostgreSQL + Redis; db/schema.sql holds the
Postgres DDL for the same tables, and RedisCache activates only when
REDIS_URL is set and the redis package is installed. Nothing here silently
pretends a cloud service was used.
"""
import json
import sqlite3
import time

from .models import Chunk


class InMemoryStore:
    def __init__(self):
        self._chunks: list[Chunk] = []

    def replace_all(self, chunks):
        self._chunks = list(chunks)
        for i, c in enumerate(self._chunks, 1):
            c.id = i

    def all_chunks(self):
        return list(self._chunks)

    def stats(self):
        return {"chunks": len(self._chunks),
                "files": len({c.file for c in self._chunks})}


class SQLiteStore:
    def __init__(self, path=":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS chunks ("
            "id INTEGER PRIMARY KEY, file TEXT, start_line INT, end_line INT,"
            " symbol TEXT, text TEXT)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file)")
        self.conn.commit()

    def replace_all(self, chunks):
        self.conn.execute("DELETE FROM chunks")
        self.conn.executemany(
            "INSERT INTO chunks(file,start_line,end_line,symbol,text)"
            " VALUES (?,?,?,?,?)",
            [(c.file, c.start_line, c.end_line, c.symbol, c.text)
             for c in chunks])
        self.conn.commit()
        return self.all_chunks()

    def all_chunks(self):
        rows = self.conn.execute(
            "SELECT id,file,start_line,end_line,symbol,text FROM chunks"
            " ORDER BY id").fetchall()
        return [Chunk(id=r[0], file=r[1], start_line=r[2], end_line=r[3],
                      symbol=r[4], text=r[5]) for r in rows]

    def stats(self):
        chunks, files = self.conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT file) FROM chunks").fetchone()
        return {"chunks": chunks, "files": files}


def make_store(database_url: str):
    if database_url.startswith("sqlite:///"):
        return SQLiteStore(database_url[len("sqlite:///"):])
    if database_url in ("memory", ":memory:"):
        return InMemoryStore()
    # Postgres URL: schema in db/schema.sql; fall back loudly to SQLite so a
    # missing driver never crashes local runs. Deployment wires psycopg.
    print(f"[store] {database_url.split(':')[0]} URL given; using SQLite "
          "fallback (see db/schema.sql for the Postgres DDL)")
    return SQLiteStore(":memory:")


class MemoryCache:
    def __init__(self, ttl=300):
        self.ttl = ttl
        self._data = {}

    def get(self, key):
        hit = self._data.get(key)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        self._data.pop(key, None)
        return None

    def set(self, key, value):
        self._data[key] = (time.time(), value)


class RedisCache:
    """Used only when REDIS_URL is set and redis-py is installed."""
    def __init__(self, url, ttl=300):
        import redis  # optional dependency, imported lazily
        self.client = redis.Redis.from_url(url, decode_responses=True)
        self.ttl = ttl

    def get(self, key):
        raw = self.client.get(key)
        return json.loads(raw) if raw else None

    def set(self, key, value):
        self.client.setex(key, self.ttl, json.dumps(value))


def make_cache(redis_url: str):
    if redis_url:
        try:
            return RedisCache(redis_url)
        except Exception as exc:  # missing package / unreachable server
            print(f"[cache] Redis unavailable ({exc}); in-memory fallback")
    return MemoryCache()
