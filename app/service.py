"""核算与报数工作流的领域服务。

所有核算都在单个 SQLite 只读事务中完成：事务开始后的第一次读建立快照，
因此一次查询涉及的活动、生效电量、基准日选择始终来自同一份已提交数据。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import date, timedelta
from typing import Any, Optional

from . import config
from .db import bump_revision, get_revision, transaction
from .errors import ConflictError, NotFoundError, ValidationError
from .timeutil import (
    format_dt,
    hour_datetime,
    hour_key_for,
    iter_hour_keys,
    now_iso,
    parse_date,
)


# --------------------------------------------------------------------------- #
# 通用序列化 / 标识
# --------------------------------------------------------------------------- #

def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


def site_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {"site_id": row["site_id"], "name": row["name"], "created_at": row["created_at"]}


def activity_dict(row: sqlite3.Row) -> dict[str, Any]:
    day = parse_date(row["activity_date"])
    start_dt = hour_datetime(day, row["start_hour"])
    end_dt = hour_datetime(day, row["end_hour"])
    return {
        "activity_id": row["activity_id"],
        "site_id": row["site_id"],
        "activity_date": row["activity_date"],
        "start_hour": row["start_hour"],
        "end_hour": row["end_hour"],
        "start_at": format_dt(start_dt),
        "end_at": format_dt(end_dt),
        "hours": iter_hour_keys(start_dt, end_dt),
        "duration_hours": row["end_hour"] - row["start_hour"],
        "note": row["note"],
        "created_at": row["created_at"],
    }


def reading_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "site_id": row["site_id"],
        "hour": row["hour"],
        "kwh": row["kwh"],
        "effective_report_id": row["effective_report_id"],
        "version": row["version"],
        "updated_at": row["updated_at"],
    }


def report_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "report_id": row["report_id"],
        "site_id": row["site_id"],
        "hour": row["hour"],
        "kwh": row["kwh"],
        "report_kind": row["report_kind"],
        "review_state": row["review_state"],
        "prev_report_id": row["prev_report_id"],
        "submitted_by": row["submitted_by"],
        "note": row["note"],
        "submitted_at": row["submitted_at"],
        "reviewed_by": row["reviewed_by"],
        "reviewed_at": row["reviewed_at"],
        "review_note": row["review_note"],
        "recon_state": row["recon_state"] if "recon_state" in row.keys() else "none",
        "recon_case_id": row["recon_case_id"] if "recon_case_id" in row.keys() else None,
        "recon_round_id": row["recon_round_id"] if "recon_round_id" in row.keys() else None,
        "recon_decision_id": row["recon_decision_id"] if "recon_decision_id" in row.keys() else None,
        "recon_decided_by": row["recon_decided_by"] if "recon_decided_by" in row.keys() else None,
        "recon_decided_at": row["recon_decided_at"] if "recon_decided_at" in row.keys() else None,
        "recon_note": row["recon_note"] if "recon_note" in row.keys() else None,
    }


# --------------------------------------------------------------------------- #
# 统一取数规则：按最初报送顺序取最新一笔合格报告
# --------------------------------------------------------------------------- #
#
# 合格集合（任务口径）：初报(initial)、补报(supplement)、普通待复核改报
# (correction + pending)、已通过的改报(correction + approved)。
# 已退回(rejected)的改报、以及非 correction 的其它状态不存在（initial/supplement
# 恒为 none）。排序以“最初报送顺序”为准：submitted_at 之后用隐式 rowid 做
# 同一毫秒内的确定性 tie-break，取顺序中的最后一笔（最新）。
ELIGIBLE_REPORT_WHERE = (
    "(report_kind IN ('initial','supplement') "
    "OR (report_kind = 'correction' AND review_state IN ('pending','approved')))"
)


def list_reports_for_hour_ordered(
    conn: sqlite3.Connection, site_id: str, hour: str
) -> list[sqlite3.Row]:
    """该小时全部报数流水，按最初报送顺序（最早在前）返回。"""
    return conn.execute(
        f"""
        SELECT * FROM reading_reports
         WHERE site_id=? AND hour=?
         ORDER BY submitted_at ASC, rowid ASC
        """,
        (site_id, hour),
    ).fetchall()


def select_effective_report_row(
    conn: sqlite3.Connection, site_id: str, hour: str
) -> Optional[sqlite3.Row]:
    """按统一取数规则返回该小时当前应生效的那笔报告（最新一笔合格报告）。"""
    return conn.execute(
        f"""
        SELECT * FROM reading_reports
         WHERE site_id=? AND hour=? AND {ELIGIBLE_REPORT_WHERE}
         ORDER BY submitted_at DESC, rowid DESC
         LIMIT 1
        """,
        (site_id, hour),
    ).fetchone()


def recompute_effective_reading(
    conn: sqlite3.Connection, site_id: str, hour: str
) -> Optional[sqlite3.Row]:
    """按取数规则重建 ``hourly_readings`` 中该小时的生效指针（必须在写事务内调用）。

    指针指向的报告变化时 version+1；指针未变则只返回当前行。任何报数/复核/复议
    状态变更后都经由本函数落生效值，保证“读数查询、核算、退回取数”同一条规则。
    """
    selected = select_effective_report_row(conn, site_id, hour)
    existing = conn.execute(
        "SELECT * FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
    ).fetchone()
    if selected is None:
        if existing is not None:
            conn.execute(
                "DELETE FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
            )
        return None
    if existing is None:
        return conn.execute(
            """
            INSERT INTO hourly_readings(site_id, hour, kwh, effective_report_id, version)
            VALUES (?, ?, ?, ?, 1)
            RETURNING *
            """,
            (site_id, hour, selected["kwh"], selected["report_id"]),
        ).fetchone()
    if existing["effective_report_id"] != selected["report_id"]:
        return conn.execute(
            """
            UPDATE hourly_readings
               SET kwh=?, effective_report_id=?, version=version+1,
                   updated_at=?
             WHERE site_id=? AND hour=?
            RETURNING *
            """,
            (
                selected["kwh"],
                selected["report_id"],
                now_iso(),
                site_id,
                hour,
            ),
        ).fetchone()
    # 指针未变；报告值不可变，仅回读。
    return existing


def reconcile_all_effective_readings(conn: sqlite3.Connection) -> int:
    """启动自愈：对所有出现过报数的 (site, hour) 按规则重建生效指针。

    返回处理的小时数。幂等；用于旧库升级或任何绕过服务层写入后的对齐。
    """
    keys = conn.execute(
        "SELECT DISTINCT site_id, hour FROM reading_reports"
    ).fetchall()
    count = 0
    with transaction(conn, immediate=True):
        for key in keys:
            recompute_effective_reading(conn, key["site_id"], key["hour"])
            count += 1
        conn.execute(
            """
            DELETE FROM hourly_readings
             WHERE NOT EXISTS (
                 SELECT 1 FROM reading_reports rr
                  WHERE rr.site_id = hourly_readings.site_id
                    AND rr.hour = hourly_readings.hour
             )
            """
        )
    return count


def ensure_site(conn: sqlite3.Connection, site_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sites WHERE site_id=?", (site_id,)).fetchone()
    if row is None:
        raise NotFoundError("site", site_id)
    return row


# --------------------------------------------------------------------------- #
# 场地
# --------------------------------------------------------------------------- #

def create_site(conn: sqlite3.Connection, site_id: str, name: Optional[str]) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        exists = conn.execute("SELECT 1 FROM sites WHERE site_id=?", (site_id,)).fetchone()
        if exists:
            raise ConflictError(f"场地已存在: {site_id}", {"site_id": site_id})
        conn.execute(
            "INSERT INTO sites(site_id, name) VALUES (?, ?)",
            (site_id, name or site_id),
        )
        bump_revision(conn)
        row = conn.execute("SELECT * FROM sites WHERE site_id=?", (site_id,)).fetchone()
    return site_dict(row)


def list_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM response_activities a WHERE a.site_id=s.site_id) AS activity_count,
               (SELECT COUNT(*) FROM hourly_readings r WHERE r.site_id=s.site_id) AS reading_hour_count
        FROM sites s ORDER BY s.created_at, s.site_id
        """
    ).fetchall()
    result = []
    for r in rows:
        d = site_dict(r)
        d["activity_count"] = r["activity_count"]
        d["reading_hour_count"] = r["reading_hour_count"]
        result.append(d)
    return result


def get_site(conn: sqlite3.Connection, site_id: str) -> dict[str, Any]:
    return site_dict(ensure_site(conn, site_id))


# --------------------------------------------------------------------------- #
# 响应活动
# --------------------------------------------------------------------------- #

def create_activity(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    activity_date: str,
    start_hour: int,
    end_hour: int,
    activity_id: Optional[str] = None,
    note: str = "",
) -> dict[str, Any]:
    day = parse_date(activity_date)  # 校验日期
    if not (0 <= start_hour <= 23 and 1 <= end_hour <= 24 and start_hour < end_hour):
        raise ValidationError("活动整点区间非法：需 0<=start<end<=24")
    ensure_site(conn, site_id)

    aid = activity_id or f"ACT-{day.isoformat().replace('-', '')}-{site_id}-{start_hour:02d}{end_hour:02d}-{uuid.uuid4().hex[:8]}"
    with transaction(conn, immediate=True):
        if conn.execute("SELECT 1 FROM response_activities WHERE activity_id=?", (aid,)).fetchone():
            raise ConflictError(f"活动 ID 已存在: {aid}", {"activity_id": aid})
        # 同一场地、同一 UTC 日的半开区间重叠判定；首尾相接不算重叠。
        overlap = conn.execute(
            """
            SELECT activity_id, start_hour, end_hour FROM response_activities
            WHERE site_id=? AND activity_date=? AND start_hour < ? AND end_hour > ?
            """,
            (site_id, day.isoformat(), end_hour, start_hour),
        ).fetchall()
        if overlap:
            raise ConflictError(
                "同一场地当日活动时段不得重叠（首尾相接允许）",
                {
                    "overlapping_activities": [dict(r) for r in overlap],
                    "requested": {"start_hour": start_hour, "end_hour": end_hour},
                },
            )
        conn.execute(
            """
            INSERT INTO response_activities
                (activity_id, site_id, activity_date, start_hour, end_hour, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (aid, site_id, day.isoformat(), start_hour, end_hour, note),
        )
        bump_revision(conn)
        row = conn.execute("SELECT * FROM response_activities WHERE activity_id=?", (aid,)).fetchone()
    return activity_dict(row)


def list_activities(
    conn: sqlite3.Connection, site_id: Optional[str] = None, activity_date: Optional[str] = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM response_activities WHERE 1=1"
    params: list[Any] = []
    if site_id:
        sql += " AND site_id=?"
        params.append(site_id)
    if activity_date:
        parse_date(activity_date)
        sql += " AND activity_date=?"
        params.append(activity_date)
    sql += " ORDER BY activity_date, start_hour, activity_id"
    return [activity_dict(r) for r in conn.execute(sql, params).fetchall()]


def get_activity_row(conn: sqlite3.Connection, activity_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM response_activities WHERE activity_id=?", (activity_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("activity", activity_id)
    return row


def delete_activity(conn: sqlite3.Connection, activity_id: str) -> dict[str, Any]:
    get_activity_row(conn, activity_id)
    with transaction(conn, immediate=True):
        conn.execute("DELETE FROM response_activities WHERE activity_id=?", (activity_id,))
        bump_revision(conn)
    return {"deleted": True, "activity_id": activity_id}


# --------------------------------------------------------------------------- #
# 电量报数 / 补报 / 更正 / 复核
# --------------------------------------------------------------------------- #

def _insert_report(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    hour: str,
    kwh: float,
    report_kind: str,
    review_state: str,
    prev_report_id: Optional[str],
    submitted_by: str,
    note: str,
) -> sqlite3.Row:
    report_id = new_id("RPT")
    return conn.execute(
        """
        INSERT INTO reading_reports
            (report_id, site_id, hour, kwh, report_kind, review_state,
             prev_report_id, submitted_by, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING *
        """,
        (report_id, site_id, hour, kwh, report_kind, review_state,
         prev_report_id, submitted_by, note),
    ).fetchone()


def submit_reading(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    hour: str,
    kwh: float,
    report_type: str = "initial",
    submitted_by: str = "",
    note: str = "",
) -> dict[str, Any]:
    """首次上报或对缺报小时的补报：写入后立即成为该小时生效值。"""
    ensure_site(conn, site_id)
    if report_type not in ("initial", "supplement"):
        raise ValidationError("report_type 只能是 initial 或 supplement")
    with transaction(conn, immediate=True):
        current = conn.execute(
            "SELECT * FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
        ).fetchone()
        if current is not None:
            raise ConflictError(
                f"小时 {hour} 已有生效电量；修改请走更正接口 /api/v1/corrections",
                {"hour": hour, "current": reading_dict(current)},
            )
        report = _insert_report(
            conn,
            site_id=site_id,
            hour=hour,
            kwh=kwh,
            report_kind=report_type,
            review_state="none",
            prev_report_id=None,
            submitted_by=submitted_by,
            note=note,
        )
        reading = recompute_effective_reading(conn, site_id, hour)
        revision = bump_revision(conn)
        return {
            "ok": True,
            "data_revision": revision,
            "report": report_dict(report),
            "reading": reading_dict(reading),
        }


def submit_readings_bulk(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> dict[str, Any]:
    """批量上报/补报，单事务原子提交；任一小时已存在则整批失败。"""
    if not items:
        raise ValidationError("批量电量不能为空")
    site_ids = {str(it["site_id"]) for it in items}
    with transaction(conn, immediate=True):
        for sid in site_ids:
            ensure_site(conn, sid)
        results: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            site_id = str(item["site_id"])
            hour = str(item["hour"])
            kwh = float(item["kwh"])
            report_type = str(item.get("report_type") or "initial")
            if report_type not in ("initial", "supplement"):
                raise ValidationError(f"第 {index} 条 report_type 非法: {report_type}")
            current = conn.execute(
                "SELECT 1 FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
            ).fetchone()
            if current is not None:
                raise ConflictError(
                    f"第 {index} 条小时 {hour} 已有生效电量；修改请走更正接口",
                    {"index": index, "hour": hour},
                )
            report = _insert_report(
                conn,
                site_id=site_id,
                hour=hour,
                kwh=kwh,
                report_kind=report_type,
                review_state="none",
                prev_report_id=None,
                submitted_by=str(item.get("submitted_by") or ""),
                note=str(item.get("note") or ""),
            )
            recompute_effective_reading(conn, site_id, hour)
            results.append({"hour": hour, "report_id": report["report_id"], "kwh": kwh})
        revision = bump_revision(conn)
    return {"ok": True, "data_revision": revision, "inserted": len(results), "items": results}


def submit_correction(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    hour: str,
    kwh: float,
    submitted_by: str = "",
    note: str = "",
) -> dict[str, Any]:
    """更正（改报）已有小时电量。

    提交后新值即进入“当前已提交数据”并参与核算（临时生效）；该改报处于
    pending，等待复核。同一 (site, hour) 同时只允许一笔待复核改报，
    保证退回时可以明确还原到唯一原数据。
    """
    ensure_site(conn, site_id)
    with transaction(conn, immediate=True):
        current = conn.execute(
            "SELECT * FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
        ).fetchone()
        if current is None:
            raise ConflictError(
                f"小时 {hour} 尚无实测电量，不能更正；缺报请先用 /api/v1/readings 补报",
                {"hour": hour},
            )
        pending = conn.execute(
            """
            SELECT report_id FROM reading_reports
            WHERE site_id=? AND hour=? AND review_state='pending'
            LIMIT 1
            """,
            (site_id, hour),
        ).fetchone()
        if pending is not None:
            raise ConflictError(
                "该小时已有待复核改报，请先复核（通过或退回）后再提交新的更正",
                {"pending_report_id": pending["report_id"]},
            )
        report = _insert_report(
            conn,
            site_id=site_id,
            hour=hour,
            kwh=kwh,
            report_kind="correction",
            review_state="pending",
            prev_report_id=current["effective_report_id"],
            submitted_by=submitted_by,
            note=note,
        )
        # 新待复核改报是该小时报送顺序中最新的合格报告 -> 规则选出的生效值即新值。
        reading = recompute_effective_reading(conn, site_id, hour)
        revision = bump_revision(conn)
        return {
            "ok": True,
            "data_revision": revision,
            "report": report_dict(report),
            "reading": reading_dict(reading),
        }


def review_report(
    conn: sqlite3.Connection,
    report_id: str,
    *,
    approve: bool,
    reviewed_by: str = "",
    note: Optional[str] = None,
) -> dict[str, Any]:
    """复核一笔普通（第一轮）改报。

    - 通过：改报标记 approved，继续作为“已通过的改报”参与取数。
    - 退回：改报标记 rejected（退出合格集合），随后按统一取数规则
      （初报/补报/普通待复核/已通过改报中按最初报送顺序取最新一笔）
      重建该小时生效读数；规则会自然落到链上最近的合格报告，而不是
      机械还原 prev 指针——退回取数同样遵守这条规则。
    """
    with transaction(conn, immediate=True):
        report = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if report is None:
            raise NotFoundError("report", report_id)
        if report["report_kind"] != "correction":
            raise ConflictError("只有更正（改报）报告需要复核", {"report_id": report_id})
        if report["review_state"] != "pending":
            raise ConflictError(
                f"该改报已复核，当前状态为 {report['review_state']}",
                {"report_id": report_id, "review_state": report["review_state"]},
            )

        review_note = note or ""
        if not approve and note is None:
            review_note = "复核退回"
        new_state = "approved" if approve else "rejected"
        conn.execute(
            """
            UPDATE reading_reports
               SET review_state=?, reviewed_by=?, reviewed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                   review_note=?
             WHERE report_id=?
            """,
            (new_state, reviewed_by, review_note, report_id),
        )

        # 无论通过还是退回，都用统一取数规则重建生效指针：
        # 通过时指针本就指向该改报（提交时已临时生效），重建为 no-op；
        # 退回时该改报被排除，指针落到报送顺序中最近的其它合格报告。
        reading = recompute_effective_reading(
            conn, report["site_id"], report["hour"]
        )
        updated_report = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        revision = bump_revision(conn)
        return {
            "ok": True,
            "data_revision": revision,
            "report": report_dict(updated_report),
            "reading": reading_dict(reading),
        }


def list_readings(
    conn: sqlite3.Connection, site_id: str, start: Optional[str] = None, end: Optional[str] = None
) -> list[dict[str, Any]]:
    ensure_site(conn, site_id)
    sql = """
        SELECT h.site_id, h.hour, h.kwh, h.effective_report_id, h.version, h.updated_at,
               r.report_kind, r.review_state, r.submitted_by, r.submitted_at AS report_submitted_at
          FROM hourly_readings h
          JOIN reading_reports r ON r.report_id = h.effective_report_id
         WHERE h.site_id=?
    """
    params: list[Any] = [site_id]
    if start:
        sql += " AND h.hour >= ?"
        params.append(start)
    if end:
        sql += " AND h.hour <= ?"
        params.append(end)
    sql += " ORDER BY h.hour"
    rows = conn.execute(sql, params).fetchall()
    result = []
    for r in rows:
        d = reading_dict(r)
        d["report_kind"] = r["report_kind"]
        d["review_state"] = r["review_state"]
        d["submitted_by"] = r["submitted_by"]
        d["report_submitted_at"] = r["report_submitted_at"]
        result.append(d)
    return result


def list_reports(
    conn: sqlite3.Connection,
    *,
    site_id: Optional[str] = None,
    hour: Optional[str] = None,
    state: Optional[str] = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM reading_reports WHERE 1=1"
    params: list[Any] = []
    if site_id:
        sql += " AND site_id=?"
        params.append(site_id)
    if hour:
        sql += " AND hour=?"
        params.append(hour)
    if state:
        sql += " AND review_state=?"
        params.append(state)
    sql += " ORDER BY submitted_at DESC, rowid DESC LIMIT ?"
    params.append(min(max(limit, 1), 2000))
    return [report_dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# 复议：旧改报重新审理（案件 / 轮次 / 决定，轮次 fencing）
# --------------------------------------------------------------------------- #

def recon_round_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "round_id": row["round_id"],
        "case_id": row["case_id"],
        "round_no": row["round_no"],
        "round_number": row["round_no"],  # 便于不同调用方取“本轮编号”
        "status": row["status"],          # open | decided | superseded
        "opened_by": row["opened_by"],
        "reason": row["reason"],
        "opened_at": row["opened_at"],
        "decided_at": row["decided_at"],
    }


def recon_decision_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "decision_id": row["decision_id"],
        "case_id": row["case_id"],
        "round_id": row["round_id"],
        "round_no": row["round_no"],
        "decision": row["decision"],      # approve | reject
        "decided_by": row["decided_by"],
        "note": row["note"],
        "submitted_at": row["submitted_at"],
        "applied_effective_report_id": row["applied_effective_report_id"],
        "applied_kwh": row["applied_kwh"],
    }


def recon_case_dict(
    row: sqlite3.Row,
    *,
    rounds: Optional[list[sqlite3.Row]] = None,
    decisions: Optional[list[sqlite3.Row]] = None,
    origin: Optional[sqlite3.Row] = None,
) -> dict[str, Any]:
    rounds = list(rounds or [])
    decisions = list(decisions or [])
    return {
        "case_id": row["case_id"],
        "origin_report_id": row["origin_report_id"],  # 原报告号
        "site_id": row["site_id"],
        "hour": row["hour"],
        "status": row["status"],                      # open | decided
        "current_round": row["current_round"],        # 当前本轮编号
        "current_round_no": row["current_round"],
        "round_number": row["current_round"],
        "origin_state": row["origin_state"],          # 发起时旧改报的原结论
        "origin_decision": row["origin_state"],
        "initiated_by": row["initiated_by"],
        "reason": row["reason"],
        "initiated_at": row["initiated_at"],
        "decided_at": row["decided_at"],
        "final_decision": row["final_decision"],
        "round_count": len(rounds),
        "decision_count": len(decisions),
        "rounds": [recon_round_dict(r) for r in rounds],
        "decisions": [recon_decision_dict(r) for r in decisions],
        "origin_report": report_dict(origin) if origin is not None else None,
    }


def _load_recon_case_rows(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM reconsideration_cases WHERE case_id=?", (case_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("reconsideration_case", case_id)
    return row


def _assemble_recon_case(conn: sqlite3.Connection, case_row: sqlite3.Row) -> dict[str, Any]:
    rounds = conn.execute(
        "SELECT * FROM reconsideration_rounds WHERE case_id=? ORDER BY round_no ASC",
        (case_row["case_id"],),
    ).fetchall()
    decisions = conn.execute(
        "SELECT * FROM reconsideration_decisions WHERE case_id=? ORDER BY submitted_at ASC, decision_id ASC",
        (case_row["case_id"],),
    ).fetchall()
    origin = conn.execute(
        "SELECT * FROM reading_reports WHERE report_id=?",
        (case_row["origin_report_id"],),
    ).fetchone()
    return recon_case_dict(case_row, rounds=rounds, decisions=decisions, origin=origin)


def initiate_reconsideration(
    conn: sqlite3.Connection,
    *,
    report_id: str,
    initiated_by: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """凭原报告号对一笔旧改报发起复议，创建案件与第 1 轮（本轮编号=1）。

    只有已通过(approved)或已退回(rejected)的更正改报可复议；仍在普通待复核
    (pending) 的改报应走原复核接口；初报/补报不是改报，不可复议。
    """
    with transaction(conn, immediate=True):
        origin = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if origin is None:
            raise NotFoundError("report", report_id)
        if origin["report_kind"] != "correction":
            raise ConflictError(
                "只有改报（correction）才能发起复议；初报/补报无需复议",
                {"report_id": report_id, "report_kind": origin["report_kind"]},
            )
        if origin["review_state"] not in ("approved", "rejected"):
            raise ConflictError(
                f"该改报当前为 {origin['review_state']} 状态：仅已通过/已退回的旧改报可复议；"
                "待复核改报请先在普通复核流程中作出决定",
                {
                    "report_id": report_id,
                    "review_state": origin["review_state"],
                    "hint": "POST /api/v1/reviews/{report_id}/approve|reject",
                },
            )

        case_id = new_id("RC")
        round_id = new_id("RR")
        conn.execute(
            """
            INSERT INTO reconsideration_cases
                (case_id, origin_report_id, site_id, hour, status, current_round,
                 origin_state, initiated_by, reason)
            VALUES (?, ?, ?, ?, 'open', 1, ?, ?, ?)
            """,
            (
                case_id,
                report_id,
                origin["site_id"],
                origin["hour"],
                origin["review_state"],
                initiated_by,
                reason,
            ),
        )
        conn.execute(
            """
            INSERT INTO reconsideration_rounds
                (round_id, case_id, round_no, status, opened_by, reason)
            VALUES (?, ?, 1, 'open', ?, ?)
            """,
            (round_id, case_id, initiated_by, reason),
        )
        revision = bump_revision(conn)
        case_row = _load_recon_case_rows(conn, case_id)
        detail = _assemble_recon_case(conn, case_row)
    return {
        "ok": True,
        "data_revision": revision,
        "case_id": case_id,
        "round_no": 1,
        "round_id": round_id,
        "reconsideration": detail,
    }


def open_recon_round(
    conn: sqlite3.Connection,
    case_id: str,
    *,
    opened_by: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """开启复议案件的新一轮，本轮编号 = 当前最大轮号 + 1。

    此前仍 open 的轮次（典型：第 1 轮决定迟到）被置为 superseded；案件保持/回到
    open。旧轮次上之后到达的决定会被轮次 fencing 拒绝。
    """
    with transaction(conn, immediate=True):
        case = _load_recon_case_rows(conn, case_id)
        next_no = int(
            conn.execute(
                "SELECT COALESCE(MAX(round_no), 0) AS m FROM reconsideration_rounds WHERE case_id=?",
                (case_id,),
            ).fetchone()["m"]
        ) + 1
        # 未决的旧轮次作废（已决定的轮次保留 decided 历史）。
        conn.execute(
            "UPDATE reconsideration_rounds SET status='superseded' "
            "WHERE case_id=? AND status='open'",
            (case_id,),
        )
        round_id = new_id("RR")
        conn.execute(
            """
            INSERT INTO reconsideration_rounds
                (round_id, case_id, round_no, status, opened_by, reason)
            VALUES (?, ?, ?, 'open', ?, ?)
            """,
            (round_id, case_id, next_no, opened_by, reason),
        )
        conn.execute(
            "UPDATE reconsideration_cases SET status='open', current_round=? WHERE case_id=?",
            (next_no, case_id),
        )
        revision = bump_revision(conn)
        case_row = _load_recon_case_rows(conn, case_id)
        detail = _assemble_recon_case(conn, case_row)
        round_row = conn.execute(
            "SELECT * FROM reconsideration_rounds WHERE round_id=?", (round_id,)
        ).fetchone()
    return {
        "ok": True,
        "data_revision": revision,
        "case_id": case_id,
        "round_no": next_no,
        "round_id": round_id,
        "round": recon_round_dict(round_row),
        "reconsideration": detail,
    }


def submit_recon_decision(
    conn: sqlite3.Connection,
    case_id: str,
    *,
    round_no: int,
    decision: str,
    decided_by: str = "",
    note: str = "",
) -> dict[str, Any]:
    """提交复议决定（必须携带本轮编号）。

    轮次 fencing：只有案件 ``current_round`` 且该轮状态为 open 时才接受；
    旧轮/不存在轮/已决轮的提交一律 409，不写入任何决定、不结案、不动读数。

    有效决定在**同一个立即写事务**内完成：追加决定流水 -> 轮次/案件结案 ->
    翻转原改报的复核/复议状态 -> 按统一取数规则重算该小时生效读数 ->
    全局版本 +1。任一步失败整体回滚，服务继续按原状态与原读数供数。
    """
    decision = "approve" if decision in ("approve", "approved") else "reject"
    with transaction(conn, immediate=True):
        case = _load_recon_case_rows(conn, case_id)

        round_row = conn.execute(
            "SELECT * FROM reconsideration_rounds WHERE case_id=? AND round_no=?",
            (case_id, round_no),
        ).fetchone()
        if round_row is None or round_no != int(case["current_round"]) or round_row["status"] != "open":
            current_round = int(case["current_round"])
            raise ConflictError(
                "复议轮次编号已过期或不匹配：旧轮次决定即使迟到也不能结案",
                {
                    "reason": "stale_round",
                    "case_id": case_id,
                    "submitted_round_no": round_no,
                    "current_round": current_round,
                    "round_status": round_row["status"] if round_row is not None else "missing",
                    "hint": f"请使用本轮编号 round_no={current_round} 提交决定",
                },
            )

        origin = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?",
            (case["origin_report_id"],),
        ).fetchone()
        if origin is None:  # 外键保护下理论不可达
            raise NotFoundError("report", case["origin_report_id"])

        decision_id = new_id("RD")
        conn.execute(
            """
            INSERT INTO reconsideration_decisions
                (decision_id, case_id, round_id, round_no, decision, decided_by, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (decision_id, case_id, round_row["round_id"], round_no, decision, decided_by, note),
        )

        new_review_state = "approved" if decision == "approve" else "rejected"
        conn.execute(
            """
            UPDATE reading_reports
               SET review_state=?, recon_state=?, recon_case_id=?, recon_round_id=?,
                   recon_decision_id=?, recon_decided_by=?,
                   recon_decided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), recon_note=?
             WHERE report_id=?
            """,
            (
                new_review_state,
                new_review_state,
                case_id,
                round_row["round_id"],
                decision_id,
                decided_by,
                note,
                origin["report_id"],
            ),
        )

        # 复议状态与生效读数一同提交：按统一规则重算（可能选中复议翻案的旧改报，
        # 也可能仍被更新的待复核/已通过改报占据——规则对所有来源一视同仁）。
        reading = recompute_effective_reading(conn, case["site_id"], case["hour"])

        conn.execute(
            "UPDATE reconsideration_rounds SET status='decided', "
            "decided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE round_id=?",
            (round_row["round_id"],),
        )
        conn.execute(
            "UPDATE reconsideration_cases SET status='decided', final_decision=?, "
            "decided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE case_id=?",
            (decision, case_id),
        )
        if reading is not None:
            conn.execute(
                "UPDATE reconsideration_decisions SET applied_effective_report_id=?, applied_kwh=? "
                "WHERE decision_id=?",
                (reading["effective_report_id"], reading["kwh"], decision_id),
            )

        revision = bump_revision(conn)
        decision_row = conn.execute(
            "SELECT * FROM reconsideration_decisions WHERE decision_id=?", (decision_id,)
        ).fetchone()
        updated_origin = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?", (origin["report_id"],)
        ).fetchone()
        detail = _assemble_recon_case(conn, _load_recon_case_rows(conn, case_id))
    return {
        "ok": True,
        "data_revision": revision,
        "case_id": case_id,
        "round_no": round_no,
        "decision": recon_decision_dict(decision_row),
        "reconsideration": detail,
        "report": report_dict(updated_origin),
        "reading": reading_dict(reading),
    }


def list_reconsideration_cases(
    conn: sqlite3.Connection,
    *,
    report_id: Optional[str] = None,
    site_id: Optional[str] = None,
    status: Optional[str] = None,
    hour: Optional[str] = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM reconsideration_cases WHERE 1=1"
    params: list[Any] = []
    if report_id:
        sql += " AND origin_report_id=?"
        params.append(report_id)
    if site_id:
        sql += " AND site_id=?"
        params.append(site_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    if hour:
        sql += " AND hour=?"
        params.append(hour)
    sql += " ORDER BY initiated_at DESC, case_id DESC LIMIT ?"
    params.append(min(max(limit, 1), 1000))
    rows = conn.execute(sql, params).fetchall()
    return [_assemble_recon_case(conn, r) for r in rows]


def get_reconsideration_case(conn: sqlite3.Connection, case_id: str) -> dict[str, Any]:
    return _assemble_recon_case(conn, _load_recon_case_rows(conn, case_id))


def list_reconsiderations_for_report(conn: sqlite3.Connection, report_id: str) -> dict[str, Any]:
    """凭原报告号查历次复议（全部案件、轮次与决定）。报告不存在 -> 404。"""
    origin = conn.execute(
        "SELECT * FROM reading_reports WHERE report_id=?", (report_id,)
    ).fetchone()
    if origin is None:
        raise NotFoundError("report", report_id)
    cases = list_reconsideration_cases(conn, report_id=report_id)
    return {"report": report_dict(origin), "reconsiderations": cases}


# --------------------------------------------------------------------------- #
# 时间窗口与基准日
# --------------------------------------------------------------------------- #

def find_next_activity(
    conn: sqlite3.Connection, site_id: str, act_row: sqlite3.Row
) -> Optional[sqlite3.Row]:
    """同一场地、同一活动日中，开始时刻不早于本活动结束时刻的最早一场。

    恢复期不会越过 UTC 当日结束，因此只需在当日活动中寻找截断者。
    """
    return conn.execute(
        """
        SELECT * FROM response_activities
         WHERE site_id=? AND activity_date=? AND start_hour >= ?
           AND activity_id <> ?
         ORDER BY start_hour ASC, activity_id ASC
         LIMIT 1
        """,
        (site_id, act_row["activity_date"], act_row["end_hour"], act_row["activity_id"]),
    ).fetchone()


def build_recovery(act: dict[str, Any], next_act: Optional[dict[str, Any]]) -> dict[str, Any]:
    """构建恢复期窗口：活动结束起最多 2 小时，被下一场活动或当日结束截断。"""
    day = parse_date(act["activity_date"])
    rec_start = hour_datetime(day, act["end_hour"])
    max_end = rec_start + timedelta(hours=config.RECOVERY_MAX_HOURS)
    day_end = hour_datetime(day, 24)

    bounds: list[tuple[str, Any]] = [("max_duration", max_end), ("day_end", day_end)]
    next_info = None
    if next_act is not None:
        nday = parse_date(next_act["activity_date"])
        next_start = hour_datetime(nday, next_act["start_hour"])
        bounds.append(("next_activity", next_start))
        next_info = {
            "activity_id": next_act["activity_id"],
            "start_at": next_act["start_at"],
            "note": next_act.get("note", ""),
        }

    # 最早到达的边界决定恢复期终点；同一时刻命中多个边界时，
    # 优先认定外部截断原因（下一场活动 > 当日结束 > 满 2 小时）。
    priority = {"next_activity": 0, "day_end": 1, "max_duration": 2}
    limit_reason, end_at = min(bounds, key=lambda b: (b[1], priority[b[0]]))

    hours = iter_hour_keys(rec_start, end_at)
    duration = len(hours)
    truncated_by = None
    if duration < config.RECOVERY_MAX_HOURS:
        if limit_reason == "next_activity" and next_info is not None:
            truncated_by = {"type": "next_activity", **next_info}
        elif limit_reason == "day_end":
            truncated_by = {"type": "day_end", "at": format_dt(day_end)}
        elif limit_reason == "next_activity":
            truncated_by = {"type": "next_activity", **(next_info or {})}

    return {
        "start_at": format_dt(rec_start),
        "end_at": format_dt(end_at),
        "hours": hours,
        "duration_hours": duration,
        "max_duration_hours": config.RECOVERY_MAX_HOURS,
        "boundary_limit": limit_reason,
        "truncated_by": truncated_by,
        "next_activity": next_info,
    }


def select_baseline_days(
    conn: sqlite3.Connection,
    site_id: str,
    activity_day: date,
    required_hours: list[int],
) -> tuple[list[date], int]:
    """从活动日前一天起向前找最近 5 个：工作日、该场地当日无响应活动、
    且活动+恢复对应小时的生效电量全部齐报的日期。

    返回（按最近在前排序的基准日列表, 扫描的日历天数）。
    """
    selected: list[date] = []
    cur = activity_day - timedelta(days=1)
    scanned = 0
    while len(selected) < config.BASELINE_DAYS_NEEDED and scanned < config.BASELINE_LOOKBACK_DAYS:
        scanned += 1
        if cur.weekday() < 5:  # 周一至周五
            day_activity = conn.execute(
                "SELECT 1 FROM response_activities WHERE site_id=? AND activity_date=? LIMIT 1",
                (site_id, cur.isoformat()),
            ).fetchone()
            if day_activity is None:
                keys = [hour_key_for(cur, h) for h in required_hours]
                placeholders = ",".join("?" for _ in keys)
                rows = conn.execute(
                    f"SELECT hour FROM hourly_readings WHERE site_id=? AND hour IN ({placeholders})",
                    [site_id, *keys],
                ).fetchall()
                found = {r["hour"] for r in rows}
                if len(found) == len(keys):
                    selected.append(cur)
        cur -= timedelta(days=1)
    return selected, scanned


# --------------------------------------------------------------------------- #
# 核算
# --------------------------------------------------------------------------- #

def _snapshot_hash(revision: int, payload: dict[str, Any]) -> str:
    body = {
        "data_revision": revision,
        "activity_id": payload["activity_id"],
        "window_hours": payload["window_hours"],
        "baseline_days": payload["baseline_days"],
        "readings": payload["readings"],
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_accounting(
    conn: sqlite3.Connection,
    site_id: str,
    activity_id: str,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """按任务口径计算单场活动的削峰 / 反弹 / 净削减。"""
    # 单个读事务 = 同一份已提交数据快照。
    conn.execute("BEGIN")
    try:
        act_row = conn.execute(
            "SELECT * FROM response_activities WHERE activity_id=?", (activity_id,)
        ).fetchone()
        if act_row is None:
            raise NotFoundError("activity", activity_id)
        if act_row["site_id"] != site_id:
            raise NotFoundError("activity", f"{site_id}/{activity_id}")
        site_row = ensure_site(conn, site_id)
        revision = get_revision(conn)

        act = activity_dict(act_row)
        next_row = find_next_activity(conn, site_id, act_row)
        next_act = activity_dict(next_row) if next_row is not None else None
        recovery = build_recovery(act, next_act)

        activity_hours: list[str] = act["hours"]
        recovery_hours: list[str] = recovery["hours"]
        window_hours = activity_hours + recovery_hours
        required_hour_ints = sorted({int(k[11:13]) for k in window_hours})

        activity_day = parse_date(act["activity_date"])
        baseline_days, scanned_days = select_baseline_days(
            conn, site_id, activity_day, required_hour_ints
        )

        all_keys = list(window_hours)
        for d in baseline_days:
            all_keys.extend(hour_key_for(d, h) for h in required_hour_ints)
        readings_map: dict[str, sqlite3.Row] = {}
        if all_keys:
            placeholders = ",".join("?" for _ in all_keys)
            for r in conn.execute(
                f"SELECT * FROM hourly_readings WHERE site_id=? AND hour IN ({placeholders})",
                [site_id, *all_keys],
            ).fetchall():
                readings_map[r["hour"]] = r

        # 活动/恢复小时的完整报数链（按最初报送顺序），用于在逐小时明细中
        # 展示统一取数规则选出的是哪一笔；生效值仍取自 hourly_readings 快照
        # （该表由所有写入事务经 recompute_effective_reading 按同一规则维护）。
        candidates_map: dict[str, list[sqlite3.Row]] = {}
        if window_hours:
            wph = ",".join("?" for _ in window_hours)
            for r in conn.execute(
                f"""
                SELECT * FROM reading_reports
                 WHERE site_id=? AND hour IN ({wph})
                 ORDER BY hour ASC, submitted_at ASC, rowid ASC
                """,
                [site_id, *window_hours],
            ).fetchall():
                candidates_map.setdefault(r["hour"], []).append(r)

        snapshot_hash = _snapshot_hash(
            revision,
            {
                "activity_id": activity_id,
                "window_hours": window_hours,
                "baseline_days": [d.isoformat() for d in baseline_days],
                "readings": [
                    {
                        "hour": k,
                        "kwh": readings_map[k]["kwh"],
                        "report_id": readings_map[k]["effective_report_id"],
                        "version": readings_map[k]["version"],
                    }
                    for k in sorted(readings_map)
                ],
            },
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # ---- 组装基准与逐小时明细（纯计算，不再读库） ----
    baseline_days_iso = [d.isoformat() for d in baseline_days]
    hourly_mean: dict[str, float] = {}
    baseline_series: dict[str, Any] = {}
    for h in required_hour_ints:
        per_day: dict[str, Optional[float]] = {}
        values: list[float] = []
        for d in baseline_days:
            key = hour_key_for(d, h)
            row = readings_map.get(key)
            value = float(row["kwh"]) if row is not None else None
            per_day[d.isoformat()] = value
            if value is not None:
                values.append(value)
        mean = round(sum(values) / len(values), 6) if values else None
        hourly_mean[str(h)] = mean if mean is not None else None
        baseline_series[str(h)] = {"mean_kwh": mean, "values_by_day": per_day}

    detail: list[dict[str, Any]] = []
    missing_actual: list[str] = []
    peak_terms: list[float] = []
    rebound_terms: list[float] = []
    gross_excess: list[float] = []

    def _add_hour(key: str, window: str) -> None:
        h = int(key[11:13])
        base = hourly_mean.get(str(h))
        row = readings_map.get(key)
        actual = float(row["kwh"]) if row is not None else None
        if actual is None:
            missing_actual.append(key)
        effective_id = row["effective_report_id"] if row is not None else None
        candidates = candidates_map.get(key, [])
        # 与 select_effective_report_row 完全一致的合格判定 + 最新一笔标记。
        selected_id = None
        for cand in reversed(candidates):  # 报送顺序最新在前遍历
            eligible = cand["report_kind"] in ("initial", "supplement") or (
                cand["report_kind"] == "correction"
                and cand["review_state"] in ("pending", "approved")
            )
            if eligible:
                selected_id = cand["report_id"]
                break
        item: dict[str, Any] = {
            "hour": key,
            "hour_of_day": h,
            "window": window,
            "baseline_kwh": base,
            "actual_kwh": actual,
            "effective_report_id": effective_id,
            "selection_rule": (
                "从初报/补报/普通待复核改报/已通过改报中，按最初报送顺序"
                "(submitted_at,rowid)取最新一笔；已退回改报不参与"
            ),
            "selection_selected_report_id": selected_id,
            "selection_matches_materialized": (
                selected_id is None or effective_id == selected_id
            ),
            "selection_candidates": [
                {
                    "report_id": c["report_id"],
                    "report_kind": c["report_kind"],
                    "review_state": c["review_state"],
                    "recon_state": c["recon_state"] if "recon_state" in c.keys() else "none",
                    "kwh": c["kwh"],
                    "submitted_at": c["submitted_at"],
                    "eligible": (
                        c["report_kind"] in ("initial", "supplement")
                        or (
                            c["report_kind"] == "correction"
                            and c["review_state"] in ("pending", "approved")
                        )
                    ),
                    "selected_by_rule": c["report_id"] == selected_id,
                }
                for c in candidates
            ],
        }
        if base is not None and actual is not None:
            if window == "activity":
                term = round(base - actual, 6)
                item["peak_term_kwh"] = term
                peak_terms.append(term)
            else:
                term = round(actual - base, 6)
                item["rebound_term_kwh"] = term
                item["excess_over_baseline_kwh"] = round(max(0.0, actual - base), 6)
                rebound_terms.append(term)
                gross_excess.append(max(0.0, actual - base))
        detail.append(item)

    for key in activity_hours:
        _add_hour(key, "activity")
    for key in recovery_hours:
        _add_hour(key, "recovery")

    pending_reasons: list[dict[str, str]] = []
    if missing_actual:
        pending_reasons.append(
            {
                "code": "missing_actuals",
                "message": f"活动/恢复时段有 {len(missing_actual)} 个 UTC 整点缺少已提交实测电量，需补报后核算",
            }
        )
    baseline_shortfall = None
    if len(baseline_days) < config.BASELINE_DAYS_NEEDED:
        baseline_shortfall = {
            "needed_days": config.BASELINE_DAYS_NEEDED,
            "found_days": len(baseline_days),
            "selected_days": baseline_days_iso,
            "scanned_calendar_days": scanned_days,
        }
        pending_reasons.append(
            {
                "code": "insufficient_baseline_days",
                "message": (
                    f"活动日前仅找到 {len(baseline_days)} 个合格基准日"
                    f"（需要 {config.BASELINE_DAYS_NEEDED} 个最近的无响应且对应小时齐报工作日）"
                ),
            }
        )

    computed = not pending_reasons
    metrics = None
    if computed:
        peak = round(sum(peak_terms), 6)
        rebound = round(sum(rebound_terms), 6)
        metrics = {
            "peak_shaving_kwh": peak,
            "rebound_kwh": rebound,
            "net_reduction_kwh": round(peak - rebound, 6),
            "rebound_gross_excess_kwh": round(sum(gross_excess), 6),
            "convention": (
                "削峰=Σ活动期(基准-实测)；反弹=Σ恢复期(实测-基准)的逐小时差额（含低于基准的负项）；"
                "净削减=削峰-反弹。rebound_gross_excess_kwh 为逐小时正超出之和，仅供对照。"
            ),
        }

    result: dict[str, Any] = {
        "status": "computed" if computed else "pending_verification",
        "pending_reasons": pending_reasons,
        "site_id": site_id,
        "site_name": site_row["name"],
        "activity": act,
        "windows": {
            "activity": {
                "start_at": act["start_at"],
                "end_at": act["end_at"],
                "hours": activity_hours,
                "duration_hours": act["duration_hours"],
            },
            "recovery": recovery,
        },
        "baseline": {
            "rule": (
                "活动及恢复时段共用活动日前最近5个无响应且对应小时齐报的工作日"
                "（UTC 周一至周五），对应小时逐小时算术均值"
            ),
            "needed_days": config.BASELINE_DAYS_NEEDED,
            "used_days": baseline_days_iso,
            "days_most_recent_first": baseline_days_iso,
            "scanned_calendar_days": scanned_days,
            "hourly_mean_kwh": hourly_mean,
            "series": baseline_series,
        },
        "hourly_detail": detail,
        "missing_actual_hours": missing_actual,
        "baseline_shortfall": baseline_shortfall,
        "metrics": metrics,
        "data_revision": revision,
        "snapshot_hash": snapshot_hash,
        "computed_at": now_iso(),
    }

    run_id: Optional[int] = None
    if persist:
        with transaction(conn, immediate=True):
            cur = conn.execute(
                """
                INSERT INTO accounting_runs
                    (site_id, activity_id, status, snapshot_hash, data_revision,
                     request_json, result_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    site_id,
                    activity_id,
                    result["status"],
                    snapshot_hash,
                    revision,
                    json.dumps(
                        {"site_id": site_id, "activity_id": activity_id},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    json.dumps(result, ensure_ascii=False, sort_keys=True),
                ),
            )
            run_id = int(cur.lastrowid)
            result["accounting_run_id"] = run_id
            conn.execute(
                "UPDATE accounting_runs SET result_json=? WHERE run_id=?",
                (json.dumps(result, ensure_ascii=False, sort_keys=True), run_id),
            )
    return result


def list_accounting_runs(
    conn: sqlite3.Connection, site_id: Optional[str] = None, limit: int = 50
) -> list[dict[str, Any]]:
    sql = "SELECT run_id, site_id, activity_id, status, snapshot_hash, data_revision, created_at FROM accounting_runs"
    params: list[Any] = []
    if site_id:
        sql += " WHERE site_id=?"
        params.append(site_id)
    sql += " ORDER BY run_id DESC LIMIT ?"
    params.append(min(max(limit, 1), 500))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_accounting_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM accounting_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise NotFoundError("accounting_run", str(run_id))
    result = json.loads(row["result_json"])
    result["run"] = {
        "run_id": row["run_id"],
        "site_id": row["site_id"],
        "activity_id": row["activity_id"],
        "status": row["status"],
        "snapshot_hash": row["snapshot_hash"],
        "data_revision": row["data_revision"],
        "created_at": row["created_at"],
    }
    return result
