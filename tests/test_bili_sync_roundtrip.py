"""B 站收藏连续同步三轮（issue #99）：同一个临时库连跑多趟，核对去重、漏抓恢复、收藏夹归属和待选记录。全部离线、全是合成数据。

怎么搭的：
- 假的只有三样：B 站接口（`World`，一个带 `.get()` 的假客户端，经 `login.http_client` 接进去）、下载器（`Downloader` 顶替
  `ytdlp.run`，往真的临时目录写合成文件）、时钟（`Clock`，顶替 sync / favorites / toview 里的 datetime，`run_sync(sleep=)` 也走它）。
- 被测的都是真的：`login.status` / `my_mid`、`favorites.list_folders` / `sync_folder`（快照、上次完整快照、关系表）、
  `toview.sync_toview`、`sync.plan` / `run_sync` / `run_choose` / `publish_pending`、`ingest.ingest_url`（验真、入库、索引）、目录重建。
- 每一趟跑完，核对用的状态全部重新从盘上读（`_disk()`：新开索引连接、重读 JSON），不拿上一趟留在内存里的东西。

用例分两类：
- `test_three_rounds_same_vault` 和 `test_small_folder_...`：现在就成立的行为（含受 6 小时快照缓存、失败后歇 10 分钟约束的场景）。
- `test_defect_*`：查出来的真实缺陷的最小复现（1219 全部修好）。说明里的「源码 / 修法建议」是修之前写的，留着当根因记录。
- `test_fix_*`：修的时候补的边界——哪些情况**不能**解除归属、结果怎么传给命令行 / 问题面板 / 目录。

跑法：python -m pytest tests/test_bili_sync_roundtrip.py -q
"""
from __future__ import annotations

import json
import re
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from link_brain import index as index_mod, storage
from link_brain.sources import bilibili as bili
from link_brain.sources.bilibili import favorites, login, sync, toview, ytdlp

MID = 4242                      # 合成账号
MUSIC, STUDY = 101, 102         # 合成收藏夹 id
BV_SHARED, BV_FAIL, BV_PLAIN = "BV1shared001", "BV1failed002", "BV1plain0003"
BV_PICK, BV_LONG, BV_NEW = "BV1pick6p004", "BV1long2h005", "BV1newone006"
BV_L3, BV_M9, BV_TWO = "BV1long3p007", "BV1nine9p008", "BV1twopart09"
SRT = "1\n00:00:01,000 --> 00:00:02,500\n合成字幕\n\n"
XML = '<?xml version="1.0" encoding="UTF-8"?><i><d p="1.2,1,25,16777215,0,0,0,0">合成弹幕</d></i>'
TIMEOUT_TAIL = "ERROR: unable to download video data: The read operation timed out"
_DL_URL_RE = re.compile(r"/video/(BV[0-9A-Za-z]{10})/?(?:\?p=(\d+))?")


# ---- 假 B 站 --------------------------------------------------------------------------------------------------------

def _aid(bvid: str) -> int:
    return zlib.crc32(bvid.encode()) % 10**8 + 1


def _media(bvid, title, duration, *, page=1, fav_time=1):
    """收藏夹分页接口里的一条。"""
    return {"id": _aid(bvid), "type": 2, "title": title, "bvid": bvid, "attr": 0, "page": page, "duration": duration,
            "fav_time": fav_time, "pubtime": 1700000000, "upper": {"mid": 7, "name": "合成UP"},
            "cover": "https://i0.hdslb.com/bfs/archive/synthetic.jpg", "ugc": {"first_cid": 1}}


def _later(bvid, title, duration, *, videos=1, add_at=1):
    """稍后再看接口里的一条。"""
    return {"aid": _aid(bvid), "bvid": bvid, "title": title, "videos": videos, "duration": duration, "state": 0, "add_at": add_at,
            "owner": {"mid": 7, "name": "合成UP"}, "cid": 1, "pubdate": 1700000000,
            "pic": "https://i0.hdslb.com/bfs/archive/synthetic.jpg"}


class Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        return self._body


class World:
    """假 B 站：nav / 收藏夹列表 / 分页 / 全部 id / 稍后再看。别的地址一律报错（测试里不该有别的请求）。"""

    def __init__(self):
        self.folders: dict[int, dict] = {}
        self.later: list[dict] = []
        self.page_error: set[int] = set()        # 这些收藏夹的分页接口回 HTTP 500
        self.truncate: dict[int, int] = {}       # 收藏夹 → 分页和全部 id 接口都只给前 n 条，media_count 照旧报全数
        self.hide: dict[int, set[str]] = {}      # 收藏夹 → 分页列表不给的 BV（全部 id 接口照给）
        self.later_truncate: int | None = None   # 稍后再看只给前 n 条，count 照旧报全数

    def set_folder(self, media_id, title, medias):
        self.folders[media_id] = {"title": title, "medias": list(medias)}

    def _visible(self, media_id):
        medias = self.folders[media_id]["medias"]
        return medias[: self.truncate[media_id]] if media_id in self.truncate else medias

    def get(self, url, params=None):
        params = dict(params or {})
        if url == login.NAV_API:
            return Resp({"code": 0, "data": {"isLogin": True, "mid": MID, "vipStatus": 0}})
        if url == favorites.FOLDERS_URL:
            rows = [{"id": mid, "fid": mid // 100, "mid": MID, "title": f["title"], "attr": 2, "media_count": len(f["medias"])}
                    for mid, f in self.folders.items()]
            return Resp({"code": 0, "data": {"count": len(rows), "list": rows}})
        if url == favorites.RESOURCE_URL:
            mid = int(params["media_id"])
            if mid in self.page_error:
                return Resp({}, status=500)
            f = self.folders[mid]
            medias = [m for m in self._visible(mid) if m["bvid"] not in self.hide.get(mid, ())]
            pn, ps = int(params["pn"]), int(params["ps"])
            info = {"id": mid, "fid": mid // 100, "mid": MID, "title": f["title"], "attr": 2, "media_count": len(f["medias"]),
                    "upper": {"mid": MID}}
            return Resp({"code": 0, "data": {"info": info, "medias": medias[(pn - 1) * ps: pn * ps], "has_more": pn * ps < len(medias)}})
        if url == favorites.IDS_URL:
            return Resp({"code": 0, "data": [{"id": m["id"], "type": 2, "bvid": m["bvid"]} for m in self._visible(int(params["media_id"]))]})
        if url == toview.TOVIEW_URL:
            lst = self.later if self.later_truncate is None else self.later[: self.later_truncate]
            return Resp({"code": 0, "data": {"count": len(self.later), "list": lst}})
        raise AssertionError(f"测试里不该请求 {url}")

    def close(self):
        pass


class Downloader:
    """假 yt-dlp（顶替 ytdlp.run）：成功就往真的临时目录写视频 / 字幕 / 弹幕 / info.json；`failing` 里的 BV 回下载失败。"""

    def __init__(self):
        self.calls: list[tuple[str, int]] = []   # 实际下载调用：(BV, 第几 P)
        self.failing: dict[str, str] = {}        # BV → 下载器报错的最后一行

    def run(self, url, *, log=lambda m: None, timeout_s=None, use_cookies=True):
        m = _DL_URL_RE.search(url)
        bv, page = m[1], int(m[2] or 1)
        self.calls.append((bv, page))
        d = ytdlp.new_tmp_dir()
        res = {"dir": d, "exit_code": 0, "argv": ["yt-dlp", url], "cookies_used": use_cookies, "stderr_tail": "",
               "duration_s": 0.1, "need_login_subtitle": False, "stdout_tail": ""}
        if bv in self.failing:
            res.update(exit_code=1, stderr_tail=self.failing[bv])
        else:
            stem = bv[2:] + (f"_p{page}" if page > 1 else "")
            (d / f"{stem}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048 + url.encode())
            (d / f"{stem}.zh-CN.srt").write_text(SRT, encoding="utf-8")
            (d / f"{stem}.danmaku.xml").write_text(XML, encoding="utf-8")
            info = {"id": stem, "title": f"合成视频 {bv}" + (f" p{page:02d} 第{page}段" if page > 1 else ""), "description": "合成简介",
                    "uploader": "合成UP", "uploader_id": "7", "upload_date": "20260101", "timestamp": 1767225600, "duration": 120,
                    "tags": ["合成"], "webpage_url": url}
            (d / f"{stem}.info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        res.update(ytdlp.collect_files(d))
        return res


class Clock:
    """模拟时钟：同步代码里的 datetime.now() 和 run_sync 的 sleep 都走它。"""

    def __init__(self, start):
        self.now = start
        self.slept: list[float] = []

    def advance(self, **kw):
        self.now += timedelta(**kw)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def env(tmp_path, monkeypatch):
    world, dl = World(), Downloader()
    clock = Clock(datetime(2026, 11, 2, 9, 0, tzinfo=timezone(timedelta(hours=11))))

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz) if tz else clock.now.astimezone().replace(tzinfo=None)

    for mod in (sync, favorites, toview):
        monkeypatch.setattr(mod, "datetime", FakeDatetime)
    # 翻页 / 重试之间的歇息 run_sync 没把 sleep 传给 favorites.sync_folder（走真的 time.sleep），这里只把间隔调成 0，不换逻辑
    monkeypatch.setattr(sync, "PAGE_GAP_S", 0)
    monkeypatch.setattr(favorites, "RETRY_GAP_S", 0)
    monkeypatch.setattr(login, "has_cookies", lambda: True)             # 假登录：有 cookie 文件
    monkeypatch.setattr(login, "http_client", lambda **k: world)        # 带 Cookie 的客户端 = 假 B 站
    monkeypatch.setattr(ytdlp, "missing_tools", lambda: [])
    monkeypatch.setattr(ytdlp, "ffmpeg_ok", lambda: True)
    monkeypatch.setattr(ytdlp, "version", lambda: "0.test")
    monkeypatch.setattr(ytdlp, "run", dl.run)
    monkeypatch.setattr(ytdlp, "probe_video", lambda path: {"ok": True, "duration_sec": 120.0, "width": 1280, "height": 720,
                                                            "vcodec": "h264", "acodec": "aac", "has_audio": True, "error": None})
    (tmp_path / "vault").mkdir()
    return SimpleNamespace(world=world, dl=dl, clock=clock)


# ---- 跑一趟 / 重新读盘 ----------------------------------------------------------------------------------------------

def _read_json(path):
    try:
        return storage.read_json(path)
    except (OSError, ValueError):
        return None


def _disk() -> SimpleNamespace:
    """核对用的状态全部重新从盘上读：索引库（新连接）、关系表、选择表、待选页数据、last-sync.json、待选清单、目录数据。"""
    root = favorites.sync_root()
    conn = index_mod.connect()
    try:
        library = sorted(r["source_id"] for r in conn.execute("select source_id from objects where source = 'bilibili'"))
    finally:
        conn.close()
    catalog = _read_json(storage.archive_root(storage.vault_root()) / "catalog-data.json") or {}
    note = sync.pending_note_path()
    return SimpleNamespace(
        library=library,
        archived={sid for sid in library if (storage.object_dir("bilibili", sid) / "meta.json").is_file()},
        relations={k: bool(v.get("active")) for k, v in favorites.load_relations().items()},
        albums=bili.note_albums(),
        choices=_read_json(root / "choices.json"),
        pending={r["bvid"]: r for r in (_read_json(root / sync.PENDING_DATA) or {}).get("items", [])},
        last=_read_json(root / sync.LAST_SYNC) or {},
        note=note.read_text(encoding="utf-8") if note.is_file() else "",
        catalog_albums={it["id"]: it.get("albums") for it in catalog.get("items", [])},
        scans={p.name: _read_json(p) for p in sorted((root / "folders").glob("*.json"))} if (root / "folders").is_dir() else {},
    )


def _run(env) -> SimpleNamespace:
    """跑一趟真的 run_sync。回 {out, calls（这一趟的下载调用）, slept（这一趟歇了多久）, folders（标题 → 这一趟的收藏夹行）, disk}。"""
    c0, s0 = len(env.dl.calls), len(env.clock.slept)
    out = sync.run_sync(gap_s=0, folder_gap_s=0, min_free_gb=0, log=lambda m: None, sleep=env.clock.sleep)
    return SimpleNamespace(out=out, calls=env.dl.calls[c0:], slept=env.clock.slept[s0:],
                           folders={f["title"]: f for f in out["folders"]}, disk=_disk())


def _rel(media_id, bvid) -> str:
    return favorites.relation_key(MID, media_id, bvid)


def _choose(**kw):
    """用户在「挑要下的视频」页点了「下载」/「删除」：走真的 run_choose（写 choices.json、重出待选页数据）。"""
    assert sync.run_choose(SimpleNamespace(allow=kw.get("allow"), deny=kw.get("deny"), undo=kw.get("undo"), max_duration=None)) == 0


def _pending_view(disk) -> dict:
    return {bv: (r["kind"], r["chosen"], r["done"]) for bv, r in disk.pending.items()}


# ---- 三轮连续同步（现在就成立的行为）--------------------------------------------------------------------------------

def test_three_rounds_same_vault(env):
    world, dl, clock = env.world, env.dl, env.clock

    # ===== 第一轮：同一个 BV 在两个收藏夹 + 稍后再看；一条可重试的下载失败；一条等用户选的多 P =====
    world.set_folder(MUSIC, "音乐", [_media(BV_SHARED, "共享短片", 300, fav_time=300), _media(BV_FAIL, "先失败后恢复", 200, fav_time=200)])
    world.set_folder(STUDY, "学习", [_media(BV_SHARED, "共享短片", 300, fav_time=290), _media(BV_PICK, "六P课程", 1800, page=6, fav_time=150),
                                     _media(BV_PLAIN, "普通短片", 240, fav_time=100)])
    world.later = [_later(BV_SHARED, "共享短片", 300, add_at=280)]
    dl.failing[BV_FAIL] = TIMEOUT_TAIL
    r1 = _run(env)
    assert r1.out["bv_total"] == 4                                                  # 6 条收藏记录去重成 4 个 BV
    assert r1.calls == [(BV_SHARED, 1), (BV_FAIL, 1), (BV_PLAIN, 1)]                # 共享的只下一次；多 P 没人选，不下
    assert r1.disk.library == sorted([BV_SHARED, BV_PLAIN]) and r1.disk.archived == set(r1.disk.library)
    assert (r1.out["ok"], r1.out["code"]) == (False, "SYNC_FAILED")
    assert [(r["bvid"], "网络不通或超时" in r["reason"]) for r in r1.disk.last["buckets"]["failed"]] == [(BV_FAIL, True)]
    assert r1.disk.last["counts"]["downloaded"] == 2 and r1.disk.last["counts"]["failed"] == 1 and r1.disk.last["counts"]["multi_p"] == 1
    # 冷却：断网 / 超时类失败后，同一趟里下一条之前先歇 PAUSE_S（模拟时钟被推进 10 分钟），歇完接着下
    assert r1.slept == [sync.PAUSE_S]
    # 归属：6 条收藏关系全在、全有效；共享的那条三个专辑都记
    assert r1.disk.relations == {_rel(MUSIC, BV_SHARED): True, _rel(MUSIC, BV_FAIL): True, _rel(STUDY, BV_SHARED): True,
                                 _rel(STUDY, BV_PICK): True, _rel(STUDY, BV_PLAIN): True, _rel(toview.TOVIEW_ID, BV_SHARED): True}
    assert r1.disk.albums[BV_SHARED] == ["音乐", "学习", "稍后再看"]
    assert r1.disk.catalog_albums[f"bili-{BV_SHARED}"] == ["音乐", "学习", "稍后再看"]
    # 待选：只有那条 6 P，没点过「下载」、一 P 都没下
    assert _pending_view(r1.disk) == {BV_PICK: ("multi", False, 0)}
    assert r1.disk.choices is None and "有 1 个视频" in r1.disk.note

    # ===== 第二轮（1 小时后）：调归属、失败的恢复、用户在挑选页选定多 P =====
    clock.advance(hours=1)
    # 音乐：共享短片取消收藏，普通短片挪进来，新收一条两小时的（3 条，总数变了）；学习：普通短片挪走、换进一条新的（还是 3 条，总数没变）
    world.set_folder(MUSIC, "音乐", [_media(BV_LONG, "两小时讲座", 7200, fav_time=400), _media(BV_PLAIN, "普通短片", 240, fav_time=390),
                                     _media(BV_FAIL, "先失败后恢复", 200, fav_time=200)])
    world.set_folder(STUDY, "学习", [_media(BV_NEW, "新换入短片", 180, fav_time=410), _media(BV_SHARED, "共享短片", 300, fav_time=290),
                                     _media(BV_PICK, "六P课程", 1800, page=6, fav_time=150)])
    dl.failing.clear()
    _choose(allow=[BV_PICK])
    picked = _disk()
    assert set(picked.choices["allow"]) == {BV_PICK} and picked.pending[BV_PICK]["chosen"] is True   # 选择已落盘，待选页跟着变
    r2 = _run(env)
    # 已存的不重下；失败的追回来；选定的多 P 按每 P 一条下
    assert r2.calls == [(BV_FAIL, 1)] + [(BV_PICK, p) for p in range(1, 7)]
    assert r2.slept == []                                                           # 上一趟的失败不带跨趟的冷却，直接重试
    assert r2.out["ok"] is True and r2.out["counts"]["downloaded"] == 7 and r2.out["counts"]["hit"] == 2
    assert r2.disk.library == sorted([BV_SHARED, BV_PLAIN, BV_FAIL, BV_PICK] + [f"{BV_PICK}_p{p}" for p in range(2, 7)])
    # 归属（总数变了的收藏夹当场重扫）：共享短片在「音乐」里的关系解除，另两处还在；普通短片进了「音乐」
    assert r2.folders["音乐"]["reused"] is False
    assert r2.disk.relations[_rel(MUSIC, BV_SHARED)] is False and r2.disk.albums[BV_SHARED] == ["学习", "稍后再看"]
    assert r2.disk.relations[_rel(MUSIC, BV_PLAIN)] is True and r2.disk.catalog_albums[f"bili-{BV_SHARED}"] == ["学习", "稍后再看"]
    # 缓存约束：「学习」总数没变、上次完整快照不到 RESCAN_HOURS → 直接复用不重扫。所以换进来的新视频这一趟看不到（没下、没关系），
    # 挪走的那条在「学习」里的关系也还挂着
    assert r2.folders["学习"]["reused"] is True
    assert BV_NEW not in r2.disk.library and _rel(STUDY, BV_NEW) not in r2.disk.relations
    assert r2.disk.relations[_rel(STUDY, BV_PLAIN)] is True
    # 待选：新收的两小时讲座等用户挑；选定的 6 P 记着「点过下载、6 P 都在库」
    assert _pending_view(r2.disk) == {BV_LONG: ("long", False, 0), BV_PICK: ("multi", True, 6)}

    # ----- 第二轮续（再过 6 小时 05 分，缓存过期）：换进来的补上，挪走的归属解除，本地归档不删 -----
    clock.advance(hours=6, minutes=5)
    r2b = _run(env)
    assert r2b.folders["学习"]["reused"] is False and r2b.calls == [(BV_NEW, 1)]
    assert r2b.disk.relations[_rel(STUDY, BV_PLAIN)] is False and r2b.disk.albums[BV_PLAIN] == ["音乐"]
    assert BV_PLAIN in r2b.disk.archived and len(r2b.disk.library) == 10

    # ===== 第三轮（7 小时后）：列表暂时只回来一部分 =====
    clock.advance(hours=7)
    before = r2b.disk
    world.page_error.add(MUSIC)        # 「音乐」分页接口 HTTP 500（重试一次还是 500）
    world.truncate[STUDY] = 1          # 「学习」说有 3 条，分页和全部 id 接口都只给 1 条
    world.later_truncate = 0           # 稍后再看说有 1 条，一条没给
    r3 = _run(env)
    assert {t: (f["status"], f["complete"]) for t, f in r3.folders.items()} == {
        "音乐": ("error", False), "学习": ("partial", False), "稍后再看": ("partial", False)}
    assert r3.calls == []                                                           # 没读全不触发任何下载
    assert r3.disk.library == before.library and r3.disk.archived == set(before.library)    # 本地归档一条没少
    assert r3.disk.relations == before.relations and r3.disk.albums == before.albums        # 归属不因为没读全被解除
    assert r3.disk.choices == before.choices                                        # 用户的选择还在
    # 没读全的那次扫描不覆盖「上次完整快照」
    assert r3.disk.scans[f"{MID}-{MUSIC}.last-complete.json"]["complete"] is True
    assert len(r3.disk.scans[f"{MID}-{STUDY}.last-complete.json"]["items"]) == 3

    # ----- 第三轮续（半小时后，列表恢复完整）-----
    clock.advance(minutes=30)
    world.page_error.clear()
    world.truncate.clear()
    world.later_truncate = None
    r3b = _run(env)
    assert all(f["complete"] for f in r3b.folders.values()) and r3b.folders["音乐"]["reused"] is False
    assert r3b.calls == [] and r3b.out["counts"]["downloaded"] == 0 and r3b.out["counts"]["hit"] == 10
    assert r3b.disk.library == before.library and r3b.disk.relations == before.relations and r3b.disk.choices == before.choices
    assert _pending_view(r3b.disk) == {BV_LONG: ("long", False, 0), BV_PICK: ("multi", True, 6)}

    # ----- 最终重跑（5 分钟后）：全部复用快照，不重复入库 -----
    clock.advance(minutes=5)
    r3c = _run(env)
    assert r3c.folders["音乐"]["reused"] is True and r3c.folders["学习"]["reused"] is True
    assert r3c.calls == [] and r3c.out["ok"] is True
    assert r3c.out["counts"]["downloaded"] == 0 and r3c.out["counts"]["hit"] == 10 and r3c.out["counts"]["long"] == 1
    assert r3c.disk.library == before.library and r3c.disk.archived == set(before.library)
    assert r3c.disk.relations == before.relations and r3c.disk.choices == before.choices
    # 全程下载调用 11 次：成功入库的 10 条各一次 + 第一轮失败的那一次，没有哪条成功过的被再下一遍
    assert len(dl.calls) == 11 and dl.calls.count((BV_FAIL, 1)) == 2 and len(set(dl.calls)) == 10


def test_small_folder_shrinking_consistently_keeps_archive_and_recovers(env):
    """列表「自洽地」缩水（总数和条目一起变少，程序分不出是接口抽风还是真的取消收藏）：不到 SUSPICIOUS_MIN 条的小收藏夹没有
    「少了一半先不解除」的保护，缺的那几条会被当成取消收藏。这里只核对不该变的：本地归档不删、不重下，列表恢复后归属回来。"""
    world, clock = env.world, env.clock
    full = [_media(BV_SHARED, "共享短片", 300, fav_time=3), _media(BV_PLAIN, "普通短片", 240, fav_time=2), _media(BV_NEW, "新短片", 180, fav_time=1)]
    world.set_folder(MUSIC, "音乐", full)
    r1 = _run(env)
    assert len(r1.calls) == 3 and r1.disk.albums[BV_PLAIN] == ["音乐"]
    clock.advance(hours=7)
    world.set_folder(MUSIC, "音乐", full[:1])
    r2 = _run(env)
    assert r2.folders["音乐"]["complete"] is True and r2.calls == []
    assert r2.disk.library == r1.disk.library and r2.disk.archived == set(r1.disk.library)
    clock.advance(hours=7)
    world.set_folder(MUSIC, "音乐", full)
    r3 = _run(env)
    assert r3.calls == [] and r3.disk.library == r1.disk.library
    assert r3.disk.relations == r1.disk.relations and r3.disk.albums == r1.disk.albums


# ---- 真实缺陷的最小复现（1219 已修，断言是应该有的结果）----------------------------------------------------------------

def test_defect_multi_p_parts_lose_folder_album(env):
    """最小复现：一个收藏夹、一条 2 P 视频，同步一趟。
    源码：link_brain/catalog.py `_collect_one` 的 `"albums": album_map.get(source_id, [])`；
    link_brain/sources/bilibili/__init__.py `note_albums()` 的键是关系表里的 bvid。P2 起的 source_id 是 `BV_pN`，查不到。
    修法建议：note_albums() 回的表按 BV 展开到库里同 BV 的各 P，或目录那边对 B 站来源先把 `_pN` 去掉再查。"""
    env.world.set_folder(STUDY, "学习", [_media(BV_TWO, "两P短课", 600, page=2, fav_time=1)])
    r = _run(env)
    assert r.calls == [(BV_TWO, 1), (BV_TWO, 2)] and r.disk.library == [BV_TWO, f"{BV_TWO}_p2"]
    assert r.disk.catalog_albums[f"bili-{BV_TWO}"] == ["学习"]          # P1 有专辑
    assert r.disk.catalog_albums[f"bili-{BV_TWO}_p2"] == ["学习"], \
        f"P2 的专辑是 {r.disk.catalog_albums[f'bili-{BV_TWO}_p2']}"


def test_defect_long_multi_p_stays_pending_after_all_parts_downloaded(env):
    """最小复现：一条 3 P、共 2.5 小时的视频 → 第一趟进待选（太长）→ 用户点「下载」→ 第二趟 3 P 全部入库 → 看待选页数据。
    源码：link_brain/sources/bilibili/sync.py `long_list()` 调 `plan()` 时不带 allow，`plan()` 里
    `page_count > 1 and bv not in allow and duration > max` 这一支排在按 P 判在不在库之前，所以已经全下好的仍归 long；
    `pending_data()` 又把 long 的 `done` 写死成 0。页面（bili-pending-view.js）靠 `done >= page_count` 才显示「已经下好了」。
    修法建议：long_list() 对多 P 的条目按 `_parts()` 数一遍已入库的 P（同 multi_list 的 done），全在库就不列或带上真实的 done。"""
    env.world.set_folder(MUSIC, "音乐", [_media(BV_L3, "三P长课", 9000, page=3, fav_time=1)])
    r1 = _run(env)
    assert r1.calls == [] and (r1.disk.pending[BV_L3]["kind"], r1.disk.pending[BV_L3]["chosen"]) == ("long", False)
    _choose(allow=[BV_L3])
    env.clock.advance(minutes=10)
    r2 = _run(env)
    assert r2.calls == [(BV_L3, 1), (BV_L3, 2), (BV_L3, 3)] and len(r2.disk.library) == 3
    row = r2.disk.pending.get(BV_L3)
    assert row is None or (row.get("done") or 0) >= row["page_count"], \
        f"3 P 都在库了，待选页还列着：kind={row and row['kind']} done={row and row.get('done')}"


def test_defect_unlisted_stub_bypasses_long_and_multi_p_gate(env):
    """最小复现：收藏夹里一条 2 小时的和一条 9 P 的，都在等用户选；之后某次扫描分页列表没给这两条、全部 id 接口给全了。
    源码：link_brain/sources/bilibili/favorites.py `_reconcile()` / `_stub()` 补的占位 `page_count=0, duration=None, listed=False`；
    link_brain/sources/bilibili/sync.py `plan()` 没看 `listed`，占位既不算多 P 也不算超时长，落进 download。
    结果：2 小时的整条被下载，9 P 的被当单条下了 P1，都没经过用户选择。
    修法建议：plan() 里 listed=false（或时长、P 数都未知）的条目不进 download——沿用上次完整快照里同一 BV 的详情再分流，查不到就先挂起。
    说明：仓库注释记的是 2026-10-29 未登录读公开收藏夹时实测到分页少给；登录态下会不会出现，这里验证不了。"""
    world = env.world
    world.set_folder(MUSIC, "音乐", [_media(BV_PLAIN, "普通短片", 240, fav_time=3), _media(BV_LONG, "两小时讲座", 7200, fav_time=2),
                                     _media(BV_M9, "九P合集", 1800, page=9, fav_time=1)])
    r1 = _run(env)
    assert r1.calls == [(BV_PLAIN, 1)] and set(r1.disk.pending) == {BV_LONG, BV_M9}
    env.clock.advance(hours=7)
    world.hide[MUSIC] = {BV_LONG, BV_M9}
    r2 = _run(env)
    assert r2.folders["音乐"]["complete"] is True                        # 全部 id 接口核对后补了占位，算完整扫描
    assert r2.calls == [], \
        f"用户没选过，却下载了 {r2.calls}"


def test_defect_failed_scan_empties_pending_page(env):
    """最小复现：收藏夹里一条 2 小时的在等用户选；7 小时后再同步，这个收藏夹的分页接口 HTTP 500。
    源码：link_brain/sources/bilibili/favorites.py `_scan_locked()` 出错也 `_checkpoint()`，把 `folders/<owner>-<id>.json` 覆盖成空的出错快照；
    link_brain/sources/bilibili/sync.py `_local_snapshots()`（long_list / multi_list / pending_data / picker 的数据来源）只读这份「最近一次扫描」，
    跳过 `.last-complete.json`；`run_sync()` 的 plan 也直接用了没读全的快照，`render_pending_note()` 于是写成「都自动下了」。
    修法建议：`_local_snapshots()` 和 run_sync 里，最近一次扫描不完整时退回同一收藏夹的上次完整快照（文件就在旁边）。"""
    env.world.set_folder(MUSIC, "音乐", [_media(BV_LONG, "两小时讲座", 7200, fav_time=1)])
    r1 = _run(env)
    assert set(r1.disk.pending) == {BV_LONG} and "有 1 个视频" in r1.disk.note
    env.clock.advance(hours=7)
    env.world.page_error.add(MUSIC)
    r2 = _run(env)
    assert r2.folders["音乐"]["status"] == "error" and r2.disk.relations[_rel(MUSIC, BV_LONG)] is True
    assert set(r2.disk.pending) == {BV_LONG} and "这次没有要挑的视频" not in r2.disk.note, \
        f"待选页剩 {sorted(r2.disk.pending)}；待选清单写了「这次没有要挑的视频」: {'这次没有要挑的视频' in r2.disk.note}"


def test_defect_pending_page_stays_stale_while_cache_is_reused(env):
    """最小复现：完整同步一趟 → 10 分钟后收藏夹多了一条（总数变了要重扫）但分页接口 500 → 再 10 分钟后那条又取消、接口也好了。
    第三趟同步自己的结果里 long=1（plan 用的是复用的上次完整快照），待选清单也说「有 1 个视频」，但页面数据里没有它。
    源码：同上一条；外加 link_brain/sources/bilibili/sync.py `_fresh_snapshot()` 复用缓存时不会把「最近一次扫描」那份文件补回来。"""
    world, clock = env.world, env.clock
    world.set_folder(MUSIC, "音乐", [_media(BV_LONG, "两小时讲座", 7200, fav_time=1)])
    assert set(_run(env).disk.pending) == {BV_LONG}
    clock.advance(minutes=10)
    world.folders[MUSIC]["medias"].append(_media(BV_NEW, "刚收又取消的", 180, fav_time=2))
    world.page_error.add(MUSIC)
    assert _run(env).folders["音乐"]["status"] == "error"
    clock.advance(minutes=10)
    world.folders[MUSIC]["medias"].pop()
    world.page_error.clear()
    r3 = _run(env)
    assert r3.folders["音乐"]["reused"] is True and r3.out["counts"]["long"] == 1 and "有 1 个视频" in r3.disk.note
    assert set(r3.disk.pending) == {BV_LONG}, \
        f"同步结果说有 1 条等你挑，待选页数据里是 {sorted(r3.disk.pending)}"


def test_defect_deleted_folder_keeps_album_and_pending_items(env):
    """最小复现：两个收藏夹同步一趟 → 在 B 站删掉「学习」→ 7 小时后再同步（收藏夹列表正常返回，只是不再有「学习」）。
    源码：link_brain/sources/bilibili/sync.py `run_sync()` 只遍历这次列到的收藏夹；不在列表里的收藏夹没人去
    `favorites.update_relations()` 解除关系（关系表 active 一直是 true → `note_albums()` 一直回「学习」），
    它的快照文件也留在 `folders/` 下，被 `_local_snapshots()` 继续读。
    修法建议：收藏夹列表成功返回（status=ok）时，对同一 owner 下不在列表里的收藏夹：关系置 inactive，快照挪走或标成已删。"""
    world = env.world
    world.set_folder(MUSIC, "音乐", [_media(BV_PLAIN, "普通短片", 240, fav_time=3)])
    world.set_folder(STUDY, "学习", [_media(BV_SHARED, "共享短片", 300, fav_time=2), _media(BV_M9, "九P合集", 1800, page=9, fav_time=1)])
    r1 = _run(env)
    assert r1.disk.albums[BV_SHARED] == ["学习"] and set(r1.disk.pending) == {BV_M9}
    env.clock.advance(hours=7)
    del world.folders[STUDY]
    r2 = _run(env)
    assert list(r2.folders) == ["音乐", "稍后再看"] and r2.calls == []
    assert BV_SHARED in r2.disk.archived                                   # 本地归档不删（这点是对的）
    assert r2.disk.albums.get(BV_SHARED, []) == [] and BV_M9 not in r2.disk.pending, \
        f"专辑还是 {r2.disk.albums.get(BV_SHARED)}；待选页还有 {sorted(r2.disk.pending)}"


def test_defect_sync_reports_ok_when_no_folder_could_be_read(env):
    """最小复现：一个收藏夹同步一趟 → 7 小时后它的分页接口 HTTP 500。
    源码：link_brain/sources/bilibili/sync.py `run_sync()` 结尾 `ok = out["stopped"] is None and not b["failed"]`，只看下载失败，
    不看 `out["folders"][i]["complete"]`；message 也不提没读全的收藏夹（每个收藏夹的 error 只躺在 last-sync.json 的 folders 里）。
    修法建议：有收藏夹没读全时在 message 里说明「N 个收藏夹这次没读全」，并给一个非空 code（或至少不报 ok）。
    这条是不是缺陷取决于产品口径（单个收藏夹读不到不该挡住其他的），留给作者定。"""
    env.world.set_folder(MUSIC, "音乐", [_media(BV_PLAIN, "普通短片", 240, fav_time=1)])
    assert _run(env).out["ok"] is True
    env.clock.advance(hours=7)
    env.world.page_error.add(MUSIC)
    r2 = _run(env)
    assert r2.folders["音乐"]["complete"] is False and r2.disk.last["folders"][0]["error"]
    assert r2.out["ok"] is False or r2.out["code"] or "没读" in r2.out["message"], \
        f"ok={r2.out['ok']} code={r2.out['code']!r} message={r2.out['message']!r}"


# ---- 修的时候补的边界 ------------------------------------------------------------------------------------------------

def _two_folders(env):
    env.world.set_folder(MUSIC, "音乐", [_media(BV_PLAIN, "普通短片", 240, fav_time=3)])
    env.world.set_folder(STUDY, "学习", [_media(BV_SHARED, "共享短片", 300, fav_time=2), _media(BV_M9, "九P合集", 1800, page=9, fav_time=1)])
    r = _run(env)
    assert r.out["ok"] is True and r.out["unread"] == "" and set(r.disk.pending) == {BV_M9}
    env.clock.advance(hours=7)
    return r


def _cli_sync(monkeypatch, capsys, out):
    """同一份结果走命令行出口：回 (退出码, stdout 最后一行 JSON)。"""
    monkeypatch.setattr(sync, "run_sync", lambda **kw: out)
    code = sync.run(SimpleNamespace(folder=None))
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _open_problems():
    from link_brain import problems
    return {r["code"]: r["reason"] for r in problems.load() if r["step"] == sync.PROBLEM_STEP and not r.get("resolved_at")}


def test_fix_unread_result_reaches_exit_code_panel_and_last_summary(env, monkeypatch, capsys):
    """一个都没读到 = 失败（退出 1）；读到一部分 = 部分完成（退出 3，说清几个）；都登记进问题面板，读全了自己消。"""
    _two_folders(env)
    env.world.page_error = {MUSIC, STUDY}
    r = _run(env)
    assert (r.out["ok"], r.out["code"], r.out["state"]) == (False, "SYNC_FAILED", "failed")
    assert "2 个收藏夹这次一个都没读到（HTTP 500）" in r.out["message"] and "同步完" not in r.out["message"]
    assert sync.last_summary()["message"] == r.out["message"] and r.disk.last["counts"]["unread_folders"] == 2
    assert set(r.disk.pending) == {BV_M9} and "一个都没读到" in r.disk.note
    real = sync.run_sync
    code, js = _cli_sync(monkeypatch, capsys, r.out)
    assert code == 1 and js["ok"] is False and js["message"] == r.out["message"]
    assert list(_open_problems()) == ["TRANSIENT.SYNC_FAILED"]

    monkeypatch.setattr(sync, "run_sync", real)
    env.world.page_error = {STUDY}
    r = _run(env)
    assert (r.out["ok"], r.out["code"], r.out["state"]) == (False, "FAVORITES_SUSPICIOUS", "done")
    assert "2 个收藏夹和稍后再看里有 1 个没读到（学习）" in r.out["message"]
    code, js = _cli_sync(monkeypatch, capsys, r.out)
    assert code == 3 and js["waiting"] == 1
    assert list(_open_problems()) == ["TRANSIENT.FAVORITES_SUSPICIOUS"]

    monkeypatch.setattr(sync, "run_sync", real)
    env.world.page_error = set()
    r = _run(env)
    code, js = _cli_sync(monkeypatch, capsys, r.out)
    assert code == 0 and js["ok"] is True and js["message"].startswith("同步完：") and _open_problems() == {}


def test_fix_rate_limited_everywhere_keeps_the_real_code(env):
    """全部被限流：码是 HTTP_429（不是笼统的失败），带上怎么办；预演也不报成功。"""
    _two_folders(env)
    real_get = env.world.get
    env.world.get = lambda url, params=None: Resp({}, 412) if url in (favorites.RESOURCE_URL, toview.TOVIEW_URL) else real_get(url, params)
    out = sync.run_sync(dry_run=True, gap_s=0, folder_gap_s=0, log=lambda m: None, sleep=env.clock.sleep)
    assert (out["ok"], out["code"]) == (False, "HTTP_429")
    r = _run(env)
    assert (r.out["ok"], r.out["code"]) == (False, "HTTP_429") and sync.HINTS["HTTP_429"] in r.out["message"]
    assert r.folders["稍后再看"]["complete"] is False            # 退回上次的快照 ≠ 这次读到了


def test_fix_partial_toview_keeps_waiting_items(env):
    """稍后再看只回来一部分：里面等用户挑的还在待选页。"""
    env.world.set_folder(MUSIC, "音乐", [_media(BV_PLAIN, "普通短片", 240)])
    env.world.later = [_later(BV_NEW, "短", 60, add_at=2), _later(BV_LONG, "两小时讲座", 7200, add_at=1)]
    assert set(_run(env).disk.pending) == {BV_LONG}
    for _ in range(2):                                            # 连着两次都只给一部分也一样
        env.clock.advance(hours=1)
        env.world.later_truncate = 1
        r = _run(env)
        assert r.folders["稍后再看"]["status"] == "partial" and set(r.disk.pending) == {BV_LONG} and "有 1 个视频" in r.disk.note


def test_fix_unread_folder_triggers_no_download(env):
    """没读到的收藏夹里，上次没下成的那条不趁机重下（不在这次读到的名单里），待办照旧留着。"""
    env.world.set_folder(MUSIC, "音乐", [_media(BV_FAIL, "没下成", 200)])
    env.dl.failing[BV_FAIL] = TIMEOUT_TAIL
    _run(env)
    env.dl.failing.clear()
    env.clock.advance(hours=7)
    env.world.page_error.add(MUSIC)
    r = _run(env)
    assert r.calls == [] and r.out["unsaved"][BV_FAIL]["state"] == "failed"


@pytest.mark.parametrize("case", ["list_error", "empty", "count_mismatch", "logged_out_midway"])
def test_fix_untrusted_folder_list_never_removes_anything(env, monkeypatch, case):
    r1 = _two_folders(env)
    del env.world.folders[STUDY]
    real_get, navs = env.world.get, []

    def get(url, params=None):
        if url == favorites.FOLDERS_URL and case != "logged_out_midway":
            return {"list_error": Resp({}, 500), "empty": Resp({"code": 0, "data": {"count": 0, "list": None}}),
                    "count_mismatch": Resp({"code": 0, "data": {**real_get(url)._body["data"], "count": 2}})}[case]
        if url == login.NAV_API and case == "logged_out_midway":
            navs.append(url)
            if len(navs) > 2:                                     # 列完收藏夹之后登录失效：私密收藏夹只是没给
                return Resp({"code": -101, "data": {"isLogin": False}})
        return real_get(url, params)
    env.world.get = get
    r2 = _run(env)
    assert r2.disk.relations == r1.disk.relations and r2.disk.albums == r1.disk.albums
    assert set(r2.disk.pending) == {BV_M9} and r2.disk.archived == r1.disk.archived


def test_fix_big_drop_in_folder_list_waits_for_a_second_listing(env):
    """一下少了一半以上：第一次先不解除，下一次列出来还是这样才算真删。"""
    for i in range(12):
        env.world.set_folder(200 + i, f"夹{i}", [_media(BV_SHARED, "共享短片", 300)])
    assert len(_run(env).disk.albums[BV_SHARED]) == 12
    env.clock.advance(hours=1)
    for i in range(2, 12):
        del env.world.folders[200 + i]
    assert len(_run(env).disk.albums[BV_SHARED]) == 12
    env.clock.advance(hours=1)
    r = _run(env)
    assert r.disk.albums[BV_SHARED] == ["夹0", "夹1"] and BV_SHARED in r.disk.archived


def _twelve_folders_short_list(env, count):
    """B 站上 12 个收藏夹一直都在；列表接口只给前 2 个，总数由 count() 说。"""
    for i in range(12):
        env.world.set_folder(200 + i, f"夹{i}", [_media(BV_SHARED, "共享短片", 300)])
    assert len(_run(env).disk.albums[BV_SHARED]) == 12
    get = env.world.get

    def short(url, params=None):
        r = get(url, params)
        if url == favorites.FOLDERS_URL and count() is not None:
            data = r._body["data"]
            data["list"], data["count"] = data["list"][:2], count()
        return r
    env.world.get = short


def test_fix_untrusted_list_is_not_evidence_for_the_next_run(env):
    """1219 GPT 验收：条数对不上的列表、设置页刷新，都不能算「上一次就没有」。"""
    said = {"count": 12}
    _twelve_folders_short_list(env, lambda: said["count"])
    env.clock.advance(hours=1)
    assert len(_run(env).disk.albums[BV_SHARED]) == 12, "条数对不上：不动"
    said["count"] = 2
    sync.refresh_folder_list()          # 设置页打开时也会列一次
    env.clock.advance(hours=1)
    assert len(_run(env).disk.albums[BV_SHARED]) == 12, "第一次看到可信的「只剩 2 个」：先不动"
    said["count"] = None                # 列表恢复正常
    env.clock.advance(hours=1)
    _run(env)
    said["count"] = 2
    env.clock.advance(hours=1)
    assert len(_run(env).disk.albums[BV_SHARED]) == 12, "中间恢复过：重新从第一次数起"
    env.clock.advance(hours=1)
    assert len(_run(env).disk.albums[BV_SHARED]) == 2, "连续两次可信的都这样，才解除"


def test_fix_login_lost_midway_is_not_evidence(env, monkeypatch):
    _twelve_folders_short_list(env, lambda: 2)
    real, calls = sync.login.my_mid, []

    def lost(client=None):
        calls.append(1)
        return real(client) if len(calls) == 1 else None
    monkeypatch.setattr(sync.login, "my_mid", lost)
    env.clock.advance(hours=1)
    _run(env)
    assert len(calls) >= 2
    monkeypatch.setattr(sync.login, "my_mid", real)
    env.clock.advance(hours=1)
    assert len(_run(env).disk.albums[BV_SHARED]) == 12


def test_fix_deleted_folder_updates_catalog_and_comes_back_when_listed_again(env):
    """删掉的收藏夹：目录页的专辑跟着变、挑选弹窗不再列它；再次列出来时归属和待选恢复，视频不重下。"""
    r1 = _two_folders(env)
    study = env.world.folders.pop(STUDY)
    r2 = _run(env)
    assert r2.calls == [] and r2.disk.catalog_albums[f"bili-{BV_SHARED}"] == [] and r2.disk.library == r1.disk.library
    assert str(STUDY) not in {f["id"] for f in sync.picker()["folders"]}
    env.clock.advance(minutes=5)
    env.world.folders[STUDY] = study
    r3 = _run(env)
    assert r3.calls == [] and r3.disk.catalog_albums[f"bili-{BV_SHARED}"] == ["学习"] and set(r3.disk.pending) == {BV_M9}


def test_fix_partly_downloaded_long_multi_p_shows_real_progress(env):
    """超时长的多 P 下了一部分：待选页报真实的「已下几 P」，不是 0。"""
    env.world.set_folder(MUSIC, "音乐", [_media(BV_L3, "三P长课", 9000, page=3)])
    _run(env)
    _choose(allow=[BV_L3])
    env.clock.advance(minutes=10)
    sync.run_sync(gap_s=0, folder_gap_s=0, min_free_gb=0, limit=2, log=lambda m: None, sleep=env.clock.sleep)
    assert _pending_view(_disk()) == {BV_L3: ("long", True, 2)}
    _choose(undo=[BV_L3])                                          # 撤掉「下载」也不影响已下的
    assert _pending_view(_disk()) == {BV_L3: ("long", False, 2)}
