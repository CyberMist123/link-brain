"""1212 去屎山修复轮 · 集成：两条线（fix-p 保全 / fix-c 归属结算）留给集成的接口。

1. 围栏在 CLI 开跑之后才出现（recover_turns 收遗留操作 / 别的进程叫停没确认释放）：手动同步也如实说「释放未确认」，
   不说「正在执行其他账号任务」——CLI 预检已删，唯一出口是 favorites 持锁路径里的 AccountBusyError(unconfirmed_release)。
2. B10：首装消费手动同步结果里的 derived：正文那一步不改成失败，收尾消息如实说派生没做完。
3. C1：B 站同步摘要、补评论状态、迁移器的判活都走 sync_state._alive（PID + 创建时间）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from _jsandbox import V2_SESSION, Sandbox, fav, fetched, v2_routes

MANUAL = {"LINK_BRAIN_SYNC_TRIGGER": "manual"}
N1, N2 = "aaaaaaaaaaaaaaaaaaaa0001", "aaaaaaaaaaaaaaaaaaaa0002"


def _dead_pid() -> int:
    """自己起、自己等它退出的一个 PID（不结束任何别人的进程）。"""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _fence_aware_session(box: Sandbox):
    """围栏文件在 = 读取组件说还有活动操作（释放确认不了）；不在 = 空闲 v2。"""
    fence = box.home / "release-unconfirmed.json"
    return lambda m, b: (200, {**V2_SESSION, "active_operation": {"operation_id": "op-b"}} if fence.exists()
                         else dict(V2_SESSION))


# ============================================================================ 1 围栏开跑后才出现


def test_fence_created_after_cli_start_by_recover_turns_is_reported_honestly(tmp_path):
    box = Sandbox(tmp_path / "box", routes=v2_routes([fav(N1)]))
    try:
        box.configure_account()
        box.reader.routes["/api/v1/login/session"] = _fence_aware_session(box)
        # 上一个用号任务的监督进程被打断：控制文件里还挂着开页中的操作，进程已不在。开跑时没有围栏文件
        locks = box.home / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        (locks / f"task-{'a' * 32}.json").write_text(json.dumps(
            {"active": {"op-a": {"scope": "", "pid": _dead_pid(), "created": 1.0}}}), encoding="utf-8")
        assert not (box.home / "release-unconfirmed.json").exists()
        r = box.run(["sync-favorites", "--limit", "0", "--extract"], env=MANUAL)
        assert (box.home / "release-unconfirmed.json").exists()      # 围栏是这次运行中途立起来的
        assert r.code == 6 and not r.account_requests, (r.code, r.account_requests, r.stderr[-600:])
        p = r.payload
        assert p.get("released") is False and p.get("end_reason") == "release_unconfirmed", p
        assert "释放未确认" in p.get("message", "") and "其他账号任务" not in p.get("message", ""), p.get("message")
    finally:
        box.close()


FENCE_MID_SYNC = r'''
from link_brain import cli, accounts
FENCE = accounts.home() / "release-unconfirmed.json"
_orig = xhs.fetch_detail
def fetch(note_id, token=None, **kw):
    # 真 adapter 开页前查围栏（adapter.fetch_detail → accounts.check_release_fence）
    accounts.check_release_fence()
    out = _orig(note_id, token, **kw)
    # 抓完第一篇：另一个进程叫停自己的任务、取消回执没确认释放 → 围栏立起来
    FENCE.write_text(json.dumps({"operation_id": "op-x", "reason": "stop_task", "error": "UNCONFIRMED"}), encoding="utf-8")
    return out
xhs.fetch_detail = fetch
sys.exit(cli.main(["sync-favorites", "--limit", "0"]))
'''


def test_fence_created_between_notes_stops_and_reports_release_unconfirmed(tmp_path):
    box = Sandbox(tmp_path / "box", routes=v2_routes([fav(N1), fav(N2)]))
    try:
        box.configure_account()
        box.reader.routes["/api/v1/login/session"] = _fence_aware_session(box)
        r = box.driver(FENCE_MID_SYNC, env=MANUAL)
        assert r.code == 6, (r.code, r.stderr[-800:])
        assert fetched(box) == [N1], fetched(box)                       # 围栏立起来后一页不再开
        p = r.payload
        assert p.get("released") is False and p.get("end_reason") == "release_unconfirmed", p
        assert "释放未确认" in p.get("message", "") and "其他账号任务" not in p.get("message", ""), p.get("message")
        st = json.loads((box.vault / "_archive" / "sync-status.json").read_text(encoding="utf-8"))
        assert st.get("end_reason") == "release_unconfirmed", st
    finally:
        box.close()


# ============================================================================ 2 B10 首装消费 derived


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    from link_brain import comment_fill, providers
    from link_brain.setup import components, pipeline
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path))
    monkeypatch.setattr(components, "check", lambda targets: {"results": []})
    monkeypatch.setattr(pipeline, "selected", lambda: list(pipeline.LIGHT))
    monkeypatch.setattr(providers, "resolve", lambda cap: None)
    monkeypatch.setattr(comment_fill, "spawn_worker", lambda: {"ok": True})
    monkeypatch.setattr(comment_fill, "survey", lambda: {"pending": 0, "missing": 0})
    return pipeline


def _sync_child(pipeline, derived):
    def child(args, **kwargs):
        if args[0] == "sync-favorites":
            payload = {"ok": True, "end_reason": "completed", "message": "同步完成：新收 3 篇；新收的识图和概要：1 篇没做成、1 篇还没做"}
            if derived is not None:
                payload["derived"] = derived
            return pipeline.procs.ChildResult(code=0, payload=payload)
        return pipeline.procs.ChildResult(code=0)
    return child


def test_first_run_keeps_body_success_and_states_unfinished_derived(isolated):
    pipeline = isolated
    derived = {"step": "enrich", "total": 3, "done": 1, "failed": 1, "pending": 1, "complete": False}
    result = pipeline.run(lambda ev: None, child=_sync_child(pipeline, derived), account_check=lambda: ("", ""))
    sync = next(s for s in result["stages"] if s["id"] == "sync")
    assert sync["state"] == "ok" and sync["derived"] == derived          # 正文那一步不改成失败
    assert result["ok"] and result["end_reason"] == "completed"
    assert "正文已入库" in result["message"] and "1 篇没做成" in result["message"] and "1 篇还没做" in result["message"]
    assert "都跑完了" in result["message"]


def test_first_run_says_nothing_extra_when_derived_complete_or_absent(isolated):
    pipeline = isolated
    for derived in (None, {"step": "enrich", "total": 2, "done": 2, "failed": 0, "pending": 0, "complete": True}):
        result = pipeline.run(lambda ev: None, child=_sync_child(pipeline, derived), account_check=lambda: ("", ""))
        sync = next(s for s in result["stages"] if s["id"] == "sync")
        assert "derived" not in sync and "正文已入库" not in result["message"]


def test_first_run_later_enrich_step_does_not_prove_derived_gap(isolated, monkeypatch):
    pipeline = isolated
    monkeypatch.setattr(pipeline, "selected", lambda: ["ai_text", "ai_vision"])
    monkeypatch.setattr(pipeline, "_ai_on", lambda sel, cap: cap in ("summaryAI", "visionAI"))
    derived = {"step": "enrich", "total": 3, "done": 0, "failed": 0, "pending": 3, "complete": False}
    result = pipeline.run(lambda ev: None, child=_sync_child(pipeline, derived), account_check=lambda: ("", ""))
    assert next(s for s in result["stages"] if s["id"] == "enrich")["state"] == "ok"
    assert "正文已入库" in result["message"] and "3 篇还没做" in result["message"]


# ============================================================================ 3 C1 判活只有一处


def _write_last(pid, created):
    from link_brain.sources.bilibili import favorites as bfav, sync as bsync
    root = bfav.sync_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / bsync.LAST_SYNC).write_text(json.dumps(
        {"state": "running", "pid": pid, "pid_created": created, "progress": {"done": 2, "total": 5},
         "counts": {}, "started_at": "2026-12-12T03:00:00"}), encoding="utf-8")


def test_bili_last_summary_uses_the_shared_liveness(monkeypatch, tmp_path):
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LINK_BRAIN_VAULT", str(tmp_path / "vault"))
    from link_brain import procs, sync_state
    from link_brain.sources.bilibili import sync as bsync
    assert not hasattr(bsync, "_pid_alive")                              # 自己那套已删
    me = os.getpid()
    _write_last(me, procs.created_of(me))
    assert bsync.last_summary()["state"] == "running"
    _write_last(me, 1.0)                                                 # PID 被复用（创建时间对不上）= 已死
    assert bsync.last_summary()["state"] == "interrupted"
    seen = []
    monkeypatch.setattr(sync_state, "_alive", lambda pid, created=None, **kw: seen.append((pid, created)) or True)
    assert bsync.last_summary()["state"] == "running" and seen == [(me, 1.0)]


def test_comment_fill_status_uses_the_shared_liveness(monkeypatch, tmp_path):
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LINK_BRAIN_VAULT", str(tmp_path / "vault"))
    from link_brain import storage
    from link_brain.sources.xiaohongshu import comment_fill as cf
    me = os.getpid()
    st = cf.Status(1, background=True)
    assert st.data["pid"] == me and st.data["pid_created"] is not None
    path = cf.status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for created, expect in ((st.data["pid_created"], "running"), (1.0, "stopped"), (None, "running")):
        storage.atomic_write_text(path, json.dumps({"state": "running", "pid": me, "pid_created": created,
                                                    "updated_at": cf._now().isoformat(timespec="seconds")}))
        assert cf.read_status()["state"] == expect, created


# ============================================================================ 4 双真源收口


def test_catch_needs_fetch_uses_the_single_saved_judgment(monkeypatch, tmp_path):
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LINK_BRAIN_VAULT", str(tmp_path / "vault"))
    from link_brain import catch, domain, storage
    P = domain.Presence
    for state, want in ((P.NEW, True), (P.IN_LIBRARY, False), (P.DELETED, False), (P.ORPHAN, False)):
        monkeypatch.setattr(storage, "lookup", lambda conn, src, sid, st=state: domain.Lookup(st))
        assert catch._needs_fetch({"note_id": N1}) is want, state


@pytest.mark.parametrize("payload, code, want", [
    ({"released": False, "cancelled": True}, 1, "release_unconfirmed"),
    ({"cancelled": True}, 1, "cancelled"),
    ({"code": "RATE_LIMITED"}, 0, "waiting"),
    ({}, 3, "partial"), ({}, 5, "blocked"), ({}, 6, "busy"), ({}, 1, "failed"),
    ({"deferred": 4, "deferred_reason": "daily_limit"}, 0, "daily_limit"),
    ({"deferred": 4}, 0, "deferred"), ({"deferred": 0}, 0, "completed"), ({}, 0, "completed"),
])
def test_sync_end_reason_goes_through_the_shared_table(payload, code, want):
    from link_brain import sync_state
    assert sync_state.end_reason(payload, code) == want


def test_c2_last_turn_reaches_cli_status_and_log(tmp_path):
    box = Sandbox(tmp_path / "box", routes=v2_routes([fav(N1)]))
    try:
        box.configure_account()
        r = box.driver(r'''
from link_brain import accounts, cli
original = xhs.fetch_detail
accounts.cancel_operation = lambda *a, **kw: {"released": False}
accounts.confirm_release = lambda oid, first: first

def fetch(*a, **kw):
    out = original(*a, **kw)
    op = {"operation_id": "last"}
    with accounts.active_turn(op):
        accounts._finish_turn({}, op, None, KeyboardInterrupt())
    return out
xhs.fetch_detail = fetch
sys.exit(cli.main(["sync-favorites", "--limit", "0"]))
''', env=MANUAL)
        assert fetched(box) == [N1] and r.code != 0, r.stderr
        archive = box.vault / "_archive"
        row = json.loads((archive / "sync-log.jsonl").read_text("utf8").splitlines()[-1])
        status = json.loads((archive / "sync-status.json").read_text("utf8"))
        for result in (r.payload, row["result"], status):
            assert result.get("released") is False and result["end_reason"] == "release_unconfirmed", result
            assert "释放未确认" in result["message"]
    finally:
        box.close()
