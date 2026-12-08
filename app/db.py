"""SQLite 连接与表结构。

设计要点
--------
- ``reading_reports`` 是不可变的报数事件流水：常规上报 / 补报 / 更正（改报），
  更正带复核状态（pending / approved / rejected）与被替代报告指针。
- ``hourly_readings`` 是每个 (site, hour) 当前“已提交数据集”中的生效值，
  核算只读取这张表，保证一次查询看到同一份数据。
- 更正提交后即作为当前提交数据生效（临时值）；复核退回时把生效指针还原到
  原报告，原数据始终保留在流水里。
- ``accounting_runs`` 持久化每次核算的状态、输入快照哈希与结果，便于复核/重放。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sites (
    site_id TEXT PRIMARY KEY,
    name    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS response_activities (
    activity_id   TEXT PRIMARY KEY,
    site_id       TEXT NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    activity_date TEXT NOT NULL,              -- UTC 日历日 YYYY-MM-DD
    start_hour    INTEGER NOT NULL CHECK (start_hour BETWEEN 0 AND 23),
    end_hour      INTEGER NOT NULL CHECK (end_hour BETWEEN 1 AND 24),
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (start_hour < end_hour)
);
CREATE INDEX IF NOT EXISTS idx_activities_site_date
    ON response_activities(site_id, activity_date, start_hour);

CREATE TABLE IF NOT EXISTS reading_reports (
    report_id           TEXT PRIMARY KEY,
    site_id             TEXT NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    hour                TEXT NOT NULL,        -- UTC 整点键
    kwh                 REAL NOT NULL CHECK (kwh >= 0),
    report_kind         TEXT NOT NULL CHECK (report_kind IN ('initial','supplement','correction')),
    review_state        TEXT NOT NULL CHECK (review_state IN ('none','pending','approved','rejected')),
    prev_report_id      TEXT REFERENCES reading_reports(report_id),
    submitted_by        TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',
    submitted_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    reviewed_by         TEXT,
    reviewed_at         TEXT,
    review_note         TEXT,
    -- 复议留痕：该改报最近一次复议结论（none/approved/rejected）及对应案件/轮次/决定。
    -- 复议决定生效时会同时把 review_state 翻转为复议结论，使“按报送顺序取最新合格一笔”
    -- 的取数规则无需特殊分支即可覆盖复议通过/驳回的旧改报。
    recon_state         TEXT NOT NULL DEFAULT 'none' CHECK (recon_state IN ('none','approved','rejected')),
    recon_case_id       TEXT,
    recon_round_id      TEXT,
    recon_decision_id   TEXT,
    recon_decided_by    TEXT,
    recon_decided_at    TEXT,
    recon_note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_reports_site_hour
    ON reading_reports(site_id, hour, submitted_at);
CREATE INDEX IF NOT EXISTS idx_reports_review
    ON reading_reports(review_state, submitted_at);

-- 复议案件：复核员凭“原报告号”（一笔已通过/已退回的旧改报）发起。
-- 一个案件可含多个轮次（本轮编号 round_no）；只有案件当前轮次上的决定能结案，
-- 旧轮次迟到的决定一律 409 且不产生任何状态/读数变更。
CREATE TABLE IF NOT EXISTS reconsideration_cases (
    case_id             TEXT PRIMARY KEY,
    origin_report_id    TEXT NOT NULL REFERENCES reading_reports(report_id) ON DELETE CASCADE,
    site_id             TEXT NOT NULL,
    hour                TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('open','decided')),
    current_round       INTEGER NOT NULL DEFAULT 1 CHECK (current_round >= 1),
    origin_state        TEXT NOT NULL CHECK (origin_state IN ('approved','rejected')),
    initiated_by        TEXT NOT NULL DEFAULT '',
    reason              TEXT NOT NULL DEFAULT '',
    initiated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    decided_at          TEXT,
    final_decision      TEXT CHECK (final_decision IN ('approve','reject')),
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_recon_cases_origin
    ON reconsideration_cases(origin_report_id);
CREATE INDEX IF NOT EXISTS idx_recon_cases_site
    ON reconsideration_cases(site_id, status, initiated_at);

CREATE TABLE IF NOT EXISTS reconsideration_rounds (
    round_id    TEXT PRIMARY KEY,
    case_id     TEXT NOT NULL REFERENCES reconsideration_cases(case_id) ON DELETE CASCADE,
    round_no    INTEGER NOT NULL CHECK (round_no >= 1),
    status      TEXT NOT NULL CHECK (status IN ('open','decided','superseded')),
    opened_by   TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    opened_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    decided_at  TEXT,
    UNIQUE (case_id, round_no)
);
CREATE INDEX IF NOT EXISTS idx_recon_rounds_case
    ON reconsideration_rounds(case_id, round_no);

-- 历次复议决定（只追加）：每次有效决定一行，携带提交时的本轮编号与生效读数快照。
CREATE TABLE IF NOT EXISTS reconsideration_decisions (
    decision_id                   TEXT PRIMARY KEY,
    case_id                       TEXT NOT NULL REFERENCES reconsideration_cases(case_id) ON DELETE CASCADE,
    round_id                      TEXT NOT NULL REFERENCES reconsideration_rounds(round_id),
    round_no                      INTEGER NOT NULL,
    decision                      TEXT NOT NULL CHECK (decision IN ('approve','reject')),
    decided_by                    TEXT NOT NULL DEFAULT '',
    note                          TEXT NOT NULL DEFAULT '',
    submitted_at                  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    applied_effective_report_id   TEXT REFERENCES reading_reports(report_id),
    applied_kwh                   REAL
);
CREATE INDEX IF NOT EXISTS idx_recon_decisions_case
    ON reconsideration_decisions(case_id, submitted_at);

CREATE TABLE IF NOT EXISTS hourly_readings (
    site_id             TEXT NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    hour                TEXT NOT NULL,
    kwh                 REAL NOT NULL CHECK (kwh >= 0),
    effective_report_id TEXT NOT NULL REFERENCES reading_reports(report_id) ON DELETE CASCADE,
    version             INTEGER NOT NULL DEFAULT 1,
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (site_id, hour)
);
CREATE INDEX IF NOT EXISTS idx_readings_site_hour ON hourly_readings(site_id, hour);

CREATE TABLE IF NOT EXISTS accounting_runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id         TEXT NOT NULL,
    activity_id     TEXT NOT NULL,
    status          TEXT NOT NULL,           -- computed | pending_verification
    snapshot_hash   TEXT NOT NULL,
    data_revision   INTEGER NOT NULL,
    request_json    TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_runs_site ON accounting_runs(site_id, run_id);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('dataset_revision', '0');
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个连接。使用 autocommit 模式，事务由服务层显式控制。"""
    path = db_path or config.DB_PATH
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧版库做 additive 迁移（新表由 SCHEMA 的 IF NOT EXISTS 自动创建）。"""
    report_cols = {r["name"] for r in conn.execute("PRAGMA table_info(reading_reports)")}
    recon_columns = {
        "recon_state": "TEXT NOT NULL DEFAULT 'none'",
        "recon_case_id": "TEXT",
        "recon_round_id": "TEXT",
        "recon_decision_id": "TEXT",
        "recon_decided_by": "TEXT",
        "recon_decided_at": "TEXT",
        "recon_note": "TEXT",
    }
    for name, ddl in recon_columns.items():
        if name not in report_cols:
            conn.execute(f"ALTER TABLE reading_reports ADD COLUMN {name} {ddl}")


def init_db(conn: sqlite3.Connection) -> None:
    """建表、迁移并开启 WAL（持久化库时）。"""
    conn.executescript(SCHEMA)
    _migrate(conn)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        # 内存库或特殊文件系统上 WAL 不可用时退回默认模式。
        pass


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """显式事务上下文。

    写操作使用 ``BEGIN IMMEDIATE`` 立即取得写锁，保证“重叠校验 + 插入”
    等复合操作在并发请求下仍然串行、正确。
    """
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def bump_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT CAST(value AS INTEGER) AS rev FROM meta WHERE key='dataset_revision'"
    ).fetchone()
    rev = int(row["rev"]) + 1
    conn.execute(
        "UPDATE meta SET value=? WHERE key='dataset_revision'", (str(rev),)
    )
    return rev


def get_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT CAST(value AS INTEGER) AS rev FROM meta WHERE key='dataset_revision'"
    ).fetchone()
    return int(row["rev"]) if row else 0
