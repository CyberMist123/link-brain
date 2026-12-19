"""1213 保号 P0/P1（Python 侧）：Astra 风险判断 §2–§5、§4「今天就该做」。

她的补充（12-13 03:10）：评论同步保留；遇限制就停，已取得内容与进度不丢；她显式发起的单篇全量不被自动规则误伤；
不为热门帖新增自动全量 / 价值排序；不新建状态框架。

读取组件一律是假的（httpx.request / fetch_detail 替身），不起服务、不联网、不开页；合成数据，临时库。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from link_brain import accounts, comment_fill, favorites, ingest as ingest_mod, nightly as nightly_mod, storage, sync_state
from link_brain.adapters import xiaohongshu as xhs

from test_fav_incremental_1011 import Reader, _fav, _snapshot, _run as _fav_run
from test_night_sync import _ids, env  # noqa: F401 - env 是 fixture
from test_render import NOTE_ID, load_fixture, setup_env

REAL_FETCH_DETAIL = xhs.fetch_detail


# ======================================================================== P0-1 夜跑：本趟新撞验证 → 停剩余用号步骤

def _night(tmp_path, monkeypatch, *, discovery, codes, scope="favorites"):
    ran: list[tuple[str, str]] = []
    repair: list[bool] = []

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
    monkeypatch.setattr(nightly_mod, "choose_tab", lambda now: dict(discovery))
    monkeypatch.setattr(favorites, "pending_preserve", lambda: {"n1": {}})
    monkeypatch.setattr(nightly_mod.Nightly, "_refine", lambda self, step: self.run_step(step))
    monkeypatch.setattr(nightly_mod.Nightly, "_audit", lambda self, step: (self.run_step(step), 0))
    monkeypatch.setattr(nightly_mod.Nightly, "_repair_round", lambda self, since: repair.append(not self.account_stop))
    monkeypatch.setattr(nightly_mod.Nightly, "restriction_scope", lambda self: scope)
    job = nightly_mod.Nightly(log_path=tmp_path / "n.log")
    out = job.run()
    return job, out, [n for k, n in ran if k == "run"], repair


# 1218：补评论挪到附件之前（作者定的顺序：正文 → 一级评论 → 楼中楼 / 附件）
ACCOUNT_AFTER = ("sync-favorites --from-snapshot", "comments --fill-pending", "attachments --all", nightly_mod.TAIL_STEP)
LOCAL = ("catalog", "videos --transcribe", "enrich --pending", "embed", "index catch-up", "attachments --audit")


def test_new_favorites_captcha_stops_remaining_account_steps(tmp_path, monkeypatch):
    """本趟读收藏新撞验证（收藏范围）：不做当趟名单补抓、登录附件、补评论、碰号自愈；纯本地步骤照跑。"""
    job, out, runs, repair = _night(tmp_path, monkeypatch, discovery=dict(mode="favorites", exit=0, message="读收藏"),
                                    codes={"sync-favorites": 5, "captcha-recover": 5})
    assert runs.count("sync-favorites") == 1
    for name in ACCOUNT_AFTER:
        assert name not in runs, f"本趟新撞验证后不该再跑 {name}：{runs}"
    assert set(LOCAL) <= set(runs), runs
    assert repair == [False], "自愈轮不许碰号"
    assert job.account_stop and out["exit"] == nightly_mod.EXIT_NEEDS_HUMAN


def test_new_album_captcha_stops_remaining_account_steps(tmp_path, monkeypatch):
    """专辑晚：专辑页签新撞验证，同样不做当趟名单补抓和其余用号步骤。"""
    job, out, runs, repair = _night(tmp_path, monkeypatch, discovery=dict(mode="albums", exit=0, message="专辑轮值"),
                                    codes={nightly_mod.ALBUM_STEP: 5, "captcha-recover": 5})
    assert runs[0] == nightly_mod.ALBUM_STEP and "sync-favorites" not in runs
    for name in ACCOUNT_AFTER:
        assert name not in runs, runs
    assert set(LOCAL) <= set(runs) and repair == [False]


def test_new_favorites_rate_limit_keeps_independent_recovery(tmp_path, monkeypatch):
    """限频沿用原有独立恢复：captcha-recover 等到点退出 0 → 按名单补抓 + 补跑停下的用号步骤（收藏列表不读第二次）。"""
    job, out, runs, _ = _night(tmp_path, monkeypatch, discovery=dict(mode="favorites", exit=0, message="读收藏"),
                               codes={"sync-favorites": 5, "captcha-recover": 0})
    i = runs.index("captcha-recover")
    assert runs[i + 1:i + 5] == list(ACCOUNT_AFTER)
    assert runs.count("sync-favorites") == 1 and not job.account_stop


def test_existing_favorites_restriction_is_not_a_new_hit(tmp_path, monkeypatch):
    """既存收藏限制（开跑前就在）：不读列表、按名单补抓，单篇正文 / 附件 / 评论照跑——和本趟新撞分开。"""
    from link_brain.sources.xiaohongshu import favorites as fav_real
    monkeypatch.setattr(accounts, "check_release_fence", lambda: None)
    monkeypatch.setattr(accounts, "current_facts", lambda launch=False: {
        "auth": {"state": "logged_in"}, "restrictions": [{"code": "CAPTCHA_REQUIRED", "scope": "favorites"}]})
    monkeypatch.setattr(accounts, "tab_attempts", lambda since: {})
    monkeypatch.setattr(fav_real, "load_snapshot", lambda: {})
    monkeypatch.setattr(sync_state, "load", lambda: {})
    d = nightly_mod.choose_tab(datetime.now().astimezone())
    assert d["mode"] == "snapshot" and d.get("scopes") == ["favorites"], d

    job, out, runs, repair = _night(tmp_path, monkeypatch, discovery=d, codes={})
    assert set(ACCOUNT_AFTER) <= set(runs) and repair == [True] and not job.account_stop

    # 同一个「收藏范围退出 5」：既存的不停整晚，本趟新撞的停
    old = nightly_mod.Nightly(log_path=tmp_path / "a.log")
    old.discovery = d
    monkeypatch.setattr(nightly_mod.Nightly, "restriction_scope", lambda self: "favorites")
    step = nightly_mod.Step(nightly_mod.SNAPSHOT_SYNC_STEP, ["sync-favorites", "--from-snapshot"], 1, True)
    old._classify(step, nightly_mod.StepResult(step.name, code=5), 1)
    assert not old.account_stop
    new = nightly_mod.Nightly(log_path=tmp_path / "b.log")
    new.discovery = dict(mode="favorites", exit=0, message="读收藏", scopes=[])
    sync = nightly_mod.Step(nightly_mod.SYNC_STEP, ["sync-favorites"], 1, True)
    new._classify(sync, nightly_mod.StepResult(sync.name, code=5), 1)
    assert new.account_stop and new.account_stop_step == nightly_mod.SYNC_STEP


@pytest.mark.parametrize("starts", [True, False])
def test_stopped_reader_is_launched_before_admission(monkeypatch, starts):
    """1215：04:00 读取服务没开着 → 先拉起再判准入；真拉不起才停整晚的用号步骤。"""
    from link_brain.sources.xiaohongshu import favorites as fav_real
    def down(*a, **kw):
        raise accounts.ReaderError("DISCONNECTED")
    launched = []
    def ensure():
        launched.append(1)
        return {"auth": {"state": "logged_in"}, "restrictions": []} if starts else down()
    monkeypatch.setattr(accounts, "_api", down)
    monkeypatch.setattr(accounts, "ensure_reader", ensure)
    monkeypatch.setattr(accounts, "check_release_fence", lambda: None)
    monkeypatch.setattr(accounts, "hold_file_entries", lambda: [])
    monkeypatch.setattr(accounts, "auth_file", lambda: None)
    monkeypatch.setattr(accounts, "tab_attempts", lambda since: {})
    monkeypatch.setattr(fav_real, "load_snapshot", lambda: {})
    monkeypatch.setattr(sync_state, "load", lambda: {})
    d = nightly_mod.choose_tab(datetime.now().astimezone())
    assert launched == [1]
    assert (d["mode"], d["exit"]) == (("favorites", 0) if starts else ("stop", 1)), d


# ======================================================================== P0-2 风险 + 可保存部分：先存再停

def _risk_list(ids, **extra):
    return {"nickname": "alice", "items": [_fav(i) for i in ids], "partial": True, "stop_reason": "api_refused", **extra}


@pytest.mark.parametrize("status,code,hold", [
    (423, "ACCOUNT_RISK", {"code": "ACCOUNT_RISK", "scope": "global", "since": "2026-12-13T04:00:00+11:00"}),
    (502, "FAVORITES_FAILED", None),
])
def test_favorites_risk_with_partial_list_saves_pending_then_stops(env, monkeypatch, capsys, status, code, hold):
    """读收藏中途被拒（461 → 423 ACCOUNT_RISK）或技术失败（502 FAVORITES_FAILED）：已读到的名单先进永久待办，再停车；
    不开正文、不标全量、不推进可信读取时间。回包形状照读取组件 P0-GO-HANDOFF：非 2xx、顶层 partial=true + data.items。"""
    ids = _ids(3, "eeeeeeeeeeeeeeee")
    storage.archive_root().mkdir(parents=True, exist_ok=True)
    storage.write_json(sync_state.path(), {"state": "ready", "last_favorites": 10,
                                           "last_list_read_at": "2026-12-01T04:00:00+11:00"})
    body = {"code": code, "error": "收藏接口拒绝（461）", "details": "api_refused", "partial": True,
            "data": {**_risk_list(ids), "count": 3, "scroll": {"loaded": 3, "scrolls": 1}}}
    if hold:
        body["hold"] = hold
    Reader(monkeypatch, lambda m, b: httpx.Response(status, json=body))
    code, out = _fav_run(capsys)
    assert code == 5, out
    assert set(ids) <= set(favorites.pending_preserve()), "读到的名单先进永久待办"
    assert out["pending_preserve_count"] == 3 and out["discovered_count"] == 3 and out["list_read"] is False
    snap = favorites.load_snapshot()
    assert not snap.get("full_at") and snap.get("full_tried_at"), "只读到一截：不标全量完成，记一次部分全量"
    assert env.fetched == [], "撞限制：不接着开正文"
    assert sync_state.load().get("last_list_read_at") == "2026-12-01T04:00:00+11:00"


def test_favorites_sync_note_saved_before_risk_counts_as_saved(env, monkeypatch, capsys):
    """收藏同步开正文时读取组件交回首屏、同时报限制：这篇已存好（出永久待办、可见页渲染好），再停车，不开下一篇。"""
    from link_brain import index as index_mod
    ids = _ids(2, "ffffffffffffffff")
    _snapshot(ids)
    assert favorites._remember_list([_fav(i) for i in ids], full=False, library=set())
    assert set(ids) <= set(favorites.pending_preserve())
    raw = load_fixture()
    raw["risk"] = {"code": "CAPTCHA_REQUIRED", "scope": "global"}

    def fetch(note_id, token, **kw):
        env.fetched.append(note_id)
        return raw
    monkeypatch.setattr(xhs, "fetch_detail", fetch)
    Reader(monkeypatch, lambda m, body: pytest.fail("不读列表"))
    code, out = _fav_run(capsys, from_snapshot=True)
    assert code == 5 and env.fetched == [ids[0]], "存好这篇就停，不开下一篇"
    pend = favorites.pending_preserve()
    assert ids[0] not in pend and ids[1] in pend
    conn = index_mod.connect()
    try:
        assert index_mod.get_object(conn, f"xhs-{ids[0]}") is not None
    finally:
        conn.close()
    assert list(storage.vault_root().glob("Web/Xiaohongshu/*.md")), "已存的这篇渲染出可见页"


def _ingest_fixture(monkeypatch, tmp_path):
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(ingest_mod, "download_image", lambda url, dest, stem, client: {
        "file": None, "requested_url": url, "mime": None, "width": None, "height": None, "bytes": None,
        "sha256": None, "download_status": "failed", "error": "测试不联网"})


def test_ingest_risk_with_first_screen_saves_then_raises(tmp_path, monkeypatch):
    """新帖首屏正文与评论已取得、同时报全局风险：先发布这一版，再按账号受限抛出；不再为附件额外开网页探测。"""
    _ingest_fixture(monkeypatch, tmp_path)
    raw = load_fixture()
    raw["risk"] = {"code": "ACCOUNT_RISK", "scope": "global", "message": "安全跳转"}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    monkeypatch.setattr(xhs, "fetch_related_file", lambda *a, **k: pytest.fail("撞限制后不再额外联网"))
    with pytest.raises(xhs.AccountBlockedError) as ei:
        ingest_mod.ingest_url("https://example.invalid/share")
    assert ei.value.code == "ACCOUNT_RISK" and ei.value.saved["item_id"] == f"xhs-{NOTE_ID}"
    meta = storage.read_json(storage.object_dir("xiaohongshu", NOTE_ID) / "meta.json")
    source = storage.read_json(storage.raw_dir("xiaohongshu", NOTE_ID, meta["current_version"]) / "source.json")
    assert source["note"]["title"] and source["comments"], "首屏正文与评论已落盘"


def test_ingest_subcomment_risk_is_not_account_stop(tmp_path, monkeypatch):
    """楼中楼范围的拒绝（423 SUB_COMMENTS_PAUSED，hold.scope=comments）沿用读取组件自己的楼中楼闸：照常保存、不停整趟。"""
    _ingest_fixture(monkeypatch, tmp_path)
    raw = load_fixture()
    raw["risk"] = {"code": "SUB_COMMENTS_PAUSED", "hold": {"scope": "comments"}}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    out = ingest_mod.ingest_url("https://example.invalid/share")
    assert out["item_id"] == f"xhs-{NOTE_ID}"


def test_fill_one_risk_saves_union_and_does_not_mark_done(tmp_path, monkeypatch):
    """补评论途中撞全局风险：这次取得的评论与旧评论按并集合并存下，再停；不算一次没进展、不标补齐。"""
    _ingest_fixture(monkeypatch, tmp_path)
    raw = load_fixture()
    first = raw["data"]["comments"]["list"][0]
    first["subCommentCount"] = 40
    first["subComments"] = (first.get("subComments") or [])[:1] or [{"id": "sub-x", "content": "回复", "userInfo": {}}]
    raw["data"]["comment_load"] = {"floor_limit": 10, "replies_missing": 39, "stop_reason": "budget", "partial": True,
                                   "replies_partial": [{"floor": 1, "comment_id": first["id"], "shown": 40,
                                                        "loaded": len(first["subComments"]), "missing": 39,
                                                        "reason": "not_reached"}]}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    ingest_mod.ingest_url("https://example.invalid/share")
    item = f"xhs-{NOTE_ID}"
    raw2 = json.loads(json.dumps(raw))
    f2 = raw2["data"]["comments"]["list"][0]
    f2["subComments"] = f2["subComments"] + [{"id": f"sub-{i}", "content": f"回复 {i}", "userInfo": {}} for i in range(10)]
    for c in raw2["data"]["comments"]["list"][1:]:
        c["subComments"] = []
    raw2["data"]["comment_load"] = {**raw["data"]["comment_load"], "stop_reason": "risk", "replies_missing": 29}
    raw2["risk"] = {"code": "CAPTCHA_REQUIRED", "scope": "global"}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw2)
    before = storage.read_json(storage.raw_dir("xiaohongshu", NOTE_ID, 1) / "source.json")
    with pytest.raises(xhs.AccountBlockedError):
        comment_fill.fill_one(item, floors=10)
    meta = storage.read_json(storage.object_dir("xiaohongshu", NOTE_ID) / "meta.json")
    assert meta["current_version"] == 2
    source = storage.read_json(storage.raw_dir("xiaohongshu", NOTE_ID, 2) / "source.json")
    by = {c["comment_id"]: c for c in source["comments"]}
    assert len(by[first["id"]]["sub_comments"]) == len(first["subComments"]) + 10
    for c in before["comments"][1:]:
        assert len(by[c["comment_id"]]["sub_comments"]) == len(c["sub_comments"]), "旧评论不丢"
    state = comment_fill.load_state("xiaohongshu", NOTE_ID)
    assert not state.get("no_progress") and not state.get("done_at") and not state.get("floors_done")
    assert state.get("last_at"), "开过页：同一篇照样隔一段时间再开"


def _go_partial(code="ACCOUNT_RISK", scope="global", feed_id=None):
    """读取组件 P0-GO-HANDOFF 的 MCP get_feed_detail 部分结果：IsError=true，文本是这段 JSON。"""
    raw = load_fixture()
    raw["data"]["comment_load"] = {"partial": True, "stop_reason": "risk", "floors_loaded": 1}
    if feed_id is not None:
        raw["feed_id"] = feed_id
    return json.dumps({"code": code, "error": "安全跳转", "hold": {"scope": scope, "code": code},
                       "partial": True, "data": raw}, ensure_ascii=False)


def test_mcp_partial_detail_matches_go_shape():
    """MCP IsError + JSON（code / partial / data）→ 同成功形状的原始响应 + risk；对不上 noteId、没有 data 的照旧按错误分类。"""
    text = _go_partial()
    raw = xhs.mcp_partial(xhs.MCP_TOOL, text)
    assert raw["data"]["note"] and raw["risk"]["code"] == "ACCOUNT_RISK" and raw["risk"]["hold"]["scope"] == "global"
    assert xhs.detail_risk(raw)["code"] == "ACCOUNT_RISK"
    assert xhs.mcp_partial("get_my_profile", text) is None, "只认 get_feed_detail"
    assert xhs.mcp_partial(xhs.MCP_TOOL, _go_partial(feed_id="ffffffffffffffffffffffff")) is None, "feed_id 对不上不认"
    sub = xhs.mcp_partial(xhs.MCP_TOOL, _go_partial("SUB_COMMENTS_PAUSED", "comments"))
    assert sub is not None and xhs.detail_risk(sub) is None, "楼中楼拒绝照常保存、不停整趟"
    nodata = json.dumps({"code": "ACCOUNT_RISK", "error": "安全跳转", "hold": {"scope": "global"}})
    assert xhs.mcp_partial(xhs.MCP_TOOL, nodata) is None
    err = xhs.tool_error(xhs.MCP_TOOL, xhs.mcp_error_text(nodata))
    assert isinstance(err, xhs.AccountBlockedError) and err.code == "ACCOUNT_RISK"
    wf = xhs.tool_error(xhs.MCP_TOOL, xhs.mcp_error_text(json.dumps({"code": "RISK_HOLD_WRITE_FAILED", "error": "x"})))
    assert isinstance(wf, xhs.AccountBlockedError) and wf.code == "RISK_HOLD_WRITE_FAILED", "限制写盘失败：整趟停，不当单篇失败、不重试"


def _set_floors(value) -> None:
    from link_brain import ai_config
    p = ai_config.data_json_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(p.read_text("utf-8")) if p.exists() else {}
    data.setdefault("sync", {})["commentFloors"] = value
    p.write_text(json.dumps(data, ensure_ascii=False), "utf-8")


def test_comment_floors_default_20_setting_10_20_50_auto_max_50(tmp_path, monkeypatch):
    """她定：自动评论楼数默认 20，可选 10 / 20 / 50，自动最多 50（旧设置里的 "all" 也按 50）；手动全量走显式参数不受限。"""
    from link_brain import ai_config
    setup_env(tmp_path, monkeypatch)
    assert ai_config.sync_options()["commentFloors"] == 20 and comment_fill.floor_target() == 20
    for v, want in ((10, 10), (20, 20), (50, 50), ("all", 50), (200, 20), (37, 20), ("坏值", 20)):
        _set_floors(v)
        assert comment_fill.floor_target() == want, v
        assert xhs._detail_kwargs(None, fill=True)["comment_limit"] == want, "补评论按设置"
        assert xhs._detail_kwargs(None)["comment_limit"] == want, "首屏入库也显式带设置楼数"
    assert comment_fill.floor_target("all") == comment_fill.FLOOR_ALL, "手动点名全部：不受自动上限"
    assert xhs._detail_kwargs("all")["comment_limit"] == comment_fill.FLOOR_ALL


def test_new_setting_used_by_next_automatic_read(tmp_path, monkeypatch):
    """改设置后，之后自动读到的那篇（新入库首屏）把设置楼数显式传给读取组件，并记成这篇的楼数。"""
    _ingest_fixture(monkeypatch, tmp_path)
    _set_floors(50)
    sent = []
    monkeypatch.setattr(xhs, "fetch_detail", REAL_FETCH_DETAIL)
    monkeypatch.setattr(xhs, "call_tool", lambda tool, arguments, **k: sent.append(arguments) or load_fixture())
    ingest_mod.ingest_url("https://example.invalid/share")
    assert sent[0]["load_all_comments"] is False and sent[0]["limit"] == 50
    assert comment_fill.load_state("xiaohongshu", NOTE_ID)["target_floors"] == 50
    assert comment_fill.note_floors(comment_fill.load_state("xiaohongshu", NOTE_ID)) == 50
    _set_floors(10)
    assert comment_fill.note_floors(comment_fill.load_state("xiaohongshu", NOTE_ID)) == 50, "复核：调低不改变旧任务资格"
    assert comment_fill.recorded_floors(comment_fill.load_state("xiaohongshu", NOTE_ID)) == 50, "已记录的完整度不改写"


# ======================================================================== P1-3 收藏读法

def test_snapshot_failures_do_not_trigger_full_next(env, monkeypatch, capsys):
    """三篇按名单补抓失败不能证明整份名单口令都过期：不再自动安排下次全量深滚。"""
    monkeypatch.setenv("LWA_FAV_FULL_WEEKDAY", "-1")
    old = _ids(4, "aaaaaaaaaaaaaaaa")
    _snapshot(old)
    env.fail = set(old)
    Reader(monkeypatch, lambda m, body: pytest.fail("不读列表"))
    _fav_run(capsys, from_snapshot=True)
    assert not favorites.load_snapshot().get("full_next")
    assert favorites.read_mode()[0] == "incremental"


def test_stale_full_next_flag_is_ignored(monkeypatch):
    monkeypatch.setenv("LWA_FAV_FULL_WEEKDAY", "-1")
    _snapshot(["a"], days_ago=1)
    data = storage.read_json(favorites.fav_list_path())
    data["full_next"] = "按名单抓连着失败（旧版本留下的）"
    storage.write_json(favorites.fav_list_path(), data)
    assert favorites.read_mode() == ("incremental", "")


def test_unattended_full_flag_respects_partial_retry_interval(monkeypatch):
    """--full 只在她手动明确要求时绕过「部分全量 3 天内不重跑」；没人看着（夜跑 / 后台）带 --full 也照规矩。"""
    now = datetime.now().astimezone()
    _snapshot(["a"], days_ago=10, now=now)
    data = favorites._load_raw()
    data["accounts"][data["active"]]["full_tried_at"] = (now - timedelta(days=1)).isoformat(timespec="seconds")
    assert favorites._save_raw(data)
    monkeypatch.delenv("LINK_BRAIN_UNATTENDED", raising=False)
    assert favorites.read_mode(force_full=True, now=now)[0] == "full", "她手动点的全量照跑"
    monkeypatch.setenv("LINK_BRAIN_UNATTENDED", "nightly")
    mode, why = favorites.read_mode(force_full=True, now=now)
    assert mode == "incremental" and "3 天内不重跑全量" in why


# ======================================================================== P1-4 补评论：失败分类、本趟停、媒体不反复开、手动单篇

def _fill_args(**kw):
    a = dict(until_done=False, budget_min=30, limit=0, wait_lock_min=1, only=None, floors=None, verbose=False,
             then_background=False)
    a.update(kw)
    return SimpleNamespace(**a)


def _fake_survey(monkeypatch, entries, attempted):
    monkeypatch.setattr(comment_fill, "survey", lambda *a, **k: {
        "floors": 10, "total": len(entries), "pending": len(entries) - len(attempted),
        "ready": [e for e in entries if e["item_id"] not in attempted],
        "cooling": [], "stuck": [], "restricted": [], "missing": 5 * len(entries)})


def test_many_read_failures_stop_this_run_with_objective_message(tmp_path, monkeypatch, capsys):
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    monkeypatch.setenv("LWA_FETCH_REST", "0,0")
    entries = [{"item_id": f"xhs-n{i}", "title": f"测试{i}", "missing": 5, "mode": "floors"} for i in range(7)]
    attempted: list[str] = []

    def boom(item_id, *a, **k):
        attempted.append(item_id)
        raise xhs.AdapterError("MCP get_feed_detail 报错: 笔记不可访问: 当前笔记暂时无法浏览")

    _fake_survey(monkeypatch, entries, attempted)
    monkeypatch.setattr(comment_fill, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(comment_fill, "fill_one", boom)
    monkeypatch.setattr(comment_fill, "note_failure", lambda *a, **k: None)
    comment_fill.run(_fill_args(), sleep=lambda s: None)
    out = capsys.readouterr().out
    assert len(attempted) == comment_fill.SOFT_FAIL_STREAK
    assert "多篇读取失败，本次暂停" in out and "风控" not in out
    # 1218 作者批（R3，有意改行为）：批量补评论连着多篇读不成后另记 6 小时暂停（跨进程）；仍不把原因不明的失败说成风控
    st = comment_fill.read_status()
    assert st.get("soft_fail_until"), "记下暂停到几点"
    assert "为保护账号" in st["message"] and "后可继续" in st["message"] and "风控" not in st["message"]
    attempted.clear()
    comment_fill.run(_fill_args(), sleep=lambda s: None)   # 下一趟（新进程）：暂停没到点，一页不开
    assert attempted == [], "暂停期间不开页"
    assert comment_fill.read_status().get("soft_fail_until") == st["soft_fail_until"], "等待的这一趟不冲掉暂停"


def test_single_note_restriction_is_not_a_read_failure(tmp_path, monkeypatch, capsys):
    """单篇受限（[NOTE_RESTRICTED]）是这一篇的事：按篇记、不进「多篇读取失败」连败，后面的正常帖照补。"""
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    monkeypatch.setenv("LWA_FETCH_REST", "0,0")
    entries = [{"item_id": f"xhs-n{i}", "title": f"测试{i}", "missing": 5, "mode": "floors"} for i in range(6)]
    attempted: list[str] = []
    noted: list[str] = []

    def one(item_id, *a, **k):
        attempted.append(item_id)
        i = int(item_id[-1])
        if i < 3:
            raise xhs.AdapterError("MCP get_feed_detail 报错: [NOTE_RESTRICTED] 页面上没有这篇")
        if i < 5:
            raise xhs.AdapterError("MCP get_feed_detail 报错: 当前笔记暂时无法浏览")
        return {"item_id": item_id, "filled": True, "missing_after": 0, "done": True, "mode": "floors"}

    _fake_survey(monkeypatch, entries, attempted)
    monkeypatch.setattr(comment_fill, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(comment_fill, "fill_one", one)
    monkeypatch.setattr(comment_fill, "note_failure", lambda item_id, err: noted.append(item_id))
    comment_fill.run(_fill_args(), sleep=lambda s: None)
    out = json.loads(capsys.readouterr().out)
    assert "xhs-n5" in attempted, "单篇受限不算多篇读取失败"
    assert sorted(x["item_id"] for x in out["failed"]) == ["xhs-n3", "xhs-n4"]
    assert noted[:3] == ["xhs-n0", "xhs-n1", "xhs-n2"], "单篇受限照样按篇记下"


def test_media_only_gap_does_not_reopen_same_note_within_a_day(tmp_path, monkeypatch):
    """纯媒体缺口：直接重下没成才开一次页拿新地址；过了 45 分钟间隔、24 小时内后台不再为它开同一篇（她手动点照开）。"""
    _ingest_fixture(monkeypatch, tmp_path)
    ingest_mod.ingest_url("https://example.invalid/share")
    item = f"xhs-{NOTE_ID}"
    gaps = [{"role": "note_image", "index": 1}, {"role": "note_image", "index": 2}]
    monkeypatch.setattr(comment_fill, "plan_fill", lambda sc: ("media", []) if sc.get("media_gaps") else (None, []))
    monkeypatch.setattr(comment_fill, "media_gaps", lambda *a, **k: list(gaps))
    monkeypatch.setattr(comment_fill, "heal_media_direct", lambda *a, **k: {"published": False, "gained": 0, "left": 2})
    opens: list[str] = []
    monkeypatch.setattr(ingest_mod, "ingest_url", lambda url, **k: opens.append(url) or {"refreshed_unchanged": True})
    t0 = datetime.now().astimezone() + timedelta(hours=2)   # 离入库那次开页已过 45 分钟间隔
    monkeypatch.setattr(comment_fill, "_now", lambda: t0)
    assert comment_fill.fill_one(item)["opened"] is True
    monkeypatch.setattr(comment_fill, "_now", lambda: t0 + timedelta(minutes=50))
    out = comment_fill.fill_one(item)
    assert out["opened"] is False and len(opens) == 1, "24 小时内后台不为媒体再开同一篇"
    monkeypatch.setattr(comment_fill, "_now", lambda: t0 + timedelta(minutes=100))
    assert comment_fill.fill_one(item, manual=True)["opened"] is True and len(opens) == 2


def test_manual_only_pull_not_blocked_by_daily_open_cap(tmp_path, monkeypatch):
    """她点名的单篇（--only）：不被「同一篇每天最多开 1 次」挡住（她定的 20 分钟 2 次节奏照管）；后台自动队列照旧受限。"""
    _ingest_fixture(monkeypatch, tmp_path)
    raw = load_fixture()
    first = raw["data"]["comments"]["list"][0]
    first["subCommentCount"] = 900
    first["subComments"] = (first.get("subComments") or [])[:1] or [{"id": "sub-x", "content": "回复", "userInfo": {}}]
    raw["data"]["comment_load"] = {"floor_limit": 10, "replies_missing": 899, "stop_reason": "budget", "partial": True,
                                   "replies_partial": [{"floor": 1, "comment_id": first["id"], "shown": 900,
                                                        "loaded": 1, "missing": 899, "reason": "not_reached"}]}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    ingest_mod.ingest_url("https://example.invalid/share")
    now = datetime.now().astimezone() + timedelta(hours=3)
    ago = (now - timedelta(hours=3)).isoformat(timespec="seconds")
    comment_fill.save_state("xiaohongshu", NOTE_ID, {"last_at": ago, "attempts": 1,
                                                     "history": [{"at": ago, "mode": "expand", "before": 899, "after": 899}]})
    item = f"xhs-{NOTE_ID}"
    auto = comment_fill.survey(10, now=now)
    assert item not in [e["item_id"] for e in auto["ready"]], "后台：缺口 >300 不进自动队列"
    auto_all = comment_fill.survey(10, now=now, max_missing=0)
    assert item in [e["item_id"] for e in auto_all["cooling"]], "后台：每天开页上限照旧"
    manual = comment_fill.survey(10, now=now, gap_min=comment_fill.ONLY_GAP_MIN,
                                 window=(comment_fill.ONLY_WINDOW_MIN, comment_fill.ONLY_MAX_OPENS), max_missing=0)
    assert item in [e["item_id"] for e in manual["ready"]], manual


# ======================================================================== 复核后修复（Astra astra-p0-review.md §4）

def test_review2_write_failure_never_retried_and_stops_run(tmp_path, monkeypatch):
    """限制写盘失败：不当服务故障重试，按要人处理整趟停（补评论退出 5、专辑退出 5 → 夜跑不再调起名单补抓）。"""
    from link_brain.sources.xiaohongshu import albums
    err = xhs.tool_error(xhs.MCP_TOOL, "[RISK_HOLD_WRITE_FAILED] 限制没写进磁盘")
    assert isinstance(err, xhs.NeedsHumanError) and not isinstance(err, xhs.ServiceDownError)
    assert err.code == "RISK_HOLD_WRITE_FAILED"
    calls = []

    def fail(*a, **k):
        calls.append(1)
        e = xhs.ServiceDownError("写盘失败")
        e.code = "RISK_HOLD_WRITE_FAILED"
        raise e
    monkeypatch.setattr(xhs, "fetch_detail", fail)
    monkeypatch.setattr(xhs.time, "sleep", lambda s: pytest.fail("写盘失败不许等了再试"))
    with pytest.raises(xhs.NeedsHumanError):
        xhs._fetch_with_retry({"note_id": "n", "xsec_token": "t"}, log=lambda m: None)
    assert calls == [1]
    assert comment_fill._account_stop("RISK_HOLD_WRITE_FAILED", "x")[0] == 5
    monkeypatch.setattr(accounts, "check_admission", lambda scope: (_ for _ in ()).throw(
        accounts.ReaderError("RISK_HOLD_WRITE_FAILED", "写盘失败")))
    code, _ = albums.sync(max_boards=1, budget_min=1, verbose=False)
    assert code == albums.EXIT_NEEDS_HUMAN


def test_review4_partial_list_save_failure_is_reported(env, monkeypatch, capsys):
    """撞限制前读到的名单没写进永久待办：照样停车，同时如实交代「没存上」，不报 0 条了事。"""
    ids = _ids(2, "eeeeeeeeeeeeeeee")
    monkeypatch.setattr(favorites, "_remember_list", lambda *a, **k: False)
    Reader(monkeypatch, lambda m, b: httpx.Response(423, json={
        "code": "ACCOUNT_RISK", "error": "461", "hold": {"scope": "global", "code": "ACCOUNT_RISK"},
        "partial": True, "data": _risk_list(ids)}))
    code, out = _fav_run(capsys)
    assert code == 5 and out["discovered_count"] == 0
    assert "2" in out.get("partial_save_error", "") and "没" in out["partial_save_error"]


def test_review4_ingest_save_error_keeps_the_stop(tmp_path, monkeypatch):
    """风险快照保存过程中另出错：照样按账号受限停车，两件事都带着（不让保存异常盖掉停车）。"""
    _ingest_fixture(monkeypatch, tmp_path)
    raw = load_fixture()
    raw["risk"] = {"code": "ACCOUNT_RISK", "hold": {"scope": "global"}}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)

    def boom(*a, **k):
        raise OSError("磁盘满了")
    monkeypatch.setattr(ingest_mod, "download_plan", boom)
    with pytest.raises(xhs.AccountBlockedError) as ei:
        ingest_mod.ingest_url("https://example.invalid/share")
    assert ei.value.code == "ACCOUNT_RISK" and "磁盘满了" in ei.value.save_error and ei.value.saved is None


def test_review4_saved_before_risk_counts_as_new(env, monkeypatch, capsys):
    from link_brain import ai_config
    ids = _ids(2, "ffffffffffffffff")
    _snapshot(ids)
    assert favorites._remember_list([_fav(i) for i in ids], full=False, library=set())
    raw = load_fixture()
    raw["risk"] = {"code": "CAPTCHA_REQUIRED", "hold": {"scope": "global"}}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    Reader(monkeypatch, lambda m, body: pytest.fail("不读列表"))
    quota0 = favorites._Quota().count
    code, out = _fav_run(capsys, from_snapshot=True)
    assert code == 5 and out["body_saved_count"] == 1 and out.get("fetched_new") == [ids[0]]
    assert favorites._Quota().count == quota0 + 1, "已存的这篇占当天额度"


def test_review5_switched_account_gets_its_own_first_full_read(env, monkeypatch, capsys):
    """A 号读全过、现在登录的是 B：先认出 B，再按 B 自己的分区决定读法（B 第一次 = 全量），不借 A 的名单增量判停。"""
    monkeypatch.setenv("LWA_FAV_FULL_WEEKDAY", "-1")
    storage.archive_root().mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    storage.write_json(favorites.fav_list_path(), {"schema_version": 2, "active": "ua", "accounts": {"ua": {
        "account": {"user_id": "ua", "nickname": "alice"}, "items": [_fav("aaaaaaaaaaaaaaaa0001")],
        "pending_preserve": {}, "unavailable": {}, "full_at": now, "at": now}}})
    session = {"state": "idle", "risk_hold": None, "lock": None, "contract_version": 2,
               "auth": {"state": "logged_in", "account_id": "ub", "nickname": "bob"}}
    reader = Reader(monkeypatch, lambda m, body: {"nickname": "bob", "user_id": "ub", "items": []})
    real = reader.__call__

    def call(method, url, json=None, timeout=None, **kw):
        if url.endswith("/api/v1/login/session"):
            reader.calls.append((method, "/api/v1/login/session", json))
            return httpx.Response(200, json=session)
        return real(method, url, json=json, timeout=timeout, **kw)
    monkeypatch.setattr(accounts.httpx, "request", call)
    assert favorites.read_mode()[0] == "incremental", "A 自己仍是增量"
    _fav_run(capsys)
    assert [c[0] for c in reader.fav_calls()] == ["GET"], "B 第一次读全量（GET），不按 A 的名单 POST 增量"


@pytest.mark.parametrize("value,want", [(10, 10), (20, 20), (50, 50), ("all", 50), (37, 20), (11, 20), (200, 20), (None, 20)])
def test_review6_comment_floors_only_10_20_50(value, want):
    from link_brain import ai_config
    assert ai_config.comment_floors(value) == want


def test_review6_setting_change_mid_run_does_not_resurvey(tmp_path, monkeypatch):
    """补评论这一趟开跑时定下楼数；跑的中途改设置不触发重算全库 survey、不换楼数（下一趟才用新值）。"""
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: ("", ""))
    monkeypatch.setenv("LWA_FETCH_REST", "0,0")
    floors = iter([10] + [20] * 50)
    monkeypatch.setattr(comment_fill, "floor_target", lambda value=None: next(floors) if value is None else 10)
    entries = [{"item_id": f"xhs-n{i}", "title": f"t{i}", "missing": 5, "mode": "expand"} for i in range(3)]
    surveys, got = [], []

    def sv(floors=None, **k):
        surveys.append(floors)
        return {"floors": floors, "total": 3, "pending": 3 - len(got), "ready": [e for e in entries if e["item_id"] not in got],
                "cooling": [], "stuck": [], "restricted": [], "missing": 15}
    monkeypatch.setattr(comment_fill, "survey", sv)
    monkeypatch.setattr(comment_fill, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(comment_fill, "fill_one", lambda item_id, floors=None, **k: got.append(item_id) or {
        "item_id": item_id, "filled": True, "missing_after": 0, "done": True, "mode": "expand", "floors": floors})
    seen = []
    real_fill = comment_fill.fill_one
    monkeypatch.setattr(comment_fill, "fill_one", lambda item_id, floors=None, **k: seen.append(floors) or real_fill(item_id, floors=floors))
    comment_fill.run(_fill_args(), sleep=lambda s: None)
    assert set(seen) == {10}, seen
    assert set(f for f in surveys[:-1]) == {10}, surveys


def test_review6_lowering_then_raising_does_not_change_old_task(tmp_path, monkeypatch):
    """旧任务资格只看这篇记下的楼数：调低再调高，不会多放出、也不会收回它原来的缺口。"""
    _ingest_fixture(monkeypatch, tmp_path)
    floors = [{"id": f"c{i}", "content": "x", "userInfo": {}, "subCommentCount": "1",
               "subComments": [{"id": f"c{i}-r", "content": "r", "userInfo": {}}]} for i in range(1, 21)]
    floors[14]["subCommentCount"] = "5"     # 第 15 楼缺 4 条回复
    raw = load_fixture()
    raw["data"]["comments"] = {"list": floors, "cursor": "", "hasMore": True}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    _set_floors(20)
    ingest_mod.ingest_url("https://example.invalid/share")
    item = f"xhs-{NOTE_ID}"
    later = datetime.now().astimezone() + timedelta(hours=2)
    listed = lambda: item in [e["item_id"] for e in comment_fill.survey(now=later)["ready"]]  # noqa: E731
    assert listed()
    _set_floors(10)
    assert listed(), "调低不收回它原来按 20 楼的任务"
    _set_floors(20)
    assert listed()


def test_review6_after_publish_binds_requested_floors(tmp_path, monkeypatch):
    """新收的这篇记下的是这次实际请求的楼数；读取途中改设置不影响记录。"""
    _ingest_fixture(monkeypatch, tmp_path)
    _set_floors(50)

    def fetch(*a, **k):
        _set_floors(10)           # 读的时候她改了设置
        return load_fixture()
    monkeypatch.setattr(xhs, "fetch_detail", fetch)
    ingest_mod.ingest_url("https://example.invalid/share")
    assert comment_fill.load_state("xiaohongshu", NOTE_ID)["target_floors"] == 50


def test_review6_manual_only_not_filtered_by_skip_or_restriction(tmp_path, monkeypatch):
    """她点名的单篇：「这篇不补了」和网页版受限都不挡她主动发起的读取；后台队列照旧跳过。"""
    from link_brain.sources.xiaohongshu import restricted
    _ingest_fixture(monkeypatch, tmp_path)
    raw = load_fixture()
    first = raw["data"]["comments"]["list"][0]
    first["subCommentCount"] = 9
    first["subComments"] = (first.get("subComments") or [])[:1] or [{"id": "sub-x", "content": "回复", "userInfo": {}}]
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    ingest_mod.ingest_url("https://example.invalid/share")
    item = f"xhs-{NOTE_ID}"
    later = datetime.now().astimezone() + timedelta(hours=2)
    comment_fill.set_skip(item, True)
    monkeypatch.setattr(restricted, "is_restricted", lambda sid: True)
    auto = comment_fill.survey(now=later)
    assert item not in [e["item_id"] for e in auto["ready"] + auto["restricted"]]
    manual = comment_fill.survey(comment_fill.FLOOR_ALL, now=later, gap_min=comment_fill.ONLY_GAP_MIN,
                                 window=(comment_fill.ONLY_WINDOW_MIN, comment_fill.ONLY_MAX_OPENS), max_missing=0, manual=True)
    assert item in [e["item_id"] for e in manual["ready"]]


def test_review6_busy_is_busy_not_blocked_or_service(env, monkeypatch, capsys):
    """读取服务正忙（BUSY）/ 账号占用：退出 6，不当要人处理（5），也不当服务故障重试。"""
    def busy(**k):
        raise accounts.ReaderError("BUSY", "读取服务正在处理别的任务")
    monkeypatch.setattr(accounts, "ensure_reader", busy)
    with pytest.raises(accounts.AccountBusyError):
        favorites.fetch_favorites(mode="full")
    with pytest.raises(accounts.AccountBusyError):
        xhs._call_tool(xhs.MCP_TOOL, {"feed_id": "n"})
    calls = []

    def taken(*a, **k):
        calls.append(1)
        raise accounts.AccountBusyError({"owner": "别的任务"})
    monkeypatch.setattr(xhs, "fetch_detail", taken)
    monkeypatch.setattr(xhs.time, "sleep", lambda s: pytest.fail("占用不重试"))
    with pytest.raises(accounts.AccountBusyError):
        xhs._fetch_with_retry({"note_id": "n", "xsec_token": "t"}, log=lambda m: None)
    assert calls == [1]


def test_review6_media_risk_stop_counts_as_page_open(tmp_path, monkeypatch):
    _ingest_fixture(monkeypatch, tmp_path)
    ingest_mod.ingest_url("https://example.invalid/share")
    state = {}
    comment_fill._opened_before_stop("xiaohongshu", NOTE_ID, state, "media", {"refreshed_unchanged": True})
    assert len(comment_fill.page_opens_within(state, 60)) == 1


def test_review_go_mcp_errors_carry_hold_and_probe_write_failure_shape():
    """读取组件复核后的 MCP 形状：自探成功但写盘失败 = 单段 JSON（RISK_HOLD_WRITE_FAILED + hold + data）→ 先存后停；
    没快照的错误带 hold；楼中楼范围（SUB_COMMENTS_PAUSED）不算单篇失败。"""
    raw = load_fixture()
    probe = json.dumps({"code": "RISK_HOLD_WRITE_FAILED", "error": "限制未可靠保存", "partial": True,
                        "hold": {"scope": "global", "code": "XHS_RATE_LIMITED", "probing": True}, "data": raw},
                       ensure_ascii=False)
    got = xhs.mcp_partial(xhs.MCP_TOOL, probe)
    risk = xhs.detail_risk(got)
    assert risk and risk["code"] == "RISK_HOLD_WRITE_FAILED"
    err = xhs.risk_error(risk)
    assert isinstance(err, xhs.AccountBlockedError) and err.code == "RISK_HOLD_WRITE_FAILED"
    sub = xhs.tool_error(xhs.MCP_TOOL, xhs.mcp_error_text(json.dumps(
        {"code": "SUB_COMMENTS_PAUSED", "error": "楼中楼", "hold": {"scope": "comments", "code": "300013"}})))
    assert sub.code == "SUB_COMMENTS_PAUSED" and comment_fill._account_stop(sub.code, "")[0] == 0


# ======================================================================== 二次复核（astra-p0-rereview.md）

def test_rereview1_write_failure_beats_comments_scope():
    """楼中楼范围的限制写盘失败：写盘失败优先于范围豁免——先存后停（退出 5），不按楼中楼冷却正常继续。"""
    raw = load_fixture()
    text = json.dumps({"code": "RISK_HOLD_WRITE_FAILED", "error": "限制未可靠保存", "partial": True,
                       "hold": {"scope": "comments", "code": "SUB_COMMENTS_PAUSED"}, "data": raw}, ensure_ascii=False)
    risk = xhs.detail_risk(xhs.mcp_partial(xhs.MCP_TOOL, text))
    assert risk and risk["code"] == "RISK_HOLD_WRITE_FAILED"
    nodata = json.dumps({"code": "RISK_HOLD_WRITE_FAILED", "error": "[SUB_COMMENTS_PAUSED] 楼中楼",
                         "hold": {"scope": "comments"}}, ensure_ascii=False)
    err = xhs.tool_error(xhs.MCP_TOOL, xhs.mcp_error_text(nodata))
    assert err.code == "RISK_HOLD_WRITE_FAILED" and comment_fill._account_stop(err.code, "")[0] == 5


def test_rereview2_lowered_setting_caps_the_real_request(tmp_path, monkeypatch):
    """原来按 50 楼读的旧任务：排队资格保留，但调到 10 之后真正发出的请求是 10 楼；已存评论一条不删。"""
    _ingest_fixture(monkeypatch, tmp_path)
    floors = [{"id": f"c{i}", "content": "x", "userInfo": {}, "subCommentCount": "1",
               "subComments": [{"id": f"c{i}-r", "content": "r", "userInfo": {}}]} for i in range(1, 6)]
    raw = load_fixture()
    raw["data"]["note"]["interactInfo"]["commentCount"] = "9999"
    raw["data"]["comments"] = {"list": floors, "cursor": "", "hasMore": True}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    _set_floors(50)
    ingest_mod.ingest_url("https://example.invalid/share")
    item = f"xhs-{NOTE_ID}"
    later = datetime.now().astimezone() + timedelta(hours=2)
    monkeypatch.setattr(comment_fill, "_now", lambda: later)
    _set_floors(10)
    assert item in [e["item_id"] for e in comment_fill.survey(now=later)["ready"]], "排队资格保留"
    calls = []

    def fetch(note_id, token, **kw):
        calls.append(kw)
        return raw
    monkeypatch.setattr(xhs, "fetch_detail", fetch)
    comment_fill.fill_one(item)
    assert calls and calls[0]["comment_limit"] == 10, calls
    assert len(comment_fill.current_source("xiaohongshu", NOTE_ID)[1]["comments"]) == 5


def test_rereview3_body_save_error_reaches_result(env, monkeypatch, capsys):
    """正文保存失败：不只挂在异常上——收藏同步的结果行和同步记录里都看得到。"""
    from link_brain import synclog
    ids = _ids(1, "ffffffffffffffff")
    _snapshot(ids)
    assert favorites._remember_list([_fav(i) for i in ids], full=False, library=set())
    raw = load_fixture()
    raw["risk"] = {"code": "CAPTCHA_REQUIRED", "hold": {"scope": "global"}}
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: raw)
    monkeypatch.setattr(ingest_mod, "download_plan", lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘满了")))
    Reader(monkeypatch, lambda m, body: pytest.fail("不读列表"))
    noted = []
    real = synclog.error
    monkeypatch.setattr(synclog, "error", lambda step, text, code="": noted.append(text) or real(step, text, code))
    code, out = _fav_run(capsys, from_snapshot=True)
    blocked = [x for x in out["items"] if x.get("status") == "blocked"]
    assert code == 5 and "磁盘满了" in blocked[0].get("save_error", "")
    assert any("磁盘满了" in t for t in noted)
    assert ids[0] in favorites.pending_preserve(), "没存上：留在永久待办"
