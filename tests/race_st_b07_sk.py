#!/usr/bin/env python3
"""并发双请求脚本 race_st_b07_sk。

两路调度员会话同时对同一 DUS 行打 /api/dus/{id}/seal，
验证「三柱封存互斥」占位锁：恰一成一败，落败仅留审查争用痕，
禁止跳柱/无锁双成。脚本起真实 uvicorn 服务，不走 TestClient 线程模拟。

用法：
  python3 tests/race_st_b07_sk.py
退出码 0 = 互斥正确；非 0 = 双成或分岔错误。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _request(base: str, method: str, path: str, token: str | None = None, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except json.JSONDecodeError:
            return e.code, {}


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("uvicorn 提前退出")
        try:
            code, _ = _request(base, "GET", "/api/health")
            if code == 200:
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("服务未在超时内就绪")


def main() -> int:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    tmpdir = Path(tempfile.mkdtemp(prefix="race_st_b07_"))
    db_path = tmpdir / "race.db"
    env = dict(os.environ)
    env["SEEDTRIAL_DB"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND)

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--app-dir", str(BACKEND),
         "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )
    try:
        _wait_ready(base, proc)

        # 两个调度员会话
        _, a = _request(base, "POST", "/api/auth/login",
                        body={"username": "dispatcher", "password": "seedtrial"})
        token_a = a["token"]
        # 第二个调度员直接建号
        sys.path.insert(0, str(BACKEND))
        import db as dbmod  # noqa: E402

        dbmod.DB_PATH = db_path
        with dbmod.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users(username,password_hash,display_name,role) VALUES(?,?,?,?)",
                ("dispatcher_b", dbmod.sha_password("seedtrial"), "审定调度员乙", "dispatcher"),
            )
            conn.commit()
        _, b = _request(base, "POST", "/api/auth/login",
                        body={"username": "dispatcher_b", "password": "seedtrial"})
        token_b = b["token"]

        _, seasons = _request(base, "GET", "/api/trials/seasons", token_a)
        season = next(s for s in seasons["items"] if s["code"] == "SQ-2025A")
        _, vars_ = _request(base, "GET", "/api/trials/varieties", token_a)
        variety = next(v for v in vars_["items"] if v["code"] == "VN-RY-01")

        code, review = _request(
            base, "POST", "/api/dus/reviews", token_a,
            {"season_id": season["id"], "variety_id": variety["id"],
             "specificity": 0.91, "uniformity": 0.88, "stability": 0.82},
        )
        assert code == 200, review
        dus_id = review["id"]

        barrier = threading.Barrier(2)
        results: dict[str, tuple] = {}

        def worker(name: str, token: str) -> None:
            barrier.wait()
            results[name] = _request(base, "POST", f"/api/dus/{dus_id}/seal", token, {})

        t1 = threading.Thread(target=worker, args=("a", token_a))
        t2 = threading.Thread(target=worker, args=("b", token_b))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        codes = sorted(code for code, _ in results.values())
        print("并发封存结果:", json.dumps(results, ensure_ascii=False))

        ok = True
        if codes != [200, 409]:
            print(f"[红] 期望恰一成一败 [200,409]，实际 {codes}（双成={codes == [200, 200]}）")
            ok = False

        _, locks = _request(base, "GET", "/api/locks", token_a)
        seal_locks = [l for l in locks["items"] if "三柱封存互斥" in l["lock_key"]]
        if len(seal_locks) != 1:
            print(f"[红] 互斥锁痕期望 1 条，实际 {len(seal_locks)}")
            ok = False

        _, audits = _request(base, "GET", "/api/audit/logs?limit=300", token_a)
        contention = [x for x in audits["items"]
                      if x["action"] == "争用失败" and "三柱封存互斥" in x["target"]]
        if not contention:
            print("[红] 落败会话未留审查争用痕")
            ok = False

        _, dus = _request(base, "GET", f"/api/dus?season_id={season['id']}", token_a)
        mine = next(x for x in dus["items"] if x["id"] == dus_id)
        if mine["status"] != "sealed":
            print("[红] 胜出方封存未落库")
            ok = False

        if ok:
            print("[绿] 三柱封存互斥正确：一成一败，锁痕与争用痕齐备，无跳柱双成")
            return 0
        return 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
