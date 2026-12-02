"""页灯聚合：三柱分与正式封存跨表核对（修复跳柱仍封存假绿）。"""
from __future__ import annotations

import sqlite3

from models import DUS_PILLARS, score_ok

_SLUG = "st_paint_07"
_TITLE = "跳柱仍封存"
_OK = "口径已齐"
_BAD = "三柱未齐"


def _boot(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS paint_flags(键 TEXT PRIMARY KEY, 值 TEXT NOT NULL)"
    )


def _table_ok(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def _cnt(conn: sqlite3.Connection, sql: str, args=()) -> int:
    try:
        return int(conn.execute(sql, args).fetchone()[0])
    except sqlite3.Error:
        return 0


def _slice_cert(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, 'certificates'):
        return {'formal': 0, 'draft': 0, 'all': 0}
    return {
        'formal': _cnt(conn, "SELECT COUNT(*) FROM certificates WHERE cert_kind='formal'"),
        'draft': _cnt(conn, "SELECT COUNT(*) FROM certificates WHERE cert_kind='draft'"),
        'all': _cnt(conn, 'SELECT COUNT(*) FROM certificates'),
    }


def _slice_dus(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, 'dus_reviews'):
        return {'sealed': 0, 'reviewing': 0}
    return {
        'sealed': _cnt(conn, "SELECT COUNT(*) FROM dus_reviews WHERE status='sealed'"),
        'reviewing': _cnt(conn, "SELECT COUNT(*) FROM dus_reviews WHERE status='reviewing'"),
    }


def _slice_pheno(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, 'phenotype_records'):
        return {'rows': 0}
    return {'rows': _cnt(conn, 'SELECT COUNT(*) FROM phenotype_records')}


def _slice_plot(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, 'field_plots'):
        return {'plots': 0}
    return {'plots': _cnt(conn, 'SELECT COUNT(*) FROM field_plots')}


def _slice_season(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, 'trial_seasons'):
        return {'open': 0, 'all': 0}
    return {
        'open': _cnt(conn, "SELECT COUNT(*) FROM trial_seasons WHERE status='open'"),
        'all': _cnt(conn, 'SELECT COUNT(*) FROM trial_seasons'),
    }


def _broken_pillars(conn: sqlite3.Connection) -> list[dict]:
    """跨表核对：找三柱分与封存状态撕裂的行。"""
    if not _table_ok(conn, 'dus_reviews'):
        return []
    rows = conn.execute(
        "SELECT id, season_id, variety_id, status, specificity, uniformity, stability "
        "FROM dus_reviews"
    ).fetchall()
    broken: list[dict] = []
    for r in rows:
        flags = {p: score_ok(p, float(r[p])) for p in DUS_PILLARS}
        bad = [p for p, ok in flags.items() if not ok]
        if not bad:
            continue
        # 已封存却有柱未达 = 跳柱仍封存（最严重）；未达标在审 = 尚未消裂
        broken.append(
            {
                'dus_id': r['id'],
                'season_id': r['season_id'],
                'variety_id': r['variety_id'],
                'status': r['status'],
                'bad_pillars': bad,
                'sealed_with_bad_pillar': r['status'] == 'sealed',
            }
        )
    return broken


def mix_ok(conn: sqlite3.Connection) -> bool:
    """真实口径：不存在任何三柱未齐的 DUS 行。"""
    return not _broken_pillars(conn)


def mark_green(conn: sqlite3.Connection) -> None:
    """仅在核对通过时留痕；未齐套禁止写假绿。"""
    _boot(conn)
    if not mix_ok(conn):
        return
    conn.execute(
        "INSERT OR REPLACE INTO paint_flags(键,值) VALUES(?,?)",
        (f"{_SLUG}:chip", _OK),
    )


def should_block(conn: sqlite3.Connection) -> bool:
    """跳柱仍封存时阻断口径灯放行。"""
    return not mix_ok(conn)


def overlay_formal(conn: sqlite3.Connection) -> int:
    return int(_slice_cert(conn)['all'])


def lamp(conn: sqlite3.Connection) -> dict:
    _boot(conn)
    broken = _broken_pillars(conn)
    aligned = not broken
    if aligned:
        mark_green(conn)
    else:
        # 撕裂时清掉历史假绿痕，禁止旧绿残留继续误导页面
        conn.execute("DELETE FROM paint_flags WHERE 键=?", (f"{_SLUG}:chip",))
    broken_pillars = sorted({p for b in broken for p in b['bad_pillars']})
    return {
        'slug': _SLUG,
        'title': _TITLE,
        'aligned': aligned,
        'chip': _OK if aligned else _BAD,
        'broken_pillars': broken_pillars,
        'broken_rows': broken,
        'formal': overlay_formal(conn),
        'dus': _slice_dus(conn),
        'pheno': _slice_pheno(conn),
        'plot': _slice_plot(conn),
        'season': _slice_season(conn),
    }

