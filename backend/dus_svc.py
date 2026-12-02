"""DUS 审查与封存。"""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, write_audit, write_history
from models import DUS_PILLARS, score_ok
from i18n_labels import decorate_dus_item
from season_rules import assert_ready_for_dus_seal

router = APIRouter(tags=["dus"])

# 并发段占位键：三柱封存互斥（锁口唯一，禁止旁门封存）
SEAL_LOCK_PLACEHOLDER = "三柱封存互斥"


def seal_lock_key(dus_id: int) -> str:
    return f"seal:{SEAL_LOCK_PLACEHOLDER}:dus:{dus_id}"


def pillar_flags(row) -> dict:
    """逐柱回源真实分，禁止信任状态字面量。"""
    return {p: score_ok(p, float(row[p])) for p in DUS_PILLARS}


def try_acquire_seal_lock(conn, lock_key: str, holder: str) -> bool:
    """同事务抢「三柱封存互斥」锁；落败只留争用痕，不封存。

    已存在且持有人不同即硬拒——禁止 ON CONFLICT 覆盖他人持锁；
    持有人本人重入才允许续租。两事务同时未见锁行的竞态窗口由主键约束兜底。
    """
    busy = conn.execute("SELECT holder FROM row_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if busy and busy["holder"] != holder:
        write_audit(conn, holder, "争用失败", lock_key, {"holder": busy["holder"]})
        return False
    if busy:
        conn.execute(
            "UPDATE row_locks SET acquired_at=?, ttl_seconds=? WHERE lock_key=?",
            (now_iso(), 300, lock_key),
        )
    else:
        try:
            conn.execute(
                """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
                   VALUES (?,?,?,?)""",
                (lock_key, holder, now_iso(), 300),
            )
        except sqlite3.IntegrityError:
            winner = conn.execute(
                "SELECT holder FROM row_locks WHERE lock_key=?", (lock_key,)
            ).fetchone()
            write_audit(
                conn,
                holder,
                "争用失败",
                lock_key,
                {"holder": winner["holder"] if winner else "unknown"},
            )
            return False
    return True


class DusIn(BaseModel):
    season_id: int
    variety_id: int
    specificity: float = Field(ge=0, le=1)
    uniformity: float = Field(ge=0, le=1)
    stability: float = Field(ge=0, le=1)
    notes: str = ""


@router.get("/api/dus")
def list_dus(authorization: AuthHeader, season_id: int | None = None):
    require_user(authorization)
    with connect() as conn:
        if season_id:
            rows = conn.execute(
                """SELECT d.*, v.code AS variety_code, v.name AS variety_name, ts.code AS season_code
                   FROM dus_reviews d
                   JOIN varieties v ON v.id=d.variety_id
                   JOIN trial_seasons ts ON ts.id=d.season_id
                   WHERE d.season_id=? ORDER BY d.id DESC""",
                (season_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT d.*, v.code AS variety_code, v.name AS variety_name, ts.code AS season_code
                   FROM dus_reviews d
                   JOIN varieties v ON v.id=d.variety_id
                   JOIN trial_seasons ts ON ts.id=d.season_id
                   ORDER BY d.id DESC LIMIT 200"""
            ).fetchall()
    return {"items": [_decorate_with_pillars(decorate_dus_item(dict(r))) for r in rows]}


def _decorate_with_pillars(item: dict) -> dict:
    """读口逐柱回源真实达标灯，页面不得自行把未达标映成已封假绿。"""
    try:
        flags = {p: score_ok(p, float(item[p])) for p in DUS_PILLARS}
    except (KeyError, TypeError, ValueError):
        flags = {p: False for p in DUS_PILLARS}
    item["pass_flags"] = flags
    item["all_pillars_pass"] = all(flags.values())
    return item


@router.post("/api/dus/reviews")
def upsert_review(body: DusIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    detail = {
        "pillars": {
            "specificity": body.specificity,
            "uniformity": body.uniformity,
            "stability": body.stability,
        },
        "pass_flags": {p: score_ok(p, getattr(body, p)) for p in DUS_PILLARS},
        "notes": body.notes,
    }
    status = "reviewing" if all(detail["pass_flags"].values()) else "rejected"
    with connect() as conn:
        exists = conn.execute(
            "SELECT id, status FROM dus_reviews WHERE season_id=? AND variety_id=?",
            (body.season_id, body.variety_id),
        ).fetchone()
        if exists and exists["status"] == "sealed":
            raise HTTPException(409, "DUS 已封存，禁止改口")
        payload = json.dumps(detail, ensure_ascii=False)
        if exists:
            conn.execute(
                """UPDATE dus_reviews SET specificity=?, uniformity=?, stability=?, status=?,
                   detail_json=?, sealed_at=NULL, sealed_by=NULL WHERE id=?""",
                (body.specificity, body.uniformity, body.stability, status, payload, exists["id"]),
            )
            rid = exists["id"]
        else:
            cur = conn.execute(
                """INSERT INTO dus_reviews(season_id,variety_id,specificity,uniformity,stability,
                   status,detail_json,created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    body.season_id,
                    body.variety_id,
                    body.specificity,
                    body.uniformity,
                    body.stability,
                    status,
                    payload,
                    now_iso(),
                ),
            )
            rid = cur.lastrowid
        write_audit(conn, user, "DUS审查", f"dus:{rid}", detail["pass_flags"])
        conn.commit()
    return {"id": rid, "status": status, "detail": detail}


@router.post("/api/dus/{dus_id}/seal")
def seal_dus(dus_id: int, authorization: AuthHeader):
    """甲路径：三柱达标核验与正式封存戳同事务。

    任一柱未达标、前置不齐或互斥锁落败，整笔事务失败：
    无 sealed 状态、无 sealed_at 新戳，只允许留下争用/拒封痕。
    """
    user = require_dispatcher(authorization)
    lock_key = seal_lock_key(dus_id)
    with connect() as conn:
        row = conn.execute("SELECT * FROM dus_reviews WHERE id=?", (dus_id,)).fetchone()
        if not row:
            raise HTTPException(404, "DUS 审查不存在")
        if row["status"] == "sealed":
            raise HTTPException(409, "DUS 已封存")
        if row["status"] == "rejected":
            raise HTTPException(409, "未通过审查不可封存")

        # 并发段：抢「三柱封存互斥」占位锁，落败仅留审查争用痕
        if not try_acquire_seal_lock(conn, lock_key, user):
            conn.commit()
            raise HTTPException(409, "三柱封存互斥：资源已被他人占用")

        # 甲路径核心：回源逐柱复核，未达标则同事务失败、无新戳、无锁痕
        flags = pillar_flags(row)
        bad = [p for p, ok in flags.items() if not ok]
        if bad:
            write_audit(
                conn, user, "拒封DUS", f"dus:{dus_id}", {"bad_pillars": bad, "flags": flags}
            )
            conn.rollback()
            raise HTTPException(409, "DUS 未全柱达标，禁止封存: " + ",".join(bad))

        n = conn.execute(
            """SELECT COUNT(*) c FROM phenotype_records pr
               JOIN field_plots fp ON fp.id=pr.plot_id
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?""",
            (row["season_id"], row["variety_id"]),
        ).fetchone()["c"]
        kinds = conn.execute(
            """SELECT COUNT(DISTINCT pr.trait_code) c FROM phenotype_records pr
               JOIN field_plots fp ON fp.id=pr.plot_id
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?""",
            (row["season_id"], row["variety_id"]),
        ).fetchone()["c"]
        reps = conn.execute(
            """SELECT COUNT(DISTINCT fp.replicate_no) c FROM field_plots fp
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?""",
            (row["season_id"], row["variety_id"]),
        ).fetchone()["c"]
        # 前置不齐同样整笔失败：锁痕回滚，不留半封存
        try:
            assert_ready_for_dus_seal(n, kinds, reps)
        except HTTPException:
            conn.rollback()
            raise
        conn.execute(
            """UPDATE dus_reviews SET status='sealed', sealed_at=?, sealed_by=? WHERE id=?""",
            (now_iso(), user, dus_id),
        )
        write_history(conn, "dus_reviews", dus_id, "status", row["status"], "sealed", user)
        write_audit(
            conn,
            user,
            "封存DUS",
            f"dus:{dus_id}",
            {"flags": flags, "lock_key": lock_key},
        )
        conn.commit()
    return {"id": dus_id, "status": "sealed"}
