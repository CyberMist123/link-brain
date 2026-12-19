"""S3（1212 去屎山）：B 站「发现记录」与「下载资格」分开。全部离线，入库 / 下载器都是替身。

反例来源：12-12 05:00 LinkBrainBiliSync 的 last-sync.json（只读取 BV 号和它在几个收藏夹里，收藏夹名已脱敏）：
下载队列 24 条 = 2 条正常列出 + 22 条 `_reconcile` 补的 ID 存根（listed=false）；20 条存根逐条报 yt-dlp
`KeyError('bvid')`，凑满连败、歇 3 次 × 10 分钟，以 DOWNLOADER_ERROR 收场，剩 2 条存根没轮到。
设计依据：astra-design.md §4.2、§8.5 / §8.4 中的 B 站反例。
"""
from __future__ import annotations

import pytest

from link_brain import storage
from link_brain.sources.bilibili import favorites, sync, ytdlp

# 12-12 真实 22 条存根的 BV → 所在收藏夹（脱敏：收藏夹名换成 F1…F9；两条在两个收藏夹里）
STUBS_1212 = {
    "BV1Vbss6oEwU": ["F1"], "BV1sh4y1A7Wd": ["F1"], "BV1UX1eYeE7N": ["F1"], "BV1du4y1b79x": ["F1", "F2"],
    "BV1ei421k7p8": ["F1"], "BV1u94y1V7Kz": ["F1"], "BV1HQ4y1p7jG": ["F1"], "BV11Z4y1w7bt": ["F1"],
    "BV1134y1h77Z": ["F1"], "BV1Wh411r7r1": ["F1"], "BV1Bb4y1r73j": ["F3"], "BV1sd4y1B7Mx": ["F4"],
    "BV1CT411f7Jc": ["F4"], "BV1Z8411s7Uq": ["F4"], "BV19P411E7wK": ["F4"], "BV1rK411o7a8": ["F4"],
    "BV1nd4y1u73b": ["F4"], "BV1gr4y1q7DA": ["F5", "F6"], "BV1gz411B7mC": ["F5"], "BV1Eu411o7LZ": ["F7"],
    "BV14p411o7uL": ["F8"], "BV1gP4y157Ba": ["F9"],
}
# 同一晚正常列出、排在队首的 2 条（真实那晚两条都是原站没了 = NOTE_GONE；这里一条没了、一条下成）
NORMAL_1212 = {"BV1aK41187p4": "F1", "BV1ps411h7XU": "F1"}
KEYERROR = ("下载器失败（yt-dlp 退出码 1）：ERROR: 1Vbss6oEwU: An extractor error has occurred. "
            "(caused by KeyError('bvid')); please report this issue on  https://github.com/yt-dlp/yt-dlp/issues")


def _normal(bvid, title="正常视频", fav_time=1, duration=300, page=1, invalid=False):
    return {"bvid": bvid, "id": 1, "kind": "video", "type": 2, "title": title, "fav_time": fav_time, "attr": 9 if invalid else 0,
            "invalid": invalid, "invalid_reason": "up_deleted" if invalid else None, "page_count": page,
            "upper_name": "UP", "duration": duration, "cover": "https://i0.hdslb.com/x.jpg"}


def _stub(bvid):
    return favorites._stub({"bvid": bvid, "id": 9, "kind": "video", "type": 2})


def _snap(fid, title, items, *, complete=True):
    return {"media_id": fid, "owner_mid": 1, "title": title, "complete": complete, "status": "complete" if complete else "partial",
            "fetched_at": "2026-12-12T05:02:00+11:00", "items": items}


def _snaps_1212():
    by_folder: dict[str, list] = {f"F{i}": [] for i in range(1, 10)}
    for n, (bv, title) in enumerate(NORMAL_1212.items()):
        by_folder[title].append(_normal(bv, f"正常 {n}", fav_time=1700000000 - n))
    for bv, fs in STUBS_1212.items():
        for f in fs:
            by_folder[f].append(_stub(bv))
    return [_snap(100 + i, f"F{i}", by_folder[f"F{i}"]) for i in range(1, 10)]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv(storage.ENV_VAULT, str(tmp_path / "vault"))
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / ".lbhome"))
    monkeypatch.setattr(ytdlp, "missing_tools", lambda: [])
    return tmp_path


def _wire(monkeypatch, snaps_ref: dict):
    """收藏夹列表 / 扫描用替身；snaps_ref["snaps"] 可在两次同步之间换掉（模拟下一晚的快照）。"""
    from link_brain import catalog
    from link_brain.sources.bilibili import login

    class Client:
        def get(self, url, params=None):   # 稍后再看：读到了、是空的（1219 起没读到会让整趟 ok=False，替身得真回一份）
            return type("Resp", (), {"status_code": 200, "json": lambda self: {"code": 0, "data": {"count": 0, "list": None}}})()

        def close(self):
            pass
    monkeypatch.setattr(favorites, "default_client", lambda: (Client(), {"state": "logged_in"}))
    monkeypatch.setattr(login, "my_mid", lambda client=None: 1)
    monkeypatch.setattr(favorites, "list_folders", lambda client, mid: {"status": "ok", "folders": [
        {"media_id": s["media_id"], "fid": s["media_id"], "owner_mid": 1, "title": s["title"], "private": False,
         "media_count": len(s["items"])} for s in snaps_ref["snaps"]]})

    def fake_folder(client, mid_, **kw):
        snap = next(s for s in snaps_ref["snaps"] if s["media_id"] == mid_)
        return {"snapshot": snap, "diff": None, "relations": None, "summary": {}, "prev_complete_at": None}
    monkeypatch.setattr(favorites, "sync_folder", fake_folder)
    monkeypatch.setattr(catalog, "ensure_fresh", lambda **k: None)


def saved_bili(source_id, *, video=True, file_bytes: int | None = 16):
    """替身入库在盘上留下的 B 站对象（修复轮 P2 N8：下载后是否已保存只问 storage.lookup，替身也得真落盘）。
    video=False → 清单里没有视频角色；file_bytes=None → 清单说下好了但文件不在；0 → 0 字节。"""
    obj = storage.object_dir("bilibili", source_id)
    v = obj / "raw" / "v0001"
    (v / "assets").mkdir(parents=True, exist_ok=True)
    storage.write_json(v / "source.json", {"source": "bilibili", "source_id": source_id, "note": {"title": source_id}})
    media = []
    if video:
        media.append({"role": "video", "download_status": "ok", "file": "raw/v0001/assets/video.mp4"})
        if file_bytes is not None:
            (v / "assets" / "video.mp4").write_bytes(b"\x00" * file_bytes)
    storage.write_json(v / "manifest.json", {"schema_version": 1, "version": 1, "media": media})
    storage.write_json(obj / "meta.json", {"current_version": 1, "versions": [1]})
    return {"item_id": "bili-" + source_id, "hit": False, "manifest": {"media": []}}


def saved_bili_url(url):
    """按下载地址（…/video/BV…[?p=N]）落盘，返回替身入库结果。"""
    bv, _, q = url.rsplit("/", 1)[1].partition("?p=")
    return saved_bili(bv if not q or q == "1" else f"{bv}_p{q}")


def _err(code, text):
    from link_brain import sources
    e = sources.SourceError(text)
    e.code = code
    return e


# ---- 反例 1：重放 12-12 ------------------------------------------------------------------------------------------------

def test_1212_replay_stubs_do_not_burn_the_failure_streak(vault, monkeypatch):
    from link_brain import ingest
    _wire(monkeypatch, {"snaps": _snaps_1212()})
    called = []

    def fake_ingest(url, **kw):
        bv = url.rsplit("/", 1)[1]
        called.append(bv)
        if bv in STUBS_1212:   # 旧行为：存根进了队列，yt-dlp 每条都报 KeyError('bvid')
            raise _err("DOWNLOAD_FAILED", KEYERROR)
        if bv == "BV1aK41187p4":
            raise _err("NOTE_GONE", "视频不存在、已删除或有地区限制")
        return saved_bili(bv)
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    slept = []
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=slept.append)

    assert sync.PAUSE_S not in slept, "存根不该凑出连败、触发 10 分钟等待"
    assert not set(called) & set(STUBS_1212), "所有来源都只有 ID 存根的不进正常下载队列"
    assert out["code"] != "DOWNLOADER_ERROR" and out["ok"] is True
    c = out["counts"]
    assert c["download"] == 2 and c["failed"] == 0 and c["downloaded"] == 1 and c["not_reached"] == 0
    assert c["unconfirmed"] == 22
    assert [r["bvid"] for r in out["buckets"]["invalid"]] == ["BV1aK41187p4"]   # 原站没了照旧归失效
    # 存根全部可对账：一条不少、来源收藏夹都在、不被当成失效
    unc = {r["bvid"]: r for r in out["buckets"]["unconfirmed"]}
    assert set(unc) == set(STUBS_1212)
    assert sorted(unc["BV1du4y1b79x"]["folders"]) == ["F1", "F2"] and sorted(unc["BV1gr4y1q7DA"]["folders"]) == ["F5", "F6"]
    assert not set(unc) & {r["bvid"] for r in out["buckets"]["invalid"]}
    # 保全待办落盘（last-sync.json 的 unsaved），带首次发现时间
    last = storage.read_json(favorites.sync_root() / sync.LAST_SYNC)
    pend = last["unsaved"]
    assert {k for k, v in pend.items() if v["state"] == "unconfirmed"} == set(STUBS_1212)
    assert all(v["first_seen"] and v["present"] for v in pend.values())
    assert "22" in out["message"]
    s = sync.last_summary()
    assert s["unconfirmed"] == 22 and s["failed"] == 0


# ---- 反例 2：跨收藏夹「先存根后正常」顺序互换 -----------------------------------------------------------------------------

@pytest.mark.parametrize("stub_first", [True, False])
def test_cross_folder_stub_and_normal_merge_is_order_independent(stub_first):
    bv = "BV1xx411c7mD"
    a = _snap(1, "A", [_stub(bv)])
    b = _snap(2, "B", [_normal(bv, "可靠条目", fav_time=1700000123, duration=200)])
    pl = sync.plan([a, b] if stub_first else [b, a])
    dl = pl["buckets"]["download"]
    assert [r["bvid"] for r in dl] == [bv] and not pl["buckets"].get("unconfirmed")
    r = dl[0]
    assert r["listed"] is True and r["title"] == "可靠条目" and r["fav_time"] == 1700000123 and r["duration"] == 200
    assert r["page_count"] == 1 and r["cover"]
    assert sorted(r["folders"]) == ["A", "B"]


@pytest.mark.parametrize("stub_first", [True, False])
def test_stub_merged_with_invalid_listing_goes_invalid(stub_first):
    bv = "BV1xx411c7mE"
    a = _snap(1, "A", [_stub(bv)])
    b = _snap(2, "B", [_normal(bv, "已失效视频", invalid=True)])
    pl = sync.plan([a, b] if stub_first else [b, a])
    assert [r["bvid"] for r in pl["buckets"]["invalid"]] == [bv]
    assert not pl["buckets"]["download"] and not pl["buckets"]["unconfirmed"]


def test_stub_only_sorting_respects_user_decisions():
    """存根也尊重已有决定：在库 = hit；回收站 = trashed；屏蔽 = denied。"""
    snaps = [_snap(1, "A", [_stub("BV1hit"), _stub("BV1trash"), _stub("BV1deny"), _stub("BV1new")])]
    pl = sync.plan(snaps, in_library=lambda s: s == "BV1hit", trashed=lambda s: s == "BV1trash", deny={"BV1deny"})
    b = pl["buckets"]
    assert [r["bvid"] for r in b["hit"]] == ["BV1hit"]
    assert [r["bvid"] for r in b["trashed"]] == ["BV1trash"]
    assert [r["bvid"] for r in b["denied"]] == ["BV1deny"]
    assert [r["bvid"] for r in b["unconfirmed"]] == ["BV1new"] and b["unconfirmed"][0]["reason"]
    assert pl["counts"]["unconfirmed"] == 1


# ---- 反例 3：正常列出的 BV 发生同样的 KeyError，必须照旧算真失败 ------------------------------------------------------------

def test_listed_items_with_same_keyerror_still_fail_and_count_streak(vault, monkeypatch):
    from link_brain import ingest
    listed = [_normal(f"BV1fail{i:05d}", f"会坏 {i}", fav_time=1800000000 - i) for i in range(sync.FAIL_STREAK + 1)]
    snaps = _snaps_1212()
    snaps[0]["items"] = listed + snaps[0]["items"]
    _wire(monkeypatch, {"snaps": snaps})

    def fake_ingest(url, **kw):
        bv = url.rsplit("/", 1)[1]
        if bv.startswith("BV1fail"):
            raise _err("DOWNLOAD_FAILED", KEYERROR)
        return saved_bili(bv)
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    slept = []
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=slept.append)
    assert slept.count(sync.PAUSE_S) == 1, "正常候选的真实连败机制保留"
    assert out["ok"] is False and out["code"] == "SYNC_FAILED"
    assert {r["bvid"] for r in out["buckets"]["failed"]} == {r["bvid"] for r in listed}
    assert all("KeyError" in r["reason"] for r in out["buckets"]["failed"])
    assert out["counts"]["unconfirmed"] == 22
    pend = storage.read_json(favorites.sync_root() / sync.LAST_SYNC)["unsaved"]
    assert {k for k, v in pend.items() if v["state"] == "failed"} == {r["bvid"] for r in listed}
    assert all("KeyError" in pend[r["bvid"]]["reason"] for r in listed)


def test_listed_keyerror_streak_still_stops_with_downloader_error(vault, monkeypatch):
    from link_brain import ingest
    n = sync.FAIL_STREAK * (sync.MAX_PAUSES + 1) + 2
    listed = [_normal(f"BV1bad{i:06d}", f"坏 {i}", fav_time=1800000000 - i) for i in range(n)]
    snaps = _snaps_1212()
    snaps[0]["items"] = listed + snaps[0]["items"]
    _wire(monkeypatch, {"snaps": snaps})
    monkeypatch.setattr(ingest, "ingest_url", lambda url, **kw: (_ for _ in ()).throw(_err("DOWNLOAD_FAILED", KEYERROR)))
    slept = []
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=slept.append)
    assert slept.count(sync.PAUSE_S) == sync.MAX_PAUSES
    assert out["ok"] is False and out["code"] == "DOWNLOADER_ERROR"
    assert out["counts"]["failed"] + out["counts"]["not_reached"] == n + len(NORMAL_1212)   # 正常列出的 2 条也一样坏
    assert out["counts"]["unconfirmed"] == 22
    pend = storage.read_json(favorites.sync_root() / sync.LAST_SYNC)["unsaved"]
    states = {}
    for v in pend.values():
        states[v["state"]] = states.get(v["state"], 0) + 1
    assert states == {"failed": out["counts"]["failed"], "not_reached": out["counts"]["not_reached"], "unconfirmed": 22}


# ---- 保全待办跨晚保留；变成正常条目自动恢复资格 ---------------------------------------------------------------------------

def test_unsaved_survives_a_snapshot_that_lost_the_stubs_and_recovers_when_listed(vault, monkeypatch):
    from link_brain import ingest, index as index_mod
    ref = {"snaps": [_snap(1, "A", [_stub("BV1stub00001"), _normal("BV1norm00001", "坏一次", fav_time=5)])]}
    _wire(monkeypatch, ref)
    mode = {"fail": True}
    called = []

    def fake_ingest(url, **kw):
        bv = url.rsplit("/", 1)[1]
        called.append(bv)
        if mode["fail"]:
            raise _err("DOWNLOAD_FAILED", KEYERROR)
        return saved_bili(bv)
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)

    # 第 1 晚：存根待确认，正常条目真失败
    out1 = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    p1 = out1["unsaved"]
    assert p1["BV1stub00001"]["state"] == "unconfirmed" and p1["BV1norm00001"]["state"] == "failed"
    first_seen = p1["BV1stub00001"]["first_seen"]

    # 第 2 晚：全部 id 接口没对上，快照只剩另一条（存根和失败那条都不在这次的快照里）
    ref["snaps"] = [_snap(1, "A", [_normal("BV1other0001", "别的", fav_time=9)], complete=False)]
    mode["fail"] = False
    out2 = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    p2 = out2["unsaved"]
    assert set(p2) == {"BV1stub00001", "BV1norm00001"}, "最新快照没有 ≠ 已保全：保全待办不能丢"
    assert p2["BV1stub00001"]["state"] == "unconfirmed" and p2["BV1stub00001"]["present"] is False
    assert p2["BV1stub00001"]["first_seen"] == first_seen
    assert p2["BV1norm00001"]["state"] == "failed"
    assert storage.read_json(favorites.sync_root() / sync.LAST_SYNC)["unsaved"].keys() == p2.keys()
    assert out2["counts"]["unconfirmed"] == 1

    # 第 3 晚：存根成了正常条目 → 自动恢复资格、下好；失败那条已在库 → 待办消掉
    ref["snaps"] = [_snap(1, "A", [_normal("BV1stub00001", "回来了", fav_time=7), _normal("BV1norm00001", "坏一次", fav_time=5)])]
    from link_brain import domain
    real_lookup = storage.lookup   # 修复轮 P（A3）：在库 = 视频主体已保存（storage.lookup），不再是「索引有这行」
    monkeypatch.setattr(storage, "lookup", lambda conn, src, sid: domain.Lookup(domain.Presence.IN_LIBRARY)
                        if sid == "BV1norm00001" else real_lookup(conn, src, sid))
    called.clear()
    out3 = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert called == ["BV1stub00001"]
    assert out3["unsaved"] == {} and out3["counts"]["unconfirmed"] == 0
    assert storage.read_json(favorites.sync_root() / sync.LAST_SYNC)["unsaved"] == {}


def test_unsaved_dropped_only_when_every_folder_relation_is_inactive(vault, monkeypatch):
    """用户在完整扫描里取消了收藏（关系表全部 active=false）才不再追；关系表行本身不删。"""
    from link_brain import ingest
    ref = {"snaps": [_snap(1, "A", [_stub("BV1gone00001"), _stub("BV1keep00001")])]}
    _wire(monkeypatch, ref)
    monkeypatch.setattr(ingest, "ingest_url", lambda url, **kw: pytest.fail("存根不该下载"))
    sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    rel = {"1:1:BV1gone00001": {"bvid": "BV1gone00001", "active": False}, "1:1:BV1keep00001": {"bvid": "BV1keep00001", "active": True}}
    monkeypatch.setattr(favorites, "load_relations", lambda: rel)
    ref["snaps"] = [_snap(1, "A", [])]
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert set(out["unsaved"]) == {"BV1keep00001"}


# ---- 逐项记录：中断 ------------------------------------------------------------------------------------------------------

def test_killed_midway_leaves_queued_items_as_interrupted(vault, monkeypatch):
    from link_brain import ingest
    items = [_normal(f"BV1kill0000{i}", str(i), fav_time=10 - i) for i in range(3)]
    ref = {"snaps": [_snap(1, "A", items)]}
    _wire(monkeypatch, ref)

    def fake_ingest(url, **kw):
        bv = url.rsplit("/", 1)[1]
        if bv == "BV1kill00001":
            raise KeyboardInterrupt   # 点「停止」/ 关机：进程没机会收尾
        return saved_bili(bv)
    monkeypatch.setattr(ingest, "ingest_url", fake_ingest)
    monkeypatch.setattr(ingest, "after_commit", lambda *a, **k: None)
    with pytest.raises(KeyboardInterrupt):
        sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    last = storage.read_json(favorites.sync_root() / sync.LAST_SYNC)
    assert last["state"] == "running"
    assert {k: v["state"] for k, v in last["unsaved"].items()} == {"BV1kill00001": "queued", "BV1kill00002": "queued"}
    last["pid"] = 999999991   # 进程已经没了
    last["pid_created"] = None
    storage.write_json(favorites.sync_root() / sync.LAST_SYNC, last)
    monkeypatch.setattr(storage, "pid_state", lambda pid: "dead")
    s = sync.last_summary()
    assert s["state"] == "interrupted" and s["interrupted"] == 2
    # 下一晚这两条不在快照里（比如收藏夹没扫全）：保留未完成身份 = interrupted
    ref["snaps"] = [_snap(1, "A", [], complete=False)]
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert {k: v["state"] for k, v in out["unsaved"].items()} == {"BV1kill00001": "interrupted", "BV1kill00002": "interrupted"}


# ---- §5.4 末段：历史 xhs-BV… 记录，只在本地能唯一映射到一个 B 站对象时给出正确 ID ---------------------------------------------

def test_misattributed_item_id_maps_only_unique_local_bili_objects(monkeypatch):
    from link_brain import index as index_mod
    from link_brain.sources import bilibili as bili
    have = {("bilibili", "BV1Vbss6oEwU"), ("bilibili", "BV1ps411h7XU_p2"), ("bilibili", "BV1both00001"), ("xiaohongshu", "BV1both00001")}
    monkeypatch.setattr(index_mod, "find_object", lambda conn, src, sid: {} if (src, sid) in have else None)
    assert bili.misattributed_item_id(None, "xhs-BV1Vbss6oEwU") == "bili-BV1Vbss6oEwU"
    assert bili.misattributed_item_id(None, "xhs-BV1ps411h7XU_p2") == "bili-BV1ps411h7XU_p2"
    assert bili.misattributed_item_id(None, "xhs-BV1both00001") is None, "两边都有：不能唯一判断"
    assert bili.misattributed_item_id(None, "xhs-BV1sh4y1A7Wd") is None, "本地没有这个 B 站对象：保留诊断证据"
    assert bili.misattributed_item_id(None, "xhs-6512abcdef0123456789abcd") is None
    assert bili.misattributed_item_id(None, "bili-BV1Vbss6oEwU") is None
    assert bili.misattributed_item_id(None, "nonsense") is None


def test_settled_marker_and_failure_code_for_downstream(vault, monkeypatch):
    """正常结算（即使有下载失败）才带 settled=True；失败条目在保全待办里带故障码，供 S7 登记 problems。"""
    from link_brain import ingest
    _wire(monkeypatch, {"snaps": [_snap(1, "A", [_normal("BV1code00001", "坏", fav_time=2), _stub("BV1stub00009")])]})
    monkeypatch.setattr(ingest, "ingest_url", lambda url, **kw: (_ for _ in ()).throw(_err("DOWNLOAD_FAILED", KEYERROR)))
    out = sync.run_sync(gap_s=0, log=lambda m: None, sleep=lambda s: None)
    assert out["settled"] is True and out["ok"] is False
    assert out["unsaved"]["BV1code00001"]["code"] == "DOWNLOAD_FAILED"
    from link_brain.sources.bilibili import login
    monkeypatch.setattr(favorites, "default_client", lambda: (type("C", (), {"close": lambda self: None})(), {"state": "logged_out"}))
    early = sync.run_sync(gap_s=0, log=lambda m: None)
    assert "settled" not in early and early["code"] == "NOT_LOGGED_IN"
    last = storage.read_json(favorites.sync_root() / sync.LAST_SYNC)
    assert set(last["unsaved"]) == {"BV1code00001", "BV1stub00009"}, "早停保留上次的保全待办"
    assert "settled" not in last, "早停沿用上次记录时不能把上次的结算标记带过来"


def test_run_exposes_settled_to_cli(vault, monkeypatch, capsys):
    import argparse
    monkeypatch.setattr(sync, "run_sync", lambda **kw: {"ok": False, "code": "SYNC_FAILED", "message": "m", "settled": True,
                                                      "buckets": {"failed": [{"bvid": "BV1x"}]}, "unsaved": {"BV1x": {}}})
    args = argparse.Namespace()
    assert sync.run(args) != 0 and args.bili_settled is True
    assert '"unsaved"' not in capsys.readouterr().out
    monkeypatch.setattr(sync, "run_sync", lambda **kw: {"ok": False, "code": "NOT_LOGGED_IN", "message": "m"})
    args = argparse.Namespace()
    sync.run(args)
    assert args.bili_settled is False
