"""1212 去屎山第二修复轮 · 保全线 P2（astra-rereview §4 N1 / N2 / N3 / N4 / N8 / N12 / N14，§3 A1 / A3 / B7 / B12 的剩余）。

每条先在 integ 1c686bb 上失败，再由最小修复转绿：
- N1  正文 / 发布文件只认「存在」→ 空文件 / 截断 / 结构不对的也销账；改为唯一保存判断要求「可读、关键字段在」。
- N2  两个新版 B 站同步写入者用各自的内存快照整份覆盖 unsaved.json；改为按库整批互斥，第二个如实返回占用。
- N3  unsaved.json 里解释不了的条目被静默过滤后整份覆盖；旧载体读不出当「没有」；逐条写失败被忽略。
- N4  新旧开页账本按 30 分钟配对，吞掉回滚后的真实读取；改为没有可证明的同次关联就各算一次。
- N8  下载后按「失败角色列表」单独销账；改为下载后也问 storage.lookup。
- N12 同一 BV 两条正式列表记录一有效一失效，结果取决于遍历顺序；改为有一条有效就按有效。
- N14 last-sync.json 缺 / 坏时摘要说「还没同步过」，遮住 unsaved.json 里的真实待办。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from link_brain import actionlog, domain, ingest, storage
from link_brain.sources.bilibili import favorites as bfav, sync
from link_brain.sources.xiaohongshu import accounts, fav_counts, favorites

from test_acceptance_1212_content import NOTE_ID, SRC, URL, env, obj_dir, raw_with, serve  # noqa: F401 - env 是夹具
from test_bili_stub_eligibility_1212 import _normal, _snap, _stub, _wire, saved_bili, vault  # noqa: F401 - vault 是夹具

ROOT = Path(__file__).resolve().parents[1]


# =========================================================================== N1：正文 / 发布文件要可用，不只是存在


def _state() -> domain.Presence:
    return storage.lookup(None, SRC, NOTE_ID).state


@pytest.mark.parametrize("name,content", [
    ("source.json", ""),                                   # 0 字节
    ("source.json", '{"note": {"title": "半'),            # 截断
    ("source.json", "[1, 2, 3]"),                          # 类型不对
    ("source.json", '{"capture": {}}'),                     # 关键字段 note 不在
    ("manifest.json", ""),                                  # 小红书的发布文件空了
    ("manifest.json", '{"media": "oops"}'),                # 发布文件结构不对
])
def test_unusable_body_or_manifest_is_not_saved(env, monkeypatch, name, content):
    tmp, _ = env
    serve(monkeypatch, raw_with([]))
    assert ingest.ingest_url(URL)["exit_code"] == 0
    assert _state() is domain.Presence.IN_LIBRARY
    (obj_dir(tmp) / "raw" / "v0001" / name).write_text(content, "utf-8")
    assert _state() is domain.Presence.NEW, f"{name} 不可用仍算正文已保存"
    assert NOTE_ID not in fav_counts.library_ids(), "名单销账：正文不可用不得摘出永久待办"
    assert not favorites._already_archived({"note_id": NOTE_ID}), "逐篇处理：正文不可用不得先 mark_done"


def test_broken_current_version_with_good_old_version_is_adoptable(env, monkeypatch):
    tmp, _ = env
    serve(monkeypatch, raw_with([]))
    ingest.ingest_url(URL)
    raw = obj_dir(tmp) / "raw"
    shutil.copytree(raw / "v0001", raw / "v0002")
    (raw / "v0002" / "source.json").write_text("", "utf-8")
    m = storage.read_json(obj_dir(tmp) / "meta.json")
    m["current_version"] = 2
    storage.write_json(obj_dir(tmp) / "meta.json", m)
    p = storage.probe_object(None, SRC, NOTE_ID)
    assert p.complete_versions == (1, 2) and p.saved_versions == (1,)
    assert _state() is domain.Presence.ORPHAN, "当前版坏、历史版好 → 交给 _adopt 收养，不销账也不重抓"
    monkeypatch.setattr(ingest.sources.get(SRC), "fetch", lambda *a, **k: pytest.fail("能收编的不联网"))
    out = ingest.ingest_url(URL)
    assert out["adopted"] is True and out["version"] == 1
    assert _state() is domain.Presence.IN_LIBRARY


# =========================================================================== N8：B 站下载后也问唯一磁盘判断


@pytest.mark.parametrize("shape", ["no_video_role", "video_ok_file_gone", "video_ok_zero_bytes"])
def test_bili_after_download_asks_disk_authority(vault, monkeypatch, shape):
    from link_brain import problems
    bv = "BV1shape0001"
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_normal(bv, "清单里没有视频主体", fav_time=2)])]})

    def fake_ingest(url, **kw):   # 入库报「没有失败的媒体」，但盘上视频主体不在
        saved_bili(bv, video=shape != "no_video_role",
                   file_bytes={"video_ok_file_gone": None, "video_ok_zero_bytes": 0}.get(shape, 16))
        return {"item_id": "bili-" + bv, "hit": False, "manifest": {"media": []}}
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    problems.report(sync.PROBLEM_STEP, sync.DOWNLOAD_FAILED, "上次没下成", item_id="bili-" + bv)
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    b = out["buckets"]
    assert not b["downloaded"], "failed_media 为空不等于视频主体已保存"
    assert [r["bvid"] for r in b["failed"]] == [bv] and b["failed"][0]["code"] == "VIDEO_MISSING"
    assert out["unsaved"][bv]["state"] == "failed" and out["ok"] is False
    sync.record_download_problems(b)
    open_rows = [r for r in problems._fold(problems._read_rows()).values()
                 if r.get("step") == sync.PROBLEM_STEP and not r.get("resolved_at")]
    assert [r["item_id"] for r in open_rows] == ["bili-" + bv], "没真下好不得消掉原下载故障"


def test_bili_downloaded_only_when_disk_says_saved(vault, monkeypatch):
    bv = "BV1good00001"
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_normal(bv, "好", fav_time=2)])]})

    def fake_ingest(url, **kw):
        saved_bili(bv)
        return {"item_id": "bili-" + bv, "hit": False,
                "manifest": {"media": [{"role": "video_cover", "download_status": "failed"}]}}
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert [(r["bvid"], r.get("partial")) for r in out["buckets"]["downloaded"]] == [(bv, ["video_cover"])]
    assert out["unsaved"] == {} and out["ok"] is True


# =========================================================================== N12：同一 BV 正式记录矛盾，结果与遍历顺序无关


@pytest.mark.parametrize("invalid_first", [True, False])
def test_valid_listing_wins_over_invalid_listing_regardless_of_order(invalid_first):
    bv = "BV1conf00001"
    bad = _snap(1, "F1", [_normal(bv, "失效", invalid=True)])
    good = _snap(2, "F2", [_normal(bv, "正常", fav_time=1700000001, duration=120)])
    pl = sync.plan([bad, good] if invalid_first else [good, bad])
    assert [r["bvid"] for r in pl["buckets"]["download"]] == [bv] and not pl["buckets"]["invalid"]
    r = pl["buckets"]["download"][0]
    assert r["invalid"] is False and r["title"] == "正常" and sorted(r["folders"]) == ["F1", "F2"]


# =========================================================================== N2：同一个库只有一个 B 站同步写入者


def test_second_bili_sync_in_same_vault_is_busy_not_overwriting(vault, monkeypatch):
    ref = {"snaps": [_snap(1, "A", [_stub("BV1stubA0001"), _normal("BV1normA0001", "A 的", fav_time=2)])]}
    _wire(monkeypatch, ref)
    second: dict = {}

    def fake_ingest(url, **kw):
        if not second:   # A 下到第一条时，B（另一个线程 = 另一个写入者）开始同步
            t = threading.Thread(target=lambda: second.update(sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)))
            t.start()
            t.join(30)
        saved_bili(url.rsplit("/", 1)[1])
        return {"item_id": "x", "hit": False, "manifest": {"media": []}}
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    first = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert second.get("code") == "BUSY" and second.get("ok") is False and "正在" in second.get("message", "")
    assert "settled" not in second, "占用时没到业务结算"
    assert first["ok"] is True and set(storage.read_json(sync.unsaved_path())["items"]) == {"BV1stubA0001"}
    last = storage.read_json(bfav.sync_root() / sync.LAST_SYNC)
    assert last["started_at"] == first["started_at"], "占用的一方不写摘要覆盖运行者"


def test_bili_sync_busy_across_processes(vault, monkeypatch):
    env = {**os.environ, storage.ENV_VAULT: os.environ[storage.ENV_VAULT], "LINK_BRAIN_HOME": os.environ["LINK_BRAIN_HOME"],
           "PYTHONDONTWRITEBYTECODE": "1"}
    with storage.file_lock(sync.sync_lock_name(), wait_s=0, owner="bilibili sync（测试持有）"):
        p = subprocess.run([sys.executable, "-m", "link_brain", "bilibili", "sync", "--json"], cwd=str(ROOT), env=env,
                           capture_output=True, text=True, encoding="utf-8", timeout=120)
    last_line = [ln for ln in p.stdout.splitlines() if ln.strip().startswith("{")][-1]
    res = json.loads(last_line)
    assert p.returncode != 0 and res["code"] == "BUSY", p.stderr[-2000:]
    assert not (bfav.sync_root() / sync.LAST_SYNC).exists() and not sync.unsaved_path().exists()


def test_bili_sync_lock_is_per_vault(vault, monkeypatch, tmp_path):
    a = sync.sync_lock_name()
    monkeypatch.setenv(storage.ENV_VAULT, str(tmp_path / "other-vault"))
    assert sync.sync_lock_name() != a and a.startswith("bilibili-sync-")


# =========================================================================== N3 / B7：读损坏不覆盖、写失败如实说


def _write_unsaved(items) -> None:
    sync.unsaved_path().parent.mkdir(parents=True, exist_ok=True)
    sync.unsaved_path().write_text(json.dumps({"version": 1, "items": items}), "utf-8")


@pytest.mark.parametrize("items", [
    {"A": {"bvid": "A", "state": "failed"}, "B": None},                       # 条目不是对象
    {"A": {"bvid": "A", "state": "failed"}, "C": {"bvid": "C"}},              # 没有状态
    {"A": {"bvid": "A", "state": "failed"}, "D": {"bvid": "D", "state": "from_the_future"}},   # 不认识的状态（新版写的 / 回滚）
])
def test_partially_unexplainable_unsaved_is_corrupt_and_kept(vault, monkeypatch, items):
    _write_unsaved(items)
    before = sync.unsaved_path().read_text("utf-8")
    assert sync._load_unsaved()[1] == "corrupt"
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_stub("BV1other0001")])]})
    monkeypatch.setattr(ingest, "ingest_url", lambda url, **kw: pytest.fail("存根不下载"))
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert sync.unsaved_path().read_text("utf-8") == before, "读不懂的条目连同整份文件原样留着"
    assert out["unsaved_store"] == "corrupt" and out["unsaved_saved"] is False and "已记下" not in out["message"]


def test_unreadable_legacy_carrier_is_corrupt_not_missing(vault, monkeypatch):
    root = bfav.sync_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / sync.LAST_SYNC).write_text('{"unsaved": {"BV1old', "utf-8")
    assert sync._load_unsaved()[1] == "corrupt", "旧载体在但读不出 ≠ 没有旧待办"
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_stub("BV1other0001")])]})
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert (root / sync.LAST_SYNC).read_text("utf-8") == '{"unsaved": {"BV1old', "旧待办证据不被本轮摘要覆盖"
    assert not sync.unsaved_path().exists()
    assert out["unsaved_store"] == "corrupt" and out["ok"] is False and "已记下" not in out["message"]


def test_progress_write_failure_is_recorded_while_running(vault, monkeypatch):
    """首次 / 逐条写待办失败：运行中的记录（被杀后设置页看的就是它）如实写「待办没写上」，不当已记下。"""
    real = storage.write_json
    seen: dict = {}

    def flaky(path, data, *a, **k):
        if str(path).endswith(sync.UNSAVED_FILE):
            raise OSError(28, "No space left on device")
        return real(path, data, *a, **k)
    monkeypatch.setattr(storage, "write_json", flaky)
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_normal("BV1kill00001", "1", fav_time=2)])]})

    def fake_ingest(url, **kw):
        seen.update(storage.read_json(bfav.sync_root() / sync.LAST_SYNC))
        raise KeyboardInterrupt   # 第 1 条就被杀
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    with pytest.raises(KeyboardInterrupt):
        sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert seen["state"] == "running" and seen["unsaved_saved"] is False and seen["unsaved_store"] == "write_failed"
    monkeypatch.setattr(storage, "pid_state", lambda pid: "dead")
    rec = storage.read_json(bfav.sync_root() / sync.LAST_SYNC)
    rec.update(pid=999999991, pid_created=None)
    real(bfav.sync_root() / sync.LAST_SYNC, rec)
    s = sync.last_summary()
    assert s["state"] == "interrupted" and s["unsaved_store"] == "write_failed" and "没写上" in s["message"]


# =========================================================================== N14：摘要缺 / 坏不遮住真实待办


@pytest.mark.parametrize("last", [None, "{broken"])
def test_summary_without_last_sync_still_shows_unsaved(vault, last):
    _write_unsaved({"BV1a": {"bvid": "BV1a", "state": "unconfirmed"}, "BV1b": {"bvid": "BV1b", "state": "failed"}})
    if last is not None:
        (bfav.sync_root() / sync.LAST_SYNC).write_text(last, "utf-8")
    s = sync.last_summary()
    assert s["unsaved"] == 2 and s["unconfirmed"] == 1
    assert "还没同步过" not in s["message"] and "2" in s["message"]


# =========================================================================== N4 / B12：开页尝试不少算


def _lines(*rows: dict) -> None:
    p = actionlog.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), "utf-8")


def _r(ts: datetime, **kw) -> dict:
    return {"ts": ts.isoformat(timespec="seconds"), "action": "favorites", **kw}


def test_rollback_read_right_after_new_attempt_is_counted(monkeypatch):
    now = datetime.now().astimezone()
    t0 = now - timedelta(hours=3)
    _lines(_r(t0, phase="attempt"), _r(t0 + timedelta(minutes=2), phase="outcome", ok=True),
           _r(t0 + timedelta(minutes=15), ok=True))   # 回滚后旧组件另一次真实开页（无 phase）
    monkeypatch.setattr(accounts, "admission_info", lambda: None)
    assert favorites.reads_today(now) == 2, "实际两次开页，不能靠时间相近配成一次"
    last = accounts.tab_attempts(now - timedelta(hours=24))["favorites"]
    assert abs((last - (t0 + timedelta(minutes=15))).total_seconds()) < 2, "最近一次开页不倒退"


def test_four_real_reads_hit_the_daily_cap(monkeypatch):
    now = datetime.now().astimezone()
    t0 = now - timedelta(hours=6)
    _lines(_r(t0, ok=True), _r(t0 + timedelta(hours=1), ok=True),
           _r(t0 + timedelta(hours=3), phase="attempt"), _r(t0 + timedelta(hours=3, minutes=10), ok=True))
    monkeypatch.setattr(accounts, "admission_info", lambda: None)
    monkeypatch.delenv("LWA_FAV_READS_PER_DAY", raising=False)
    assert favorites.reads_today(now) == 4
    assert favorites.read_cap_reason(now) != ""
