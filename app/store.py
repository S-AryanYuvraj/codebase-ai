"""Chunk storage + answer cache.

Defaults need no external service: SQLite and an in-memory cache.
Docker Compose sets ``DATABASE_URL=postgresql://...`` and
``REDIS_URL=redis://...``, which select the PostgreSQL store (psycopg) and
the Redis cache below. If a configured PostgreSQL/Redis is unreachable the
service falls back to SQLite/in-memory, logs a warning, and reports the
store/cache actually in use in ``GET /api/health`` -- it never silently
pretends the configured service was used.

All SQL is parameterized; no query is built from user input.
"""
import copy
import json
import logging
import sqlite3
import threading
import time

from .models import Chunk

log = logging.getLogger(__name__)

_CREATE_SQLITE = (
    "CREATE TABLE IF NOT EXISTS chunks ("
    "id INTEGER PRIMARY KEY, file TEXT, start_line INT, end_line INT,"
    " symbol TEXT, text TEXT)")
_CREATE_POSTGRES = (
    "CREATE TABLE IF NOT EXISTS chunks ("
    "id SERIAL PRIMARY KEY, file TEXT NOT NULL, start_line INT NOT NULL,"
    " end_line INT NOT NULL, symbol TEXT NOT NULL DEFAULT '',"
    " text TEXT NOT NULL)")
_CREATE_INDEX = "CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file)"


class InMemoryStore:
    kind = "memory"

    def __init__(self):
        self._chunks: list[Chunk] = []
        self._lock = threading.Lock()

    def replace_all(self, chunks):
        with self._lock:
            self._chunks = list(chunks)
            for i, c in enumerate(self._chunks, 1):
                c.id = i

    def all_chunks(self):
        with self._lock:
            return list(self._chunks)

    def stats(self):
        with self._lock:
            return {"chunks": len(self._chunks),
                    "files": len({c.file for c in self._chunks})}


class SQLiteStore:
    kind = "sqlite"

    def __init__(self, path=":memory:"):
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        with self._lock:
            self.conn.execute(_CREATE_SQLITE)
            self.conn.execute(_CREATE_INDEX)
            self.conn.commit()

    def replace_all(self, chunks):
        with self._lock:
            self.conn.execute("DELETE FROM chunks")
            self.conn.executemany(
                "INSERT INTO chunks(file,start_line,end_line,symbol,text)"
                " VALUES (?,?,?,?,?)",
                [(c.file, c.start_line, c.end_line, c.symbol, c.text)
                 for c in chunks])
            self.conn.commit()

    def all_chunks(self):
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,file,start_line,end_line,symbol,text FROM chunks"
                " ORDER BY id").fetchall()
        return [Chunk(id=r[0], file=r[1], start_line=r[2], end_line=r[3],
                      symbol=r[4], text=r[5]) for r in rows]

    def stats(self):
        with self._lock:
            chunks, files = self.conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT file) FROM chunks"
            ).fetchone()
        return {"chunks": chunks, "files": files}


class PostgresStore:
    """PostgreSQL store used by the Docker Compose deployment.

    Mirrors db/schema.sql. A single connection guarded by a lock is enough
    for this single-process service; it is not a connection pool.
    """
    kind = "postgresql"

    def __init__(self, url, connect_timeout=5):
        import psycopg  # installed from requirements.txt; lazy so the
        # stdlib-only core tests run without it.
        self._lock = threading.Lock()
        self.conn = psycopg.connect(url, connect_timeout=connect_timeout,
                                    autocommit=True)
        with self._lock, self.conn.cursor() as cur:
            cur.execute(_CREATE_POSTGRES)
            cur.execute(_CREATE_INDEX)

    def replace_all(self, chunks):
        with self._lock, self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("DELETE FROM chunks")
            cur.executemany(
                "INSERT INTO chunks(file,start_line,end_line,symbol,text)"
                " VALUES (%s,%s,%s,%s,%s)",
                [(c.file, c.start_line, c.end_line, c.symbol, c.text)
                 for c in chunks])

    def all_chunks(self):
        with self._lock, self.conn.cursor() as cur:
            cur.execute(
                "SELECT id,file,start_line,end_line,symbol,text FROM chunks"
                " ORDER BY id")
            rows = cur.fetchall()
        return [Chunk(id=r[0], file=r[1], start_line=r[2], end_line=r[3],
                      symbol=r[4], text=r[5]) for r in rows]

    def stats(self):
        with self._lock, self.conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*), COUNT(DISTINCT file) FROM chunks")
            chunks, files = cur.fetchone()
        return {"chunks": chunks, "files": files}


def make_store(database_url: str):
    url = (database_url or "").strip()
    if url in ("memory", ":memory:"):
        return InMemoryStore()
    if url.startswith("sqlite:///"):
        return SQLiteStore(url[len("sqlite:///"):])
    if url.startswith(("postgresql://", "postgres://")):
        try:
            return PostgresStore(url)
        except Exception:
            log.exception("PostgreSQL unavailable; falling back to "
                          "in-memory SQLite (health reports store=sqlite)")
            return SQLiteStore(":memory:")
    if url:
        log.warning("unrecognised DATABASE_URL scheme %r; using SQLite",
                    url.split(":", 1)[0])
    return SQLiteStore(":memory:")


class MemoryCache:
    kind = "memory"

    def __init__(self, ttl=300, max_entries=512):
        self.ttl = ttl
        self.max_entries = max_entries
        self._data = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._data.get(key)
            if hit and time.time() - hit[0] < self.ttl:
                return copy.deepcopy(hit[1])
            self._data.pop(key, None)
            return None

    def set(self, key, value):
        with self._lock:
            if key not in self._data and len(self._data) >= self.max_entries:
                self._data.pop(next(iter(self._data)))  # evict oldest
            self._data[key] = (time.time(), copy.deepcopy(value))

    def clear(self):
        with self._lock:
            self._data.clear()


class RedisCache:
    """Used only when REDIS_URL is set. Pings on construction so an
    unreachable Redis is detected at startup, not on the first request."""
    kind = "redis"

    def __init__(self, url, ttl=300):
        import redis  # installed from requirements.txt; lazy import.
        self.client = redis.Redis.from_url(
            url, decode_responses=True, socket_connect_timeout=2,
            socket_timeout=2)
        self.client.ping()
        self.ttl = ttl

    def get(self, key):
        raw = self.client.get(key)
        return json.loads(raw) if raw else None

    def set(self, key, value):
        self.client.setex(key, self.ttl, json.dumps(value))

    def clear(self):
        for key in self.client.scan_iter(match="ask:*", count=100):
            self.client.delete(key)


def make_cache(redis_url: str):
    if redis_url:
        try:
            return RedisCache(redis_url)
        except Exception:
            log.exception("Redis unavailable; in-memory cache fallback "
                          "(health reports cache=memory)")
    return MemoryCache()
