"""1212 Phase 3B 双审计缺陷的 Python 侧回归（GPT / CC 终审 §2）：只用假读取组件、假 CDN，不联网、不碰真库。

- 收藏名单 / 永久待办（fav-list.json）：读不出 / 损坏 → FavoritesLedgerError，绝不拿空结构覆盖；写前留 .bak；
- fav_counts：没有 meta.json 的半成品目录不算已入库；
- 读收藏次数：账本有坏行 / admission.json 坏了 → reads_today=None → read_cap_reason 失败即关；
- cancel_operation：只有连不上才算已释放；超时 / 断连 / 404 不算；browser_turn 出事时等到 released 才放锁；
- 空壳：只有作者、没有标题 / 正文 / 图 / 视频的拒收；
- 媒体复用：同一楼同一序号换了图（media_ident 不同）不复用旧图；语音 audio_id 不同不复用；
- 补评论自愈：纯媒体缺口先不开页直接重下，CDN 地址过期才开一次页、换用新地址；
- 旧读取组件门禁、423 掉登录归一、按范围解除限制、同步发现时刻。
"""

from __future__ import annotations

import json

import httpx
import pytest

from link_brain import actionlog, domain, ingest, storage, sync_state
from link_brain.adapters import xiaohongshu as xhs
from link_brain.sources.xiaohongshu import accounts, comment_fill, fav_counts, favorites

from test_acceptance_1212_content import (  # noqa: F401 - env 是 pytest 夹具
    NOTE_ID, SRC, URL, by_key, env, floor, obj_dir, pic, raw_with, serve, voice,
)

ITEM = domain.item_id(SRC, NOTE_ID)


# =========================================================================== fav-list.json 防抹盘


def _write_ledger(data) -> None:
    p = favorites.fav_list_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), "utf-8")


ACCT = {"user_id": "u1", "nickname": "nick"}


def _ledger_with_pending() -> dict:
    key = favorites._account_key(ACCT)
    return {"schema_version": favorites.SCHEMA_VERSION, "active": key, "accounts": {key: {"account": dict(ACCT),
        "items": [{"note_id": "n1"}], "pending_preserve": {"n9": {"title": "还没入库", "discovered_at": "2026-12-01"}}}}}


def test_missing_ledger_is_empty_not_error():
    assert not favorites.fav_list_path().exists()
    assert favorites.load_snapshot() == {}


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", "\x00\x00garbage"])
def test_corrupt_ledger_raises_and_never_overwritten(bad):
    _write_ledger(bad)
    before = favorites.fav_list_path().read_bytes()
    with pytest.raises(favorites.FavoritesLedgerError):
        favorites.load_snapshot()
    with pytest.raises(favorites.FavoritesLedgerError):
        favorites._remember_list([{"note_id": "n2", "title": "t"}], full=False, library=set())
    book = favorites._PendingBook()
    book.mark_done("n9")
    assert book.save() is None, "账本读不出：永久待办这次不写回"
    assert favorites.fav_list_path().read_bytes() == before, "原文件一个字节都没动"
    assert favorites.load_snapshot_safe() is None


def test_unreadable_ledger_permission_error_raises(monkeypatch):
    _write_ledger(_ledger_with_pending())
    real = storage.read_json

    def deny(path, *a, **k):
        if path == favorites.fav_list_path():
            raise PermissionError(13, "被占用")
        return real(path, *a, **k)

    monkeypatch.setattr(storage, "read_json", deny)
    with pytest.raises(favorites.FavoritesLedgerError, match="读不出来"):
        favorites.pending_preserve()
    assert book_save_returns_none()
    monkeypatch.setattr(storage, "read_json", real)
    assert "n9" in favorites.pending_preserve(), "永久待办原样在"


def book_save_returns_none() -> bool:
    book = favorites._PendingBook()
    book.mark_done("n9")
    return book.save() is None


def test_remember_list_keeps_bak_and_pending(monkeypatch):
    monkeypatch.setattr(favorites, "_CURRENT_ACCOUNT", dict(ACCT))
    _write_ledger(_ledger_with_pending())
    before = favorites.fav_list_path().read_text("utf-8")
    assert favorites._remember_list([{"note_id": "n2", "title": "新收藏"}], full=False, library=set()) is True
    bak = favorites.fav_list_path().with_name(favorites.fav_list_path().name + ".bak")
    assert bak.read_text("utf-8") == before, "覆盖前留了上一版"
    pend = favorites.pending_preserve(favorites._account_key(ACCT))
    assert {"n9", "n2"} <= set(pend), "老待办不丢、新发现立即进待办"


def test_remember_list_write_failure_returns_false(monkeypatch):
    _write_ledger(_ledger_with_pending())
    monkeypatch.setattr(storage, "write_json", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "磁盘满")))
    assert favorites._remember_list([{"note_id": "n2"}], full=False, library=set()) is False


def test_fetch_favorites_aborts_when_ledger_not_saved(monkeypatch):
    """读到了收藏但永久待办没落盘：这一轮立刻停（FavoritesLedgerError），不接着入库。"""
    monkeypatch.setattr(accounts, "ensure_reader", lambda *a, **k: {})
    monkeypatch.setattr(accounts, "pace", lambda *a, **k: None)
    monkeypatch.setattr(accounts, "api", lambda *a, **k: {"data": {"items": [
        {"note_id": "n2", "xsec_token": "T", "title": "t", "url": "https://example.invalid/n2"}], "count": 1}})
    monkeypatch.setattr(favorites, "_remember_list", lambda *a, **k: False)
    with pytest.raises(favorites.FavoritesLedgerError, match="没写进去"):
        favorites.fetch_favorites(limit=0)


# =========================================================================== 半成品目录不算已入库


def test_library_ids_requires_meta_json():
    root = storage.archive_root() / SRC
    (root / "half-done").mkdir(parents=True)
    (root / "meta-only").mkdir(parents=True)
    (root / "meta-only" / "meta.json").write_text('{"current_version": 1}', "utf-8")
    (root / "done" / "raw" / "v0001").mkdir(parents=True)
    (root / "done" / "meta.json").write_text('{"current_version": 1}', "utf-8")
    for name, body in (("manifest.json", '{"media": []}'), ("source.json", '{"note": {}}')):   # 第二修复轮 N1：要可读、关键字段在
        (root / "done" / "raw" / "v0001" / name).write_text(body, "utf-8")
    ids = fav_counts.library_ids()
    # 修复轮 P（A1）：meta 单独在不算已入库，要当前版本正文已发布（storage.lookup）
    assert "done" in ids and "half-done" not in ids and "meta-only" not in ids


# =========================================================================== 读收藏次数 fail-closed


def _log_lines(*lines: str) -> None:
    p = actionlog.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(x + "\n" for x in lines), "utf-8")


def _row(ts, **kw) -> str:
    return json.dumps({"ts": ts.isoformat(timespec="seconds"), "action": "favorites", "phase": "attempt", **kw})


def test_read_checked_and_reads_today_fail_closed(monkeypatch):
    from datetime import datetime, timedelta
    monkeypatch.setenv("LWA_FAV_READS_PER_DAY", "2")
    now = datetime.now().astimezone()
    assert actionlog.read_checked(since=now - timedelta(hours=24)) == ([], True), "文件不存在 = 确实没读过"
    assert favorites.reads_today(now) == 0

    _log_lines(_row(now - timedelta(hours=1)))
    rows, complete = actionlog.read_checked(since=now - timedelta(hours=24))
    assert complete and len(rows) == 1
    assert favorites.reads_today(now) == 1 and favorites.read_cap_reason(now) == ""

    _log_lines(_row(now - timedelta(hours=2)), '{"ts": "half', _row(now - timedelta(hours=1)))
    assert actionlog.read_checked(since=now - timedelta(hours=24))[1] is False
    assert favorites.reads_today(now) is None
    assert "读不出来" in favorites.read_cap_reason(now), "坏行 → 失败即关"

    # 坏行比窗口还老（后面跟着一行早于窗口的好行）：不影响窗口内计数
    _log_lines('{"ts": "half', _row(now - timedelta(hours=30)), _row(now - timedelta(hours=1)))
    assert actionlog.read_checked(since=now - timedelta(hours=24))[1] is True
    assert favorites.reads_today(now) == 1


def test_reads_today_takes_admission_max_and_corrupt_fails_closed(monkeypatch):
    from datetime import datetime
    monkeypatch.setenv("LWA_FAV_READS_PER_DAY", "2")
    now = datetime.now().astimezone()
    adm = accounts.profile_dir() / "admission.json"
    adm.parent.mkdir(parents=True, exist_ok=True)
    adm.write_text(json.dumps({"version": 1, "actions": {"favorites": {
        "last_at": now.isoformat(timespec="seconds"), "day": now.date().isoformat(), "day_count": 3}}}), "utf-8")
    assert favorites.reads_today(now) == 3, "两个来源取大"
    assert "已经读过 3 次" in favorites.read_cap_reason(now)
    adm.write_text("{broken", "utf-8")
    assert accounts.admission_info()["status"] == "corrupt"
    assert favorites.reads_today(now) is None
    assert favorites.read_cap_reason(now) != ""


# =========================================================================== 取消：只有确认 released 才算安全


def _raise_reader(code, cause):
    def f(*a, **k):
        raise accounts.ReaderError(code, detail="x") from cause
    return f


@pytest.mark.parametrize("code,cause,released,extra", [
    ("DISCONNECTED", httpx.ConnectError("refused"), False, "offline"),
    ("DISCONNECTED", httpx.ReadError("reset"), False, "connection_lost"),
    ("DISCONNECTED", httpx.RemoteProtocolError("eof"), False, "connection_lost"),
    ("TIMEOUT", httpx.ReadTimeout("slow"), False, "error"),
    ("HTTP_404", None, None, "unsupported"),
])
def test_cancel_operation_requires_positive_release(monkeypatch, code, cause, released, extra):
    monkeypatch.setattr(accounts, "_api", _raise_reader(code, cause))
    out = accounts.cancel_operation("op1", wait_ms=10)
    assert out["released"] is released
    assert out.get(extra)


def test_finish_turn_waits_for_release_after_timeout(monkeypatch):
    calls = []
    answers = iter([{"released": False}, {"released": False}, {"released": True, "cancelled": ["op1"]}])
    monkeypatch.setattr(accounts, "cancel_operation", lambda op_id=None, **k: calls.append(op_id) or next(answers))
    monkeypatch.setattr(accounts, "CANCEL_WAIT_MS", 5000)
    monkeypatch.setattr(accounts, "RELEASE_POLL_S", 0.0)
    monkeypatch.setattr(accounts, "_sleep", lambda s: None)
    spec = {"preempted": 0}
    accounts._finish_turn(spec, {"operation_id": "op1"}, None, accounts.ReaderError("TIMEOUT", detail="slow"))
    assert calls == ["op1", "op1", "op1"], "没拿到 released 就接着问"
    assert spec["last_cancel"]["released"] is True and not spec.get("released_unconfirmed")


def test_finish_turn_unconfirmed_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(accounts, "cancel_operation", lambda op_id=None, **k: {"released": False, "error": "DISCONNECTED"})
    monkeypatch.setattr(accounts, "CANCEL_WAIT_MS", 30)
    monkeypatch.setattr(accounts, "RELEASE_POLL_S", 0.005)
    spec = {"preempted": 0}
    accounts._finish_turn(spec, {"operation_id": "op1"}, None, KeyboardInterrupt())
    assert spec["released_unconfirmed"] is True and spec["last_cancel"]["released"] is False
    assert "警告" in capsys.readouterr().err


def test_finish_turn_no_cancel_when_reader_answered(monkeypatch):
    monkeypatch.setattr(accounts, "cancel_operation", lambda *a, **k: pytest.fail("读取组件已回结果，不该再取消"))
    spec = {"preempted": 0}
    accounts._finish_turn(spec, {"operation_id": "op1"}, None, accounts.ReaderError("CAPTCHA_REQUIRED"))
    accounts._finish_turn(spec, {"operation_id": "op1"}, None, None)
    assert "last_cancel" not in spec


def test_browser_turn_cancels_before_releasing_lock(monkeypatch):
    """lease 里一次开页超时：先取消并等到 released，再放账号锁。"""
    seen = []
    monkeypatch.setattr(accounts, "cancel_operation",
                        lambda op_id=None, **k: seen.append(("cancel", op_id)) or {"released": True})

    import contextlib

    @contextlib.contextmanager
    def fake_session(*a, **k):
        seen.append("lock")
        try:
            yield
        finally:
            seen.append("unlock")

    monkeypatch.setattr(accounts, "account_session", fake_session)
    with pytest.raises(httpx.ReadTimeout):
        with accounts.lease("t", scope=""):
            with accounts.browser_turn("note") as op:
                raise httpx.ReadTimeout("slow")
    assert seen == ["lock", ("cancel", op["operation_id"]), "unlock"]


# =========================================================================== 旧读取组件门禁 / 423 归一 / 按范围解除


def test_require_v2_reader(monkeypatch):
    accounts.require_v2_reader({"contract_version": 1})   # 有人看着：不拦
    monkeypatch.setenv("LINK_BRAIN_UNATTENDED", "nightly")
    accounts.require_v2_reader({"contract_version": 2})
    accounts.require_v2_reader({"build_info": {"contract_version": "2"}})
    for old in ({"contract_version": 1}, {"logged_in": True, "build_info": {"revision": "abc"}}, {}):
        with pytest.raises(accounts.ReaderError) as ei:
            accounts.require_v2_reader(old)
        assert ei.value.code == "READER_OUTDATED"
    # Phase 3C P1-3：开工预检只有 ConnectError（服务未起）才暂不报错、也不标已核验；超时 / 断连一律失败即关！
    monkeypatch.setattr(accounts, "_V2_VERIFIED_BASE", None)
    monkeypatch.setattr(accounts, "_api", _raise_reader("DISCONNECTED", httpx.ConnectError("x")))
    accounts.require_v2_reader()
    assert accounts._V2_VERIFIED_BASE is None, "服务未起绝不能算已核验 v2"
    with pytest.raises(accounts.ReaderError):
        accounts.ensure_live_v2_reader()
    for code, cause in (("TIMEOUT", httpx.ReadTimeout("slow")), ("DISCONNECTED", httpx.ReadError("reset"))):
        monkeypatch.setattr(accounts, "_api", _raise_reader(code, cause))
        with pytest.raises(accounts.ReaderError) as ei:
            accounts.require_v2_reader()
        assert ei.value.code == code
    # 冷启动 ensure_reader 拉起本地旧版组件（无 contract_version）：返回前立刻抛 READER_OUTDATED，绝不放行开页
    monkeypatch.setattr(accounts, "api", lambda m, r, **k: {"logged_in": True})
    with pytest.raises(accounts.ReaderError) as ei:
        accounts.ensure_reader()
    assert ei.value.code == "READER_OUTDATED"


def test_needs_cancel_covers_mcp_service_down_and_unconfirmed_fences_next_session(monkeypatch):
    """Phase 3C P1-1：MCP ServiceDown / httpx.ReadError 均触发取消；未确认释放时落围栏阻断后续碰号，直至读取组件确认空闲。"""
    from link_brain import sources
    sd = sources.ServiceDown("MCP 断连")
    sd.code = "DISCONNECTED"
    assert accounts._needs_cancel(sd) is True
    assert accounts._needs_cancel(httpx.ReadError("reset")) is True
    assert accounts._needs_cancel(httpx.RemoteProtocolError("eof")) is True

    monkeypatch.setattr(accounts, "cancel_operation", lambda op_id=None, **k: {"released": False, "error": "TIMEOUT"})
    monkeypatch.setattr(accounts, "CANCEL_WAIT_MS", 20)
    monkeypatch.setattr(accounts, "RELEASE_POLL_S", 0.005)
    spec = {"preempted": 0}
    accounts._finish_turn(spec, {"operation_id": "op-mcp"}, None, sd)
    assert spec.get("released_unconfirmed") is True
    assert accounts._release_fence_path().is_file()

    # 读取组件仍占着锁（active_operation 非空）——即便围栏文件是 1 小时前写的，也绝不按时间自动放行（Phase 3D P1-1）
    accounts._release_fence_path().write_text(
        json.dumps({"operation_id": "op-mcp", "reason": "DISCONNECTED", "at": 1000.0}), "utf-8")
    monkeypatch.setattr(accounts, "_api", lambda m, r, **k: {"contract_version": 2, "lock": {"owner": "op-mcp"},
                                                             "active_operation": {"operation_id": "op-mcp"}})
    with pytest.raises(accounts.AccountBusyError):
        with accounts.account_session("next-task", wait_s=0):
            pass
    assert accounts._release_fence_path().is_file(), "旧操作仍占锁时围栏保留"

    # 读取组件收尾完毕（v2 且 lock / active_operation 均为空）：自动撤除围栏放行
    monkeypatch.setattr(accounts, "_api", lambda m, r, **k: {"contract_version": 2, "lock": None, "active_operation": None})
    with accounts.account_session("next-task", wait_s=0):
        pass
    assert not accounts._release_fence_path().exists()


def test_cancel_active_cli_and_nightly_unconfirmed_stops_account(monkeypatch, capsys):
    """Phase 3C P1-2：login --cancel-active 拒绝无编号宽取消；夜跑超时未确认释放时置 account_stop=True。"""
    from types import SimpleNamespace
    from link_brain import nightly
    sent = []
    monkeypatch.setattr(accounts, "_api", lambda m, r, **k: sent.append((m, r, k.get("body"))) or {"released": True, "cancelled": ["fg-1"]})
    rc = accounts.run_login(SimpleNamespace(cancel_active=True, cancel_background=False, wait_ms=1200, json=True))
    assert rc == 1 and not sent
    assert json.loads(capsys.readouterr().out)["released"] is False

    runner = nightly.Nightly(log_path=accounts.home() / "nightly.log")
    monkeypatch.setattr(nightly.procs, "run_child", lambda *a, **kw:
                        nightly.procs.ChildResult(timed_out=True, released=False))
    runner.run_step(nightly.Step(name="sync-favorites", args=[], timeout_min=1, account=True))
    assert runner.account_stop is True and "释放未确认" in runner.account_stop_why
    assert not sent


def test_media_heal_does_not_rollback_concurrent_newer_version(env, monkeypatch):
    """Phase 3C P1-4：heal_media_direct 下图期间另一入口发布了 v2（新增了第二楼评论），自愈提交时发现基线仍是 v1，
    必须以 stale_version 放弃本次提交，绝不把 v1 的旧评论覆盖发布成 v3！"""
    tmp, cdn = env
    cdn.fail.add(pic("s1", "note-1"))
    serve(monkeypatch, _note_raw("s1", floors=[floor("c1", "一楼")]))
    v1 = ingest.ingest_url(URL)
    assert v1["version"] == 1

    cdn.fail.clear()
    real_reuse = comment_fill._reuse_media

    def concurrent_v2_during_download(*a, **k):
        res = real_reuse(*a, **k)
        # 模拟下图期间用户/补评论发布了带两楼评论的 v2
        serve(monkeypatch, _note_raw("s2", floors=[floor("c1", "一楼"), floor("c2", "新抓到的二楼")]))
        v2 = ingest.ingest_url(URL, refresh=True)
        assert v2["version"] == 2
        return res

    monkeypatch.setattr(comment_fill, "_reuse_media", concurrent_v2_during_download)
    out = comment_fill.heal_media_direct(SRC, NOTE_ID)
    assert out["published"] is False and out.get("discarded") == "stale_version"
    meta = storage.read_json(obj_dir(tmp) / "meta.json")
    assert meta["current_version"] == 2, "没有产生回退的 v3"
    cur_src = storage.read_json(obj_dir(tmp) / "raw" / "v0002" / "source.json")
    assert [c["comment_id"] for c in cur_src["comments"]] == ["c1", "c2"], "v2 的两条评论完好保留"


def test_423_not_logged_in_is_normalized(monkeypatch):
    def fake(method, url, **kw):
        return httpx.Response(423, json={"success": False, "code": "RISK_HOLD", "error": "受限",
                                         "hold": {"code": "NOT_LOGGED_IN", "scope": "global"}},
                              request=httpx.Request(method, url))
    monkeypatch.setattr(accounts.httpx, "request", fake)
    with pytest.raises(accounts.ReaderError) as ei:
        accounts._api("GET", "/api/v1/favorites")
    assert ei.value.code == "NOT_LOGGED_IN"


def test_clear_hold_sends_scope(monkeypatch):
    sent = []
    session = {"restrictions": [{"scope": "global", "code": "ACCOUNT_RISK"},
                                {"scope": "favorites", "code": "CAPTCHA_REQUIRED"}]}
    monkeypatch.setattr(accounts, "ensure_reader", lambda *a, **k: session)
    monkeypatch.setattr(accounts, "api", lambda m, r, **k: sent.append((m, r, k.get("body"))) or {})
    monkeypatch.setattr(accounts, "_hold_cleared_row", lambda msg: {"state": "ready", "message": msg})
    assert accounts.clear_hold(by_owner=True, scope="bogus")["code"] == "BAD_SCOPE"
    assert sent == []
    accounts.clear_hold(by_owner=True, scope="global")
    assert sent[-1] == ("POST", "/api/v1/risk/clear", {"scope": "global"})
    accounts.clear_hold(by_owner=True)
    assert sent[-1][2] is None, "不给范围：老请求（无 body）"


def test_sync_progress_discovery_not_erased_by_blocked_note():
    status = {}
    sync_state._update_progress(status, {"list_read": True, "discovered_count": 3,
                                         "items": [{"status": "blocked"}]}, "2026-12-12T05:00:00+11:00")
    assert status["last_discovered_at"] == "2026-12-12T05:00:00+11:00"
    status = {}
    sync_state._update_progress(status, {"list_read": False, "discovered_count": 3}, "2026-12-12T05:00:00+11:00")
    assert "last_discovered_at" not in status


# =========================================================================== 空壳


def test_empty_shell_rejects_user_only():
    assert xhs.is_empty_shell({"noteId": NOTE_ID, "user": {"userId": "u", "nickname": "某人"}})
    assert not xhs.is_empty_shell({"desc": "纯文字帖"})
    assert not xhs.is_empty_shell({"imageList": [{"urlDefault": "x"}]})
    assert not xhs.is_empty_shell({"video": {"media": {}}})
    with pytest.raises(xhs.AdapterError, match="空壳"):
        xhs.check_identity({"noteId": NOTE_ID, "user": {"userId": "u"}}, NOTE_ID)


# =========================================================================== 媒体复用按资产核对


def _old_entry(obj, rel, **kw):
    f = obj / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"x")
    return {"download_status": "ok", "file": rel, **kw}


def test_split_reusable_checks_ident_and_audio_id(tmp_path):
    obj = tmp_path / "obj"
    old = {"media": [
        _old_entry(obj, "raw/v0001/assets/a.jpg", role="comment_image", comment_id="c1", index=1,
                   original_url=pic("s1", "A")),
        _old_entry(obj, "raw/v0001/assets/v.m4a", role="comment_audio", comment_id="c2", audio_id="aud-1",
                   original_url=voice("s1")),
        {"download_status": "ok", "file": "raw/v0001/assets/gone.jpg", "role": "comment_image", "comment_id": "c3",
         "index": 1, "original_url": pic("s1", "C")},
    ]}
    plan = [
        {"kind": "image", "role": "comment_image", "comment_id": "c1", "index": 1, "url": pic("s2", "B")},   # 换了图
        {"kind": "audio", "role": "comment_audio", "comment_id": "c2", "url": voice("s2"), "audio_id": "aud-2"},
        {"kind": "image", "role": "comment_image", "comment_id": "c3", "index": 1, "url": pic("s2", "C")},   # 文件丢了
    ]
    reused, todo = ingest.split_reusable(plan, old, obj, ident=xhs.media_ident)
    assert reused == [] and len(todo) == 3
    same = [{"kind": "image", "role": "comment_image", "comment_id": "c1", "index": 1, "url": pic("s9", "A")},
            {"kind": "audio", "role": "comment_audio", "comment_id": "c2", "url": voice("s9"), "audio_id": "aud-1"}]
    reused, todo = ingest.split_reusable(same, old, obj, ident=xhs.media_ident)
    assert len(reused) == 2 and todo == [], "签名段变了、资产没变：复用"


def test_fill_same_slot_new_image_is_not_reused(env, monkeypatch):
    """同一楼第 1 张图从 A 换成 B：新版本里那一格是新下的 B，不是旧文件 A。"""
    tmp, cdn = env
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s1", "p-A")])]))
    ingest.ingest_url(URL)
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s2", "p-B")])]))
    out = ingest.ingest_url(URL, refresh=True, fill=True, expand_floors=["c1"], fill_budget_s=60)
    m = by_key(out["manifest"])[("comment_image", "c1", 1)]
    assert m["download_status"] == "ok"
    assert xhs.media_ident(m["original_url"]) == "p-B"
    assert m["file"].startswith(f"raw/v{out['version']:04d}/"), "换了资产：新下的，不引用旧文件"


def test_refresh_reuses_intact_old_media(env, monkeypatch):
    """--refresh 重抓：上一版完好的同一张评论图直接引用；这次 CDN 偶发失败也不把好图降成 failed。"""
    tmp, cdn = env
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s1", "p-A")])]))
    ingest.ingest_url(URL)
    cdn.fail.add(pic("s2", "p-A"))
    serve(monkeypatch, raw_with([floor("c1", "一楼 改", pics=[pic("s2", "p-A")])]))
    out = ingest.ingest_url(URL, refresh=True)
    assert out["version"] == 2
    m = by_key(out["manifest"])[("comment_image", "c1", 1)]
    assert m["download_status"] == "ok" and m["file"].startswith("raw/v0001/")
    assert pic("s2", "p-A") not in cdn.hits, "完好的旧图不重下"


# =========================================================================== 补评论：纯媒体缺口自愈


def _note_raw(sig: str, *, floors=None):
    raw = raw_with(floors or [floor("c1", "一楼")])
    raw["data"]["note"]["imageList"] = [{"width": 3, "height": 2, "urlDefault": pic(sig, "note-1"),
                                         "urlPre": pic(sig, "note-1-pre")}]
    return raw


def _fill_one():
    return comment_fill.fill_one(ITEM, manual=True)


def test_media_gap_healed_without_opening_page(env, monkeypatch):
    tmp, cdn = env
    cdn.fail.add(pic("s1", "note-1"))
    serve(monkeypatch, _note_raw("s1"))
    first = ingest.ingest_url(URL)
    assert by_key(first["manifest"])[("note_image", None, 1)]["download_status"] == "failed"
    from datetime import timedelta
    assert comment_fill.survey()["media"] == [], "刚开过页（入库）：冷却中不列，后台补跑不为它干等"
    sv = comment_fill.survey(now=comment_fill._now() + timedelta(hours=2))
    entry = next(e for e in sv["media"] if e["item_id"] == ITEM)
    assert entry["mode"] == "media" and entry["media"] == 1
    assert sv["pending"] == 0 and not sv["ready"] and not sv["cooling"], "纯媒体缺口不算「评论还没补齐」"

    cdn.fail.clear()   # CDN 恢复了：原地址就能下
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: pytest.fail("纯媒体缺口能直接重下时不该开页"))
    out = _fill_one()
    assert out["mode"] == "media" and out["opened"] is False and out["filled"] is True
    assert out["media_after"] == 0 and out["done"] is True
    meta = storage.read_json(obj_dir(tmp) / "meta.json")
    assert meta["current_version"] == 2
    man = storage.read_json(obj_dir(tmp) / "raw" / "v0002" / "manifest.json")
    assert by_key(man)[("note_image", None, 1)]["download_status"] == "ok"
    assert comment_fill.media_gaps(SRC, NOTE_ID) == []


def test_media_gap_expired_url_opens_page_once_and_uses_fresh_url(env, monkeypatch):
    tmp, cdn = env
    cdn.fail.add(pic("s1", "note-1"))
    serve(monkeypatch, _note_raw("s1"))
    ingest.ingest_url(URL)
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: pytest.fail("刚开过页：地址是新的，再开也拿不到更新的"))
    assert _fill_one()["opened"] is False
    from datetime import timedelta
    later = comment_fill._now() + timedelta(hours=2)
    monkeypatch.setattr(comment_fill, "_now", lambda: later)
    calls = []
    serve(monkeypatch, _note_raw("s2"), calls)   # 两小时后：旧地址签名过期（还在 fail 里），页面上换了新签名
    out = _fill_one()
    assert len(calls) == 1, "直接重下不成才开一次页"
    assert out["opened"] is True and out["media_after"] == 0, out
    meta = storage.read_json(obj_dir(tmp) / "meta.json")
    man = storage.read_json(obj_dir(tmp) / "raw" / f"v{meta['current_version']:04d}" / "manifest.json")
    m = by_key(man)[("note_image", None, 1)]
    assert m["download_status"] == "ok" and "/s2/" in m["original_url"]


def test_media_gap_missing_file_counts(env, monkeypatch):
    """记成下好了、文件却被删了：也是缺口（HIT 如实报，自愈能补）。"""
    tmp, cdn = env
    serve(monkeypatch, _note_raw("s1"))
    out = ingest.ingest_url(URL)
    m = by_key(out["manifest"])[("note_image", None, 1)]
    (obj_dir(tmp) / m["file"]).unlink()
    gaps = comment_fill.media_gaps(SRC, NOTE_ID)
    assert [(g["role"], g.get("index")) for g in gaps] == [("note_image", 1)]
    hit = ingest.ingest_url(URL)
    assert any(x.get("missing_file") for x in hit["failed"])
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: pytest.fail("不该开页"))
    healed = _fill_one()
    assert healed["opened"] is False and healed["media_after"] == 0


def test_media_gap_respects_download_settings(env, monkeypatch):
    """设置里关了下图：没下成的正文图不算缺口（不空转）。"""
    tmp, cdn = env
    cdn.fail.add(pic("s1", "note-1"))
    serve(monkeypatch, _note_raw("s1"))
    ingest.ingest_url(URL)
    assert comment_fill.media_gaps(SRC, NOTE_ID, opts={"downloadImages": False}) == []
    assert comment_fill.media_gaps(SRC, NOTE_ID, opts={"downloadImages": True})



def test_worker_converges_with_unfixable_media_gap(env, monkeypatch):
    """原站删了的图永远下不成：后台补跑（until_done）每篇最多顺手试一次就收工，绝不为纯媒体缺口干等 / 空转。"""
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    tmp, cdn = env
    cdn.fail.update({pic("s1", "note-1"), pic("s1", "note-1-pre")})
    serve(monkeypatch, _note_raw("s1"))
    ingest.ingest_url(URL)
    later = datetime.now().astimezone() + timedelta(hours=2)
    monkeypatch.setattr(comment_fill, "_now", lambda: later)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    monkeypatch.setattr(accounts, "lock_wanted", lambda: False)
    calls = []
    serve(monkeypatch, _note_raw("s1"), calls)   # 开页拿到的还是那个坏地址
    args = SimpleNamespace(fill_pending=True, until_done=True, budget_min=0, limit=0, then_background=False,
                           verbose=False, wait_lock_min=2, detach=False, fill_status=False, target=None)
    naps = []
    assert comment_fill.run(args, sleep=naps.append) == 0
    assert len(calls) <= 1, "一趟里最多开一次页拿新地址"
    state = comment_fill.load_state(SRC, NOTE_ID)
    assert state["last_mode"] == "media" and state["attempts"] == 1
    assert comment_fill.survey(now=later)["media"] == [], "刚试过：冷却中不列"
