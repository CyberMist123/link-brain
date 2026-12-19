"""1218 第一批：前 20 楼补得上、补不上照实说；新收藏的一级楼先补；前台让路后号空出来接着跑；共库待办不被别的号划掉。
全程合成数据、假读取组件，不联网、不碰号。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from link_brain import nightly as nightly_mod, storage
from link_brain import favorites as fav_mod
from link_brain.adapters import xiaohongshu as xhs
from link_brain.sources.xiaohongshu import comment_fill, presentation

import test_comments_fill_1009 as T

ITEM, NOTE_ID = T.ITEM, T.NOTE_ID


def _one_floor_note(monkeypatch, capsys, tmp_path):
    """首屏只存下 1 楼、原帖显示还有很多评论（还有下一页）。"""
    T.setup_env(tmp_path, monkeypatch)
    T._ingest(monkeypatch, capsys, T._raw([T._floor("c1", 0, 0)]))


@pytest.mark.parametrize("stop", ["budget", "cancelled", "throttled", "risk", "stalled"])
def test_floors_pass_without_gain_is_not_marked_done(tmp_path, monkeypatch, capsys, stop):
    _one_floor_note(monkeypatch, capsys, tmp_path)
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: T._raw([T._floor("c1", 0, 0)], cl={
        "floor_limit": 20, "stop_reason": stop, "floors_loaded": 17, "replies_partial": []}))
    out = comment_fill.fill_one(ITEM)
    state = comment_fill.load_state("xiaohongshu", NOTE_ID)
    assert "floors_done" not in state, f"停在 {stop} 不算到底"
    assert out["more_floors"] is True and out["done"] is False
    assert state["no_progress"] == 1, "没进展照旧计数（连着几次进问题面板、3/7/14 天再试）"
    view = comment_fill.view_for_render(T._source(), state)
    text = presentation.comment_status_text(T._source().get("capture"), T._source()["comments"], view)
    assert text.startswith("评论只存下 1 楼") and "还没读够" in text, "楼数没读够也要让人看到"
    assert "17" not in text, "只认存下来的楼，不报读取组件滚到的楼数"


def test_floors_pass_that_reaches_end_is_done_in_the_same_run(tmp_path, monkeypatch, capsys):
    _one_floor_note(monkeypatch, capsys, tmp_path)
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: T._raw([T._floor("c1", 0, 0)], has_more=False, cl={
        "floor_limit": 20, "stop_reason": "end", "has_more": False, "replies_partial": []}))
    out = comment_fill.fill_one(ITEM)
    assert out["done"] is True, "真到底了：这一趟就认作做完（以前要等下一轮）"
    assert comment_fill.load_state("xiaohongshu", NOTE_ID)["floors_done"] >= 20


def test_old_reader_without_stop_reason_keeps_old_behaviour(tmp_path, monkeypatch, capsys):
    _one_floor_note(monkeypatch, capsys, tmp_path)
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: T._raw([T._floor("c1", 0, 0)]))
    comment_fill.fill_one(ITEM)
    assert comment_fill.load_state("xiaohongshu", NOTE_ID).get("floors_done"), "老读取组件不报停因：照旧按楼数记一次"


def test_zero_floors_with_comments_shown_is_not_treated_as_complete():
    src = {"capture": {"comment_load": {"has_more": False}}, "comments": [],
           "note": {"engagement": {"comment_count": 35}}}
    assert comment_fill.may_have_more_floors(src), "0 楼、原帖有 35 条评论：补一次楼数"
    src["capture"]["comment_load"]["stop_reason"] = "end"
    assert not comment_fill.may_have_more_floors(src), "读取组件明说翻到底了：不再补"


def test_fill_queue_order_new_floors_then_old_floors_then_replies():
    now = datetime(2026, 12, 18, 12, 0).astimezone()
    recent = (now - timedelta(days=1)).isoformat(timespec="seconds")
    newer = (now - timedelta(hours=2)).isoformat(timespec="seconds")
    old = (now - timedelta(days=40)).isoformat(timespec="seconds")
    entries = [
        {"item_id": "xhs-reply-small", "mode": "expand", "missing": 2, "attempts": 0, "archived_at": newer},
        {"item_id": "xhs-old-floors", "mode": "floors", "missing": 0, "attempts": 0, "archived_at": old},
        {"item_id": "xhs-new-floors", "mode": "floors", "missing": 0, "attempts": 3, "archived_at": recent},
        {"item_id": "xhs-newest-floors", "mode": "floors", "missing": 5, "attempts": 0, "archived_at": newer},
        {"item_id": "xhs-reply-big", "mode": "expand", "missing": 40, "attempts": 0, "archived_at": old},
    ]
    entries.sort(key=comment_fill._fill_priority(now))
    assert [e["item_id"] for e in entries] == ["xhs-newest-floors", "xhs-new-floors", "xhs-old-floors",
                                               "xhs-reply-small", "xhs-reply-big"]


# ---------------------------------------------------------------- 前台让路后接着跑

def _nightly(monkeypatch, tmp_path, codes, free):
    ran = []

    def fake_run_step(self, step, *, env_extra=None):
        r = nightly_mod.StepResult(step.name)
        if step.account and self.account_stop:
            r.skipped = True
            if step not in self.skipped_account:
                self.skipped_account.append(step)
            ran.append(("skip", step.name))
            return r
        r.code = codes.get(step.name, 0)
        ran.append(("run", step.name))
        self._classify(step, r, step.timeout_min)
        return r

    monkeypatch.setattr(nightly_mod.Nightly, "run_step", fake_run_step)
    monkeypatch.setattr(nightly_mod, "choose_tab", lambda now: dict(mode="favorites", exit=0, message="读收藏"))
    from link_brain.sources.xiaohongshu import favorites
    monkeypatch.setattr(favorites, "pending_preserve", lambda *a: {"n1": {}})
    monkeypatch.setattr(nightly_mod.Nightly, "_refine", lambda self, step: self.run_step(step))
    monkeypatch.setattr(nightly_mod.Nightly, "_audit", lambda self, step: (self.run_step(step), 0))
    monkeypatch.setattr(nightly_mod.Nightly, "_repair_round", lambda self, since: None)
    answers = iter(free)
    monkeypatch.setattr(nightly_mod.Nightly, "account_free_now", lambda self: next(answers, (False, "号还被前台占着")))
    naps = []
    job = nightly_mod.Nightly(log_path=tmp_path / "n.log", sleep=naps.append)
    job.run()
    return ran, naps


def test_after_yield_to_foreground_nightly_resumes_once_account_is_free(tmp_path, monkeypatch):
    ran, naps = _nightly(monkeypatch, tmp_path, {"sync-favorites": 6},
                         free=[(False, "号还被前台占着"), (True, "")])
    names = [x[1] for x in ran if x[0] == "run"]
    i = names.index("sync-favorites")
    assert names[i + 1] == "sync-favorites --from-snapshot", "号空出来了：按名单补抓剩下的"
    assert "comments --fill-pending" in names and "attachments --all" in names, "后面的碰号步骤照常"
    assert not any(x == ("skip", "comments --fill-pending") for x in ran)
    assert naps == [nightly_mod.YIELD_POLL_S], "只读地等了一轮，没有开页"


def test_after_yield_account_still_busy_keeps_yielding(tmp_path, monkeypatch):
    ran, naps = _nightly(monkeypatch, tmp_path, {"sync-favorites": 6}, free=[])
    assert ("skip", "comments --fill-pending") in ran and ("skip", "attachments --all") in ran
    assert "sync-favorites --from-snapshot" not in [x[1] for x in ran]
    assert sum(naps) == nightly_mod.YIELD_WAIT_MAX_MIN * 60, "最多等 20 分钟"


def test_after_captcha_no_yield_recovery(tmp_path, monkeypatch):
    """撞验证（退出 5）不走让路续跑：今晚照旧停用号。"""
    monkeypatch.setattr(nightly_mod.Nightly, "restriction_scope", lambda self: "global")
    monkeypatch.setattr(nightly_mod.Nightly, "_captcha_recover", lambda self: None)
    ran, naps = _nightly(monkeypatch, tmp_path, {"sync-favorites": 5}, free=[(True, "")])
    assert ("skip", "comments --fill-pending") in ran and naps == []


def test_comment_fill_runs_before_guest_recheck():
    names = [s.name for s in nightly_mod.default_steps()]
    assert names.index("comments --fill-pending") < names.index(nightly_mod.GUEST_STEP)
    guest = next(s for s in nightly_mod.default_steps() if s.name == nightly_mod.GUEST_STEP)
    assert guest.args[guest.args.index("--budget-min") + 1] == "90" and not guest.account


# ---------------------------------------------------------------- 手动同步单次上限

def test_manual_sync_gets_a_time_budget(monkeypatch):
    seen = {}

    def fake_fetch(args, deadline, wait_s):
        seen["left"] = None if deadline is None else deadline - fav_mod._clock()
        return 0, {"items": []}

    monkeypatch.setattr(fav_mod, "_fetch_locked", fake_fetch)
    from types import SimpleNamespace
    args = SimpleNamespace(budget_min=0, wait_lock_min=0, extract=False)
    monkeypatch.setenv("LINK_BRAIN_SYNC_TRIGGER", "manual")
    fav_mod._run(args)
    assert seen["left"] == pytest.approx(fav_mod.MANUAL_BUDGET_MIN * 60, abs=5)
    monkeypatch.setenv("LINK_BRAIN_SYNC_TRIGGER", "cli")
    fav_mod._run(args)
    assert seen["left"] is None, "命令行手跑照旧不限时（要限时自己给 --budget-min）"


# ---------------------------------------------------------------- 共库待办：别的号抓不到不算永久不可获取

def _ledger(nid, fail_days):
    rec = {"discovered_at": "2026-11-01T00:00:00+11:00", "fail_count": len(fail_days), "fail_days": fail_days,
           "last_error": "笔记不存在"}
    storage.write_json(storage.archive_root() / "fav-list.json", {
        "schema_version": 2, "active": "ua",
        "accounts": {"ua": {"account": {"user_id": "ua", "nickname": "A"}, "items": [], "pending_preserve": {nid: rec},
                            "unavailable": {}}}})


@pytest.mark.parametrize("login, gone", [("ua", True), ("ub", False), (None, False)])
def test_other_or_unknown_account_cannot_write_off_shared_pending(login, gone):
    storage.archive_root().mkdir(parents=True, exist_ok=True)
    days = [f"2026-12-{d:02d}" for d in (1, 5, 9, 13)]
    _ledger("n1", days)
    book = fav_mod._PendingBook(login_key=login)
    book.mark_failed("n1", "笔记不存在")
    book.save()
    part = storage.read_json(storage.archive_root() / "fav-list.json")["accounts"]["ua"]
    assert ("n1" in part["unavailable"]) is gone
    assert ("n1" in part["pending_preserve"]) is not gone, "不是名单主人自己抓的：留在待办里"
    if not gone:
        assert part["pending_preserve"]["n1"]["failed_as_other"] is True


# ---------------------------------------------------------------- R3：批量补评论连续读取失败后暂停 6 小时（1218 作者批）

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402


def _fail_env(monkeypatch, tmp_path, n=7):
    T.setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    monkeypatch.setattr(comment_fill, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(comment_fill, "note_failure", lambda *a, **k: None)
    entries = [{"item_id": f"xhs-n{i}", "title": f"测试{i}", "missing": 5, "mode": "floors"} for i in range(n)]
    attempted: list[str] = []

    def boom(item_id, *a, **k):
        attempted.append(item_id)
        raise xhs.AdapterError("MCP get_feed_detail 报错: 笔记不可访问: 当前笔记暂时无法浏览")

    monkeypatch.setattr(comment_fill, "survey", lambda *a, **k: {
        "floors": 10, "total": n, "pending": n, "ready": [e for e in entries if e["item_id"] not in attempted],
        "cooling": [], "stuck": [], "restricted": [], "missing": 5 * n, "media": []})
    monkeypatch.setattr(comment_fill, "fill_one", boom)
    return attempted


def _args(**kw):
    a = dict(until_done=False, budget_min=30, limit=0, wait_lock_min=1, only=None, floors=None, verbose=False,
             then_background=False)
    a.update(kw)
    return SimpleNamespace(**a)


def test_pause_after_streak_blocks_batch_runs_and_spawn_until_expiry(tmp_path, monkeypatch, capsys):
    attempted = _fail_env(monkeypatch, tmp_path)
    comment_fill.run(_args(), sleep=lambda s: None)
    assert len(attempted) == comment_fill.SOFT_FAIL_STREAK
    until = comment_fill.soft_fail_until()
    assert until is not None
    # 暂停期间：再跑一趟（夜跑 / 重复点「现在补」）一页不开，正常结束为「等待」，不是失败
    attempted.clear()
    capsys.readouterr()
    code = comment_fill.run(_args(), sleep=lambda s: None)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert attempted == [] and code == 0 and out["deferred_reason"] == "waiting" and "后可继续" in out["message"]
    # 「现在补」拉起：不起进程
    monkeypatch.setattr("link_brain.procs.spawn_detached", lambda *a, **k: pytest.fail("暂停期间不该起进程"))
    sp = comment_fill.spawn_worker(budget_min=40)
    assert sp["started"] is False and sp["paused"] and sp["paused_until"]
    # 进度接口：插件据此置灰按钮、写明几点后可继续
    st = comment_fill.status_payload()
    assert st["paused_until"] and "为保护账号" in st["message"]
    # 到点：照常再试（不自动起任务，下一次正常调度才跑）
    later = until + timedelta(minutes=1)
    monkeypatch.setattr(comment_fill, "_now", lambda: later)
    assert comment_fill.soft_fail_until() is None and comment_fill.status_payload()["paused_until"] == ""
    comment_fill.run(_args(), sleep=lambda s: None)
    assert attempted, "到点后照常补"


def test_named_single_note_is_not_blocked_by_batch_pause(tmp_path, monkeypatch, capsys):
    attempted = _fail_env(monkeypatch, tmp_path)
    comment_fill.run(_args(), sleep=lambda s: None)
    assert comment_fill.soft_fail_until() is not None
    attempted.clear()
    comment_fill.run(_args(only=["xhs-n0"], floors="20"), sleep=lambda s: None)
    assert attempted == ["xhs-n0"], "点名单篇（--only）不受批量暂停管"


def test_favorites_sync_never_reads_the_comment_pause():
    import inspect
    from link_brain.sources.xiaohongshu import favorites
    assert "soft_fail" not in inspect.getsource(favorites), "收藏同步不受补评论的暂停影响"
