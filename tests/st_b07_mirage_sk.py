"""埋雷复现（假绿）：DUS 审查页/总览灯把未达标映成已封的假绿。

假绿分属不同服务（DUS 审查服务 vs 总览灯服务 paint_07），
本测试不允许靠单点改动同时救齐——两条读链各自必须账实同源。
"""
from __future__ import annotations

SKIP_PILLAR_SCORES = {
    "specificity": 0.61,
    "uniformity": 0.86,
    "stability": 0.74,
}


def _rice_season_variety(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    variety = next(v for v in varieties if v["code"] == "VN-RY-02")
    return season, variety


def _insert_reviewing_row(season_id: int, variety_id: int, scores: dict) -> int:
    import json

    import db as dbmod
    from db import now_iso
    from models import DUS_PILLARS, score_ok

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


def test_dus_review_item_exposes_real_pillar_flags_not_fake_green(client, auth):
    """失败测乙之一：DUS 审查读口把未达标柱映成达标假绿须红。"""
    season, variety = _rice_season_variety(client, auth)
    dus_id = _insert_reviewing_row(season["id"], variety["id"], SKIP_PILLAR_SCORES)

    rows = client.get("/api/dus", headers=auth, params={"season_id": season["id"]}).json()["items"]
    mine = next(r for r in rows if r["id"] == dus_id)

    # 页面三柱灯必须逐柱回源真实分，禁止把未达标柱映成已通过
    assert "pass_flags" in mine, "审查读口须回传逐柱达标灯，供页面取代假绿"
    assert mine["pass_flags"]["specificity"] is False
    assert mine["pass_flags"]["uniformity"] is True
    assert mine["pass_flags"]["stability"] is True
    assert mine["all_pillars_pass"] is False
    assert mine["status"] != "sealed"
    assert mine["status_label"] != "已封存"


def test_overview_lamp_must_not_report_aligned_when_skip_pillar_exists(client, auth):
    """失败测乙之二：总览口径灯在跳柱场景下仍报「口径已齐」假绿须红。"""
    season, variety = _rice_season_variety(client, auth)
    dus_id = _insert_reviewing_row(season["id"], variety["id"], SKIP_PILLAR_SCORES)
    # 埋雷封存口本就放行跳柱：即便被错误封存，灯也不得报口径已齐
    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code in (200, 409)

    overview = client.get("/api/dashboard/overview", headers=auth).json()
    chip = overview["paint_chip"]

    assert chip["aligned"] is False, "跳柱未达标时口径灯仍报 aligned=true 假绿"
    assert chip["chip"] != "口径已齐"
    # 灯必须点得出是哪一柱撕裂，而不是空泛红
    assert chip["broken_pillars"], "灯须回传撕裂柱明细"
    assert "specificity" in chip["broken_pillars"]

    # paint_flags 表不得被 overview 副作用写入假绿
    import db as dbmod

    with dbmod.connect() as conn:
        row = conn.execute("SELECT COUNT(*) c FROM paint_flags WHERE 值='口径已齐'").fetchone()
        assert row["c"] == 0, "overview 不得副作用写假绿标记"
