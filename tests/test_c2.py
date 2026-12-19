"""第二轮任务归属及结束事实反例。"""
import json

import pytest

from link_brain import accounts, catalog, cli, enrich, favorites, nightly, procs, storage, sync_state, synclog, videos


@pytest.fixture
def task(monkeypatch):
    synclog.reset()
    tid = "a" * 32
    monkeypatch.setenv(procs.TASK_ENV, tid)
    monkeypatch.setattr(accounts, "cancel_operation", lambda *a, **kw: {"released": False})
    monkeypatch.setattr(accounts, "confirm_release", lambda oid, result: result)
    yield tid
    synclog.reset()


def last_turn():
    op = {"operation_id": "last"}
    with accounts.active_turn(op):
        accounts._finish_turn({}, op, None, KeyboardInterrupt())


def test_c2_failed_fence_keeps_operation(task, monkeypatch):
    def unavailable(*a):
        raise OSError("busy")
    monkeypatch.setattr(accounts, "_atomic_write_text", unavailable)
    last_turn()
    accounts.finish_task(task)
    assert "last" in storage.read_json(accounts.task_path(task))["active"]
    with pytest.raises(accounts.AccountBusyError):
        accounts.check_release_fence()
    monkeypatch.setattr(accounts, "_atomic_write_text", storage.atomic_write_text)
    seen = []
    monkeypatch.setattr(accounts, "_api", lambda *a, **kw: seen.append(a) or {"contract_version": 2})
    assert accounts.stop_task(task, wait_ms=0)["released"]
    assert seen == [("GET", "/api/v1/login/session")] and not accounts.release_pending()
    assert not storage.read_json(accounts.task_path(task))["active"]


@pytest.mark.parametrize("case", ["release", "derived", "deferred"])
def test_c2_root_result(task, monkeypatch, capsys, case):
    def fetch(*args):
        if case == "release":
            last_turn()
        return 0, {"list_read": True, "deferred": int(case == "deferred"),
                   "derived": {"step": "enrich", "failed": 1, "complete": False}}
    monkeypatch.setattr(favorites, "_fetch_locked", fetch)
    monkeypatch.setattr(catalog, "ensure_fresh", lambda **kw: None)
    healed = []
    monkeypatch.setattr(cli, "_resolve_crash", healed.append)
    cli.main(["sync-favorites"])
    out = json.loads(capsys.readouterr().out)
    row = synclog._read()[-1]["result"]
    if case == "release":
        for result in (out, row):
            assert result["released"] is False and "释放未确认" in result["message"]
            assert result["end_reason"] == "release_unconfirmed" and not result["ok"]
        assert not healed
    elif case == "derived":
        assert row["derived"] == out["derived"]
    else:
        assert not healed


def test_c2_stop_original_after_successor(task, monkeypatch):
    synclog.begin("manual")
    synclog.fetch_started()
    synclog.reset()
    monkeypatch.setenv(procs.TASK_ENV, "b" * 32)
    synclog.begin("manual")
    sync_state.record("running")
    synclog.reset()
    before = sync_state._read_raw()
    monkeypatch.delenv(procs.TASK_ENV)
    monkeypatch.setattr(sync_state, "_alive", lambda *a: False)
    assert cli.main(["synclog", "stop", "--by-user", "--run", task]) == 0
    a, b = synclog._read()
    assert a["end_reason"] == "cancelled" and a["fetch_done"]
    assert not b["finished_at"] and sync_state._read_raw() == before


def test_c2_busy_video():
    rows = [{"status": "busy"}]
    kinds = enrich.tally([(1, None, rows[0])], ("ok",))
    assert kinds["busy"] == 1 and not kinds["failed"] and not kinds["skipped"]
    out = videos.batch_result(rows, kinds, 1)
    assert out["end_reason"] == "busy" and not synclog.can_heal(0, out)


def test_c2_busy_comments():
    run = nightly.Nightly()
    run.results.append(nightly.StepResult("comments", code=0, payload={"ok": True, "end_reason": "busy", "deferred": 0}))
    out = run._result(0, "夜跑按计划结束", ran=True)
    assert out["end_reason"] == "busy" and not synclog.can_heal(0, out)


def test_c2_cancel_during_extract(task, monkeypatch, capsys):
    def extract(*a, **kw):
        raise procs.TaskStopped()

    monkeypatch.setattr(favorites, "_fetch_locked", lambda *a: (0, {"list_read": True, "fetched_new": ["x"]}))
    monkeypatch.setattr(catalog, "ensure_fresh", lambda **kw: None)
    monkeypatch.setattr(enrich, "enrich_items", extract)
    assert cli.main(["sync-favorites", "--extract"]) == 1
    assert json.loads(capsys.readouterr().out)["end_reason"] == "cancelled"
    assert synclog._read()[-1]["end_reason"] == "cancelled"


def test_c2_busy_kept_when_more_items_deferred():
    rows = [{"status": "busy"}, {"status": "deferred"}]
    out = videos.batch_result(rows, enrich.tally([(1, None, r) for r in rows], ("ok",)), 1)
    assert procs.result_reason(0, out) == out["end_reason"] == "busy"


def test_c2_stop_keeps_release_fact(task, monkeypatch):
    synclog.begin("manual")
    synclog.fetch_started()
    sync_state.record("running")
    synclog.reset()
    last_turn()
    monkeypatch.delenv(procs.TASK_ENV)
    monkeypatch.setattr(sync_state, "_alive", lambda *a: False)
    assert cli.main(["synclog", "stop", "--by-user", "--run", task]) == 0
    row = synclog._read()[-1]
    assert row["fetch_done"] and row["result"]["cancelled"]
    assert row["result"]["released"] is False and row["end_reason"] == "release_unconfirmed"
    assert sync_state._read_raw()["end_reason"] == row["end_reason"]


def test_c2_unknown_process_is_not_dead(monkeypatch):
    monkeypatch.setattr(storage, "pid_state", lambda pid: "unknown")
    monkeypatch.setattr(procs, "process_table", lambda: [])
    assert sync_state._alive(123, updated=100)


def test_c2_stop_after_fetch_without_current_status(monkeypatch):
    synclog.reset()
    run = synclog.begin("manual")
    synclog.fetch_started()
    synclog._fetch_done(0)
    synclog.reset()
    monkeypatch.setattr(sync_state, "_alive", lambda *a: False)
    assert cli.main(["synclog", "stop", "--by-user", "--run", run]) == 0
    assert synclog._read()[-1]["end_reason"] == "cancelled"


def test_c2_direct_sync_log_keeps_derived():
    synclog.reset()
    synclog.begin("manual")
    result = {"end_reason": "completed", "derived": {"failed": 1, "complete": False}}
    synclog.command_result(result)
    synclog.finish_command("sync-favorites", exit_code=0)
    assert synclog._read()[-1]["result"] == result


def test_c2_child_receives_actual_timeout(monkeypatch):
    import sys
    monkeypatch.setenv(storage.ENV_STEP_LIMIT, "30")
    child = procs.run_child([sys.executable, "-c", f"import os; print(os.environ['{storage.ENV_STEP_LIMIT}'])"],
                            timeout=120, control=accounts)
    assert float(child.stdout[-1]) == 2
