import contextlib
import json
import os
import shutil
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from link_brain import actionlog, cli, nightly, sync_schedule, problems, procs, repair, storage, sync_state, synclog
from link_brain.sources.xiaohongshu import accounts, favorites as fav


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    synclog.reset()
    monkeypatch.delenv(synclog.ENV_RUN, raising=False)
    yield
    synclog.reset()


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(accounts, "require_v2_reader", lambda: None)
    monkeypatch.setattr(accounts, "account_session", lambda *a, **kw: contextlib.nullcontext())
    monkeypatch.setattr(fav, "_admission", lambda scope: None)
    monkeypatch.setattr(fav, "read_cap_reason", lambda: "")
    monkeypatch.setattr(fav, "sync_favorites", lambda **kw: dict(list_read=True, discovered_count=1, items=[]))


def test_pause(local, monkeypatch, capsys):
    monkeypatch.setattr(fav, "read_cap_reason", lambda: "今天次数已满")
    assert cli.main(["sync-favorites"]) == 3
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and data["end_reason"] == "waiting"
    assert not sync_state.load()["list_read"]


def test_snapshot(local, monkeypatch, capsys):
    sync_state.record("finished", payload=dict(list_read=True, discovered_count=2))
    old = sync_state.load()
    monkeypatch.setattr(fav, "sync_favorites", lambda **kw: dict(list_read=False, read_mode="snapshot", items=[]))
    assert cli.main(["sync-favorites", "--from-snapshot"]) == 0
    assert "未读收藏列表" in json.loads(capsys.readouterr().out)["message"]
    now = sync_state.load()
    assert now["last_success"] == old["last_success"]
    assert now["last_list_read_at"] == old["last_list_read_at"]
    assert now["finished_at"] and now["snapshot_only"]


@pytest.mark.parametrize("pause", [False, True])
def test_next_owner(local, monkeypatch, pause):
    lock = storage.file_lock
    if pause:
        monkeypatch.setattr(fav, "read_cap_reason", lambda: "次数已满")

    @contextlib.contextmanager
    def boundary(name, *a, **kw):
        with lock(name, *a, **kw):
            yield
        if name == fav.RUN_LOCK:
            sync_state.record("running", message="第二趟")

    monkeypatch.setattr(storage, "file_lock", boundary)
    fav._run(SimpleNamespace())
    assert sync_state.load()["message"] == "第二趟"


def test_crash_scope(monkeypatch):
    problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "上次同步崩溃")
    from link_brain.sources.bilibili import sync as bili
    dispatch = cli._dispatch
    monkeypatch.setattr(cli, "_dispatch", lambda args: 0)
    cli.main(["bilibili", "status"])
    assert problems.load()
    monkeypatch.setattr(cli, "_dispatch", dispatch)

    def fake_sync(**kwargs):
        out = dict(ok=False, code="NETWORK", state="stopped", pid=None)
        storage.write_json(bili.favorites.sync_root() / bili.LAST_SYNC, out)
        return out
    monkeypatch.setattr(bili, "run_sync", fake_sync)
    assert cli.main(["bilibili", "sync"]) == 1
    assert problems.load()

    def settled(**kwargs):
        out = dict(ok=False, code="SYNC_FAILED", state="done", pid=os.getpid(), counts={"failed": 1}, settled=True)
        storage.write_json(bili.favorites.sync_root() / bili.LAST_SYNC, out)
        return out
    monkeypatch.setattr(bili, "run_sync", settled)
    assert cli.main(["bilibili", "sync", "--dry-run"]) == 1
    assert problems.load()
    assert cli.main(["bilibili", "sync"]) == 1
    assert not problems.load()


def test_repair_actual_exit(monkeypatch):
    monkeypatch.setattr(repair, "run", lambda **kw: dict(ok=False, results=[dict(step="embed", status="unresolved",
                        message="仍失败")], message="仍失败"))
    assert cli.main(["problems", "repair"]) == 1
    assert synclog.load()[0]["exit"] == 1


def test_missing_not_success():
    assert not nightly.Nightly()._result(2, "缺附件", ran=True)["ok"]


def test_unknown_owner(monkeypatch):
    job = nightly.Nightly()
    job.steps = [nightly.Step("local", [], 1, argv=[sys.executable, "-c", "print(42)"], reserve_min=0)]
    monkeypatch.setattr(job, "running_sync", lambda: dict(pid=1, unverified="unknown"))
    monkeypatch.setattr(job, "_repair_round", lambda since: None)
    result = job.run()
    assert result["exit"] and result["ran"]

@pytest.mark.parametrize("entry", ["nightly", "repair", "retry"])
def test_timeout_after_account_passed_to_b(monkeypatch, tmp_path, entry):
    """独立进程 A 放锁后发信号，只有 B 已开页才让 A 到期。"""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ready, expire = tmp_path / "returned", Event()
    calls = []
    def cancel(operation_id=None, **kw):
        calls.append(operation_id)
        return {"released": True}
    monkeypatch.setattr(accounts, "cancel_operation", cancel)

    class Timer:
        def monotonic(self):
            return time.monotonic() + (50000 if expire.is_set() else 0)

        def __getattr__(self, k):
            return getattr(time, k)
    monkeypatch.setattr(procs, "time", Timer())
    src = """import time, sys
from pathlib import Path
from link_brain.sources.xiaohongshu import accounts
with accounts.account_session('A'), accounts.browser_turn('A') as op:
    oid = op['operation_id']
Path(sys.argv[1]).write_text(oid)
while True:
    accounts.check_stop()
    time.sleep(.05)
"""
    popen = procs.subprocess.Popen
    def local_provider(argv, **kw):
        assert argv[1:3] == ["-m", "link_brain"]
        return popen([sys.executable, "-c", src, str(ready)], **kw)
    monkeypatch.setattr(procs.subprocess, "Popen", local_provider)
    job = nightly.Nightly(workdir=tmp_path)
    with ThreadPoolExecutor(1) as pool:
        if entry == "nightly":
            future = pool.submit(job.run_step, nightly.Step("A", ["sync-favorites"], 1, account=True))
        elif entry == "repair":
            future = pool.submit(procs.repair_child.real, ["sync-favorites"], 60, control=accounts)
        else:
            rid = synclog.begin()
            monkeypatch.setattr(synclog, "retry_plan", lambda row: ([dict(cmd=["embed"], items=[])], []))
            future = pool.submit(synclog.retry, rid, control=accounts)
        try:
            for _ in range(200):
                if ready.exists() or future.done():
                    break
                time.sleep(.025)
            if future.done():
                pytest.fail(f"A 提前退出 {future.result()}")
            assert ready.exists()
            with accounts.account_session("B"), accounts.browser_turn("B") as other:
                assert ready.read_text() != other["operation_id"]
                expire.set()
                result = future.result(timeout=10)
                assert accounts.current_operation() == other
                if entry == "nightly":
                    assert result.timed_out and result.released
                elif entry == "repair":
                    assert result.timed_out and result.released
                else:
                    assert not result["ok"] and "超过" in result["results"][0]["error"]
        finally:
            expire.set()
    assert calls == [] and not accounts._release_fence_path().exists()


def test_stop_between_turns(monkeypatch, capsys):
    task = "a" * 32
    monkeypatch.setenv("LINK_BRAIN_TASK_ID", task)
    with accounts.browser_turn("A"):
        pass
    monkeypatch.delenv("LINK_BRAIN_TASK_ID")
    assert cli.main(["login", "--stop-task", task]) == 0
    assert json.loads(capsys.readouterr().out)["released"]
    monkeypatch.setenv("LINK_BRAIN_TASK_ID", task)
    with pytest.raises(procs.TaskStopped):
        with accounts.browser_turn("next"):
            pytest.fail("又开了一页")


def test_exact_stop_fenced(monkeypatch, tmp_path):
    calls = []
    def cancel(operation_id=None, **kw):
        calls.append(operation_id)
        (tmp_path / "return").touch()
        return {"released": False}
    monkeypatch.setattr(accounts, "cancel_operation", cancel)
    src = ("import time,os; from link_brain.sources.xiaohongshu import accounts as a;"
           "import pathlib;\nwith a.browser_turn('A') as op:\n"
           " pathlib.Path('owner').write_text(op['operation_id']);\n"
           " while not pathlib.Path('return').exists(): time.sleep(.01)\n"
           " pathlib.Path('saved').write_text('body')")
    r = procs.run_child([sys.executable, "-c", src], timeout=2, cwd=tmp_path, control=accounts)
    assert (tmp_path / "saved").read_text() == "body"
    assert calls == [(tmp_path / "owner").read_text()]
    assert not r.released and r.timed_out and accounts._release_fence_path().exists()


def test_retry_reads_result(monkeypatch):
    rid = synclog.begin()
    from subprocess import Popen
    monkeypatch.setattr(procs.subprocess, "Popen", lambda argv, **kw: Popen(
        [sys.executable, "-c", "import json; print(json.dumps(dict(ok=False,message='broken')))"], **kw))
    monkeypatch.setattr(synclog, "retry_plan", lambda row: ([dict(cmd=["embed"], items=[])], []))
    result = synclog.retry(rid, control=accounts)
    assert not result["ok"] and result["results"][0]["error"] == "broken"


def test_dead_owner_pid_reused(monkeypatch):
    monkeypatch.setattr(procs, "created_of", lambda pid: 12)
    synclog.begin(trigger="nightly")
    monkeypatch.setattr(procs, "created_of", lambda pid: 19)
    row = synclog.load()[0]
    assert row["interrupted"] and not row.get("running")


def test_unconfigured_is_unknown(monkeypatch):
    monkeypatch.setattr(accounts, "ever_logged_in", lambda: False)
    row, _ = accounts.status_report(deep=False, launch=False)
    assert row["auth"]["state"] == "unknown"




@pytest.mark.parametrize("fav_age,album_age,scope,mode", [
    (None, None, "", "favorites"), (19, 80, "", "favorites"),
    (20, 72, "", "favorites"), (72, 90, "", "favorites"),
    (6.85, None, "", "favorites"),    # 1221：晚上 21:09 手动读过，凌晨 4 点照读
    (5, 80, "", "snapshot"),          # 23:00 读过：不到 6 小时，这晚只按名单补抓
    (50, 4, "", "snapshot"), (25, 35, "comments", "favorites"),
    (30, 80, "favorites", "snapshot"), (80, None, "global", "stop")])
def test_rotation(monkeypatch, fav_age, album_age, scope, mode):
    now = datetime.fromisoformat("2026-12-13T04:00:00+11:00")
    acts = {k: {"last_at": (now - timedelta(hours=v)).isoformat()}
            for k, v in (("favorites", fav_age), ("boards", album_age)) if v is not None}
    if fav_age is not None:
        storage.write_json(sync_state.path(), {"last_list_read_at": acts["favorites"]["last_at"]})
    monkeypatch.setattr(accounts, "admission_info", lambda: dict(status="ok", actions=acts))
    monkeypatch.setattr(accounts, "current_facts", lambda **kw: dict(auth=dict(state="logged_in"),
                        restrictions=[dict(scope=scope)] if scope else []))
    assert nightly.choose_tab(now)["mode"] == mode


def test_legacy_and_corrupt(monkeypatch):
    now = datetime.now().astimezone()
    monkeypatch.setattr(accounts, "current_facts", lambda **kw: dict(auth=dict(state="logged_in")))
    monkeypatch.setattr(accounts, "admission_info", lambda: None)
    actionlog.append_line(dict(ts=(now-timedelta(hours=5)).isoformat(), action="boards", phase="attempt"))
    assert nightly.choose_tab(now)["mode"] == "snapshot"
    monkeypatch.setattr(accounts, "admission_info", lambda: {"status": "corrupt"})
    assert nightly.choose_tab(now)["mode"] == "stop"


def test_no_real_second_read(tmp_path, monkeypatch):
    marker = tmp_path / "counter"
    src = "from pathlib import Path; p=Path('counter'); p.write_text('x'+(p.read_text() if p.exists() else ''));exit(1)"
    job = nightly.Nightly(steps=[nightly.Step("sync-favorites", [], 1, True, argv=[sys.executable, "-c", src])],
                          workdir=tmp_path, sleep=lambda _: None)
    monkeypatch.setattr(job, "_repair_round", lambda since: None)
    assert job.run()["exit"] == 1
    assert marker.read_text() == "x"


def test_night_plan(monkeypatch, tmp_path):
    job = nightly.Nightly(workdir=tmp_path)
    def fake(argv, **kw):
        cmd = argv[3:]
        calls.append(cmd)
        if cmd[:2] == ["albums", "sync"]:
            return procs.ChildResult(code=0, payload={"listed": {"listed": 1}})
        return procs.ChildResult(code=0, payload={"list_read": False}, stdout=['{"missing":0}'])
    calls = []
    monkeypatch.setattr(nightly, "choose_tab", lambda now: dict(mode="albums", exit=0, message="专辑轮值"))
    monkeypatch.setattr(procs, "run_child", fake)
    monkeypatch.setattr(job, "_vision_keys", lambda: ("TEST", []))
    monkeypatch.setattr(job, "_repair_round", lambda since: None)
    out = job.run()
    assert out["ok"] and out["discovery"]["mode"] == "albums"
    assert [a[0] for a in calls][:5] == ["albums", "sync-favorites", "catalog", "videos", "enrich"]
    assert "--from-snapshot" in calls[1]
    assert "--then-background" not in next(a for a in calls if a[0] == "comments")
    assert synclog.load()[0]["result"]["steps"] == out["steps"]


def test_task_conflict(monkeypatch):
    monkeypatch.setattr(sync_schedule, "_ps", lambda cmd: (True, json.dumps(
        {"task": "XhsFavSync", "conflict": True, "triggers": [], "state": "Ready"})))
    assert sync_schedule.get_schedule()["conflict"]
    assert not sync_schedule.set_rules([{"kind":"daily", "times":["04:00"]}])["ok"]


def test_checked_list_then_local_progress_does_not_overwrite_next(local, monkeypatch):
    from link_brain import enrich
    monkeypatch.setattr(fav, "sync_favorites", lambda **kw: {"list_read":True, "fetched_new":["one"]})
    monkeypatch.setattr(enrich, "enrich_items", lambda *a, **k: {})
    lock = storage.file_lock

    @contextlib.contextmanager
    def boundary(name, *a, **kw):
        with lock(name, *a, **kw):
            yield
        if name == fav.RUN_LOCK:
            sync_state.record("running", message="新的同步")

    monkeypatch.setattr(storage, "file_lock", boundary)
    fav._run(SimpleNamespace(extract=True))
    assert sync_state.load()["message"] == "新的同步"


def test_task_crash_fence(monkeypatch):
    task = "b"*32
    storage.write_json(storage.locks_dir() / f"task-{task}.json",
                       {"active": {"lost": {"scope": "", "pid": 2147483647, "created": 123.0}}})
    monkeypatch.setattr(accounts, "_api", lambda *a, **kw: {"contract_version": 2, "lock": {"owner":"lost"}})
    with pytest.raises(accounts.AccountBusyError):
        with accounts.account_session("next"):
            pytest.fail("操作未确认释放")
    assert accounts._release_fence_path().exists()


def test_cannot_clear_fence_offline(monkeypatch):
    import httpx
    accounts._mark_release_unconfirmed("lost", "cancel")
    def offline(*args, **kw):
        raise accounts.ReaderError("DISCONNECTED") from httpx.ConnectError("offline")
    monkeypatch.setattr(accounts, "_api", offline)
    with pytest.raises(accounts.AccountBusyError):
        accounts.check_release_fence()
    assert accounts._release_fence_path().exists()


def test_list_minimum_gap(monkeypatch):
    now = datetime.now().astimezone()
    actionlog.append_line(dict(action="boards", phase="attempt", ts=(now-timedelta(minutes=29)).isoformat()))
    assert fav.read_cap_reason(now)
    assert not fav.read_cap_reason(now+timedelta(minutes=2))


def test_stopped_no_success(local, monkeypatch, capsys):
    task = "c"*32
    monkeypatch.setenv("LINK_BRAIN_TASK_ID", task)
    def stop_before_return(**kw):
        accounts.stop_task(task)
        return {"list_read": True, "fetched_new":["saved"], "discovered_count":1}
    monkeypatch.setattr(fav, "sync_favorites", stop_before_return)
    assert cli.main(["sync-favorites"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["end_reason"] == "cancelled"
    status = sync_state.load()
    assert not status["last_success"] and status["body_saved_count"] == 1


def test_budget_all_skipped(monkeypatch):
    job = nightly.Nightly(steps=[nightly.Step("stay", [], 1)], budget_min=0)
    out = job.run()
    assert out["exit"] and not out["ran"] and not out["ok"]


def test_synchronization_history_not_empty(local, capsys):
    assert cli.main(["sync-favorites", "--from-snapshot"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert synclog.load()[0]["result"]["message"] == out["message"]

@pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 pwsh")
def test_refine_secret_is_private(tmp_path, monkeypatch):
    from link_brain import providers
    script = tmp_path / "secret.ps1"
    script.write_text("param($Verb,$Name,$ToFile)\nSet-Content -LiteralPath $ToFile -Value fake-only", encoding="utf8")
    monkeypatch.setenv("LWA_SECRET_SCRIPT", str(script))
    monkeypatch.setenv("LWA_GEMINI_SECRET_NAMES", "demo")
    name = providers.pool_env_name("gemini")
    monkeypatch.delenv(name, raising=False)
    job = nightly.Nightly(workdir=tmp_path, log_path=tmp_path/"n.log")
    src = f"import os; assert os.getenv({name!r}) == 'fake-only'"
    result = job._refine(nightly.Step(nightly.REFINE_STEP, [], 1, argv=[sys.executable, "-c", src]))
    assert result.code == 0 and name not in os.environ
    assert "fake-only" not in (tmp_path/"n.log").read_text("utf8")


def test_no_keys_for_deferred_steps(monkeypatch):
    job = nightly.Nightly(budget_min=0)
    monkeypatch.setattr(job, "_vision_keys", lambda: pytest.fail("预算耗尽仍取密钥"))
    for fn in [job._vision_step, job._refine]:
        assert fn(nightly.Step(nightly.REFINE_STEP, [], 1)).skipped


def test_window_stop_while_polling(monkeypatch):
    task = "d" * 32
    monkeypatch.setenv(procs.TASK_ENV, task)
    monkeypatch.setattr(accounts, "ensure_reader", lambda **kw: {})
    monkeypatch.setattr(accounts.time, "sleep", lambda _: None)
    seen, cancelled = [], []
    def fake_api(method, route, **kw):
        if method == "POST":
            seen.append(accounts.current_operation()["operation_id"])
            return {}
        accounts.stop_task(task)
        return {"state": "cancelled"}
    monkeypatch.setattr(accounts, "_api", fake_api)
    monkeypatch.setattr(accounts, "cancel_operation", lambda oid, **kw: cancelled.append(oid) or {"released": True})
    accounts.login()
    assert seen == cancelled


def test_timeout_after_return_keeps_body(tmp_path):
    src = """from link_brain.sources.xiaohongshu import accounts
from pathlib import Path
import time
with accounts.browser_turn('detail'):
    pass
time.sleep(2.5)
Path('saved').write_text('body')
"""
    result = procs.run_child([sys.executable, "-c", src], timeout=2, cwd=tmp_path, control=accounts)
    assert result.timed_out and (tmp_path / "saved").exists()


def test_step_release_failure_propagates(tmp_path):
    src = """from link_brain.sources.xiaohongshu import accounts
with accounts.browser_turn('detail') as op:
    accounts._mark_release_unconfirmed(op['operation_id'], 'interrupted')
"""
    result = procs.run_child([sys.executable, "-c", src], timeout=5, cwd=tmp_path, control=accounts)
    assert not result.released


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_local_daemon_not_left_behind(tmp_path):
    src = """import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(child.pid)
time.sleep(.2)
"""
    r = procs.run_child([sys.executable, "-c", src], timeout=5, control=accounts, cwd=tmp_path)
    assert r.code == 0
    assert procs.wait_gone(int(r.stdout[0]), timeout=1)


def test_soft_stop_does_not_claim_partial_list(monkeypatch, capsys):
    monkeypatch.setattr(accounts, "require_v2_reader", lambda: None)
    monkeypatch.setattr(accounts, "account_session", lambda *a, **kw: contextlib.nullcontext())
    monkeypatch.setattr(fav, "_admission", lambda scope: None)
    monkeypatch.setattr(fav, "read_cap_reason", lambda: "")
    def refused(**kwargs):
        raise fav.FavoritesSoftStop("HIDDEN_WIDGET")
    monkeypatch.setattr(fav, "fetch_favorites", refused)
    assert cli.main(["sync-favorites", "--full"]) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["list_read"] is False and "未读" in result["message"]


def test_real_read_required_for_success(local, monkeypatch, capsys):
    monkeypatch.setattr(fav, "sync_favorites", lambda **kw: dict(list_read=False, items=[]))
    assert cli.main(["sync-favorites"]) == 3
    assert "未读" in json.loads(capsys.readouterr().out)["message"]
    assert not sync_state.load().get("last_success")


def test_empty_audit_is_unknown(tmp_path):
    task = nightly.Step(nightly.AUDIT_STEP, [], 1, argv=[sys.executable, "-c", "print('{}')"])
    job = nightly.Nightly(steps=[task], workdir=tmp_path)
    out = job.run()
    assert not out["ok"] and out["exit"] == 1


@pytest.mark.parametrize("cmd", [["videos", "--all", "--transcribe"], ["enrich", "--pending"]])
def test_only_new_args(cmd):
    parser = cli.build_parser()
    assert parser.parse_args(cmd + ["--only-new"]).only_new
    assert not parser.parse_args(cmd).only_new


@pytest.mark.parametrize("spent", [90.5, 1200, 1250])
def test_shared_budget_and_checkpoint(monkeypatch, tmp_path, spent):
    now = [0.]
    calls = []
    def child(argv, timeout, **kw):
        args = argv[3:]
        if args[0] == "comments":
            calls.append(("comments",))
            return procs.ChildResult(code=0)
        kind, new = args[0], "--only-new" in args
        budget = float(args[args.index("--budget-min") + 1])
        calls.append((kind, new, budget, timeout))
        now[0] += spent if kind == "videos" and new else 60
        data = {"deferred": 1, "checkpoints": [{"done_segments": 3, "total_segments": 7, "item_id": "test"}]} if kind == "videos" else {"deferred": 2}
        return procs.ChildResult(code=0, payload=data)
    monkeypatch.setattr(procs, "run_child", child)
    steps = [s for s in nightly.default_steps() if s.args[0] in ("videos", "enrich", "comments")]
    job = nightly.Nightly(steps=steps, workdir=tmp_path, clock=lambda: now[0])
    monkeypatch.setattr(job, "_repair_round", lambda since: None)
    out = job.run()
    assert calls[:3] == [("videos", True, 20, 1500), ("enrich", True, 60, 4200), ("comments",)]
    if spent >= 1200:
        assert len(calls) == 4
    else:
        assert calls[3] == ("videos", False, pytest.approx(20-spent/60), pytest.approx(1500-spent))
    assert calls[-1] == ("enrich", False, 59, 4140)
    assert out["end_reason"] == "deferred" and out["exit"] == 0 and not out["problems"]
    assert out["deferred"] == 3 and "3" in out["message"]
    assert out["steps"][0]["checkpoints"][0]["done_segments"] == 3
    assert out["steps"][0]["used_s"] == spent
    assert out["steps"][0]["only_new"] and not out["steps"][-1]["only_new"]
    assert synclog.load()[0]["result"]["deferred"] == 3


@pytest.mark.parametrize("offline", [True, False])
def test_unknown_admission_reports_once(monkeypatch, offline):
    monkeypatch.setattr(accounts, "current_facts", lambda **kw: dict(auth=dict(state="unknown"), offline=offline))
    monkeypatch.setattr(accounts, "admission_info", lambda: {"status": "corrupt"})
    job = nightly.Nightly(steps=[s for s in nightly.default_steps() if s.name == nightly.SYNC_STEP])
    monkeypatch.setattr(procs, "run_child", lambda *a, **kw: pytest.fail("准入不明仍执行"))
    result = job.run()
    assert not result["ran"] and not result["ok"] and result["exit"] == 1
    assert "未读收藏列表" in result["message"]
    [issue] = problems.load(include_resolved=False)
    assert issue["step"] == "nightly.admission" and issue["count"] == 1
    assert issue["code"] == "TRANSIENT.STEP_CRASHED"


def test_no_business_step_not_success():
    result = nightly.Nightly(steps=[]).run()
    assert not result["ok"] and result["exit"] == 1 and not result["ran"]


def test_total_deadline_wins_over_second_pass(monkeypatch):
    now = [0.]
    calls = []
    def child(argv, timeout, **kwargs):
        assert timeout <= 60 * (30 - 15) - now[0]
        assert float(argv[argv.index("--budget-min") + 1]) * 60 <= timeout
        calls.append(argv[3])
        now[0] += timeout
        return procs.ChildResult(timed_out=True)
    monkeypatch.setattr(procs, "run_child", child)
    job = nightly.Nightly(steps=[s for s in nightly.default_steps() if s.args[0] in ("videos", "enrich")],
                          budget_min=30, clock=lambda: now[0])
    out = job.run()
    assert calls == ["videos"] and out["exit"] == 1
    assert out["steps"][0]["timed_out"] and all(r["skipped"] for r in out["steps"][1:])


def test_deferred_retry_does_not_erase_failure(monkeypatch):
    rid = synclog.begin()
    synclog.error("nightly.embed", "上次未完成", "TRANSIENT.STEP_TIMEOUT")
    synclog.flush()
    monkeypatch.setattr(synclog, "retry_plan", lambda row: ([dict(cmd=["embed"], items=[], step="nightly.embed")], []))
    out = synclog.retry(rid, runner=lambda *a: procs.ChildResult(code=0, payload={"deferred": 2}))
    assert out["results"][0]["end_reason"] == "deferred"
    assert out["run"]["errors"] and "延期" in out["message"]


@pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 PowerShell 7")
@pytest.mark.parametrize("legacy", [False, True])
def test_task_query_with_local_scheduler(monkeypatch, legacy):
    import subprocess
    seen = []
    def fake_scheduler(script):
        seen.append(script)
        if len(seen) > 1:
            return True, "ok"
        mock = """
$ErrorActionPreference = 'Stop'
function Get-ScheduledTask($TaskName) {
    if ($TaskName -eq 'LinkBrainNightly' -or LEGACY) {
        [pscustomobject]@{TaskName=$TaskName;State='Ready';Triggers=@()}
    }
}
function Get-ScheduledTaskInfo($TaskName) { [pscustomobject]@{ LastTaskResult=0 } }
""".replace("LEGACY", "$true" if legacy else "$false")
        p = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", mock + script],
                           capture_output=True, encoding="utf8", timeout=20, check=True)
        return True, p.stdout
    monkeypatch.setattr(sync_schedule, "_ps", fake_scheduler)
    monkeypatch.setattr(sync_schedule, "TASK", "XhsFavSync")
    monkeypatch.delenv("LINK_BRAIN_NIGHTLY_TASK", raising=False)
    out = sync_schedule.set_schedule("off")
    if legacy:
        assert not out["ok"] and len(seen) == 1
        assert "XhsFavSync" in out["error"] and "LinkBrainNightly" in out["error"]
    else:
        assert out["ok"] and out["task"] == "LinkBrainNightly"
        assert seen[1].startswith("Disable-ScheduledTask -TaskName 'LinkBrainNightly'")


def test_budget_dry_run_discloses_shared_limit():
    plan = nightly.Nightly().plan()
    for command, budget in [("videos", 20), ("enrich", 60)]:
        first, second = [s for s in plan["steps"] if s["argv"][3] == command]
        assert first["shared_budget_min"] == second["shared_budget_min"] == budget
        assert first["only_new"] and not second["only_new"]


def test_manual_stop_never_closes_newer_nightly(monkeypatch):
    task = "a" * 32
    monkeypatch.setenv(procs.TASK_ENV, task)
    assert synclog.begin("manual") == task
    sync_state.record("running")
    assert sync_state._read_raw()["run_id"] == task
    synclog.fetch_started()
    synclog.reset()
    monkeypatch.delenv(procs.TASK_ENV)
    other = synclog.begin("nightly")
    synclog.reset()
    monkeypatch.setattr(sync_state, "_alive", lambda *a: False)
    assert cli.main(["synclog", "stop", "--by-user", "--run", other]) == 1
    assert cli.main(["synclog", "stop", "--by-user"]) == 1
    assert cli.main(["synclog", "stop", "--by-user", "--run", task]) == 0
    rows = {r["run_id"]: r for r in synclog._read()}
    assert rows[task]["end_reason"] == "cancelled" and rows[task]["fetch_done"]
    assert not rows[other]["finished_at"]
    assert synclog.end(other, exit_code=0, result={"end_reason": "completed"})


def test_repair_and_retry_keep_offline_jobs_after_unconfirmed_release(monkeypatch):
    groups = []
    for action, step in (("attachments", "attachments"), ("comments_fill", "comments.fill"), ("catalog", "nightly.catalog")):
        row = problems.report(step, "TRANSIENT.STEP_TIMEOUT", "未完成")
        groups.append((row, {"action": action}))
    monkeypatch.setattr(repair, "_select", lambda *a, **kw: groups)
    monkeypatch.setattr(repair, "_risk_hold", lambda *a: False)
    calls = []

    def execute(argv, *a):
        calls.append(argv[0])
        if argv[0] == "attachments":
            return procs.ChildResult(timed_out=True, released=False)
        return procs.ChildResult(code=0)

    out = repair.run(execute=execute)
    assert calls == ["attachments", "catalog"]
    assert [r["status"] for r in out["results"]] == ["release_unconfirmed", "skipped", "resolved"]
    assert not out["released"] and out["results"][0]["timed_out"]
    calls.clear()
    jobs = [dict(cmd=[cmd], account=cmd != "catalog", items=[]) for cmd in ("attachments", "comments", "catalog")]
    monkeypatch.setattr(synclog, "retry_plan", lambda row: (jobs, []))
    retried = synclog.retry(synclog.begin(), runner=execute)
    assert calls == ["attachments", "catalog"]
    assert not retried["released"] and retried["end_reason"] == "release_unconfirmed"


def test_nightly_repair_release_and_cancel_reach_top(monkeypatch):
    monkeypatch.setattr(repair, "run", lambda **kw: dict(ok=False, released=False, cancelled=True, results=[]))
    monkeypatch.setattr(procs, "run_child", lambda *a, **kw: procs.ChildResult(code=0))
    out = nightly.Nightly(steps=[nightly.Step("catalog", ["catalog"], 2)]).run()
    assert out["exit"] == 1 and out["end_reason"] == "release_unconfirmed"
    assert not out["released"] and out["steps"][-1]["cancelled"]
    assert synclog.load()[0]["result"]["released"] is False


def test_repair_deferral_cannot_heal_by_exit_code():
    row = problems.report("nightly.catalog", "TRANSIENT.STEP_TIMEOUT", "未完成")
    out = repair.run(key=row["key"], execute=lambda *a: procs.ChildResult(code=0, payload={"deferred": 3}))
    assert not out["ok"] and out["end_reason"] == "deferred" and out["fixed"] == 0
    assert out["results"][0]["deferred"] == 3
    assert problems.load(include_resolved=False)[0]["key"] == row["key"]


def test_repair_dead_owner_does_not_show_running():
    row = problems.report("nightly.catalog", "TRANSIENT.STEP_TIMEOUT", "未完成")
    problems.annotate(row, repair_state="running", repair_pid=os.getpid(), repair_created=1,
                      repair_at=datetime.now().astimezone().isoformat())
    assert not problems.load()[0].get("repairing")


def test_both_enrich_passes_get_same_vision_fallback(monkeypatch):
    envs = []
    steps = [s for s in nightly.default_steps() if s.args[0] == "enrich"]
    job = nightly.Nightly(steps=steps)
    monkeypatch.setattr(job, "_vision_keys", lambda: ("TEST_BACKUP", ["fake"]))
    monkeypatch.setattr(job, "_repair_round", lambda since: None)
    monkeypatch.setattr(procs, "run_child", lambda *a, **kw: envs.append(kw["env"].get("TEST_BACKUP"))
                        or procs.ChildResult(code=0, payload={"deferred": 0}))
    job.run()
    assert envs == ["fake", "fake"]


def test_release_follows_owning_branch_not_offline_sibling(monkeypatch):
    task = "d" * 32
    monkeypatch.setenv(procs.TASK_ENV, task)
    monkeypatch.setenv(procs.SCOPE_ENV, "repair/read/")
    with accounts.active_turn({"operation_id": "fake-op"}):
        accounts._mark_release_unconfirmed("fake-op", "test")
    for scope in ("repair/read/", "repair/", "repair/catalog/"):
        result = procs.ChildResult(code=0)
        accounts.finish_child(task, scope, result)
        assert result.released == (scope == "repair/catalog/")
    assert accounts.release_pending()


def test_offline_enrich_obeys_parent_stop(monkeypatch):
    from link_brain import enrich
    task = "e" * 32
    monkeypatch.setenv(procs.TASK_ENV, task)
    monkeypatch.setenv(procs.SCOPE_ENV, "repair/enrich/")
    storage.write_json(sync_state.task_path(task), {"stop": ["repair/"]})
    with pytest.raises(procs.TaskStopped):
        enrich.run_limited([sys.executable, "-c", "pass"], 5)
