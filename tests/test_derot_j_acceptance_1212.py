"""1212 去屎山集成验收 J1–J5（integration-acceptance.md；astra-design.md §8）。

原则：查交界、异常状态、部署环境，不分别验绿。入口都是真的：真 `python -m link_brain` 子进程（tests/_jsandbox.py：
临时家目录 / 库、假读取组件（本机 HTTP，记账）、进程与联网账本、拒绝联网），旧代码 d300051 用只读副本跑真子进程；
只换外部依赖（读取组件、抓详情、B 站列表与下载器）。Astra 终审第六节的八个反例在 test_derot_j_counterexamples_1212.py。

"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from _jsandbox import Sandbox, V2_SESSION, fav, fetched, v2_routes
from test_derot_j_counterexamples_1212 import (BILI_DRIVER, MANUAL, SYNC, TESTS, _bili, _last_sync, _ledger, _pending,
                                               _problems, old_code)  # noqa: F401 - old_code 是 fixture

NOTE = "aaaaaaaaaaaaaaaaaaaa0001"
SEED_BACKLOG = r'''
import datetime
from link_brain import ingest, cli
past = (datetime.datetime.now().astimezone() - datetime.timedelta(hours=3)).isoformat(timespec="seconds")
ingest.now_iso = lambda: past          # 三小时前抓的：评论补齐不在冷却里，是「能补的」
NID = "aaaaaaaaaaaaaaaaaaaa0001"
floor = {"id": "c1", "content": "楼", "userInfo": {"userId": "u1", "nickname": "x"}, "subCommentCount": "5",
         "subComments": [{"id": "c1-r0", "content": "r", "userInfo": {"userId": "u2"}}]}
RAWS[NID] = raw_for(NID, [floor], has_more=True, count=9999)
sys.exit(cli.main(["ingest", f"https://www.xiaohongshu.com/explore/{NID}?xsec_token=T"]))
'''


def _no_leftovers(box: Sandbox, r) -> None:
    """命令结束后：账本里它拉起的 Python 一个都不剩（不留后台 worker），没有联网、没被沙箱拦下的危险命令。"""
    alive = box.alive_starts(r.starts)
    assert not alive, f"{r.argv} 留下了还活着的进程：{[a['argv'] for a in alive]}"
    assert not r.blocked, f"{r.argv} 试图起读取组件 / 浏览器 / 改计划任务：{r.blocked}"
    assert not r.timed_out, f"{r.argv} 没有在时限内结束"
    assert "Traceback (most recent call last)" not in r.stderr, r.stderr[-1500:]


@pytest.fixture(scope="module")
def backlog(tmp_path_factory):
    """配置过账号、库里有一篇「能补」的评论缺口；读取组件不可用（只记账、断开）。"""
    box = Sandbox(tmp_path_factory.mktemp("j1") / "box")
    box.configure_account()
    r = box.driver(SEED_BACKLOG)
    assert r.code == 0, r.stderr[-800:]
    yield box
    box.close()


# ====================================================================================== J1 新旧并存
# ① d300051 插件源码（obsidian-plugins/link-brain-actions/*.js）里会自动 / 隐式发出的命令行（逐条抽自
#    main.src.js:1091（启动 20 秒）、1089/1345/2025（启动 90 秒、同步完、调楼数补评论）、home-ui.js:610、problems-ui.js:164、
#    report-ui.js:118、settings-v6.js:822、main.src.js:2483 账号卡）：新 CLI 下零碰号、不起后台进程、秒级结束。

IMPLICIT = [
    (["catalog", "--if-dirty"], (0,), None),
    (["comments", "--fill-status"], (0,), None),
    (["comments", "--fill-pending", "--detach"], (1,), "LEGACY_DETACH_REFUSED"),
    (["problems", "summary"], (0,), None),
    (["problems", "list"], (0,), None),
    (["synclog", "list", "--limit", "30"], (0,), None),
    (["bilibili", "last", "--json"], (0,), None),
    (["login", "--status", "--json"], (0, 4), None),
]


@pytest.mark.parametrize("argv,codes,code", IMPLICIT, ids=[" ".join(a[0]) for a in IMPLICIT])
def test_j1_old_plugin_implicit_argv_touch_nothing(backlog, argv, codes, code):
    r = backlog.run(argv, timeout=90, settle=0.5)
    _no_leftovers(backlog, r)
    assert r.code in codes, (r.code, r.payload, r.stderr[-400:])
    assert r.elapsed < 30
    assert len(r.starts) == 1, f"不许另起进程：{[s['argv'] for s in r.starts]}"
    assert not r.account_requests, f"隐式调用碰了号：{r.account_requests}"
    assert not r.net
    if code:
        assert r.payload.get("code") == code


LEGACY_FILL = [
    ["comments", "--fill-pending", "--until-done"],                                 # 计划任务 LwaCommentsFill / 旧 worker
    ["comments", "--fill-pending", "--budget-min", "40", "--then-background"],      # 旧 ps1:775 / 旧 nightly.py:122
    ["comments", "--fill-pending"],                                                 # 裸调
]


@pytest.mark.parametrize("argv", LEGACY_FILL, ids=[" ".join(a) for a in LEGACY_FILL])
def test_j1_legacy_fill_argv_is_one_bounded_pass(backlog, argv):
    """积压里有能补的一篇、读取组件不可用（旧代码在这种状态下会原地等 12 小时）：一趟有界、立刻收手、不派生、状态不停在 running。"""
    r = backlog.run(argv, timeout=120, settle=0.5)
    _no_leftovers(backlog, r)
    assert r.elapsed < 60
    assert len(r.starts) == 1 and not any("--until-done" in " ".join(s["argv"][1:]) for s in r.starts[1:])
    assert r.payload.get("budget_min", 99) <= 45 and r.payload.get("left") == 1
    st = backlog.run(["comments", "--fill-status"]).payload
    assert st["status"].get("state") != "running" and st["running"] is False


EXPLICIT = [
    (["sync-favorites", "--limit", "0", "--extract"], MANUAL),           # 旧 syncNow（含扫码后自动调用：A6，见报告）
    (["setup", "run"], None),                                            # 旧 firstRun / syncAfterRun / 一键装好
    (["comments", f"xhs-{NOTE}", "--progress", "--wait-lock-min", "10"], None),   # 抓全部评论
    (["problems", "repair"], None),
    (["attachments", "--all"], None),
    (["bilibili", "sync", "--json", "--quality", "1080", "--max-duration", "30", "--workers", "2"], None),
    (["synclog", "stop", "--by-user"], None),
]


@pytest.mark.parametrize("argv,env", EXPLICIT, ids=[" ".join(a[0][:2]) for a in EXPLICIT])
def test_j1_old_plugin_explicit_argv_bounded(backlog, argv, env):
    """用户动作类旧命令行：照常执行，但有界结束、不留后台进程、不联网（沙箱拦下的联网尝试只记账，不出网）。"""
    r = backlog.run(argv, env=env, timeout=240, settle=0.5)
    alive = backlog.alive_starts(r.starts)
    assert not alive, [a["argv"] for a in alive]
    assert not r.timed_out and r.code is not None and r.elapsed < 180
    assert not r.blocked and "Traceback (most recent call last)" not in r.stderr, r.stderr[-1200:]
    assert not any("--until-done" in " ".join(s["argv"]) for s in r.starts)


def test_j1_legacy_broad_cancel_does_not_cancel_other_task(tmp_path):
    box = Sandbox(tmp_path / "box", routes=v2_routes([]))
    try:
        box.configure_account()
        r = box.run(["login", "--cancel-active", "--wait-ms", "15000", "--json"])
        cancels = [q for q in r.new_requests if q["path"].startswith("/api/v1/operations/cancel")]
        assert all((q["body"] or {}).get("operation_id") for q in cancels), f"宽取消（无 operation_id）：{cancels}"
    finally:
        box.close()


def test_j1_fence_is_shown_honestly_on_manual_sync(tmp_path):
    busy = {**V2_SESSION, "active_operation": {"operation_id": "op-b"}}
    box = Sandbox(tmp_path / "box", routes={"/api/v1/login/session": lambda m, b: (200, busy)})
    try:
        box.configure_account()
        (box.home / "release-unconfirmed.json").write_text(json.dumps(
            {"operation_id": "op-a", "reason": "stop_task", "error": "UNCONFIRMED", "at": time.time()}), encoding="utf-8")
        r = box.run(["sync-favorites", "--limit", "0", "--extract"], env=MANUAL)
        assert r.code == 6 and not r.account_requests        # 围栏守住了（这一半是对的）
        assert "释放未确认" in (r.payload.get("message") or ""), r.payload.get("message")
    finally:
        box.close()


# ② 回滚：新代码写出的状态让 d300051 读

ROLLBACK_SOFTSTOP = r'''
from link_brain import cli
from link_brain.sources.xiaohongshu import favorites as fav
def refused(**kw): raise fav.FavoritesSoftStop("HIDDEN_WIDGET")
fav.fetch_favorites = refused
sys.exit(cli.main(["sync-favorites", "--limit", "0"]))
'''


def test_j1_rollback_d300051_reads_new_state_without_misjudging(tmp_path, old_code):
    sys.path.insert(0, TESTS)
    import test_bili_stub_eligibility_1212 as T
    box = Sandbox(tmp_path / "box", routes=v2_routes([fav(NOTE), fav("aaaaaaaaaaaaaaaaaaaa0002")]))
    try:
        box.configure_account()
        # —— 新代码跑一轮，写出各类状态 ——
        assert box.driver(SYNC, env=MANUAL).code == 0                          # 读到列表、新收 2 篇
        new_status = json.loads((box.vault / "_archive" / "sync-status.json").read_text(encoding="utf-8"))
        assert box.driver(ROLLBACK_SOFTSTOP, env=MANUAL).code == 3              # 未读列表（新字段 end_reason / list_read）
        snaps = [T._snap(1, "A", [T._stub("BV1stub00001"), T._normal("BV1norm00001", "坏", fav_time=5),
                                  T._normal("BV1good00001", "好", fav_time=6)])]
        _bili(box, snaps, fail=["BV1norm00001"])                                # unsaved + 新问题码 VIDEO_DOWNLOAD_FAILED
        n = box.run(["nightly", "--vault", str(box.vault), "--log", str(tmp_path / "n.log"), "--budget-min", "10"])
        assert n.payload.get("end_reason") in ("deferred", "missing") and n.code is not None
        box.run(["comments", "--fill-pending", "--budget-min", "5"])            # comments-fill-status 带 task_id
        status_new = json.loads((box.vault / "_archive" / "sync-status.json").read_text(encoding="utf-8"))
        assert status_new.get("end_reason") == "partial" and status_new.get("last_list_read_at") == new_status.get("last_list_read_at")
        (box.home / "release-unconfirmed.json").write_text(json.dumps(
            {"operation_id": "op-a", "reason": "stop_task", "error": "UNCONFIRMED", "at": time.time()}), encoding="utf-8")
        new_panel = box.run(["problems", "list"]).payload

        # —— d300051 读 ——
        reads = {}
        for argv in (["problems", "summary"], ["problems", "list"], ["synclog", "list", "--limit", "30"],
                     ["bilibili", "last", "--json"], ["comments", "--fill-status"], ["catalog", "--if-dirty"]):
            r = box.run(argv, code_root=old_code)
            reads[argv[0] + " " + argv[1]] = r
            assert r.code == 0 and "Traceback" not in r.stderr, (argv, r.code, r.stderr[-800:])
            assert "d300051" in str(old_code) or "old" in str(old_code)
        summ = reads["problems summary"].payload
        sync = summ["sync"]
        # 未读那一轮不被旧代码说成成功 / 掉登录；可信成功时间不前移
        assert sync["state"] != "ready" and "登录" not in (sync.get("label") or "") and sync.get("code") != "NOT_LOGGED_IN"
        assert sync.get("last_success") == new_status.get("last_success")
        # 新问题码、新 step 照样列出（不丢、不崩），数目一致
        old_keys = {p["key"] for p in reads["problems list"].payload["problems"]}
        assert {p["key"] for p in new_panel["problems"]} <= old_keys
        assert any(k.startswith("bilibili.sync|bili-BV1norm00001|") for k in old_keys)
        last = reads["bilibili last"].payload
        assert last["failed"] == 1 and last["downloaded"] == 1 and "待确认" in last["message"]
        # 夜跑的新结构化结果旧窗口读得出（不崩），exit 按原样
        assert any(row.get("trigger") == "nightly" for row in reads["synclog list"].payload["runs"])
        # 新围栏旧代码照样认：读取组件说正忙 → 不开页、退出 6
        busy = {**V2_SESSION, "active_operation": {"operation_id": "op-b"}}
        box.reader.routes["/api/v1/login/session"] = lambda m, b: (200, busy)
        r = box.driver(SYNC, env=MANUAL, code_root=old_code)
        assert r.code == 6 and not r.account_requests, (r.code, r.account_requests)
        assert (box.home / "release-unconfirmed.json").exists()
    finally:
        box.close()


# ====================================================================================== J2 取消归属

HOLDER_B = r'''
import time
from pathlib import Path
from link_brain.sources.xiaohongshu import accounts
out = Path(sys.argv[1])
with accounts.account_session("B"), accounts.browser_turn("B") as op:
    (out / "b-op").write_text(op["operation_id"])
    while not (out / "b-release").exists():
        time.sleep(.05)
(out / "b-done").write_text("ok")
'''
LOCAL_A = r'''
import time
from pathlib import Path
from link_brain import procs
from link_brain.sources.xiaohongshu import accounts
out = Path(sys.argv[1])
with accounts.account_session("A"), accounts.browser_turn("A") as op:
    (out / "a-op").write_text(op["operation_id"])
(out / "a-local").write_text("ok")          # 开页结束、放了号，进入本地收尾
try:
    while True:
        accounts.check_stop()
        time.sleep(.05)
except procs.TaskStopped:
    (out / "a-stopped").write_text("ok")
    try:
        with accounts.browser_turn("A-next"):
            (out / "a-opened-again").write_text("bad")
    except procs.TaskStopped:
        pass
'''


def _wait(p: Path, s: float = 30) -> bool:
    end = time.monotonic() + s
    while time.monotonic() < end:
        if p.exists():
            return True
        time.sleep(.05)
    return False


def test_j2_plugin_stop_targets_only_its_own_task_across_processes(tmp_path):
    """真实三进程：A（插件起的任务，编号 A）开过页、正在本地收尾；B 已拿到号在开页；插件停止 A =
    独立进程 `login --stop-task A --wait-ms 15000`。只停 A（含页间：A 之后再要开页也被拦），B 的操作不被取消、正常结束，无围栏。"""
    import subprocess
    box = Sandbox(tmp_path / "box", routes=v2_routes([]))
    a = b = None
    try:
        box.configure_account()
        flags = tmp_path / "flags"
        flags.mkdir()
        from _jsandbox import DRIVER_PRELUDE, PY
        ta, tb = "a" * 32, "b" * 32
        a = subprocess.Popen([PY, "-c", DRIVER_PRELUDE + LOCAL_A, str(flags)], env=box.env({"LINK_BRAIN_TASK_ID": ta}),
                             cwd=str(box.root), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert _wait(flags / "a-local"), "A 没进到本地收尾"
        b = subprocess.Popen([PY, "-c", DRIVER_PRELUDE + HOLDER_B, str(flags)], env=box.env({"LINK_BRAIN_TASK_ID": tb}),
                             cwd=str(box.root), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert _wait(flags / "b-op"), "B 没拿到号"
        r = box.run(["login", "--stop-task", ta, "--wait-ms", "15000"])
        assert r.code == 0 and r.payload.get("released") is True, r.payload
        assert _wait(flags / "a-stopped"), "A 没停"
        assert a.wait(timeout=30) is not None
        assert not (flags / "a-opened-again").exists(), "A 停止后又开了一页"
        cancels = [q for q in box.reader.requests if q["path"].startswith("/api/v1/operations/cancel")]
        b_op = (flags / "b-op").read_text()
        assert not any((q["body"] or {}).get("cancel_active") or (q["body"] or {}).get("operation_id") == b_op
                       for q in cancels), f"误取消了 B：{cancels}"
        (flags / "b-release").write_text("go")
        assert b.wait(timeout=30) == 0 and (flags / "b-done").exists(), b.stderr.read().decode("utf-8", "replace")[-800:]
        assert not (box.home / "release-unconfirmed.json").exists()
    finally:
        for p in (a, b):
            if p is not None and p.poll() is None:
                p.kill()
        box.close()


# ====================================================================================== J3 中断恢复（真进程被杀 = os._exit，不走 finally）

KILL_AT = r'''
import os
from link_brain import ingest, index as index_mod, sync_state
from link_brain.sources.xiaohongshu import favorites as fav
POINT = os.environ["J_KILL_AT"]
def killer(real):
    def f(*a, **k):
        with FETCH_LOG.open("a", encoding="utf-8") as fh:
            fh.write("KILLED-AT-" + POINT + "\n")
        os._exit(137)
    return f
if POINT == "meta":          # ① RAW 已发布、meta / 索引还没写
    ingest._write_meta = killer(ingest._write_meta)
elif POINT == "index":       # ① RAW + meta 已写、索引还没写
    index_mod.add_source_version = killer(index_mod.add_source_version)
elif POINT == "status":      # ② 索引已写、同步状态 / 结果还没落盘（开跑时那次 running 照写，收尾那次被杀）
    _rec = sync_state._record_locked
    def _final(state, *a, **k):
        if state != "running":
            return killer(_rec)(state, *a, **k)
        return _rec(state, *a, **k)
    sync_state._record_locked = _final
elif POINT == "pending":     # ③ 永久待办销账前
    fav._PendingBook._save_locked = killer(fav._PendingBook._save_locked)
from link_brain import cli
sys.exit(cli.main(["sync-favorites", "--limit", "0"]))
'''
N1, N2 = "aaaaaaaaaaaaaaaaaaaa0001", "aaaaaaaaaaaaaaaaaaaa0002"


@pytest.mark.parametrize("point", ["meta", "index", "status", "pending"])
def test_j3_kill_between_publish_index_status_pending_then_restart(tmp_path, point):
    box = Sandbox(tmp_path / "box", routes=v2_routes([fav(N1), fav(N2)]))
    try:
        box.configure_account()
        r = box.driver(KILL_AT, env={**MANUAL, "J_KILL_AT": point})
        assert r.code == 137, (r.code, r.stderr[-800:])
        # 被杀之后：发现的每一篇不是已完整入库，就还在永久待办里（没丢待办）
        def complete(nid):
            obj = box.vault / "_archive" / "xiaohongshu" / nid
            return (obj / "meta.json").is_file() and (obj / "raw" / "v0001" / "source.json").is_file() \
                and (obj / "raw" / "v0001" / "manifest.json").is_file()
        pend = _pending(box)
        assert all(nid in pend or complete(nid) for nid in (N1, N2)), (sorted(pend), complete(N1), complete(N2))
        first = [x for x in fetched(box) if not x.startswith("KILLED")]
        # 重启：正常同步一次（读取组件照常给列表）
        r = box.driver(SYNC, env=MANUAL)
        assert r.code == 0, r.stderr[-800:]
        allf = [x for x in fetched(box) if not x.startswith("KILLED")]
        assert allf.count(first[0]) == 1, f"被杀前已发布的那篇又抓了一遍（重复破坏性下载）：{allf}"
        assert allf.count(N1) == 1 and allf.count(N2) == 1, allf
        for nid in (N1, N2):
            obj = box.vault / "_archive" / "xiaohongshu" / nid
            meta = json.loads((obj / "meta.json").read_text(encoding="utf-8"))
            raw = obj / "raw" / f"v{int(meta['current_version']):04d}"
            assert (raw / "manifest.json").is_file() and (raw / "source.json").is_file(), "完整归档没降级"
            assert sorted(p.name for p in (obj / "raw").iterdir() if p.name.startswith("v")) == ["v0001"]
        assert not _pending(box), "全部入库后待办清空（不永久漏篇）"
        listed = {r["item_id"] for r in box.run(["problems", "list"]).payload.get("problems") or [] if r.get("item_id")}
        assert not listed & {f"xhs-{N1}", f"xhs-{N2}"}
    finally:
        box.close()


BILI_REAL_INGEST = r'''
sys.path.insert(0, os.environ["J_TESTS"])
import test_bili_stub_eligibility_1212 as T
import test_bilibili_source as S
from link_brain import ingest, cli
from link_brain.sources.bilibili import login, ytdlp, sync
class MP:
    def setattr(self, o, n, v): setattr(o, n, v)
ytdlp.missing_tools = lambda: []
ytdlp.ffmpeg_ok = lambda: True
ytdlp.version = lambda: "0.test"
login.has_cookies = lambda: False
fake = S._fake_run()
def run(url, **kw):
    with FETCH_LOG.open("a", encoding="utf-8") as f:
        f.write("ytdlp " + url + "\n")
    return fake(url, **kw)
ytdlp.run = run
ytdlp.probe_video = S._probe_ok
T._wire(MP(), {"snaps": [T._snap(1, "A", [T._normal(S.BV, "真下载", fav_time=5)])]})
sync.time.sleep = lambda s: None
if os.environ.get("J_KILL_AFTER_DOWNLOAD"):
    real = ingest.after_commit
    def killer(*a, **k):
        os._exit(137)      # 下载 + RAW 发布 + 索引都完成，B 站同步自己的记账（last-sync / unsaved）还没写
    ingest.after_commit = killer
sys.exit(cli.main(["bilibili", "sync", "--json"]))
'''


def test_j3_bili_killed_after_download_before_bookkeeping_is_not_redownloaded(tmp_path):
    box = Sandbox(tmp_path / "box")
    try:
        r = box.driver(BILI_REAL_INGEST, env={"J_TESTS": TESTS, "J_KILL_AFTER_DOWNLOAD": "1"}, timeout=180)
        assert r.code == 137, r.stderr[-800:]
        r = box.driver(BILI_REAL_INGEST, env={"J_TESTS": TESTS}, timeout=180)
        assert r.code == 0, r.stderr[-800:]
        runs = [x for x in fetched(box) if x.startswith("ytdlp")]
        assert len(runs) == 1, f"已下好的视频被重下：{runs}"
        last = _last_sync(box)
        assert last["counts"]["hit"] == 1 and not last.get("unsaved"), last.get("counts")
    finally:
        box.close()


# ====================================================================================== J4 存根（跨收藏夹、可见、不红标）


def test_j4_stub_lifecycle_through_real_cli_and_panel(tmp_path):
    sys.path.insert(0, TESTS)
    import test_bili_stub_eligibility_1212 as T
    box = Sandbox(tmp_path / "box")
    try:
        # 第 1 晚：X 在 F1 只有编号、在 F2 正常（先存根后正常）；Y 只在存根里；Z 正常但真下载失败
        snaps = [T._snap(1, "F1", [T._stub("BV1xxxx00001"), T._stub("BV1yyyy00001")]),
                 T._snap(2, "F2", [T._normal("BV1xxxx00001", "跨夹正常", fav_time=3), T._normal("BV1zzzz00001", "会失败", fav_time=4)])]
        r = _bili(box, snaps, fail=["BV1zzzz00001"])
        got = [x for x in fetched(box) if x.startswith("BV")]
        assert "BV1xxxx00001" in got, "先存根后正常：恢复下载资格并下载"
        assert "BV1yyyy00001" not in got, "持续存根不进下载队列"
        last = box.run(["bilibili", "last", "--json"]).payload
        assert last["unconfirmed"] == 1 and last["failed"] == 1 and "待确认" in last["message"], last
        panel = _problems(box)
        assert any(p.get("item_id") == "bili-BV1zzzz00001" for p in panel), "真实下载失败有红标"
        assert not any("BV1yyyy00001" in json.dumps(p, ensure_ascii=False) for p in panel), "存根不产生红标"
        # 第 2 晚：Y 仍是存根，Z 不在本次（局部）快照：存根不消掉 Z 的真实失败；Y 的计数仍可见
        snaps2 = [T._snap(1, "F1", [T._stub("BV1yyyy00001")])]
        _bili(box, snaps2)
        panel = _problems(box)
        assert any(p.get("item_id") == "bili-BV1zzzz00001" for p in panel), "同批存根不能消掉真实下载失败"
        last = box.run(["bilibili", "last", "--json"]).payload
        assert last["unconfirmed"] >= 1 and last.get("unsaved", 0) >= 1
        # 第 3 晚：Y 在 F2 正常出现 → 自动恢复资格并下载、待办清掉
        snaps3 = [T._snap(1, "F1", [T._stub("BV1yyyy00001")]), T._snap(2, "F2", [T._normal("BV1yyyy00001", "回来了", fav_time=9)])]
        before = fetched(box).count("BV1yyyy00001")
        _bili(box, snaps3)
        assert fetched(box).count("BV1yyyy00001") == before + 1
        assert "BV1yyyy00001" not in (_last_sync(box).get("unsaved") or {})
    finally:
        box.close()


# ====================================================================================== J5 预算链：S4 → S5 → S1 → S7

SEED_ENRICH_ONLY = r'''
from link_brain import cli
for i in range(3):
    nid = "dddddddddddddddddddd000%d" % i
    RAWS[nid] = raw_for(nid)
    assert cli.main(["ingest", f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=T"]) in (0, 2)
print(json.dumps({"ok": True}))
'''
NIGHTLY_ENRICH = r'''
from link_brain import nightly
steps = [nightly.Step("enrich --pending", ["enrich", "--pending", "--budget-min", "0.01"], 5)]
out = nightly.Nightly(steps=steps, workdir=Path(os.environ["LINK_BRAIN_VAULT"]).parent).run()
print(json.dumps(out, ensure_ascii=False))
sys.exit(out["exit"])
'''


def test_j5_real_module_deferral_reaches_nightly_result_synclog_and_panel(tmp_path):
    """真 enrich 子 CLI（S4）到预算延期 → 夜跑汇总（S5）→ 结果 / 退出码（S1）→ 同步记录与面板（S7）：
    延期数如实、不报失败、不报全部完成、退出 0、不登记失败问题。"""
    box = Sandbox(tmp_path / "box")
    try:
        assert box.driver(SEED_ENRICH_ONLY).code == 0
        r = box.driver(NIGHTLY_ENRICH, timeout=180)
        out = r.payload
        assert r.code == 0 and out["exit"] == 0, (r.code, out, r.stderr[-800:])
        assert out["deferred"] >= 1 and out["end_reason"] == "deferred", out
        assert "延期" in out["message"] and "完成" not in out["message"].replace("按计划结束", "")
        assert out["steps"][0].get("deferred_reason") == "budget" and not out["steps"][0]["timed_out"]
        runs = box.run(["synclog", "list", "--limit", "5"]).payload["runs"]
        night = next(x for x in runs if x.get("trigger") == "nightly")
        assert night["result"]["end_reason"] == "deferred" and night["result"]["deferred"] == out["deferred"]
        assert not night.get("error") and night.get("exit") == 0
        assert not [p for p in _problems(box) if "enrich" in (p.get("step") or "")], "预算延期不登记失败"
    finally:
        box.close()
