"""SQLite 持久化层。

表设计：
- meetings          会议
- statements        发言编号（一场会议内唯一）
- segments          译音片段（一场会议内按 seq_no 唯一；补交沿用原序号）
- lists             补录单版本，只有一份 effective=1，重算期间旧单仍可查
- list_items        单内条目
- claims            补录认领（每句发言限领一次）
- audio_blobs       成品原始 WAV，整批只存一份（不按句复制）
- deliverables      每句成品：指向 audio_blob 的采样帧区间 [start, end)
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

DB_PATH = os.environ.get("DB_PATH", "/data/recordings.db")

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meetings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS statements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
    statement_no INTEGER NOT NULL,
    UNIQUE(meeting_id, statement_no)
);

CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
    seq_no      INTEGER NOT NULL,
    low_no      INTEGER NOT NULL,
    high_no     INTEGER NOT NULL,
    is_supplement INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(meeting_id, seq_no)
);

CREATE TABLE IF NOT EXISTS lists (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
    version     INTEGER NOT NULL,
    feasible    INTEGER NOT NULL,
    segment_count INTEGER NOT NULL,
    effective   INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(meeting_id, version)
);

CREATE TABLE IF NOT EXISTS list_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id     INTEGER NOT NULL REFERENCES lists(id),
    statement_no INTEGER NOT NULL,
    UNIQUE(list_id, statement_no)
);

CREATE TABLE IF NOT EXISTS claims (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
    statement_no INTEGER NOT NULL,
    list_version INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(meeting_id, statement_no)
);

-- 一批成品的原始 WAV，整批一条记录；按句下载时只按帧区间切片，不复制整份录音
CREATE TABLE IF NOT EXISTS audio_blobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
    nchannels   INTEGER NOT NULL,
    sampwidth   INTEGER NOT NULL,
    framerate   INTEGER NOT NULL,
    nframes     INTEGER NOT NULL,
    data        BLOB NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 每句成品：sample_start 含、sample_end 不含；每句至多一条（重录整体替换）
CREATE TABLE IF NOT EXISTS deliverables (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id),
    statement_no INTEGER NOT NULL,
    audio_blob_id INTEGER NOT NULL REFERENCES audio_blobs(id),
    sample_start INTEGER NOT NULL,
    sample_end  INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(meeting_id, statement_no)
);

CREATE INDEX IF NOT EXISTS idx_deliverables_blob
    ON deliverables(audio_blob_id);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    # FastAPI 的同步依赖在线程池里建连接、路由可能在另一线程使用；
    # check_same_thread=False 表示由调用方保证同一连接不会并发使用。
    conn = sqlite3.connect(
        db_path or DB_PATH, timeout=30, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: str | None = None) -> None:
    path = db_path or DB_PATH
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
