"""1218 复验（Codex）退回的两个额度问题：修之前用合成数据复现，修之后都要过。
合成目录、假抓取；不联网、不碰号。"""

from __future__ import annotations

import pytest

from link_brain import mac_queue, procs, storage
from link_brain import favorites as fav_mod

NIDS = [f"6650aaaabbbbccccdddd{i:04x}" for i in range(1, 5)]   # 合成 id


def _url(nid: str) -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=ABtok1%3D&xsec_source=pc_collect"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("link_brain.ai_config.sync_options", lambda: {"dailyNewLimit": 50})
    monkeypatch.setenv(mac_queue.QUEUE_ENV, str(tmp_path / "mq" / "mac-queue.json"))
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "0")
    monkeypatch.delenv(mac_queue.DAILY_ENV, raising=False)
    monkeypatch.delenv(procs.TASK_ENV, raising=False)
    storage.archive_root().mkdir(parents=True, exist_ok=True)


def _ledger(**kw) -> None:
    storage.write_json(storage.archive_root() / "sync-quota.json", {"date": fav_mod._Quota._today(), **kw})


def _run(calls: list[str], status: str = "new"):
    def fetch(u):
        calls.append(u)
        return {"status": status, "item_id": "x"}
    return mac_queue.run_queue(fetch=fetch, admit=lambda: ("", ""), sleep=lambda s: None)   # quota=None → 共享额度


# ① 账本是合法 JSON、计数值非法：共享额度起不来 → 扩展队列暂停新增并说清原因（以前返回 None 照抓）
@pytest.mark.parametrize("bad", ["abc", [1], {"n": 1}])
def test_shared_quota_unavailable_pauses_queue(bad):
    _ledger(new=bad, ids=[])
    q = mac_queue._shared_quota()
    assert q is not None and q.broken and q.exhausted() and not q.reserve(NIDS[0])
    mac_queue.enqueue([{"url": _url(n)} for n in NIDS[:2]])
    calls: list[str] = []
    out = _run(calls)
    assert calls == [], "共享额度不可用：一篇都不开"
    assert out["stopped"] == "quota_unavailable" and out["code"] == "QUOTA_UNAVAILABLE" and not out["ok"]
    assert "额度" in out["message"] and out["error"] in out["message"]
    assert out["pending_left"] == 2, "队列原样留着"


# ② 49/50：两个任务抢同一篇——第二个占不到、也放不掉第一个的占位；最后实际计数不超过 50
def test_same_note_cannot_be_reserved_twice_or_released_by_other():
    _ledger(new=49, ids=[f"o{i}" for i in range(49)])
    a, b, c = fav_mod._Quota(), fav_mod._Quota(), fav_mod._Quota()
    n, m = NIDS[0], NIDS[1]
    assert a.reserve(n) is True
    assert b.reserve(n) is False and b.held == n, "A 正占着这一篇：B 不重复占"
    b.release(n)                                   # B 失败后的「放回」不能动 A 的占位
    assert c.reserve(m) is False, "A 的占位还在：最后一个名额没被放出来"
    assert a.add(n) and fav_mod._Quota().count == 50
    assert c.reserve(m) is False and fav_mod._Quota().count == 50


def test_own_release_still_frees_the_slot():
    _ledger(new=49, ids=[f"o{i}" for i in range(49)])
    a, c = fav_mod._Quota(), fav_mod._Quota()
    assert a.reserve(NIDS[0]) and a.reserve(NIDS[0]), "自己占的再问一次照旧算占到"
    a.release(NIDS[0])
    assert c.reserve(NIDS[1]), "自己没存成、放回名额，别的任务能用"


def test_queue_skips_note_held_by_other_job_without_releasing_it():
    _ledger(new=10, ids=[f"o{i}" for i in range(10)])
    other = fav_mod._Quota()
    assert other.reserve(NIDS[0])                  # 别的任务（夜跑 / 插件）正在抓这一篇
    mac_queue.enqueue([{"url": _url(NIDS[0])}, {"url": _url(NIDS[1])}])
    calls: list[str] = []
    out = _run(calls, status="error")
    assert calls == [_url(NIDS[1])], "别人正在抓的这一篇不开页，下一篇照抓"
    assert mac_queue.load()["items"][NIDS[0]]["status"] == "pending", "留在队列里下次看"
    reserved = storage.read_json(storage.archive_root() / "sync-quota.json")["reserved"]
    assert NIDS[0] in reserved and NIDS[1] not in reserved, "别人的占位没被放掉；自己失败的放回了"
    assert other.add(NIDS[0]) and fav_mod._Quota().count == 11
    assert out["exit"] == 0


# 1219：占着名额的进程被杀 / 断电——那篇不用等 60 分钟，下一趟就接着收
def test_reservation_of_a_dead_process_is_dropped_at_once():
    import subprocess, sys
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    _ledger(new=49, ids=[f"o{i}" for i in range(49)])
    a = fav_mod._Quota()
    assert a.reserve(NIDS[0])
    path = storage.archive_root() / "sync-quota.json"
    data = storage.read_json(path)
    assert list(data["reserved_pid"]) == [NIDS[0]]
    b = fav_mod._Quota()
    assert b.reserve(NIDS[0]) is False and b.held == NIDS[0], "进程还在：照旧不抢"
    data["reserved_pid"][NIDS[0]] = gone.pid
    storage.write_json(path, data)
    assert b.reserve(NIDS[0]) is True and b.held == ""
    assert b.add(NIDS[0]) and fav_mod._Quota().count == 50
