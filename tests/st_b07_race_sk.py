"""埋雷复现（争用）：两路并发抢「三柱封存互斥」，缺持锁仍双成须红。

落败会话只允许留下审查争用痕（审计可查），禁止再封存；
胜出方持锁完成同事务封存，row_locks 中锁痕留存。
"""
from __future__ import annotations

import threading

import pytest

GOOD_SCORES = {"specificity": 0.91, "uniformity": 0.88, "stability": 0.82}
LOCK_PLACEHOLDER = "三柱封存互斥"


def _second_dispatcher_token(client):
    """在测试库内补一个同级调度员，模拟双人会话。"""
    import db as dbmod

    with dbmod.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(username,password_hash,display_name,role) VALUES(?,?,?,?)",
            ("dispatcher_b", dbmod.sha_password("seedtrial"), "审定调度员乙", "dispatcher"),
        )
        conn.commit()
    r = client.post(
        "/api/auth/login", json={"username": "dispatcher_b", "password": "seedtrial"}
    )
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _seal_concurrently(client, auth_a, auth_b, dus_id):
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def worker(name, headers):
        barrier.wait()
        r = client.post(f"/api/dus/{dus_id}/seal", headers=headers)
        results[name] = (r.status_code, r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text)

    t1 = threading.Thread(target=worker, args=("a", auth_a))
    t2 = threading.Thread(target=worker, args=("b", auth_b))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    return results


def test_concurrent_seal_requires_mutual_exclusion_lock(client, auth):
    """争用失败测：两路抢封存缺持锁仍双成须红。"""
    auth_b = _second_dispatcher_token(client)
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    variety = next(v for v in varieties if v["code"] == "VN-RY-01")

    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={"season_id": season["id"], "variety_id": variety["id"], **GOOD_SCORES},
    )
    assert up.status_code == 200
    dus_id = up.json()["id"]

    results = _seal_concurrently(client, auth, auth_b, dus_id)
    codes = sorted(code for code, _ in results.values())

    # 恰一成一败：禁止双成，也禁止双败把正常链路打挂
    assert codes == [200, 409], f"并发封存分岔错误: {results}"

    # 落库只有一条封存戳
    rows = client.get("/api/dus", headers=auth, params={"season_id": season["id"]}).json()["items"]
    mine = next(r for r in rows if r["id"] == dus_id)
    assert mine["status"] == "sealed"

    # 落败会话留审查争用痕，且锁痕可在争用锁页读到
    logs = client.get("/api/audit/logs", headers=auth).json()["items"]
    contention = [a for a in logs if a["action"] == "争用失败" and LOCK_PLACEHOLDER in a["target"]]
    assert contention, "落败方必须留下审查争用痕"
    locks = client.get("/api/locks", headers=auth).json()["items"]
    held = [l for l in locks if LOCK_PLACEHOLDER in l["lock_key"]]
    assert held, "胜出方必须持有「三柱封存互斥」占位锁"
    assert len(held) == 1

    # 落败方重试封存仍被拒（跳柱/争用后禁再封存），且不会产生第二戳
    loser_headers = auth_b if results["a"][0] == 200 else auth
    retry = client.post(f"/api/dus/{dus_id}/seal", headers=loser_headers)
    assert retry.status_code == 409
    rows2 = client.get("/api/dus", headers=auth, params={"season_id": season["id"]}).json()["items"]
    mine2 = next(r for r in rows2 if r["id"] == dus_id)
    assert mine2["sealed_at"] == mine["sealed_at"]
