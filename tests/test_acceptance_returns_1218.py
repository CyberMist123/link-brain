"""1218 独立验收（GPT）退回的六个边界：修之前全部复现，修之后都要过。
合成目录、假计划任务、假读取组件；不起真进程、不联网、不碰号、不删真计划任务。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from link_brain import ai_config, storage, sync_schedule
from link_brain import favorites as fav_mod
from link_brain.sources.xiaohongshu import comment_fill

PID = ai_config.PLUGIN_ID


# ① 移除后台任务：D:\Books 不能把 D:\Books-old 的任务认成自己的
@pytest.mark.parametrize("args, expect", [
    ('-m link_brain nightly --vault "D:\\Books-old"', "other"),
    ('-m link_brain nightly --vault "D:\\Books"', "mine"),
    ('-m link_brain nightly --vault D:\\Books', "mine"),
    ('-m link_brain nightly --vault "D:\\Books\\sub"', "other"),
    ('-m link_brain nightly', "other"),                       # 没写库：认不出，不删
])
def test_task_owner_is_judged_by_the_whole_vault_argument(monkeypatch, args, expect):
    monkeypatch.setattr(sync_schedule, "_ps", lambda cmd: (True, args))
    assert sync_schedule.task_vault_state("X", "D:\\Books", platform="win32") == expect


# ② 插件目录还在、data.json 还在、manifest.json 没了、community-plugins.json 也没有 → 不许后台跑
def test_half_uninstalled_plugin_blocks_background(tmp_path, monkeypatch):
    v = tmp_path / "库"
    plug = v / ".obsidian" / "plugins" / PID
    plug.mkdir(parents=True)
    (plug / "data.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv(storage.ENV_VAULT, str(v))
    monkeypatch.delenv("LINK_BRAIN_OBSIDIAN_DIR", raising=False)
    assert ai_config.plugin_presence() == "missing"
    assert ai_config.background_allowed()[0] is False


def _quota_env(monkeypatch, limit=50):
    monkeypatch.setattr("link_brain.ai_config.sync_options", lambda: {"dailyNewLimit": limit})
    storage.archive_root().mkdir(parents=True, exist_ok=True)


# ③ 额度账本读坏了：不从 0 重新放行，暂停新增、照实说
def test_corrupt_quota_file_pauses_new_instead_of_resetting(monkeypatch):
    _quota_env(monkeypatch)
    path = storage.archive_root() / "sync-quota.json"
    path.write_text('{"date": "x", "new": 49', encoding="utf-8")
    q = fav_mod._Quota()
    assert q.exhausted() and q.broken, "账本坏了：不放行"
    assert not q.reserve("n1")
    assert path.read_text(encoding="utf-8") == '{"date": "x", "new": 49', "坏文件原样留着"


# ④ 两个任务抢最后一个额度：只有一个拿得到
def test_two_jobs_cannot_both_take_the_last_slot(monkeypatch):
    _quota_env(monkeypatch)
    today = fav_mod._Quota._today()
    storage.write_json(storage.archive_root() / "sync-quota.json",
                       {"date": today, "new": 49, "ids": [f"o{i}" for i in range(49)]})
    a, b = fav_mod._Quota(), fav_mod._Quota()
    assert a.reserve("na") is True
    assert b.reserve("nb") is False, "A 已经占了最后一个名额"
    assert a.add("na") and a.count == 50
    assert b.exhausted() and b.reserve("nb") is False, "B 不用旧的内存数"
    a2 = fav_mod._Quota()
    assert a2.count == 50


def test_reservation_released_on_failure(monkeypatch):
    _quota_env(monkeypatch, limit=1)
    a, b = fav_mod._Quota(), fav_mod._Quota()
    assert a.reserve("x")
    assert not b.reserve("y")
    a.release("x")
    assert b.reserve("y"), "A 没存成、放回名额，B 能用"


# ⑤ R3：恰好 5 篇全失败也要记 6 小时暂停
def _fail_env(monkeypatch, tmp_path, n):
    import test_comments_fill_1009 as T
    from link_brain.adapters import xiaohongshu as xhs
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


def test_exactly_five_failures_still_record_the_pause(tmp_path, monkeypatch):
    attempted = _fail_env(monkeypatch, tmp_path, comment_fill.SOFT_FAIL_STREAK)
    comment_fill.run(_args(), sleep=lambda s: None)
    assert len(attempted) == comment_fill.SOFT_FAIL_STREAK
    assert comment_fill.soft_fail_until() is not None


# ⑥ 暂停期间手动补一篇：不清掉批量暂停
def test_named_single_note_keeps_the_batch_pause(tmp_path, monkeypatch):
    attempted = _fail_env(monkeypatch, tmp_path, 7)
    comment_fill.run(_args(), sleep=lambda s: None)
    until = comment_fill.soft_fail_until()
    assert until is not None
    attempted.clear()
    comment_fill.run(_args(only=["xhs-n0"], floors="20"), sleep=lambda s: None)
    assert attempted == ["xhs-n0"]
    assert comment_fill.soft_fail_until() == until, "手动补一篇之后，批量暂停还在"


# ②b 已经在跑的远程阅读服务：插件被停用 / 卸载后，下一次巡检就退出（不只在启动时查）
def test_running_remote_service_exits_after_plugin_disabled(tmp_path, monkeypatch):
    import asyncio
    from test_remote_mcp import write_settings
    from link_brain.remote import server
    v = tmp_path / "库"
    v.mkdir()
    settings = write_settings(v, 18999, enabled=True)
    (v / ".obsidian" / "community-plugins.json").write_text(json.dumps([PID]), encoding="utf-8")
    app = server.build(v, settings, tmp_path / "state", port=18999)
    exits = []
    app.on_should_exit = lambda: exits.append(1)
    (v / ".obsidian" / "community-plugins.json").write_text("[]", encoding="utf-8")   # 在 Obsidian 里停用了

    async def no_wait(_):
        return None
    monkeypatch.setattr(server.asyncio, "sleep", no_wait)
    asyncio.run(app._watch())
    assert exits == [1] and "已停用" in app.exit_reason


# ⑦ 远程旧工具名：收藏库没开放给这个连接，就和新工具一样拒（不只是路径脱敏）
@pytest.mark.parametrize("name, args", [("lb_search", {"query": "火锅"}), ("lb_retrieve", {"question": "火锅"}),
                                        ("lb_selections", {}), ("lb_selection", {"name": "a"})])
def test_legacy_remote_tools_respect_open_library(tmp_path, monkeypatch, name, args):
    from link_brain import mcp_tools
    from link_brain.remote.policy import Policy
    v = tmp_path / "库"
    (v / "读书").mkdir(parents=True)
    monkeypatch.setenv(storage.ENV_VAULT, str(v))
    closed = mcp_tools.Ctx(policy=Policy.build(v, ["读书"]), local=False, who="远程")
    with pytest.raises(mcp_tools.Denied) as e:
        mcp_tools.call(closed, name, args)
    assert e.value.code == "NOT_OPEN"


def test_quota_and_vault_problems_tell_the_user_what_to_do():
    """1219：登记出来的码是 NEEDS_HUMAN.*，以前被通用规则先截走，面板上没有下一步。"""
    from link_brain import problems, repair
    for sub, word in (("QUOTA_CORRUPT", "sync-quota.json"), ("VAULT_NOT_WRITABLE", "腾出空间")):
        assert problems.classify(f"NEEDS_HUMAN.{sub}") == "NEEDS_HUMAN"
        got = repair.plan({"code": f"NEEDS_HUMAN.{sub}", "step": "sync.favorites"})
        assert got["kind"] == "manual" and word in got["next"] and got["auto"] is False
