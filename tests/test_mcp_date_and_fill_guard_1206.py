"""12-06 补齐 MCP recent/search 按天与日期段查看入库 + 补评论连续软风控熔断与失败休息保护。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from link_brain import actionlog, comment_fill, mcp_tools as mt, storage
from link_brain.adapters import xiaohongshu as xhs
from link_brain.remote.policy import Denied, Policy
from test_remote_mcp import make_vault
from test_render import setup_env


def _day_iso(days_ago: int = 0, hour: int = 10) -> tuple[str, str]:
    dt = (datetime.now().astimezone() - timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return dt.strftime("%Y-%m-%d"), dt.isoformat(timespec="seconds")


@pytest.fixture
def dated_vault(monkeypatch):
    v = Path(os.environ["LINK_BRAIN_VAULT"])
    make_vault(v)
    data = storage.read_json(v / "_archive" / "catalog-data.json")
    base = data["items"][0]
    d0, ts0 = _day_iso(0, 11)
    d1, ts1 = _day_iso(1, 9)
    d5, ts5 = _day_iso(5, 8)
    data["items"] = [
        {**base, "id": "xhs-today001", "title": "今天新收的海缸", "date": d0, "ts": ts0, "summary": "今天海缸概要。"},
        {**base, "id": "xhs-yest0002", "title": "昨天的药屋猫猫", "date": d1, "ts": ts1, "summary": "昨天猫猫概要。"},
        {**base, "id": "xhs-five0003", "title": "五天前的菜谱", "date": d5, "ts": ts5, "summary": "五天前概要。"},
    ]
    storage.write_json(v / "_archive" / "catalog-data.json", data)
    monkeypatch.setattr(mt, "rebuild_catalog_async", lambda *a, **k: "queued")
    return v


def _ctx(v: Path):
    return mt.Ctx(policy=Policy.build(v, ["@xhs"]), local=False, who="测试")


def test_recent_by_date_today_yesterday_and_range(dated_vault):
    c = _ctx(dated_vault)
    d0, _ = _day_iso(0)
    d1, _ = _day_iso(1)
    d5, _ = _day_iso(5)

    r_today = mt.recent(c, {"date": "today"})
    assert r_today["date"] == d0 and r_today["found"] == 1
    assert [x["id"] for x in r_today["items"]] == ["today001"]

    r_cn = mt.recent(c, {"date": "昨天"})
    assert r_cn["date"] == d1 and [x["id"] for x in r_cn["items"]] == ["yest0002"]

    r_exact = mt.recent(c, {"date": d5})
    assert [x["id"] for x in r_exact["items"]] == ["five0003"]

    r_range = mt.recent(c, {"since": d5, "until": d1, "limit": 1, "offset": 0})
    assert r_range["found"] == 2 and r_range["next_offset"] == 1
    assert [x["id"] for x in r_range["items"]] == ["yest0002"]
    r_page2 = mt.recent(c, {"since": d5, "until": d1, "limit": 1, "offset": 1})
    assert r_page2["next_offset"] is None and [x["id"] for x in r_page2["items"]] == ["five0003"]

    with pytest.raises(Denied) as exc_bad:
        mt.recent(c, {"date": "2026-02-30"})
    assert exc_bad.value.code == "INVALID_ARGUMENT"

    with pytest.raises(Denied) as exc_order:
        mt.recent(c, {"since": d0, "until": d5})
    assert exc_order.value.code == "INVALID_ARGUMENT"


def test_search_added_on_supports_today_and_yesterday(dated_vault):
    c = _ctx(dated_vault)
    s_today = mt.search(c, {"added_on": "today", "detail": "brief"})
    assert s_today["found"] == 1 and s_today["results"][0]["id"] == "today001"

    s_yest = mt.search(c, {"added_on": "昨天", "detail": "brief"})
    assert s_yest["found"] == 1 and s_yest["results"][0]["id"] == "yest0002"


def test_in_process_soft_fail_streak_stops_fill_across_distinct_items(tmp_path, monkeypatch, capsys):
    """1206/1212：连着 5 次在 ≥3 篇不同笔记上打开失败（疑似软风控）→ 本进程直接停批，不再从 actionlog 反推。"""
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    monkeypatch.setenv("LWA_FETCH_REST", "0,0")
    entries = [{"item_id": f"xhs-n{i}", "title": f"测试{i}", "missing": 5, "eligible": True} for i in range(7)]
    attempted: list[str] = []

    def boom(item_id, *a, **k):
        attempted.append(item_id)
        raise xhs.AdapterError("MCP get_feed_detail 报错: 笔记不可访问: 当前笔记暂时无法浏览")

    monkeypatch.setattr(comment_fill, "survey", lambda *a, **k: {
        "floors": 10, "total": 7, "pending": len(entries) - len(attempted),
        "ready": [e for e in entries if e["item_id"] not in attempted],
        "cooling": [], "stuck": [], "restricted": [], "missing": 35,
    })
    monkeypatch.setattr(comment_fill, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(comment_fill, "fill_one", boom)
    monkeypatch.setattr(comment_fill, "note_failure", lambda *a, **k: None)
    args = SimpleNamespace(until_done=False, budget_min=30, limit=0, wait_lock_min=1,
                           only=None, floors=None, verbose=False, then_background=False)
    rc = comment_fill.run(args, sleep=lambda s: None)
    out = capsys.readouterr().out
    assert rc == 1
    assert len(attempted) == comment_fill.SOFT_FAIL_STREAK == 5, "连败 5 篇不同笔记后立刻收手，不再开第 6、7 篇"
    assert "多篇读取失败，本次暂停" in out   # 1213（Astra §3 R3）：只说事实，不给账号定性


def test_comment_fill_adapter_error_still_sleeps_fetch_rest_and_honors_restriction(tmp_path, monkeypatch):
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    sleeps: list[float] = []
    monkeypatch.setenv("LWA_FETCH_REST", "180,180")

    entries = [{"item_id": "xhs-n1", "title": "测试一", "missing": 5, "eligible": True}]
    monkeypatch.setattr(comment_fill, "survey", lambda *a, **k: {
        "floors": 10, "total": 1, "pending": 1, "ready": entries if not sleeps else [],
        "cooling": [], "stuck": [], "restricted": [], "missing": 5,
    })
    monkeypatch.setattr(comment_fill, "_rebuild_catalog", lambda: None)

    def boom(*a, **k):
        raise xhs.AdapterError("MCP get_feed_detail 报错: 笔记不可访问: 当前笔记暂时无法浏览")

    monkeypatch.setattr(comment_fill, "fill_one", boom)
    monkeypatch.setattr(comment_fill, "note_failure", lambda *a, **k: None)

    args = SimpleNamespace(until_done=False, budget_min=30, limit=1, wait_lock_min=1,
                           only=None, floors=None, verbose=False, then_background=False)
    rc = comment_fill.run(args, sleep=lambda s: sleeps.append(s))
    assert rc == 1
    assert sum(sleeps) >= 180.0, f"AdapterError 失败后也必须走 LWA_FETCH_REST 休息，实际 sleeps={sleeps}"

    # 读取组件限制生效时：一篇都不许再打开
    called = []
    monkeypatch.setattr(comment_fill, "fill_one", lambda *a, **k: called.append(1))
    monkeypatch.setattr(comment_fill, "survey", lambda *a, **k: {
        "floors": 10, "total": 1, "pending": 1, "ready": entries,
        "cooling": [], "stuck": [], "restricted": [], "missing": 5,
    })
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("XHS_RATE_LIMITED", "限频冷却中，不用处理"))
    rc2 = comment_fill.run(args, sleep=lambda s: None)
    assert rc2 == 0 and called == []
