"""1212 S7（astra-design §6.4 / §6.5 / §5.4 末段，DEROT-S3/S4/S6/ASTRA 交接里留给 S7 的事）。

- B 站旧红标：按真实子命令区分 sync 与 status / 预演 / 早停；只有 `bilibili sync` 到了业务结算（args.bili_settled）
  才解决旧「解释器崩溃」（含旧宽键 cli.bilibili），STUCK 遵守 problems.resolve；本次真实下载失败独立登记
  （bilibili.sync + TRANSIENT.VIDEO_DOWNLOAD_FAILED，按 BV 一条），之后真下好了才消。
- 重试与修复：repair.plan 是唯一分类；同步记录重试只提供失败目标；执行走 procs 的统一子进程接口；修复记录用实际退出。
- `xhs-BV…` 历史问题记录：只对能唯一映射到本地 B 站对象的未解决项一次校正，原始行保留。
- 账号旧红标：历史验证码记录与此刻限制分开表达，面板只读。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from link_brain.procs import ChildResult
from link_brain import cli, problems, repair, storage, synclog
from link_brain.sources.bilibili import sync as bili


@pytest.fixture(autouse=True)
def _fresh_synclog(monkeypatch):
    synclog.reset()
    monkeypatch.delenv(synclog.ENV_RUN, raising=False)
    yield
    synclog.reset()


def _open(step=None, code=None):
    return [r for r in problems._fold(problems._read_rows()).values()
            if not r.get("resolved_at") and (step is None or r.get("step") == step)
            and (code is None or r.get("code") == code)]


def _bv(bvid, **kw):
    return {"bvid": bvid, "source_id": bvid, "title": f"视频 {bvid}", "duration": 60,
            "url": f"https://www.bilibili.com/video/{bvid}", **kw}


def _fake_sync(monkeypatch, out):
    calls = []

    def fake(**kw):
        calls.append(kw)
        return json.loads(json.dumps(out))
    monkeypatch.setattr(bili, "run_sync", fake)
    return calls


SETTLED_WITH_FAILURE = {"ok": False, "code": "SYNC_FAILED", "message": "同步完：新下 1 条、失败 1 条", "settled": True,
                        "state": "done", "counts": {"downloaded": 1, "failed": 1},
                        "buckets": {"downloaded": [_bv("BV1okay00001")],
                                    "failed": [_bv("BV1fail00001", reason="yt-dlp 报 KeyError('bvid')", code="DOWNLOAD_FAILED")]}}


# ---------------------------------------------------------------- B 站旧红标


def test_settled_sync_with_failures_resolves_old_crash_and_registers_download_failure(monkeypatch):
    problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "pythonw 下 AttributeError（旧宽键）")
    problems.report("cli.bilibili-sync", "TRANSIENT.STEP_CRASHED", "上次同步中途出错")
    _fake_sync(monkeypatch, SETTLED_WITH_FAILURE)
    assert cli.main(["bilibili", "sync"]) == 1
    assert not _open(code="TRANSIENT.STEP_CRASHED"), "到了业务结算：旧崩溃（含旧宽键）都该消"
    fails = _open("bilibili.sync")
    assert [(r["code"], r["item_id"]) for r in fails] == [("TRANSIENT.VIDEO_DOWNLOAD_FAILED", "bili-BV1fail00001")]
    assert "KeyError" in fails[0]["reason"]


@pytest.mark.parametrize("argv,out", [
    (["bilibili", "sync", "--dry-run"], {"ok": True, "code": "", "message": "预演：会下载 2 条", "dry_run": True}),
    (["bilibili", "sync"], {"ok": False, "code": "NETWORK", "message": "查不到 B 站登录状态", "state": "stopped"}),
    (["bilibili", "sync"], {"ok": False, "code": "NOT_LOGGED_IN", "message": "B 站没登录"}),
    # 退出 0 但没到结算（例如只打印计划的旧路径）：退出码不是恢复证据
    (["bilibili", "sync"], {"ok": True, "code": "", "message": "没跑主体"}),
])
def test_sync_without_settlement_never_resolves_crash(monkeypatch, argv, out):
    problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "上次同步崩溃")
    _fake_sync(monkeypatch, out)
    cli.main(argv)
    assert _open("cli.bilibili", "TRANSIENT.STEP_CRASHED")
    assert not _open("bilibili.sync"), "没结算的同步不登记下载失败"


def test_status_and_other_subcommands_do_not_resolve_sync_crash(monkeypatch):
    from link_brain.sources.bilibili import login as bili_login
    problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "上次同步崩溃")
    problems.report("cli.bilibili-sync", "TRANSIENT.STEP_CRASHED", "上次同步崩溃")
    monkeypatch.setattr(bili_login, "status", lambda: {"state": "logged_in", "detail": "", "mid_masked": "1***"})
    assert cli.main(["bilibili", "status"]) == 0
    monkeypatch.setattr(bili, "run_last", lambda args: 0)
    assert cli.main(["bilibili", "last"]) == 0
    assert len(_open(code="TRANSIENT.STEP_CRASHED")) == 2


def test_busy_before_sync_body_does_not_resolve(monkeypatch):
    from link_brain.sources.xiaohongshu import accounts
    problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "上次同步崩溃")

    def busy(**kw):
        raise accounts.AccountBusyError({"owner": "测试"})
    monkeypatch.setattr(bili, "run_sync", busy)
    assert cli.main(["bilibili", "sync"]) == 6
    assert _open("cli.bilibili", "TRANSIENT.STEP_CRASHED")


def test_stuck_follows_problems_resolve_when_other_transient_still_open(monkeypatch):
    day0 = datetime(2026, 12, 9, 5, 0).astimezone()
    for d in range(3):
        problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "崩溃", _now_fn=lambda d=d: day0 + timedelta(days=d))
    problems.report("cli.bilibili", "TRANSIENT.NETWORK", "另一件没好的临时故障")
    assert _open("cli.bilibili", "NEEDS_HUMAN.STUCK")
    _fake_sync(monkeypatch, SETTLED_WITH_FAILURE)
    cli.main(["bilibili", "sync"])
    assert not _open("cli.bilibili", "TRANSIENT.STEP_CRASHED")
    assert _open("cli.bilibili", "NEEDS_HUMAN.STUCK"), "这一步还有没好的临时故障：STUCK 留着"
    assert _open("cli.bilibili", "TRANSIENT.NETWORK"), "不粗暴清空整步"


def test_stuck_resolves_with_crash_when_nothing_else_open(monkeypatch):
    day0 = datetime(2026, 12, 9, 5, 0).astimezone()
    for d in range(3):
        problems.report("cli.bilibili", "TRANSIENT.STEP_CRASHED", "崩溃", _now_fn=lambda d=d: day0 + timedelta(days=d))
    _fake_sync(monkeypatch, SETTLED_WITH_FAILURE)
    cli.main(["bilibili", "sync"])
    assert not _open("cli.bilibili")


def test_download_failure_resolves_only_when_that_bv_is_later_saved(monkeypatch):
    _fake_sync(monkeypatch, SETTLED_WITH_FAILURE)
    cli.main(["bilibili", "sync"])
    assert _open("bilibili.sync")
    # 下一晚它还是失败（另一条下好了）：照旧挂着，不被别的成功销账
    _fake_sync(monkeypatch, {**SETTLED_WITH_FAILURE, "buckets": {"downloaded": [_bv("BV1other0001")],
                                                                  "failed": SETTLED_WITH_FAILURE["buckets"]["failed"]}})
    cli.main(["bilibili", "sync"])
    assert len(_open("bilibili.sync")) == 1
    # 没到结算的那一趟：不消
    _fake_sync(monkeypatch, {"ok": False, "code": "NETWORK", "message": "断网"})
    cli.main(["bilibili", "sync"])
    assert len(_open("bilibili.sync")) == 1
    # 真下好了：消
    _fake_sync(monkeypatch, {"ok": True, "code": "", "message": "同步完", "settled": True,
                             "buckets": {"downloaded": [_bv("BV1fail00001")], "failed": []}})
    assert cli.main(["bilibili", "sync"]) == 0
    assert not _open("bilibili.sync")


def test_unconfirmed_stubs_are_not_failures(monkeypatch):
    _fake_sync(monkeypatch, {"ok": True, "code": "", "message": "同步完", "settled": True,
                             "buckets": {"downloaded": [], "failed": [], "unconfirmed": [_bv("BV1stub00001", listed=False)]}})
    assert cli.main(["bilibili", "sync"]) == 0
    assert not _open("bilibili.sync")


def test_video_download_failed_is_registered_planned_and_documented():
    code = "TRANSIENT.VIDEO_DOWNLOAD_FAILED"
    assert code in problems.STATE_REGISTRY and "bilibili.sync" in problems.STEPS
    assert problems.lookup(code)["label"] != problems.lookup("TRANSIENT.DOWNLOAD_FAILED")["label"], "不是「附件没下好」"
    row = {"step": "bilibili.sync", "item_id": "bili-BV1fail00001_p2", "code": code, "ts": "2026-12-12T05:10:00+08:00"}
    p = repair.plan(row)
    assert p["kind"] == "run" and not p["auto"], "下载器坏了时自愈轮不自动重下（下次 B 站同步本来就会再排）"
    argv = repair.command(row)["argv"]
    assert argv[:2] == ["ingest", "https://www.bilibili.com/video/BV1fail00001?p=2"] and "favorite" in argv
    assert not repair.ACTIONS[p["action"]].account, "B 站不碰小红书号"
    from pathlib import Path
    assert code in (Path(cli.__file__).resolve().parents[1] / "docs" / "ERRORS.md").read_text("utf-8")


# ---------------------------------------------------------------- 重试与修复：一套分类、一套执行


def test_repair_has_no_private_child_runner_and_defaults_to_unified_interface(monkeypatch, no_real_repair_children):
    assert not hasattr(repair, "_child_run"), "repair 不再自己写一套超时 / kill_tree / 丢 stdout"
    row = problems.report("nightly.catalog", "TRANSIENT.STEP_TIMEOUT", "目录超时")
    repair.run(key=row["key"])
    assert no_real_repair_children == [["catalog"]], "默认执行就是 procs.repair_child"


def test_repair_log_records_actual_exit_not_fixed_zero(monkeypatch):
    row = problems.report("nightly.catalog", "TRANSIENT.STEP_TIMEOUT", "目录超时")
    # 跳过（号有限制）不是「没修好」的错误行，以前 _close_log 写死 0、synclog 只看 repair.* 错误 → 记成成功
    monkeypatch.setattr(repair, "_risk_hold", lambda auto=False: True)
    monkeypatch.setitem(repair.ACTIONS, "catalog", repair.ACTIONS["catalog"].__class__(
        **{**repair.ACTIONS["catalog"].__dict__, "account": True}))
    assert cli.main(["problems", "repair", "--key", row["key"]]) == 1
    assert synclog.load()[0]["result"]["results"][0]["status"] == "skipped"
    assert synclog.load()[0]["exit"] == 1


def test_comments_repair_passes_the_target_note():
    """§6.4：用户修 A 篇，不能因为全库候选排序补了 B 篇（repair.py:89 的全库续读只给步骤级那条）。"""
    row = problems.report("comments.fill", "PERMANENT.COMMENTS_INCOMPLETE", "楼中楼还缺 9 条", item_id="xhs-aaaa")
    ran = []
    repair.run(key=row["key"], execute=lambda argv, t: ran.append(argv) or ChildResult(code=1))
    assert ran == [["comments", "xhs-aaaa", "--fill"]]
    assert repair.command({"step": "comments.fill", "item_id": None, "code": "TRANSIENT.RETRY_EXHAUSTED"})["argv"][:2] \
        == ["comments", "--fill-pending"], "只有步骤级（没有具体篇）才走全库续读"


def test_synclog_has_no_own_error_to_command_table():
    for name in ("STEP_RETRY", "TIMEOUT_SEC"):
        assert not hasattr(synclog, name), f"synclog.{name} 是第二份「错误该执行什么」"


def _retry_fixture():
    rid = synclog.begin("nightly")
    synclog.note("attachment", "xhs-a", False, title="A", reason="超时")
    synclog.note("comments", "xhs-b", False, title="B", reason="楼中楼还缺", code="COMMENTS_PARTIAL",
                 retry=["comments", "xhs-b", "--fill"])
    synclog.note("note", "xhs-c", False, title="C", reason="撞验证", code="CAPTCHA_REQUIRED",
                 url="https://www.xiaohongshu.com/explore/c")
    synclog.error("nightly.attachments-all", "超时", "TRANSIENT.STEP_TIMEOUT")
    synclog.flush()
    synclog.end(rid)
    return rid


def test_synclog_retry_follows_repair_plan_admission_and_timeouts(monkeypatch):
    rid = _retry_fixture()
    later = datetime.now().astimezone() + timedelta(hours=1)
    monkeypatch.setattr(repair, "_now", lambda: later)
    monkeypatch.setattr(repair, "_risk_hold", lambda auto=False: False)
    row = next(r for r in synclog.load() if r["run_id"] == rid)
    jobs, notes = synclog.retry_plan(row)
    by = {tuple(j["cmd"]): j for j in jobs}
    want = repair.command({"step": "attachments.download", "item_id": "xhs-a", "code": "TRANSIENT.RETRY_EXHAUSTED",
                           "ts": row["items"][0]["at"]}, later)
    assert tuple(want["argv"]) in by and by[tuple(want["argv"])]["timeout"] == want["timeout"]
    assert ("comments", "xhs-b", "--fill") in by
    assert tuple(repair.ACTIONS["attachments_all"].argv(None)) in by, "夜跑那一步：repair 的步骤级动作"
    assert not any(c[0] == "ingest" for c in by), "撞验证的那篇要人处理，不在重试里开页"
    assert any("C：" in n for n in notes)
    # 号身上有限制：碰号的动作和修复一样不跑，说清楚
    monkeypatch.setattr(repair, "_risk_hold", lambda auto=False: True)
    ran = []
    out = synclog.retry(rid, runner=lambda cmd, run_id, timeout: ran.append(cmd) or ChildResult(code=0))
    assert ran == [] and out["ok"] is False and "号要人处理" in out["message"]


def test_synclog_retry_waits_like_repair_for_just_opened_attachment(monkeypatch):
    rid = synclog.begin("manual")
    synclog.note("attachment", "xhs-a", False, title="A", reason="超时")
    synclog.flush()
    synclog.end(rid)
    monkeypatch.setattr(repair, "_risk_hold", lambda auto=False: False)
    ran = []
    out = synclog.retry(rid, runner=lambda *a: ran.append(a) or ChildResult(code=0))
    assert ran == [] and "分钟" in out["message"], "同一篇 20 分钟内不重开：修复和重试同一条规矩"


# ---------------------------------------------------------------- xhs-BV… 历史问题记录一次校正（§5.4 末段）


@pytest.fixture
def bili_objects(monkeypatch):
    from link_brain import index as index_mod
    have = {("bilibili", "BV1only00001"), ("bilibili", "BV1both00001"), ("xiaohongshu", "BV1both00001"),
            ("bilibili", "BV1done00001")}
    monkeypatch.setattr(index_mod, "find_object", lambda conn, src, sid: {} if (src, sid) in have else None)
    monkeypatch.setattr(index_mod, "connect", lambda *a, **kw: None)


def _raw_rows():
    return [json.loads(x) for x in problems.path().read_text("utf-8").splitlines() if x.strip()]


def test_migrate_misattributed_bili_ids_only_unique_open_rows(bili_objects, capsys):
    day0 = datetime(2026, 12, 10, 4, 30).astimezone()
    for d in range(2):
        problems.report("enrich.summary", "TRANSIENT.HTTP_5XX", "接口 500", item_id="xhs-BV1only00001",
                        _now_fn=lambda d=d: day0 + timedelta(days=d))
    problems.report("enrich.summary", "TRANSIENT.HTTP_5XX", "接口 500", item_id="xhs-BV1both00001")
    problems.report("enrich.summary", "TRANSIENT.HTTP_5XX", "接口 500", item_id="xhs-BV1gone00001")
    problems.report("enrich.summary", "TRANSIENT.HTTP_5XX", "接口 500", item_id="xhs-BV1done00001")
    problems.resolve("enrich.summary", "xhs-BV1done00001")
    problems.report("enrich.summary", "TRANSIENT.HTTP_5XX", "接口 500", item_id="xhs-6512abcdef0123456789abcd")
    before = _raw_rows()
    rid = synclog.begin("nightly")
    synclog.note("summary", "xhs-BV1only00001", False, title="B 站视频", reason="接口 500")
    synclog.note("summary", "xhs-BV1both00001", False, title="两边都有", reason="接口 500")
    synclog.flush()
    synclog.end(rid)

    assert cli.main(["problems", "migrate-bili-ids"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] and out["moved"] == 1
    after = _raw_rows()
    assert after[:len(before)] == before, "原始历史一行不改，只追加"
    live = {r["item_id"]: r for r in _open("enrich.summary")}
    assert "xhs-BV1only00001" not in live and "bili-BV1only00001" in live
    moved = live["bili-BV1only00001"]
    assert moved["code"] == "TRANSIENT.HTTP_5XX" and len(moved["days"]) == 2, "出现过的日子带过去（升级判断不重置）"
    assert {"xhs-BV1both00001", "xhs-BV1gone00001", "xhs-6512abcdef0123456789abcd"} <= set(live), "不能唯一判断的保留原样"
    assert "bili-BV1done00001" not in live, "已解决的不动"
    items = {it["id"]: it for it in next(r for r in synclog.load() if r["run_id"] == rid)["items"]}
    assert "bili-BV1only00001" in items and items["bili-BV1only00001"]["orig_id"] == "xhs-BV1only00001"
    assert "xhs-BV1both00001" in items
    # 一次性：再跑不再动
    assert cli.main(["problems", "migrate-bili-ids"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["moved"] == 0
    assert _raw_rows() == after


def test_migrate_dry_run_writes_nothing(bili_objects, capsys):
    problems.report("enrich.summary", "TRANSIENT.HTTP_5XX", "接口 500", item_id="xhs-BV1only00001")
    before = _raw_rows()
    assert cli.main(["problems", "migrate-bili-ids", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["moved"] == 1 and out["dry_run"] is True
    assert _raw_rows() == before


# ---------------------------------------------------------------- 账号旧红标：历史验证记录 ≠ 此刻限制（§6.4）


@pytest.fixture
def reader_files(monkeypatch, tmp_path):
    from link_brain.sources.xiaohongshu import accounts
    prof = tmp_path / "reader-profile"
    prof.mkdir()
    monkeypatch.setattr(accounts, "profile_dir", lambda: prof)

    def forbid(*a, **kw):
        raise AssertionError("面板只读：不许问读取服务 / 解除限制 / 探活")
    for name in ("current_facts", "ensure_reader", "_api", "clear_hold", "cancel_operation"):
        monkeypatch.setattr(accounts, name, forbid)
    return prof


def _captcha_row(at="2026-12-11T04:20:00+08:00"):
    return problems.report("login", "NEEDS_HUMAN.CAPTCHA_REQUIRED", "读收藏时判到验证",
                           _now_fn=lambda: datetime.fromisoformat(at))


def _list_rows(capsys):
    assert cli.main(["problems", "list"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    return out, {r["key"]: r for r in out["problems"]}


def test_captcha_still_held_shows_action(reader_files, capsys):
    row = _captcha_row()
    (reader_files / "risk-hold.json").write_text(json.dumps({"version": 2, "holds": [
        {"scope": "favorites", "code": "CAPTCHA_REQUIRED", "since": "2026-12-11T04:20:00+08:00"}]}), "utf-8")
    out, rows = _list_rows(capsys)
    assert rows[row["key"]]["live_restriction"] == "held"
    assert out["summary"]["needs_human"] == 1


def test_captcha_history_when_reader_says_clear(reader_files, capsys):
    row = _captcha_row()
    (reader_files / "auth-state.json").write_text(json.dumps(
        {"state": "logged_in", "observed_at": "2026-12-12T09:00:00+08:00", "evidence": "session"}), "utf-8")
    before = problems.path().read_text("utf-8")
    out, rows = _list_rows(capsys)
    r = rows[row["key"]]
    assert r["live_restriction"] == "clear" and "历史" in r["live_note"]
    assert out["summary"]["needs_human"] == 0 and out["summary"]["history"] == 1, "旧事件不再算当前要你验证的事"
    assert problems.path().read_text("utf-8") == before, "打开面板不写问题记录（不自动 resolve）"
    assert problems.is_open("login", None, "NEEDS_HUMAN.CAPTCHA_REQUIRED"), "历史诊断保留"


@pytest.mark.parametrize("hold_file,auth", [
    ("{坏的 json", {"state": "logged_in", "observed_at": "2026-12-12T09:00:00+08:00"}),   # 限制文件读不清
    (None, None),                                                                          # 读取组件没落过事实
    (None, {"state": "logged_in", "observed_at": "2026-12-11T03:00:00+08:00"}),          # 最后观察早于出事
])
def test_captcha_unknown_when_current_state_unavailable(reader_files, capsys, hold_file, auth):
    row = _captcha_row()
    if hold_file is not None:
        (reader_files / "risk-hold.json").write_text(hold_file, "utf-8")
    if auth is not None:
        (reader_files / "auth-state.json").write_text(json.dumps(auth), "utf-8")
    out, rows = _list_rows(capsys)
    r = rows[row["key"]]
    assert r["live_restriction"] == "unknown" and "未确认" in r["live_note"]
    assert out["summary"]["needs_human"] == 1, "查不清不假装解除"


# ---------------------------------------------------------------- 「现在补」拉起的进程可见可停（S2 定向停止）


def test_fill_worker_gets_its_own_task_id_for_targeted_stop(monkeypatch):
    from link_brain import procs
    from link_brain.sources.xiaohongshu import comment_fill
    caller = "a" * 32
    monkeypatch.setenv(procs.TASK_ENV, caller)
    monkeypatch.setenv(procs.SCOPE_ENV, "zz/")
    seen = {}
    monkeypatch.setattr(procs, "spawn_detached", lambda argv, **kw: seen.update(kw) or 4321)
    r = comment_fill.spawn_worker(budget_min=40)
    task = seen["env"][procs.TASK_ENV]
    assert r["started"] and r["task_id"] == task and r["pid"] == 4321
    assert len(task) == 32 and task != caller, "不沿用拉起它那条短命令的编号（那条一返回就收尾删控制文件）"
    assert procs.SCOPE_ENV not in seen["env"], "后台这一趟是顶层任务"
    monkeypatch.setenv(procs.TASK_ENV, task)
    assert comment_fill.Status(20, background=True).data["task_id"] == task, "状态文件写着编号：重载插件后照样能停"


def test_stop_task_does_not_claim_release_while_fence_unconfirmed(monkeypatch):
    from link_brain.sources.xiaohongshu import accounts
    accounts._mark_release_unconfirmed("op-1", "stop_task", {"error": "timeout"})

    def offline(*a, **kw):
        raise accounts.ReaderError("DISCONNECTED", "读取服务没在运行")
    monkeypatch.setattr(accounts, "_api", offline)
    out = accounts.stop_task("b" * 32, wait_ms=0)
    assert out["released"] is False and out["ok"] is False


# ---------------------------------------------------------------- 小清理


def test_crawl_has_no_dead_busy_shim():
    import inspect

    from link_brain import crawl
    assert "busy" not in inspect.signature(crawl.run).parameters, "夜跑让路的来源已删（S6），垫片一起删"


def test_legacy_fill_flags_help_says_ignored():
    p = cli.build_parser()
    sub = next(a for a in p._subparsers._group_actions if getattr(a, "choices", None))
    comments = sub.choices["comments"]
    helps = {a.dest: a.help for a in comments._actions}
    assert helps["then_background"] == "旧参数，已忽略"
    assert "有界" in helps["until_done"] and "后台一直补" not in helps["until_done"]
    assert "--budget-min" in helps["detach"] and "--until-done" not in helps["detach"]
