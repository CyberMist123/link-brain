"""1126 / 1212 收藏页签分域限制：读取组件记下 scope=favorites 限制时，sync-favorites / albums sync 不再进收藏页签，
收藏同步改按全量名单 + 永久待办补抓单篇（不冲掉之前成功时间、登记 sync.favorites 验证卡，无人值守静默不推送）；
一天读收藏列表的次数照旧有上限（LWA_FAV_READS_PER_DAY）。以前从用号日志反推的 actionlog.collect_pause 已在 1212 删除。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from link_brain import actionlog, albums, favorites, problems, sync_state
from link_brain.sources.xiaohongshu import accounts, night_captcha

from test_fav_incremental_1011 import Reader, _fav, _ids, _run, _snapshot  # noqa: F401
from test_night_sync import env  # noqa: F401 - env 是 fixture

NOW = datetime(2026, 11, 26, 4, 0).astimezone()
FAV_HOLD = {"scope": "favorites", "code": "CAPTCHA_REQUIRED", "since": NOW.isoformat(timespec="seconds"),
            "tab": "fav", "want_tab": "fav", "detail": "captcha-element"}


def _row(action, hours_ago, code="CAPTCHA_REQUIRED", ok=False, now=NOW):
    return {"ts": (now - timedelta(hours=hours_ago)).isoformat(timespec="seconds"), "action": action,
            "ok": ok, "code": code}


def _write_log(rows):
    p = actionlog.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


# ---------------------------------------------------------------- 纯逻辑：分域限制代替旧日志反推

def test_collect_pause_replaced_by_scoped_restrictions():
    assert not hasattr(actionlog, "collect_pause")
    facts = accounts.session_facts({"contract_version": 2, "auth": {"state": "logged_in"}, "restrictions": [FAV_HOLD]})
    assert accounts._pick(facts["restrictions"], "favorites")["scope"] == "favorites"
    assert accounts._pick(facts["restrictions"], "general") is None, "收藏页签滑块绝不挡单篇与登录态"
    assert accounts._pick(facts["restrictions"], "comments") is None


# ---------------------------------------------------------------- 读收藏

@pytest.fixture
def fav_restricted(monkeypatch):
    monkeypatch.setattr(accounts, "blocking_restriction",
                        lambda scope="general", session=None: dict(FAV_HOLD) if scope == "favorites" else None)


def test_unattended_sync_skips_list_and_asks_for_verification(env, monkeypatch, capsys, fav_restricted):
    _snapshot([])
    monkeypatch.setenv(night_captcha.ENV_UNATTENDED, "nightly")
    sync_state.record("finished", payload={"favorites": 3, "synced": 0, "items": []})   # 之前成功过
    before = sync_state.load()
    reader = Reader(monkeypatch, lambda m, body: pytest.fail("收藏页签受限时绝不读收藏列表"))
    code, out = _run(capsys)
    assert code == favorites.EXIT_PARTIAL and reader.fav_calls() == [] and env.fetched == []
    assert out["restriction"]["scope"] == "favorites" and out["list_read"] is False
    st = sync_state.load()
    assert st["last_success"] == before["last_success"], "这次没读列表：不刷新上次成功时间"
    rows = [r for r in problems.load() if r.get("step") == "sync.favorites" and not r.get("resolved_at")]
    assert [r["code"] for r in rows] == ["NEEDS_HUMAN.CAPTCHA_REQUIRED"]
    assert not rows[0].get("notified") and env.alerts == [], "夜里只进列表，不当场推（作者 1011：别叫醒她）"


def test_attended_sync_reads_normally_when_no_active_restriction(env, monkeypatch, capsys):
    # 1212：日志里留有旧失败行，但读取组件当前没有生效限制 → 照常读列表（不再从历史日志反推 20h 暂停）
    now = datetime.now().astimezone()
    _write_log([_row("favorites", 6, now=now)])
    _snapshot(_ids(3, "aaaaaaaaaaaaaaaa"))
    monkeypatch.delenv(night_captcha.ENV_UNATTENDED, raising=False)
    monkeypatch.setenv("LWA_FAV_READS_PER_DAY", "0")
    reader = Reader(monkeypatch, lambda m, body: {"nickname": "alice", "items": [], "incremental": True,
                                                  "partial": False, "stop_reason": "known_streak"})
    code, out = _run(capsys)
    assert code == favorites.EXIT_PARTIAL and reader.fav_calls()
    assert not out.get("paused")


def test_from_snapshot_is_not_paused(env, monkeypatch, capsys, fav_restricted):
    old = _ids(2, "aaaaaaaaaaaaaaaa")
    _snapshot(old)
    monkeypatch.setenv(night_captcha.ENV_UNATTENDED, "nightly")
    Reader(monkeypatch, lambda m, body: pytest.fail("按名单补抓不读列表"))
    code, out = _run(capsys, from_snapshot=True)
    assert code == 0 and sorted(env.fetched) == sorted(old)


def test_daily_read_cap(env, monkeypatch, capsys):
    now = datetime.now().astimezone()
    _snapshot(_ids(3, "aaaaaaaaaaaaaaaa"))
    monkeypatch.setenv("LWA_FAV_READS_PER_DAY", "3")
    _write_log([_row("favorites", h, ok=True, code="", now=now) for h in (20, 10)]
               + [_row("favorites", 1, code="RATE_LIMITED", now=now), _row("favorites", 30, ok=True, code="", now=now)])
    assert favorites.reads_today() == 2 and favorites.read_cap_reason() == ""
    _write_log([_row("favorites", h, ok=True, code="", now=now) for h in (20, 10, 2)])
    reader = Reader(monkeypatch, lambda m, body: pytest.fail("今天读够了不许再读"))
    code, out = _run(capsys)
    assert code == 3 and reader.fav_calls() == [] and "上限 3 次" in out["paused"]
    assert not [r for r in problems.load() if r.get("step") == "sync.favorites" and not r.get("resolved_at")], \
        "读够了不是要人处理的事"


# ---------------------------------------------------------------- 专辑

def test_unattended_albums_skip_while_favorites_restricted(monkeypatch, fav_restricted):
    calls = []
    monkeypatch.setattr(albums.accounts, "api", lambda m, r, **k: calls.append(r) or {})
    monkeypatch.setenv(night_captcha.ENV_UNATTENDED, "nightly")
    code, out = albums.sync(max_boards=6, sleep=lambda s: None)
    assert code == albums.EXIT_NEEDS_HUMAN and calls == [] and "RISK_HOLD" in out["stopped"]


def test_quiet_report_lists_without_pushing_then_pushes_once_later(env):
    problems.report("sync.favorites", "NEEDS_HUMAN.CAPTCHA_REQUIRED", "夜里登记", quiet=True)
    assert env.alerts == [] and [r["code"] for r in problems.load() if not r.get("resolved_at")] \
        == ["NEEDS_HUMAN.CAPTCHA_REQUIRED"]
    problems.report("sync.favorites", "NEEDS_HUMAN.CAPTCHA_REQUIRED", "白天又登记")
    assert len(env.alerts) == 1


def test_partial_favorites_read_resolves_collect_captcha_but_zero_does_not(env, monkeypatch, capsys):
    """1202：真进收藏页签读回非空列表（哪怕只读到一截变成 FAVORITES_SUSPICIOUS）就清掉旧的验证卡；读回 0 条不清。"""
    old = _ids(3, "aaaaaaaaaaaaaaaa")
    _snapshot(old)
    problems.report("sync.favorites", "NEEDS_HUMAN.CAPTCHA_REQUIRED", "之前收藏页签被拦过")

    # 1) 读回 0 条（疑似限流/没加载出）：验证卡照旧留着
    monkeypatch.delenv(night_captcha.ENV_UNATTENDED, raising=False)
    monkeypatch.setenv("LWA_FAV_READS_PER_DAY", "0")
    Reader(monkeypatch, lambda m, body: {"nickname": "alice", "items": [],
                                         "partial": True, "stop_reason": "stalled"})
    code, _ = _run(capsys, full=True)
    assert code == favorites.EXIT_PARTIAL
    open_codes = [r["code"] for r in problems.load() if r.get("step") == "sync.favorites" and not r.get("resolved_at")]
    assert "NEEDS_HUMAN.CAPTCHA_REQUIRED" in open_codes

    # 2) 真读收藏页签并拿回非空数据，即使 partial=True 标了 FAVORITES_SUSPICIOUS，也要清掉旧验证卡
    Reader(monkeypatch, lambda m, body: {"nickname": "alice", "items": [_fav(old[0])],
                                         "partial": True, "stop_reason": "budget"})
    code, _ = _run(capsys, full=True)
    assert code == favorites.EXIT_PARTIAL
    open_codes = [r["code"] for r in problems.load() if r.get("step") == "sync.favorites" and not r.get("resolved_at")]
    assert "NEEDS_HUMAN.CAPTCHA_REQUIRED" not in open_codes
    assert "TRANSIENT.FAVORITES_SUSPICIOUS" in open_codes


def test_manual_verify_clears_collect_captcha_but_account_ok_does_not(env, monkeypatch):
    """1202：人工打开验证窗口确认解封时清掉收藏页签验证卡；无人值守 account_ok（只看主页）不误清。"""
    from link_brain.sources.xiaohongshu import accounts

    problems.report("sync.favorites", "NEEDS_HUMAN.CAPTCHA_REQUIRED", "收藏页签要人过验证")
    sync_state.account_ok()
    open_codes = [r["code"] for r in problems.load() if r.get("step") == "sync.favorites" and not r.get("resolved_at")]
    assert "NEEDS_HUMAN.CAPTCHA_REQUIRED" in open_codes

    monkeypatch.setattr(accounts, "ensure_reader",
                        lambda: {"risk_hold": {"code": "CAPTCHA_REQUIRED"}, "verifying": False})
    monkeypatch.setattr(accounts, "api", lambda m, route, **kw: (
        {"result": "opened"} if route == "/api/v1/verify/window"
        else {"risk_hold": None, "verifying": False, "verify_result": "cleared"}
    ))
    monkeypatch.setattr(accounts, "_hold_cleared_row", lambda msg: {"state": "ready", "message": msg})
    monkeypatch.setattr(accounts.time, "sleep", lambda _: None)
    out = accounts.open_verify(wait=True)
    assert out["state"] == "ready"
    open_codes = [r["code"] for r in problems.load() if r.get("step") == "sync.favorites" and not r.get("resolved_at")]
    assert "NEEDS_HUMAN.CAPTCHA_REQUIRED" not in open_codes
