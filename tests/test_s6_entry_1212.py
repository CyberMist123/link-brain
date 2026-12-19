"""1212 S6 入口减法（astra-design §3.2 / §3.4 / §8.3，integration-acceptance J1）。

旧插件（d300051，运行中的 Obsidian 内存里可能还是它）和旧夜跑脚本会用这些命令行调**新** CLI：
- 启动 90 秒 / 同步完 / 调楼数 / 设置页「现在补」：`comments --fill-pending --detach`（不带预算，以前拉起无限 --until-done worker）
- 夜跑 ps1:775 / nightly.py:122：`comments --fill-pending --budget-min 40 --then-background`（以前没补完就转后台常驻）
- 计划任务 LwaCommentsFill（按需）：`comments --fill-pending --until-done`
新代码对它们必须有界或明确拒绝，绝不启动无限 / 跨天进程，拒绝时绝不碰号。命令行一律走真 CLI 的参数解析（cli.build_parser）。
"""
from __future__ import annotations

import json
import types

import pytest

from link_brain import cli, deps, procs
from link_brain.setup import components, pipeline
from link_brain.sources.xiaohongshu import accounts
from link_brain.sources.xiaohongshu import comment_fill as cf


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LINK_BRAIN_VAULT", str(tmp_path / "vault"))
    (tmp_path / "vault" / "._archive").mkdir(parents=True)
    spawned = []
    monkeypatch.setattr(procs, "spawn_detached", lambda argv, **k: spawned.append(list(argv)) or 4242)
    monkeypatch.setattr(deps, "python_exe", lambda: "py")
    touched = []
    monkeypatch.setattr(accounts, "lease", lambda *a, **k: touched.append(("lease", a, k)) or pytest.fail("不许碰号"))
    monkeypatch.setattr(accounts, "account_state", lambda *a, **k: touched.append(("state",)) or ("", ""))
    return types.SimpleNamespace(tmp=tmp_path, spawned=spawned, touched=touched)


def _parse(argv: list[str]):
    return cli.build_parser().parse_args(argv)


def _endless_backlog(monkeypatch, *, media: int = 0):
    """全库永远有能补的篇（391 篇积压那种）：每次 survey 都给一篇新的。"""
    n = [0]

    def survey(*a, **k):
        n[0] += 1
        ready = [{"item_id": f"xhs-r{n[0]}", "title": "r", "mode": "expand", "targets": ["c1"], "missing": 3,
                  "more_floors": False, "attempts": 0}]
        med = [{"item_id": f"xhs-m{i}", "title": "m", "mode": "media", "targets": [], "missing": 0,
                "more_floors": False, "attempts": 0} for i in range(media)]
        return {"floors": 10, "ready": ready, "cooling": [], "stuck": [], "restricted": [], "media": med,
                "missing": 3, "pending": 1}
    monkeypatch.setattr(cf, "survey", survey)
    monkeypatch.setattr(cf, "sub_quota", lambda now=None: (6, None))
    monkeypatch.setattr(cf, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(cf, "forget_unproven_gone", lambda: 0)
    monkeypatch.setattr(cf, "remember_reached_end", lambda: 0)
    monkeypatch.setattr(accounts, "require_v2_reader", lambda: None)


def _run_with_fake_clock(monkeypatch, args, *, per_note_s: float = 5 * 60):
    clock = [0.0]
    opened = []

    class _Lease:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    leases = []
    monkeypatch.setattr(accounts, "lease", lambda owner, wait_s=0, **k: leases.append(k) or _Lease())
    monkeypatch.setattr(accounts, "account_state", lambda *a, **k: ("", ""))

    def fill_one(item_id, **k):
        opened.append(item_id)
        clock[0] += per_note_s
        return {"done": False, "mode": "media" if item_id.startswith("xhs-m") else "expand"}
    monkeypatch.setattr(cf, "fill_one", fill_one)
    rc = cf.run(args, sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
    return rc, clock[0], opened, leases


# ---------------------------------------------------------------- J1：旧 argv 调新 CLI

def test_legacy_plugin_detach_is_refused_without_touching_account_or_spawning(env, capsys):
    """旧插件启动 90 秒 / 同步完 / 调楼数发的 `comments --fill-pending --detach`：拒绝，零进程、零碰号，如实记一行。"""
    assert cli.main(["comments", "--fill-pending", "--detach"]) == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] is False and out["code"] == cf.LEGACY_DETACH_CODE and out["refused"] and out["started"] is False
    assert "旧版插件" in out["message"] and "现在补" in out["message"]
    assert env.spawned == [] and env.touched == []
    log = (env.tmp / "home" / "comments-fill.log").read_text(encoding="utf-8")
    assert "拒绝旧调用" in log and "--detach" in log


def test_legacy_status_probe_stays_read_only(env, capsys, monkeypatch):
    """旧插件先发 `comments --fill-status`：只读本地，不起进程、不碰号。"""
    monkeypatch.setattr(cf, "survey", lambda *a, **k: {"floors": 10, "ready": [], "cooling": [], "stuck": [], "restricted": [],
                                                       "media": [], "missing": 0, "pending": 0})
    assert cli.main(["comments", "--fill-status"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["ok"] is True
    assert env.spawned == [] and env.touched == []


@pytest.mark.parametrize("argv", [
    ["comments", "--fill-pending", "--until-done"],                                   # LwaCommentsFill / 旧 worker
    ["comments", "--fill-pending", "--budget-min", "40", "--then-background"],        # ps1:775 / nightly.py:122
    ["comments", "--fill-pending", "--until-done", "--budget-min", "99999"],          # 给了超大预算也封顶
    ["comments", "--fill-pending"],                                                   # 裸调
])
def test_legacy_fill_argv_runs_one_bounded_pass_and_never_spawns(env, monkeypatch, capsys, argv):
    _endless_backlog(monkeypatch)
    rc, elapsed, opened, leases = _run_with_fake_clock(monkeypatch, _parse(argv))
    assert rc == 0
    assert elapsed <= cf.RUN_BUDGET_MAX_MIN * 60, f"一趟不超过 {cf.RUN_BUDGET_MAX_MIN} 分钟（假时钟 {elapsed / 60:.1f} 分钟）"
    assert 0 < len(opened) <= cf.RUN_BUDGET_MAX_MIN // 5, "积压永远补不完也会到点退出"
    assert env.spawned == [], "不转后台、不拉 worker"
    assert all(k.get("polite") is True for k in leases), "补评论一律后台优先级"
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["budget_min"] <= cf.RUN_BUDGET_MAX_MIN
    assert cf.read_status()["state"] == "deferred" and "分钟到了" in cf.read_status()["message"]


def test_new_plugin_now_fill_spawns_one_bounded_worker(env, capsys, monkeypatch):
    """新插件「现在补」：`--detach --budget-min 40` → 拉起一个有界的后台进程（不带 --until-done），已经在跑就不再起。"""
    assert cli.main(["comments", "--fill-pending", "--detach", "--budget-min", "40"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] and out["started"] and out["budget_min"] == 40
    assert len(env.spawned) == 1
    argv = env.spawned[0]
    assert "--until-done" not in argv and argv[argv.index("--budget-min") + 1] == "40"
    assert env.touched == [], "拉起这一下不碰号（碰号在后台那一趟里，每次开页过账号锁）"
    monkeypatch.setattr(cf, "read_status", lambda: {"state": "running", "pid": 4242})
    assert cli.main(["comments", "--fill-pending", "--detach", "--budget-min", "40"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["already"] is True
    assert len(env.spawned) == 1


# ---------------------------------------------------------------- §3.4 有界执行的细节

def test_account_hold_ends_the_pass_immediately(env, monkeypatch, capsys):
    """号受限：不 nap、不等 12 小时，写明原因退出 5，一页不开。"""
    _endless_backlog(monkeypatch)
    monkeypatch.setattr(accounts, "account_state", lambda *a, **k: ("CAPTCHA_REQUIRED", "小红书弹了验证：打开验证"))
    monkeypatch.setattr(cf, "fill_one", lambda *a, **k: pytest.fail("一页不开"))
    naps = []
    assert cf.run(_parse(["comments", "--fill-pending", "--until-done"]), sleep=naps.append) == 5
    assert naps == []
    st = cf.read_status()
    assert st["state"] == "stopped" and "验证" in st["message"]


def test_all_cooling_ends_the_pass_with_next_time(env, monkeypatch, capsys):
    """全在冷却：以前 --until-done 会 nap 最长 15 分钟再循环（跨天的根因）；现在写明最早时间，结束。"""
    monkeypatch.setattr(cf, "survey", lambda *a, **k: {"floors": 10, "ready": [], "stuck": [], "restricted": [], "media": [],
                                                       "cooling": [{"item_id": "xhs-a", "eligible_at": "2026-12-13T09:30:00+11:00"}],
                                                       "missing": 3, "pending": 1})
    monkeypatch.setattr(cf, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(cf, "forget_unproven_gone", lambda: 0)
    monkeypatch.setattr(cf, "remember_reached_end", lambda: 0)
    naps = []
    assert cf.run(_parse(["comments", "--fill-pending", "--until-done"]), sleep=naps.append) == 0
    assert naps == []
    st = cf.read_status()
    assert st["state"] == "deferred" and "12-13 09:30" in st["message"]


def test_media_gaps_go_before_the_comment_backlog(env, monkeypatch, capsys):
    """§3.4（comment_fill.py:1461–1471）：原始媒体缺口独立排在评论续读前面，不再等评论队列清空才轮到。"""
    _endless_backlog(monkeypatch, media=2)
    rc, _elapsed, opened, _ = _run_with_fake_clock(monkeypatch, _parse(["comments", "--fill-pending", "--budget-min", "40"]))
    assert rc == 0
    assert opened[:2] == ["xhs-m0", "xhs-m1"] and opened[2].startswith("xhs-r")


# ---------------------------------------------------------------- §3.2 首装

def test_first_run_spawns_no_process_and_reads_no_albums(env, monkeypatch):
    """首装（setup run）登录可用时：只跑她点的同步那一步；不连读专辑，不拉起任何后台补评论进程。"""
    monkeypatch.setattr(components, "check", lambda ids: {"ok": True, "results": [{"item_id": i, "status": "ready"} for i in ids]})
    monkeypatch.setattr(pipeline, "selected", lambda: list(pipeline.LIGHT))
    ran = []
    out = pipeline.run(lambda e: None, child=lambda args, **k: (ran.append(args[0]) or pipeline.procs.ChildResult(code=0)),
                       account_check=lambda: ("", ""), bili_check=lambda: False)
    assert ran == ["catalog", "sync-favorites", "catalog"]
    assert env.spawned == []
    st = {s["id"]: s for s in out["stages"]}
    assert st["albums"]["state"] == "skipped" and st["comments"]["state"] in ("ok", "skipped")
    assert "自动" not in pipeline.LOGIN_WAIT_TEXT, "扫码后不再「自动开始同步」"
