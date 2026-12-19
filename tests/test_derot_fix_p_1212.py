"""1212 去屎山修复轮 · 保全线（P）：「正文已保存 / 视频主体已保存」只有一个基于磁盘事实的判断（storage.lookup → domain.lookup），
收藏名单销账、逐篇处理、ingest 命中、B 站计划都调它；B 站保全待办单独一份 unsaved.json（读坏 / 写不上分开说）；
开页尝试计数新旧账本一条规则；手动同步的派生处理单独给事实。

跨进程的真反例在 test_derot_j_counterexamples_1212.py（r1/r2/r3）；这里是同一规则在各入口的单元级反例。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from link_brain import actionlog, domain, ingest, storage
from link_brain.sources.bilibili import sync
from link_brain.sources.xiaohongshu import accounts, fav_counts, favorites

from test_acceptance_1212_content import NOTE_ID, SRC, URL, env, obj_dir, raw_with, serve  # noqa: F401 - env 是夹具
from test_bili_stub_eligibility_1212 import KEYERROR, _err, _normal, _snap, _stub, _wire, saved_bili, vault  # noqa: F401 - vault 是夹具


# =========================================================================== A1：索引 / meta 单独在不算正文已保存


def _state() -> domain.Presence:
    return storage.lookup(None, SRC, NOTE_ID).state


def test_body_missing_is_not_settled_by_any_entry_and_refetch_restores_it(env, monkeypatch):
    tmp, _ = env
    serve(monkeypatch, raw_with([]))
    assert ingest.ingest_url(URL)["exit_code"] == 0
    assert _state() is domain.Presence.IN_LIBRARY
    assert NOTE_ID in fav_counts.library_ids() and favorites._already_archived({"note_id": NOTE_ID})

    (obj_dir(tmp) / "raw" / "v0001" / "source.json").unlink()   # 索引行、meta、manifest 都还在
    assert _state() is domain.Presence.NEW
    assert NOTE_ID not in fav_counts.library_ids(), "名单销账：正文不在不得摘出永久待办"
    assert not favorites._already_archived({"note_id": NOTE_ID}), "逐篇处理：正文不在不得先 mark_done（预算到了也不销账）"

    out = ingest.ingest_url(URL)   # ingest 不再按索引 HIT：当新帖重抓，发布新版本号，旧目录不动
    assert out["hit"] is False and out["version"] == 2
    assert not (obj_dir(tmp) / "raw" / "v0001" / "source.json").exists()
    assert _state() is domain.Presence.IN_LIBRARY and NOTE_ID in fav_counts.library_ids()


def test_meta_alone_is_not_saved_and_tombstone_settles(env, monkeypatch):
    tmp, _ = env
    d = obj_dir(tmp)
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"current_version": 1}), "utf-8")
    assert _state() is domain.Presence.NEW and NOTE_ID not in fav_counts.library_ids()
    # 墓碑：按删除结算（不管目录里剩什么）
    assert domain.settled(domain.lookup(domain.Probe(in_index=False, has_meta=True, tombstoned=True)))


def test_meta_points_at_broken_version_adopts_saved_one_without_fetch(env, monkeypatch):
    tmp, _ = env
    serve(monkeypatch, raw_with([]))
    ingest.ingest_url(URL)
    m = storage.read_json(obj_dir(tmp) / "meta.json")
    m["current_version"] = 7                     # meta 指着一个不存在 / 坏了的版本
    storage.write_json(obj_dir(tmp) / "meta.json", m)
    assert _state() is domain.Presence.ORPHAN and NOTE_ID not in fav_counts.library_ids(), "收编之前不销账"
    monkeypatch.setattr(ingest.sources.get(SRC), "fetch", lambda *a, **k: pytest.fail("能收编的不联网"))
    out = ingest.ingest_url(URL)
    assert out["adopted"] is True and out["hit"] is True and out["version"] == 1
    assert _state() is domain.Presence.IN_LIBRARY


# =========================================================================== A3：B 站视频主体


def test_bili_video_body_failed_is_not_downloaded(vault, monkeypatch):
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_normal("BV1body00001", "主体坏", fav_time=2),
                                                 _normal("BV1covr00001", "封面坏", fav_time=1)])]})

    def fake_ingest(url, **kw):
        bv = url.rsplit("/", 1)[1]
        role = "video" if bv == "BV1body00001" else "video_cover"
        saved_bili(bv, video=role != "video")   # 第二修复轮 N8：是否下好只问盘上（主体坏的那条盘上没有视频）
        return {"item_id": "bili-" + bv, "hit": False, "manifest": {"media": [{"role": role, "download_status": "failed"}]}}
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    b = out["buckets"]
    assert [r["bvid"] for r in b["failed"]] == ["BV1body00001"] and b["failed"][0]["code"] == "VIDEO_MISSING"
    assert [(r["bvid"], r["partial"]) for r in b["downloaded"]] == [("BV1covr00001", ["video_cover"])]
    assert set(out["unsaved"]) == {"BV1body00001"} and out["unsaved"]["BV1body00001"]["state"] == "failed"
    assert out["ok"] is False


# =========================================================================== A2 / B7：B 站保全待办的持久载体


def _stub_run(monkeypatch):
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_stub("BV1stub00001"), _normal("BV1norm00001", "坏", fav_time=2)])]})
    monkeypatch.setattr(ingest, "ingest_url", lambda url, **kw: (_ for _ in ()).throw(_err("DOWNLOAD_FAILED", KEYERROR)))
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    return sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)


def test_unsaved_lives_in_its_own_file_not_overwritten_with_last_sync(vault, monkeypatch):
    out = _stub_run(monkeypatch)
    assert out["unsaved_saved"] is True and "已记下" in out["message"]
    kept = storage.read_json(sync.unsaved_path())["items"]
    assert set(kept) == {"BV1stub00001", "BV1norm00001"}
    # 旧版整份覆盖 last-sync.json（没有 unsaved 字段）：待办不受影响
    storage.write_json(favorites_root() / sync.LAST_SYNC, {"state": "done", "counts": {}})
    assert set(sync._load_unsaved()[0]) == {"BV1stub00001", "BV1norm00001"}
    assert sync.last_summary()["unsaved"] == 2


def favorites_root():
    from link_brain.sources.bilibili import favorites as bfav
    return bfav.sync_root()


def test_first_upgrade_takes_over_legacy_unsaved_field(vault, monkeypatch):
    root = favorites_root()
    root.mkdir(parents=True, exist_ok=True)
    storage.write_json(root / sync.LAST_SYNC, {"state": "done", "unsaved": {
        "BV1old000001": {"bvid": "BV1old000001", "source_id": "BV1old000001", "state": "unconfirmed", "first_seen": "x"}}})
    pend, status = sync._load_unsaved()
    assert status == "missing" and set(pend) == {"BV1old000001"}


def test_corrupt_unsaved_is_never_overwritten_and_not_promised(vault, monkeypatch):
    root = favorites_root()
    root.mkdir(parents=True, exist_ok=True)
    sync.unsaved_path().write_text("{broken", "utf-8")
    out = _stub_run(monkeypatch)
    assert sync.unsaved_path().read_text("utf-8") == "{broken", "读坏了的不拿这次的局部结果覆盖"
    assert out["ok"] is False and out["unsaved_saved"] is False and out["unsaved_store"] == "corrupt"
    assert "已记下" not in out["message"] and "读不出来" in out["message"] and "没记下" in out["message"]
    assert sync.last_summary()["unsaved_store"] == "corrupt"


def test_unsaved_write_failure_is_reported_not_promised(vault, monkeypatch):
    real = storage.write_json

    def flaky(path, data, *a, **k):
        if str(path).endswith(sync.UNSAVED_FILE):
            raise OSError(28, "No space left on device")
        return real(path, data, *a, **k)
    monkeypatch.setattr(storage, "write_json", flaky)
    out = _stub_run(monkeypatch)
    assert out["ok"] is False and out["code"] == "PENDING_NOT_SAVED"
    assert out["unsaved_saved"] is False and out["unsaved_store"] == "write_failed"
    assert "已记下" not in out["message"] and "没记下" in out["message"]


def test_early_stops_share_one_writer(vault, monkeypatch):
    """C4：开跑前停 / 扫描中停走同一个 _record_stop：沿用上次记录、换停止原因、清 settled、pid。"""
    out = _stub_run(monkeypatch)
    assert out["settled"] is True
    calls = []
    real = sync._record_stop
    monkeypatch.setattr(sync, "_record_stop", lambda *a, **k: calls.append(k["code"]) or real(*a, **k))
    sync._stop_before_start("2026-12-12T05:00:00+11:00", False, "MISSING_DEPENDENCY", "缺下载器")
    monkeypatch.setattr(favorites_mod(), "default_client", lambda: (type("C", (), {"close": lambda self: None})(), {"state": "logged_out"}))
    sync.run_sync(gap_s=0, log=lambda m: None)
    assert calls == ["MISSING_DEPENDENCY", "NOT_LOGGED_IN"]
    last = storage.read_json(favorites_root() / sync.LAST_SYNC)
    assert last["state"] == "stopped" and "settled" not in last and last["pid"] is None
    assert last["counts"]["failed"] == 1, "计数沿用上次记录"


def favorites_mod():
    from link_brain.sources.bilibili import favorites as bfav
    return bfav


# =========================================================================== B12：开页尝试计数新旧账本一条规则


def _lines(*rows: dict) -> None:
    p = actionlog.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), "utf-8")


def _r(ts: datetime, **kw) -> dict:
    return {"ts": ts.isoformat(timespec="seconds"), "action": "favorites", **kw}


def test_mixed_ledger_counts_legacy_reads_before_upgrade(monkeypatch):
    now = datetime.now().astimezone()
    _lines(_r(now - timedelta(hours=5), ok=True), _r(now - timedelta(hours=4), ok=True), _r(now - timedelta(hours=3), ok=True),
           _r(now - timedelta(hours=1), phase="attempt"), _r(now - timedelta(hours=1) + timedelta(minutes=1), phase="outcome", ok=True))
    assert favorites.reads_today(now) == 4, "旧组件读了 3 次 + 新组件 1 次（没有 admission 时也不能只数新格式）"
    last = accounts.tab_attempts(now - timedelta(hours=24))["favorites"]
    assert abs((last - (now - timedelta(hours=1))).total_seconds()) < 2, "最近一次用同一条规则（outcome 行不算开页）"


def test_old_python_with_new_reader_counts_both_rows(monkeypatch):
    """第二修复轮 N4：老行没有 operation_id，和新 attempt 没有可证明的同次关联 → 各算一次（宁多不少，不再按 30 分钟配对）。
    限频挡回来的 RATE_LIMITED 老行没开页，照旧不算。"""
    now = datetime.now().astimezone()
    _lines(_r(now - timedelta(hours=2), phase="attempt"), _r(now - timedelta(hours=2) + timedelta(minutes=3), ok=True),
           _r(now - timedelta(minutes=30), code="RATE_LIMITED"))
    assert favorites.reads_today(now) == 2
    # 回滚到旧读取组件之后（没有 attempt 了）的老格式行照算
    _lines(_r(now - timedelta(hours=6), phase="attempt"), _r(now - timedelta(hours=2), ok=True))
    assert favorites.reads_today(now) == 2


@pytest.mark.parametrize("entry", [{"day": None, "day_count": "abc"}, {"day_count": 2, "last_at": "not-a-time"}])
def test_unexplainable_admission_count_is_unknown_not_zero(monkeypatch, entry):
    now = datetime.now().astimezone()
    monkeypatch.setattr(accounts, "admission_info", lambda: {"status": "ok", "actions": {"favorites": entry}})
    assert favorites.reads_today(now) is None
    assert favorites.read_cap_reason(now) != ""


# =========================================================================== B10：手动同步的派生处理单独结算


def test_derived_facts_are_separate_and_honest():
    d = favorites._derived_facts(3, {"done": ["a"], "failed": [{"item_id": "b"}], "deferred": 1})
    assert d == {"step": "enrich", "total": 3, "done": 1, "failed": 1, "pending": 1, "complete": False}
    text = favorites._derived_text(d)
    assert "1 篇没做成" in text and "1 篇还没做" in text
    assert favorites._derived_text(favorites._derived_facts(2, {"done": ["a", "b"], "failed": []})) == ""
    err = favorites._derived_facts(2, {"error": "boom"})
    assert err["pending"] == 2 and err["complete"] is False and "没做成" in favorites._derived_text(err)
