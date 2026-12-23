"""1217 Chrome 扩展待抓队列（mac_queue）+ 本机入口（mac_native_host）+ 夜跑接入。

全部在临时目录里：队列走 LWA_MAC_QUEUE_PATH，vault / ~/.link-brain 由 conftest 指到 tmp；抓取一律换成假的，
不连读取服务、不联网（conftest 的闸门照旧兜底）。"""

from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from link_brain import mac_native_host, mac_queue, nightly, procs, storage

ROOT = Path(__file__).resolve().parents[1]
NID = "6650aaaabbbbccccddddeeee"     # 合成 id
NIDS = [f"6650aaaabbbbccccdddd{i:04x}" for i in range(1, 8)]
UID = "5a0bbbbccccddddeeeeffff0"


def url(nid: str, tok: str = "ABtok1%3D", src: str = "pc_collect") -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}?xsec_token={tok}&xsec_source={src}"


def settle(nid: str) -> None:
    """在临时 vault 里放一份「正文已保存」的对象（和真归档同一套判断：storage.lookup → domain.settled）。"""
    v = storage.raw_dir("xiaohongshu", nid, 1)
    v.mkdir(parents=True)
    storage.write_json(v / "manifest.json", {"media": []})
    storage.write_json(v / "source.json", {"note": {"noteId": nid}})
    storage.write_json(storage.object_dir("xiaohongshu", nid) / "meta.json", {"current_version": 1})


class Quota:
    def __init__(self, limit: int = 0):
        self.limit, self.count = limit, 0

    def exhausted(self) -> bool:
        return self.limit > 0 and self.count >= self.limit

    broken = ""

    def add(self, note_id=None) -> bool:   # 1218：按篇记、返回记没记上
        self.count += 1
        return True


@pytest.fixture(autouse=True)
def queue_env(tmp_path, monkeypatch):
    p = tmp_path / "mq" / "mac-queue.json"
    monkeypatch.setenv(mac_queue.QUEUE_ENV, str(p))
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "0")
    monkeypatch.delenv(mac_queue.DAILY_ENV, raising=False)
    monkeypatch.delenv(procs.TASK_ENV, raising=False)
    return p


def items() -> dict:
    return mac_queue.load()["items"]


def run(fetch=None, *, sleeps=None, admit=("", ""), quota=None, **kw):
    sleeps = [] if sleeps is None else sleeps
    calls: list[str] = []

    def fake_fetch(u):
        calls.append(u)
        return (fetch or (lambda u: {"status": "new", "item_id": "x"}))(u)
    out = mac_queue.run_queue(fetch=fake_fetch, admit=lambda: admit, sleep=sleeps.append,
                              quota=Quota() if quota is None else quota, **kw)
    out["_calls"] = calls
    out["_sleeps"] = sleeps
    return out


# --------------------------------------------------------------------------- 入队与去重

def test_enqueue_keeps_full_url_and_dedupes(queue_env):
    full = f"https://www.xiaohongshu.com/user/profile/{UID}/{NID}?xsec_token=AB%3D%3D&xsec_source=pc_collect&x=1"
    r = mac_queue.enqueue([{"url": full, "note_id": NID, "title": " 标题 ", "author": "作者", "source": "chrome-fav"}])
    assert r["added"] == 1 and r["ids"]["added"] == [NID]
    it = items()[NID]
    assert it["url"] == full, "链接原样保留（xsec_token 等全部参数）"
    assert (it["status"], it["attempts"], it["title"], it["author"]) == ("pending", 0, "标题", "作者")
    assert set(it) >= {"note_id", "url", "title", "author", "added_at", "updated_at", "status", "attempts",
                       "last_error", "last_attempt_at"}
    r2 = mac_queue.enqueue([{"url": full, "note_id": NID}])
    assert (r2["added"], r2["duplicate"]) == (0, 1) and len(items()) == 1
    assert json.loads(queue_env.read_text("utf-8"))["items"][NID]["url"] == full


def test_enqueue_refreshes_token_for_pending_and_failed():
    mac_queue.enqueue([{"url": url(NID, "OLD1"), "note_id": NID}])
    r = mac_queue.enqueue([{"url": url(NID, "NEW2"), "note_id": NID}])
    assert r["refreshed"] == 1 and items()[NID]["url"] == url(NID, "NEW2")
    with mac_queue.edit() as q:
        q["items"][NID].update(status="failed", attempts=3, last_error="口令过期")
    r = mac_queue.enqueue([{"url": url(NID, "NEW3"), "note_id": NID}])
    it = items()[NID]
    assert r["refreshed"] == 1 and it["status"] == "pending" and it["url"] == url(NID, "NEW3")
    assert [i["note_id"] for i in mac_queue._eligible(mac_queue.load())] == [NID], "换了新口令：重回待抓"


def test_new_notes_go_before_refailed_ones():
    """1222：失败过又被推回来的旧篇排在新篇后面，免得它们连撞几次把补抓停掉、新篇一篇不抓。"""
    mac_queue.enqueue([{"url": url(NIDS[0]), "note_id": NIDS[0]}, {"url": url(NIDS[1]), "note_id": NIDS[1]}])
    with mac_queue.edit() as q:
        for nid in NIDS[:2]:
            q["items"][nid].update(status="failed", attempts=3, last_error="ItemRestricted")
    mac_queue.enqueue([{"url": url(NIDS[0], "NEW"), "note_id": NIDS[0]}, {"url": url(NIDS[1], "NEW"), "note_id": NIDS[1]},
                       {"url": url(NIDS[2]), "note_id": NIDS[2]}, {"url": url(NIDS[3]), "note_id": NIDS[3]}])
    order = [i["note_id"] for i in mac_queue._eligible(mac_queue.load())]
    assert order == [NIDS[2], NIDS[3], NIDS[0], NIDS[1]]


def test_enqueue_skips_in_library_and_settles_queued():
    mac_queue.enqueue([{"url": url(NID), "note_id": NID}, {"url": url(NIDS[0]), "note_id": NIDS[0]}])
    settle(NID)
    settle(NIDS[1])
    r = mac_queue.enqueue([{"url": url(NID), "note_id": NID}, {"url": url(NIDS[1]), "note_id": NIDS[1]}])
    assert r["in_library"] == 2 and r["added"] == 0
    assert items()[NID]["status"] == "done", "队列里挂着的顺手销账"
    assert NIDS[1] not in items(), "已在库的不入队"
    c = mac_queue.check([NID, NIDS[0], NIDS[1], NIDS[2], "bad id"])
    assert c == {"in_library": [NID, NIDS[1]], "queued": [NIDS[0]], "failed": []}


def test_enqueue_rejects_what_cannot_be_fetched():
    r = mac_queue.enqueue([
        {"url": f"https://www.xiaohongshu.com/explore/{NID}"},                       # 没口令
        {"url": f"https://evil.example.com/explore/{NIDS[0]}?xsec_token=a"},        # 不是小红书
        {"url": url(NIDS[1]), "note_id": NIDS[2]},                                  # id 对不上
        {"url": f"https://www.xiaohongshu.com/user/profile/{UID}?xsec_token=a"},    # 不是笔记
        "not a dict",
        {"url": f"https://www.xiaohongshu.com/search_result/{NIDS[3]}?xsec_token=Zz&xsec_source="},
    ])
    assert r["invalid"] == 5 and r["ids"]["added"] == [NIDS[3]]
    assert items()[NIDS[3]]["url"] == f"https://www.xiaohongshu.com/explore/{NIDS[3]}?xsec_token=Zz&xsec_source="
    assert {x["reason"] for x in r["ids"]["invalid"]} >= {"链接里没有 xsec_token", "不是小红书笔记链接", "笔记 id 和链接对不上"}


def test_corrupt_queue_file_is_kept_aside(queue_env):
    queue_env.parent.mkdir(parents=True)
    queue_env.write_text("{broken", "utf-8")
    mac_queue.enqueue([{"url": url(NID)}])
    assert list(items()) == [NID]
    assert list(queue_env.parent.glob("mac-queue.json.bad-*")), "坏文件另存一份，没悄悄丢"


# --------------------------------------------------------------------------- 补抓：休眠 / 单例 / 限额

def test_run_sleeps_60_to_180_between_items():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:3]])
    q = Quota()
    out = run(quota=q)
    assert out["exit"] == 0 and out["ok"] and len(out["_calls"]) == 3 and out["fetched"] == 3
    assert len(out["_sleeps"]) == 2, "篇间歇，最后一篇之后不白等"
    assert all(60 <= s <= 180 for s in out["_sleeps"]), out["_sleeps"]
    assert all(items()[n]["status"] == "done" for n in NIDS[:3]) and q.count == 3
    nxt = mac_queue._parse_ts(mac_queue.load()["next_at"])
    assert nxt is not None and nxt > mac_queue._now() + timedelta(seconds=55), "最后一篇之后要歇到的时刻记下来（跨进程也认）"
    # 紧接着又拉起一趟（扩展连点）：先把上一篇之后该歇的歇够
    mac_queue.enqueue([{"url": url(NIDS[3])}])
    again = run()
    assert again["_sleeps"] and 50 <= again["_sleeps"][0] <= 180 and len(again["_calls"]) == 1


def test_run_sleep_args_are_honoured():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:3]])
    out = run(min_sleep=1, max_sleep=2)
    assert len(out["_sleeps"]) == 2 and all(1 <= s <= 2 for s in out["_sleeps"])


def test_run_singleton_lock_in_process():
    mac_queue.enqueue([{"url": url(NID)}])
    held, release = threading.Event(), threading.Event()

    def holder():
        with mac_queue._run_lock().hold("别的补抓", 0):
            held.set()
            release.wait(10)
    th = threading.Thread(target=holder)
    th.start()
    try:
        assert held.wait(5)
        out = run()
        assert out["_calls"] == [] and out["stopped"] == "running" and out["exit"] == 0 and out["end_reason"] == "busy"
    finally:
        release.set()
        th.join(5)
    assert len(run()["_calls"]) == 1, "锁放了就能跑"


def test_run_singleton_lock_across_processes(queue_env):
    mac_queue.enqueue([{"url": url(NID)}])
    code = ("import sys,time\nfrom link_brain import mac_queue\n"
            "with mac_queue._run_lock().hold('另一个进程', 0):\n    print('held', flush=True)\n    time.sleep(60)\n")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.Popen([sys.executable, "-c", code], cwd=str(ROOT), env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        out = run()
        assert out["_calls"] == [] and out["stopped"] == "running"
        assert mac_queue.status()["running"] is True
        assert mac_queue.maybe_spawn() == "off"
    finally:
        p.kill()
        p.wait(10)
        p.stdout.close()
    assert len(run()["_calls"]) == 1, "持锁进程没了：陈旧锁接管，照常跑"


def test_run_limit_and_daily_limit_truncate():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:5]])
    out = run(limit=2)
    assert len(out["_calls"]) == 2 and out["stopped"] == "limit" and out["pending_left"] == 3
    assert out["end_reason"] == "deferred"
    out = run(limit=10, daily=3)
    assert len(out["_calls"]) == 1, "今天已抓 2 篇，单日 3 篇只剩 1 篇"
    out = run(limit=10, daily=3)
    assert out["_calls"] == [] and out["stopped"] == "daily_limit" and out["exit"] == 0
    assert mac_queue.load()["daily"]["fetched"] == 3


def test_run_respects_shared_quota_and_budget():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:4]])
    out = run(quota=Quota(limit=1))
    assert len(out["_calls"]) == 1 and out["stopped"] == "quota"
    now = [0.0]

    def fetch(u):
        now[0] += 200
        return {"status": "new"}
    out = run(fetch, clock=lambda: now[0], budget_min=5)
    assert len(out["_calls"]) == 1 and out["stopped"] == "budget"


def test_run_skips_in_library_without_fetching():
    mac_queue.enqueue([{"url": url(NID)}, {"url": url(NIDS[0])}])
    settle(NID)
    out = run()
    assert out["_calls"] == [url(NIDS[0])] and out["skipped_in_library"] == 1
    assert items()[NID]["status"] == "done" and items()[NID]["attempts"] == 0, "已在库：不开页、不算尝试"


def test_dry_run_touches_nothing():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:3]])
    out = run(dry_run=True, limit=2, admit=("NOT_LOGGED_IN", "x"))
    assert out["_calls"] == [] and [p["note_id"] for p in out["plan"]] == NIDS[:2]
    assert mac_queue.load()["daily"]["fetched"] == 0


# --------------------------------------------------------------------------- 失败、重试、熔断、让出

def test_failure_kept_and_retried_later():
    mac_queue.enqueue([{"url": url(NID)}])
    out = run(lambda u: {"status": "error", "error": "笔记打不开"})
    it = items()[NID]
    assert out["exit"] == 0 and out["failed_items"] == 1
    assert (it["status"], it["attempts"], it["last_error"]) == ("failed", 1, "笔记打不开") and it["last_attempt_at"]
    assert run()["_calls"] == [], "刚失败的过一阵再试"
    with mac_queue.edit() as q:
        q["items"][NID]["last_attempt_at"] = mac_queue._iso(mac_queue._now() - timedelta(hours=7))
    out = run()
    assert len(out["_calls"]) == 1 and items()[NID]["status"] == "done" and items()[NID]["attempts"] == 2
    with mac_queue.edit() as q:
        q["items"][NID].update(status="failed", attempts=mac_queue.MAX_ATTEMPTS, last_attempt_at=None)
    assert run()["_calls"] == [], "失败满次数不再自动重试"


def test_fail_streak_stops():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:5]])
    out = run(lambda u: {"status": "error", "error": "坏"})
    assert len(out["_calls"]) == mac_queue.FAIL_STREAK_STOP and out["stopped"] == "fail_streak"


def test_captcha_stops_immediately_and_keeps_item():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:3]])
    out = run(lambda u: {"status": "blocked", "error": "要过验证", "code": "CAPTCHA_REQUIRED"})
    assert out["exit"] == 5 and not out["ok"] and out["code"] == "CAPTCHA_REQUIRED" and out["end_reason"] == "blocked"
    assert len(out["_calls"]) == 1 and out["_sleeps"] == [], "撞验证当场停，不再歇着等下一篇"
    it = items()[NIDS[0]]
    assert (it["status"], it["attempts"], it["last_error"]) == ("failed", 1, "要过验证")
    assert [items()[n]["status"] for n in NIDS[1:3]] == ["pending", "pending"]


def test_blocked_attachment_after_save_marks_done_but_stops():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:2]])
    out = run(lambda u: {"status": "new", "_blocked_code": "NOT_LOGGED_IN"})
    assert out["exit"] == 5 and len(out["_calls"]) == 1 and items()[NIDS[0]]["status"] == "done"


@pytest.mark.parametrize("code", ["BUSY", "NOT_LOGGED_IN", "RISK_HOLD", "UNKNOWN"])
def test_account_not_usable_defers_without_fetch(code):
    mac_queue.enqueue([{"url": url(NID)}])
    out = run(admit=(code, "号现在不能用"))
    assert out["_calls"] == [] and out["exit"] == 0 and out["ok"] and out["stopped"] == "account"
    assert out["end_reason"] == ("busy" if code == "BUSY" else "deferred")
    assert items()[NID]["status"] == "pending" and items()[NID]["attempts"] == 0


def test_lock_taken_mid_run_returns_attempt():
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:2]])
    seq = iter([{"status": "new"}, {"status": "busy", "error": "号被占"}])
    out = run(lambda u: next(seq))
    assert out["stopped"] == "busy" and out["exit"] == 0 and out["end_reason"] == "busy"
    it = items()[NIDS[1]]
    assert (it["status"], it["attempts"]) == ("pending", 0) and mac_queue.load()["daily"]["fetched"] == 1


def test_default_fetch_goes_through_account_lock_and_catch(monkeypatch):
    from link_brain import catch
    from link_brain.sources.xiaohongshu import accounts
    seen = {}

    def fake_catch_one(u, **kw):
        seen.update(url=u, holder=accounts._account_lock().state()["count"], **kw)
        return {"status": "new", "item_id": "x"}
    monkeypatch.setattr(catch, "_catch_one", fake_catch_one)
    out = mac_queue.fetch_one(url(NID))
    assert out["status"] == "new" and seen["url"] == url(NID) and seen["holder"] == 1, "抓的时候拿着号锁"
    assert seen["lock"] is None and seen["origin"] == "cli"


def test_default_admission_reports_lock_holder(monkeypatch):
    from link_brain.sources.xiaohongshu import accounts
    monkeypatch.setattr(accounts, "check_release_fence", lambda: None)
    monkeypatch.setattr(accounts, "lock_holder", lambda: {"owner": "comments-fill"})
    monkeypatch.setattr(accounts, "account_state", lambda scope: pytest.fail("号锁有人拿着就不再问"))
    assert mac_queue.admission() == ("BUSY", "号正被「后台补评论」使用")
    monkeypatch.setattr(accounts, "lock_holder", lambda: None)
    monkeypatch.setattr(accounts, "account_state", lambda scope: ("NOT_LOGGED_IN", "掉登录了"))
    assert mac_queue.admission() == ("NOT_LOGGED_IN", "掉登录了")


# --------------------------------------------------------------------------- 本机入口：协议帧

def frame(obj) -> bytes:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return struct.pack("<I", len(body)) + body


def unframe(data: bytes) -> list[dict]:
    out, i = [], 0
    while i < len(data):
        (n,) = struct.unpack("<I", data[i:i + 4])
        out.append(json.loads(data[i + 4:i + 4 + n].decode("utf-8")))
        i += 4 + n
    return out


def test_native_protocol_in_process():
    settle(NIDS[0])
    stdin = io.BytesIO(frame({"action": "enqueue", "id": 7, "source": "chrome-fav",
                              "items": [{"url": url(NID), "note_id": NID, "title": "标题"},
                                        {"url": url(NIDS[0]), "note_id": NIDS[0]}]})
                       + frame({"action": "check", "note_ids": [NID, NIDS[0], NIDS[1]]})
                       + frame({"action": "nope"}) + frame({"action": "ping"}))
    stdout = io.BytesIO()
    assert mac_native_host.serve(stdin, stdout) == 0
    raw = stdout.getvalue()
    assert struct.unpack("<I", raw[:4])[0] == len(raw[4:4 + struct.unpack("<I", raw[:4])[0]])
    enq, chk, bad, ping = unframe(raw)
    assert enq["ok"] and enq["id"] == 7 and enq["added"] == 1 and enq["in_library"] == 1 and enq["runner"] == "off"
    assert items()[NID]["source"] == "chrome-fav"
    assert chk == {"ok": True, "in_library": [NIDS[0]], "queued": [NID], "failed": []}
    assert not bad["ok"] and "不认识的动作" in bad["error"]
    assert ping == {"ok": True, "version": mac_native_host.PROTOCOL_VERSION}


def test_native_protocol_bad_frame():
    out = io.BytesIO()
    assert mac_native_host.serve(io.BytesIO(struct.pack("<I", 50) + b"{}"), out) == 1
    assert not unframe(out.getvalue())[0]["ok"]
    out = io.BytesIO()
    assert mac_native_host.serve(io.BytesIO(struct.pack("<I", mac_native_host.MAX_IN + 1)), out) == 1


def test_native_host_subprocess_end_to_end(tmp_path, queue_env):
    """真起一个本机入口进程（和 Chrome 一样经标准输入输出说话）：enqueue 再 check。"""
    settle(NIDS[0])
    env = {**os.environ, "PYTHONPATH": str(ROOT), mac_queue.QUEUE_ENV: str(queue_env), mac_queue.AUTORUN_ENV: "0"}
    msgs = frame({"action": "enqueue", "items": [{"url": url(NID), "note_id": NID, "title": "一篇", "author": "某人"}]}) \
        + frame({"action": "check", "note_ids": [NID, NIDS[0]]})
    p = subprocess.run([sys.executable, "-m", "link_brain", "mac-host", "chrome-extension://abc/"], input=msgs,
                       capture_output=True, cwd=str(ROOT), env=env, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    enq, chk = unframe(p.stdout)
    assert enq["ok"] and enq["added"] == 1 and enq["ids"]["added"] == [NID]
    assert chk["in_library"] == [NIDS[0]] and chk["queued"] == [NID]
    assert items()[NID]["url"] == url(NID)


def test_enqueue_spawns_runner_once(monkeypatch):
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "1")
    spawned = []
    monkeypatch.setattr(mac_queue, "_spawn_runner", lambda: spawned.append(1) or "spawned")
    out = mac_native_host.handle({"action": "enqueue", "items": [{"url": url(NID)}]})
    assert out["runner"] == "spawned" and spawned == [1]
    out = mac_native_host.handle({"action": "enqueue", "items": [{"url": url(NIDS[0])}]})
    assert out["runner"] == "recent" and spawned == [1], "连点：30 秒内只拉起一次"
    out = mac_native_host.handle({"action": "enqueue", "items": [{"url": url(NIDS[0])}]})
    assert out["runner"] == "nothing_new"
    with mac_queue.edit() as q:
        q["spawned_at"] = None
        q["daily"]["fetched"] = mac_queue.DEFAULT_DAILY_LIMIT
    assert mac_queue.maybe_spawn() == "daily_limit"


def test_spawn_runner_never_in_tests():
    assert mac_queue._spawn_runner() == "skipped-test"


# --------------------------------------------------------------------------- 夜跑接入

def test_nightly_mac_step_before_sync_favorites():
    steps = nightly.default_steps()
    names = [s.name for s in steps]
    i = names.index(nightly.MAC_STEP)
    assert i < names.index(nightly.SYNC_STEP)
    step = steps[i]
    assert step.account and step.args[:2] == ["mac-queue", "run"]
    assert float(step.args[step.args.index("--budget-min") + 1]) < step.timeout_min
    assert int(step.args[step.args.index("--limit") + 1]) <= mac_queue.DEFAULT_LIMIT
    assert nightly.step_slug(step.name) == "mac-queue-run"


def _job(monkeypatch, code_for):
    calls = []

    def child(argv, timeout, **kw):
        calls.append(argv[3:5])
        code, payload = code_for(argv)
        return procs.ChildResult(code=code, payload=payload)
    monkeypatch.setattr(procs, "run_child", child)
    mac = next(s for s in nightly.default_steps() if s.name == nightly.MAC_STEP)
    after = nightly.Step("attachments --all", ["attachments", "--all", "--budget-min", "30"], 35, True)
    return nightly.Nightly(steps=[mac, after]), calls


def test_nightly_empty_queue_is_free(monkeypatch):
    job, calls = _job(monkeypatch, lambda argv: (0, {"ok": True}))
    out = job.run()
    assert ["mac-queue", "run"] not in calls and calls == [["attachments", "--all"]]
    assert all(s["name"] != nightly.MAC_STEP for s in out["steps"]) and out["skipped_steps"] == 0


def test_nightly_runs_queue_and_deferral_does_not_stop_account(monkeypatch):
    mac_queue.enqueue([{"url": url(NID)}])
    job, calls = _job(monkeypatch, lambda argv: (0, {"ok": True, "end_reason": "busy", "stopped": "account"}))
    job.run()
    assert calls == [["mac-queue", "run"], ["attachments", "--all"]], "让出号 = 退出 0，后面的碰号步骤照跑"
    assert not job.account_stop


def test_nightly_queue_captcha_stops_account_steps(monkeypatch):
    mac_queue.enqueue([{"url": url(NID)}])
    job, calls = _job(monkeypatch, lambda argv: (5, {"ok": False, "code": "CAPTCHA_REQUIRED", "message": "要过验证"})
                      if argv[3] == "mac-queue" else (0, {"ok": True}))
    monkeypatch.setattr(job, "restriction_scope", lambda: "global")
    out = job.run()
    assert calls == [["mac-queue", "run"]] and job.account_stop and out["exit"] == 5
    assert any(s["name"] == "attachments --all" and s["skipped"] for s in out["steps"])


def test_cli_status_and_enqueue(capsys):
    from link_brain import cli
    assert cli.main(["mac-queue", "enqueue", "--url", url(NID), "--title", "t"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["added"] == 1
    assert cli.main(["mac-queue", "status"]) == 0
    st = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert st["counts"] == {"pending": 1, "done": 0, "failed": 0} and st["ok"]
    assert cli.main(["mac-queue", "run", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["plan"][0]["note_id"] == NID


@pytest.mark.skipif(not shutil.which("node"), reason="没有 node")
def test_extension_js_checks():
    p = subprocess.run(["node", str(ROOT / "tests" / "test_xhs_collector_extract.cjs")], capture_output=True,
                       text=True, encoding="utf-8", timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
