"""lane6：扩展队列补抓中途停止 → 停之前已存好的篇在同步记录 / 目录里看不见。全合成，不联网。"""
from __future__ import annotations

import pytest

from link_brain import catalog, cli, mac_queue, procs, synclog
from link_brain.sources.xiaohongshu import accounts

NIDS = [f"6650aaaabbbbccccdddd{i:04x}" for i in range(1, 4)]


def url(nid):
    return f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=ABtok1%3D&xsec_source=pc_collect"


class Quota:
    broken = ""
    held = ""
    def exhausted(self): return False
    def reserve(self, nid): return True
    def release(self, nid): pass
    def add(self, nid=None): return True


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv(mac_queue.QUEUE_ENV, str(tmp_path / "mq" / "mac-queue.json"))
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "0")
    monkeypatch.setenv(procs.TASK_ENV, "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv(procs.SCOPE_ENV, "0123456789abcdef0123456789abcdef/")  # 夜跑 / 插件起的子命令都带这个
    monkeypatch.setenv(synclog.ENV_RUN, "night-1")             # 夜跑把子步骤并进当晚那一行
    monkeypatch.setenv(synclog.ENV_TRIGGER, "nightly")
    monkeypatch.delenv("LINK_BRAIN_DEFER_CATALOG", raising=False)
    synclog.begin("nightly", own=True, run_id="night-1")
    synclog._run.clear()
    fetched = []

    def fake_fetch(u):
        nid = mac_queue.note_id_from_url(u)
        fetched.append(nid)
        return {"status": "new", "item_id": f"xhs-{nid}", "title": f"合成 {nid[-4:]}", "url": u}
    monkeypatch.setattr(mac_queue, "fetch_one", fake_fetch)
    monkeypatch.setattr(mac_queue, "admission", lambda: ("", ""))
    monkeypatch.setattr(mac_queue, "_shared_quota", lambda: Quota())
    monkeypatch.setattr(mac_queue.time, "sleep", lambda s: None)
    built = []
    monkeypatch.setattr(catalog, "ensure_fresh", lambda *a, **k: built.append(1) or "built")
    mac_queue.enqueue([{"url": url(n)} for n in NIDS])
    return fetched, built


def night_row():
    return next(r for r in synclog._read() if r["run_id"] == "night-1")


def test_baseline_no_stop(env):
    fetched, built = env
    code = cli.main(["mac-queue", "run", "--min-sleep", "2", "--max-sleep", "2"])
    row = night_row()
    assert row["new"] == 3 and built


def test_stop_after_first_item(env, monkeypatch):
    fetched, built = env
    calls = {"n": 0}

    def stop_on_first_rest():
        calls["n"] += 1
        raise procs.TaskStopped()        # 用户在第一篇存好、歇着等第二篇时点了停止
    monkeypatch.setattr(accounts, "check_stop", stop_on_first_rest)
    code = cli.main(["mac-queue", "run", "--min-sleep", "2", "--max-sleep", "2"])
    row = night_row()
    q = mac_queue.load()["items"]
    assert q[NIDS[0]]["status"] == "done", "第一篇确实存好了"
    # 期望：同步记录这一行记下第一篇（新入库 1，队列 1），目录收尾跟上
    assert row["new"] == 1, f"同步记录少记：new={row['new']}"
    assert row["new_by"] == {"queue": 1}
    assert built == [1]
    assert fetched == NIDS[:1] and code != 0
