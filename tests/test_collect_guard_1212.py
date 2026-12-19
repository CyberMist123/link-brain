"""1212 减法重构后收藏页签分域契约核查（取代 12-11 临时日志推断补丁）：

- 删除了 actionlog.collect_hits / collect_pause / collect_quiet_left / note_collect_hold（不再从日志反推冷却）；
- 收藏 / 专辑页签是否受限唯一以读取组件 restrictions（scope=favorites / global）为准；
- 人点「立即同步」或无人值守同步在 scope=favorites 受限时都不再撞收藏列表，改走名单 + 永久待办补抓单篇；
- open_verify 必须等读取组件同域证据解了限制才清面板上的验证卡；
- problems.last_risk 只信读取组件落盘的结构化字段（since + want_tab / tab / scope），限制解掉后不正则反猜中文；
- 夜跑 index catch-up 默认有预算，专辑列表 3 天读一次。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from link_brain import actionlog, albums, favorites, problems
from link_brain.sources.xiaohongshu import accounts, night_captcha

from test_fav_incremental_1011 import Reader, _ids, _run, _snapshot  # noqa: F401
from test_night_sync import env  # noqa: F401 - env 是 fixture

NOW = datetime(2026, 12, 11, 18, 46, 43).astimezone()
FAV_HOLD = {"scope": "favorites", "code": "CAPTCHA_REQUIRED", "since": "2026-12-11T18:15:57+11:00",
            "want_tab": "fav", "tab": "fav", "detail": "滑块"}


def test_legacy_actionlog_pause_helpers_are_deleted():
    for deleted in ("collect_hits", "collect_pause", "collect_quiet_left", "note_collect_hold",
                    "repeat_pause", "consecutive_fail_pause"):
        assert not hasattr(actionlog, deleted), deleted


def test_trigger_marks_plugin_manual_sync(monkeypatch):
    monkeypatch.delenv("LWA_TRIGGER", raising=False)
    monkeypatch.setenv("LINK_BRAIN_SYNC_TRIGGER", "manual")
    monkeypatch.setattr("sys.argv", ["link_brain", "sync-favorites", "--limit", "0"])
    assert actionlog.trigger().startswith("manual: ")


def test_api_423_preserves_structured_hold_without_python_log_backfill(env, monkeypatch):
    class Resp:
        status_code = 423

        def json(self):
            return {"success": False, "code": "RISK_HOLD", "hold": FAV_HOLD, "error": "限制中"}

    monkeypatch.setattr(accounts.httpx, "request", lambda *a, **k: Resp())
    monkeypatch.setattr(accounts, "_account_guard", lambda: None)
    with pytest.raises(accounts.ReaderError) as ei:
        accounts._api("POST", "/api/v1/favorites")
    assert ei.value.hold and ei.value.hold["want_tab"] == "fav"
    assert actionlog.read() == [], "1212 契约 §3：Go 是用号账本唯一写入者，Python _api 不再补写重复行"


def test_open_verify_clears_favorites_problem_only_when_reader_clears_restriction(env, monkeypatch):
    problems.report("sync.favorites", "NEEDS_HUMAN.CAPTCHA_REQUIRED", "读收藏弹滑块")
    seq = iter([{"verifying": False, "verify_result": "fav_tab_not_verified", "logged_in": True,
                 "restrictions": [FAV_HOLD], "contract_version": 2, "auth": {"state": "logged_in"}}])
    monkeypatch.setattr(accounts, "ensure_reader", lambda **k: {"restrictions": [FAV_HOLD], "contract_version": 2,
                                                                "auth": {"state": "logged_in"}})
    monkeypatch.setattr(accounts, "VERIFY_POLL_SECONDS", 0)
    monkeypatch.setattr(accounts, "api", lambda method, route, **kw: {"result": "opened"} if route == "/api/v1/verify/window" else next(seq))
    out1 = accounts.open_verify(wait=True)
    assert out1["verify_result"] == "fav_tab_not_verified"
    assert problems.is_open("sync.favorites", None, "NEEDS_HUMAN.CAPTCHA_REQUIRED"), "没到收藏页签：限制和卡片都保留"

    seq2 = iter([{"verifying": False, "verify_result": "cleared", "logged_in": True,
                  "restrictions": [], "contract_version": 2, "auth": {"state": "logged_in"}},
                 {"verifying": False, "restrictions": [], "contract_version": 2, "auth": {"state": "logged_in"}}])
    monkeypatch.setattr(accounts, "api", lambda method, route, **kw: {"result": "opened"} if route == "/api/v1/verify/window" else next(seq2))
    out2 = accounts.open_verify(wait=True)
    assert out2["state"] == "ready"
    assert not problems.is_open("sync.favorites", None, "NEEDS_HUMAN.CAPTCHA_REQUIRED")


def test_manual_sync_skips_list_and_backfills_snapshot_when_favorites_restricted(env, monkeypatch, capsys, tmp_path):
    notes = _ids(2, "aaaaaaaaaaaaaaaa")
    _snapshot(notes)
    monkeypatch.delenv(night_captcha.ENV_UNATTENDED, raising=False)
    monkeypatch.setenv("LWA_FAV_READS_PER_DAY", "0")
    monkeypatch.setattr(accounts, "profile_dir", lambda: tmp_path)
    (tmp_path / "risk-hold.json").write_text(json.dumps({"version": 2, "holds": [FAV_HOLD]}), encoding="utf-8")
    monkeypatch.setattr(accounts, "blocking_restriction",
                        lambda scope="general", session=None: dict(FAV_HOLD) if scope == "favorites" else None)
    reader = Reader(monkeypatch, lambda m, body: pytest.fail("收藏页签限制未解，人点的也不再撞列表"))
    code, out = _run(capsys)
    assert code == favorites.EXIT_PARTIAL and reader.fav_calls() == []
    assert sorted(env.fetched) == sorted(notes), "不读列表，但按名单把待入库单篇照常收进来"
    summary = problems.page_summary()
    assert summary["restrictions"] and summary["restrictions"][0]["scope"] == "favorites"


def test_albums_skips_immediately_when_favorites_restricted(monkeypatch):
    calls = []
    monkeypatch.setattr(albums.accounts, "api", lambda m, r, **k: calls.append(r) or {})
    monkeypatch.setattr(accounts, "blocking_restriction",
                        lambda scope="general", session=None: dict(FAV_HOLD) if scope == "favorites" else None)
    code, out = albums.sync(max_boards=6, budget_min=25, sleep=lambda s: None)
    assert code == albums.EXIT_NEEDS_HUMAN and calls == [] and "RISK_HOLD" in out["stopped"]


def test_boards_list_every_three_days():
    assert albums.LIST_EVERY_H == 72
    now = datetime.now().astimezone()
    assert albums.list_due({"listed_at": (now - timedelta(hours=30)).isoformat()}, now)[0] is False


# ---------------------------------------------------------------- 界面：上次几点、在哪一步（只认结构化字段）

def _prow(ts, reason, resolved=False):
    row = {"ts": ts, "key": "login||NIGHT_CAPTCHA", "step": "login", "item_id": None, "code": "TRANSIENT.NIGHT_CAPTCHA"}
    if resolved:
        return {**row, "resolved_at": ts, "count": 0}
    return {**row, "reason": reason, "action": "retry_later", "resolved_at": None, "count": 1}


def test_last_risk_uses_structured_hold_or_episode_start_without_regex_guessing(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "profile_dir", lambda: tmp_path)
    (tmp_path / "risk-hold.json").write_text(json.dumps({"version": 2, "holds": [FAV_HOLD]}), encoding="utf-8")
    rows = [
        _prow("2026-12-11T07:22:51+11:00", "", resolved=True),
        _prow("2026-12-11T18:16:00+11:00", "小红书弹了验证（不是掉登录）"),
        _prow("2026-12-11T18:44:15+11:00", "导入停了：[RISK_HOLD]"),
    ]
    monkeypatch.setattr(problems, "_read_rows", lambda: rows)
    r = problems.last_risk()
    assert r["at"] == "2026-12-11T18:15:57+11:00" and r["where"] == "读收藏时" and r["open"] is True
    assert r["reported_at"] == "2026-12-11T18:44:15+11:00"
    # 限制文件已解除、又来一条没写结构化限制的行：只取本轮第一次登记时刻，不正则猜中文地点
    (tmp_path / "risk-hold.json").unlink()
    rows += [_prow("2026-12-11T18:46:36+11:00", "", resolved=True),
             _prow("2026-12-11T18:47:21+11:00", "导入停了：[RISK_HOLD]")]
    r2 = problems.last_risk()
    assert r2["at"] == "2026-12-11T18:47:21+11:00" and r2["where"] == ""


# ---------------------------------------------------------------- 夜跑 index catch-up 默认有预算

def test_index_catch_up_cli_default_budget(monkeypatch):
    from link_brain import cli, indextree
    seen = {}
    monkeypatch.setattr(indextree, "catch_up", lambda **k: seen.update(k) or {"ok": True})
    monkeypatch.delenv("LINK_BRAIN_STEP_LIMIT_MIN", raising=False)
    cli.main(["index", "catch-up"])
    assert seen["budget_min"] == indextree.CATCH_UP_DEFAULT_BUDGET_MIN == 24
    cli.main(["index", "catch-up", "--budget-min", "0"])
    assert seen["budget_min"] is None, "0 = 不限"
