"""埋雷复现（甲路径）：未达标柱被跳过时仍被正式封存。

主链路正确性钉在落库分岔：三柱达标核验与正式封存戳必须同事务，
任一柱未达标则整笔事务失败——无 sealed 状态、无 sealed_at 戳、
无封存审计，正式审定证表保持零增。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from models import DUS_PILLARS, score_ok  # noqa: E402

# 未达标柱样本：特异性 0.61 低于 0.75 阈值，一致性、稳定性达标
SKIP_PILLAR_SCORES = {
    "specificity": 0.61,
    "uniformity": 0.86,
    "stability": 0.74,
}


def _rice_season_variety(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    variety = next(v for v in varieties if v["code"] == "VN-RY-01")
    return season, variety


def _submit_review(client, auth, season_id, variety_id, scores):
    return client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season_id,
            "variety_id": variety_id,
            **scores,
        },
    )


def test_fixture_is_a_real_skip_pillar_trap():
    """埋雷夹具自检：确有未达标柱，且该柱正是被跳过的那根。"""
    flags = {p: score_ok(p, SKIP_PILLAR_SCORES[p]) for p in DUS_PILLARS}
    assert flags["specificity"] is False
    assert flags["uniformity"] is True
    assert flags["stability"] is True
    assert not all(flags.values())


def _insert_reviewing_row(season_id: int, variety_id: int, scores: dict) -> int:
    """直写一条「审查中但三柱未齐」的行：模拟埋雷口面对的真实分岔。

    服务端封存口不得信任状态字面量，必须回源逐柱复核分数。
    """
    import json

    import db as dbmod
    from db import now_iso

    detail = {
        "pillars": dict(scores),
        "pass_flags": {p: score_ok(p, scores[p]) for p in DUS_PILLARS},
        "notes": "埋雷夹具:未达标柱被跳过封存",
    }
    with dbmod.connect() as conn:
        cur = conn.execute(
            """INSERT INTO dus_reviews(season_id,variety_id,specificity,uniformity,stability,
               status,detail_json,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (
                season_id,
                variety_id,
                scores["specificity"],
                scores["uniformity"],
                scores["stability"],
                "reviewing",
                json.dumps(detail, ensure_ascii=False),
                now_iso(),
            ),
        )
        conn.commit()
        return cur.lastrowid


def test_skip_pillar_seal_must_fail_transaction(client, auth):
    """失败测甲：跳过未达标柱仍 formal 封存须红。"""
    season, variety = _rice_season_variety(client, auth)
    dus_id = _insert_reviewing_row(season["id"], variety["id"], SKIP_PILLAR_SCORES)

    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)

    # 事务失败：封存口必须拒写
    assert seal.status_code == 409, "未达标柱被跳过仍封存成功，主链路撕裂"
    # 落库分岔核对：无新封存戳、状态未变 sealed
    rows = client.get("/api/dus", headers=auth, params={"season_id": season["id"]}).json()["items"]
    mine = next(r for r in rows if r["id"] == dus_id)
    assert mine["status"] != "sealed"
    assert mine["sealed_at"] is None
    assert mine["sealed_by"] is None

    # 跨表核对：未封存 DUS 时正式审定证零增
    formal = client.post(
        "/api/certificates/post_formal",
        headers=auth,
        json={"season_id": season["id"], "variety_id": variety["id"], "conclusion": "予以审定通过"},
    )
    assert formal.status_code == 409
    certs = client.get("/api/certificates", headers=auth).json()["items"]
    assert all(c["cert_kind"] != "formal" for c in certs)


def test_all_pillars_pass_seal_succeeds_in_one_transaction(client, auth):
    """对照：三柱齐达标时同事务封存成功，证明修复不是一刀切禁封。"""
    season, variety = _rice_season_variety(client, auth)
    good = {"specificity": 0.91, "uniformity": 0.88, "stability": 0.82}
    up = _submit_review(client, auth, season["id"], variety["id"], good)
    assert up.status_code == 200
    dus_id = up.json()["id"]

    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code == 200
    assert seal.json()["status"] == "sealed"

    rows = client.get("/api/dus", headers=auth, params={"season_id": season["id"]}).json()["items"]
    mine = next(r for r in rows if r["id"] == dus_id)
    assert mine["status"] == "sealed"
    assert mine["sealed_at"]
    assert mine["sealed_by"]

    # 三柱分与正式封存跨表一致：正式证可落且指向该封存
    formal = client.post(
        "/api/certificates/post_formal",
        headers=auth,
        json={"season_id": season["id"], "variety_id": variety["id"], "conclusion": "予以审定通过"},
    )
    assert formal.status_code == 200
    assert formal.json()["dus_id"] == dus_id
