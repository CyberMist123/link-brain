"""1212 合成验收（蓝图 §6 第 7 / 8 / 9 项 + 第 1 项的离线部分）：只用假读取组件、假 CDN，不联网、不碰真库。

- §6.1（离线）：主入库路径给读取组件的参数里不点「展开回复」、不展开指定楼——点击数 = 0。
- §6.7：媒体部分失败 → HIT 如实报缺口；续读时评论没变也把没下成的补下（补成才出新版本、补不成不出空版本）；
  同 ID 评论后来冒出的图 / 平台转写算多拿到；新响应缺媒体不抹旧媒体。
- §6.8：中断在暂存（下载中）/ 发布后写 meta 前 / 写 meta 后写索引前——旧版本不动、不留暂存垃圾、孤儿版本收编不重抓。
- §6.9：旧 RAW 字节、复用的媒体引用、标签、批注、归属（project / 收藏归属 / 钉的文件名）、墓碑都保住——按字节 / 字段逐一比，不比 SHA。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest

from link_brain import domain, index as index_mod, ingest, storage
from link_brain.adapters import xiaohongshu as xhs

from test_render import NOTE_ID, load_fixture, setup_env

URL = "https://example.invalid/share"
REAL_FETCH_DETAIL = xhs.fetch_detail   # 模块导入时记下真的（setup_env 会把它换成假的）
SRC = xhs.SOURCE
ITEM = domain.item_id(SRC, NOTE_ID)
M4A = b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + b"\x01" * 64
HTML = b"<!DOCTYPE html><html><body>verify</body></html>"


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (3, 2), (200, 10, 10)).save(buf, "PNG")
    return buf.getvalue()


PNG = _png()


class CDN:
    """假 CDN：默认每张图都给 PNG；fail 里的地址回 500；audio 里的地址回给定的字节（可以是 HTML 错误页）。"""

    def __init__(self):
        self.fail: set[str] = set()
        self.audio: dict[str, tuple[bytes, str]] = {}
        self.hits: list[str] = []

    def handle(self, transport, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.hits.append(url)
        if url in self.fail:
            return httpx.Response(500, content=b"oops", request=request)
        if url in self.audio:
            body, ctype = self.audio[url]
            return httpx.Response(200, headers={"content-type": ctype}, content=body, request=request)
        return httpx.Response(200, headers={"content-type": "image/png"}, content=PNG, request=request)


@pytest.fixture
def env(tmp_path, monkeypatch):
    setup_env(tmp_path, monkeypatch)
    cdn = CDN()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: cdn.handle(self, req))
    return tmp_path, cdn


def pic(sig: str, name: str) -> str:
    """同一张图每次抓签名段不同（sig），稳定的是最后一段文件名。"""
    return f"https://example.invalid/{sig}/{name}!nd_dft_wlteh_webp_3"


def voice(sig: str) -> str:
    return f"https://example.invalid/{sig}/voice-c2.m4a"


def floor(cid, text, *, pics=(), audio_url=None, asr="", subs=(), shown=None):
    d = {"id": cid, "content": text, "userInfo": {"userId": "u-" + cid, "nickname": "某人"},
         "subCommentCount": str(len(subs) if shown is None else shown), "subComments": list(subs)}
    if pics:
        d["pictures"] = [{"urlDefault": u} for u in pics]
    if audio_url:
        d["audioInfo"] = {"audioId": "aud-" + cid, "playInfo": {"url": audio_url}, "duration": 3000, "asrText": asr}
    return d


def reply(rid, text, *, pics=()):
    d = {"id": rid, "content": text, "userInfo": {"userId": "u-" + rid}}
    if pics:
        d["pictures"] = [{"urlDefault": u} for u in pics]
    return d


def raw_with(floors, *, complete=True):
    raw = load_fixture()
    raw["data"]["note"]["interactInfo"]["commentCount"] = str(len(floors) if complete else 9999)
    raw["data"]["comments"] = {"list": floors, "cursor": "", "hasMore": not complete}
    return raw


def serve(monkeypatch, raw, calls=None):
    def fake(note_id, token, **kw):
        if calls is not None:
            calls.append(kw)
        return json.loads(json.dumps(raw))
    monkeypatch.setattr(xhs, "fetch_detail", fake)


def obj_dir(tmp: Path) -> Path:
    return tmp / "_archive" / SRC / NOTE_ID


def meta(tmp: Path) -> dict:
    return storage.read_json(obj_dir(tmp) / "meta.json")


def files_bytes(d: Path) -> dict[str, bytes]:
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()}


def staging_left(tmp: Path) -> list[Path]:
    raw = obj_dir(tmp) / "raw"
    return [p for p in raw.iterdir() if p.name.startswith(storage.STAGING_PREFIX)] if raw.is_dir() else []


def fill(**kw):
    """后台续读走的同一个入口（comment_fill.fill_one → ingest_url(refresh=True, fill=True, expand_floors=…)）。"""
    return ingest.ingest_url(URL, refresh=True, fill=True, expand_floors=kw.pop("expand_floors", ["c1"]),
                             fill_budget_s=60, **kw)


def comment(source: dict, cid: str) -> dict:
    for c in source["comments"]:
        if c["comment_id"] == cid:
            return c
        for s in c.get("sub_comments") or []:
            if s["comment_id"] == cid:
                return s
    raise KeyError(cid)


def by_key(manifest: dict) -> dict:
    out = {}
    for m in manifest["media"]:
        out[(m["role"], m.get("comment_id"), m.get("index"))] = m
    return out


# =========================================================================== §6.1 离线：主路径点击数 = 0


def test_main_ingest_path_clicks_nothing(env, monkeypatch):
    tmp, _ = env
    sent = []
    monkeypatch.setattr(xhs, "fetch_detail", REAL_FETCH_DETAIL)   # 走真的参数拼装，只在最底层 call_tool 截住
    monkeypatch.setattr(xhs, "call_tool", lambda tool, args, **kw: sent.append((tool, dict(args))) or raw_with(
        [floor("c1", "一楼", subs=[reply("r1", "回")], shown=30)]))
    out = ingest.ingest_url(URL)
    assert out["version"] == 1 and len(sent) == 1
    args = sent[0][1]
    assert args.get("load_all_comments") is False
    assert not args.get("click_more_replies") and not args.get("expand_floors") and not args.get("expand_resume")
    # 缺的回复如实记成缺口交给后台，不在主路径现场点开
    src = storage.read_json(out["raw_dir"] / "source.json")
    assert comment(src, "c1")["sub_comment_count"] == 30 and len(comment(src, "c1")["sub_comments"]) == 1


def test_main_ingest_ignores_floor_setting_and_never_clicks(env):
    """导入 / catch / 同步收藏都不显式给楼数（None）：设置页的「评论楼数」再大，主路径也只要首屏、不点展开。
    只有用户自己点「抓全部评论」（显式给楼数，comments 命令）才会点——那是人在场的手动操作。"""
    from link_brain import ai_config
    p = ai_config.data_json_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"sync": {"commentFloors": "all"}}), "utf-8")
    kw = xhs._detail_kwargs(None, None, None)
    assert kw["click_more_replies"] is False and kw["full_comments"] is False and not kw.get("expand_floors")
    assert xhs._detail_kwargs("all", None, None)["click_more_replies"] is True


# =========================================================================== §6.7 部分失败 → 诚实 / 补下 / 同 ID 新媒体


FLOORS_V1 = [floor("c1", "一楼", pics=[pic("s1", "p-c1-1"), pic("s1", "p-c1-2")]),
             floor("c2", "语音楼", audio_url=voice("s1"), asr="")]


def _first_partial(env, monkeypatch):
    tmp, cdn = env
    cdn.fail.add(pic("s1", "p-c1-2"))                 # 第二张评论图 500
    cdn.audio[voice("s1")] = (HTML, "text/html")       # 语音 CDN 回了个 HTML 验证页
    serve(monkeypatch, raw_with(FLOORS_V1))
    out = ingest.ingest_url(URL)
    assert out["version"] == 1
    return out


def test_partial_failure_is_recorded_and_hit_reports_it(env, monkeypatch, capsys):
    tmp, cdn = env
    out = _first_partial(env, monkeypatch)
    media = by_key(out["manifest"])
    assert media[("comment_image", "c1", 1)]["download_status"] == "ok"
    assert media[("comment_image", "c1", 2)]["download_status"] == "failed"
    audio = media[("comment_audio", "c2", None)]
    assert audio["download_status"] == "failed" and "不是音频" in audio["error"], "HTML 错误页不能记成下好了"
    assert out["exit_code"] == ingest.EXIT_MISSING_CONTENT

    hit = ingest.ingest_url(URL)                       # 已在库：不联网、不重抓，但如实报缺口
    assert hit["hit"] is True and hit["version"] == 1
    assert {(m["role"], m.get("comment_id")) for m in hit["failed"]} == {("comment_image", "c1"), ("comment_audio", "c2")}
    assert all(m["pending"] for m in hit["failed"])
    integ = hit["integrity"]
    assert "media" in integ["pending"] and integ["complete"] is False
    assert integ["media_failed"] and integ["media_ok"] < integ["media_total"]


def test_hit_on_complete_note_is_green(env, monkeypatch):
    tmp, _ = env
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s1", "p-c1-1")])]))
    ingest.ingest_url(URL)
    hit = ingest.ingest_url(URL)
    assert hit["hit"] is True and hit["failed"] == [] and "media" not in hit["integrity"]["pending"]


def test_fill_retries_failed_media_even_without_new_comments(env, monkeypatch):
    """评论一条没多，但上一版有没下成的图 / 语音：这次补下成了就出新版本（只补缺的，下好的引用旧文件不重下）。"""
    tmp, cdn = env
    _first_partial(env, monkeypatch)
    v1 = obj_dir(tmp) / "raw" / "v0001"
    before = files_bytes(v1)
    cdn.fail.clear()
    cdn.audio[voice("s2")] = (M4A, "audio/mp4")
    floors = [floor("c1", "一楼", pics=[pic("s2", "p-c1-1"), pic("s2", "p-c1-2")]),   # CDN 签名换了，图还是那两张
              floor("c2", "语音楼", audio_url=voice("s2"), asr="")]
    serve(monkeypatch, raw_with(floors))
    cdn.hits.clear()
    out = fill()
    assert out["refreshed_unchanged"] is False and out["version"] == 2, out
    media = by_key(out["manifest"])
    assert media[("comment_image", "c1", 2)]["download_status"] == "ok"
    assert media[("comment_audio", "c2", None)]["download_status"] == "ok"
    # 同一条评论里有图没下成时，这条评论的图整组重下（_reuse_media 只整组复用，序号才对得上）；旧文件照样不动
    assert media[("comment_image", "c1", 1)]["download_status"] == "ok"
    assert media[("note_image", None, 1)]["file"].startswith("raw/v0001/"), "整组下好的（正文图）引用旧文件、不重下"
    assert files_bytes(v1) == before, "v0001 一个字节都不能动"
    assert meta(tmp)["current_version"] == 2


def test_fill_retry_without_gain_writes_no_empty_version(env, monkeypatch):
    tmp, cdn = env
    _first_partial(env, monkeypatch)
    serve(monkeypatch, raw_with(FLOORS_V1))            # 评论没变，CDN 也还是坏的
    out = fill()
    assert out["refreshed_unchanged"] is True and out.get("media_retry") == "no_gain" and out["media_pending"] == 2
    assert storage.existing_versions(SRC, NOTE_ID) == [1] and not staging_left(tmp)


def test_same_id_new_image_and_transcript_publish(env, monkeypatch):
    tmp, cdn = env
    cdn.audio[voice("s1")] = (M4A, "audio/mp4")
    serve(monkeypatch, raw_with([floor("c1", "一楼", subs=[reply("r1", "回")]),
                                 floor("c2", "语音楼", audio_url=voice("s1"), asr="")]))
    ingest.ingest_url(URL)
    # 同一条评论 c1 后来带出了图、同一条回复 r1 带出了图、c2 的平台转写出来了：文字 / id 都没变，也算多拿到
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s2", "p-c1-new")],
                                       subs=[reply("r1", "回", pics=[pic("s2", "p-r1-new")])]),
                                 floor("c2", "语音楼", audio_url=voice("s1"), asr="今天天气很好")]))
    out = fill()
    assert out["refreshed_unchanged"] is False and out["version"] == 2
    src = storage.read_json(out["raw_dir"] / "source.json")
    assert comment(src, "c1")["images"] and comment(src, "r1")["images"]
    assert comment(src, "c2")["audio"]["asr_text"] == "今天天气很好"
    media = by_key(out["manifest"])
    assert media[("comment_image", "c1", 1)]["download_status"] == "ok"
    assert media[("comment_image", "r1", 1)]["download_status"] == "ok"
    assert media[("comment_audio", "c2", None)]["file"].startswith("raw/v0001/"), "语音没变，引用旧文件"


def test_response_missing_media_does_not_erase_old(env, monkeypatch):
    tmp, cdn = env
    cdn.audio[voice("s1")] = (M4A, "audio/mp4")
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s1", "p-c1-1")], subs=[reply("r1", "回", pics=[pic("s1", "p-r1")])]),
                                 floor("c2", "语音楼", audio_url=voice("s1"), asr="原转写")]))
    ingest.ingest_url(URL)
    # 这次网页只给了文字（软限流 / 折叠）、还多了一条新回复 r2——会出新版本，但旧的图 / 语音 / 转写一个不能少
    serve(monkeypatch, raw_with([floor("c1", "一楼", subs=[reply("r1", "回"), reply("r2", "新回复")]),
                                 floor("c2", "语音楼")]))
    out = fill()
    assert out["version"] == 2
    src = storage.read_json(out["raw_dir"] / "source.json")
    assert [i["url"] for i in comment(src, "c1")["images"]] == [pic("s1", "p-c1-1")]
    assert comment(src, "r1")["images"] and comment(src, "r2")["text"] == "新回复"
    assert comment(src, "c2")["audio"]["asr_text"] == "原转写"
    media = by_key(out["manifest"])
    for key in (("comment_image", "c1", 1), ("comment_image", "r1", 1), ("comment_audio", "c2", None)):
        assert media[key]["download_status"] == "ok" and media[key]["file"].startswith("raw/v0001/"), key

    # 只少了媒体、别的都没变：不算变化，不出新版本
    serve(monkeypatch, raw_with([floor("c1", "一楼", subs=[reply("r1", "回"), reply("r2", "新回复")]), floor("c2", "语音楼")]))
    again = fill()
    assert again["refreshed_unchanged"] is True and storage.existing_versions(SRC, NOTE_ID) == [1, 2]


# =========================================================================== §6.8 中断点


class Boom(Exception):
    pass


def test_crash_while_staging_fill_leaves_old_version_intact(env, monkeypatch):
    tmp, cdn = env
    _first_partial(env, monkeypatch)
    v1 = obj_dir(tmp) / "raw" / "v0001"
    before, meta_before = files_bytes(v1), (obj_dir(tmp) / "meta.json").read_bytes()
    cdn.fail.clear()
    serve(monkeypatch, raw_with(FLOORS_V1 + [floor("c3", "新楼")]))
    monkeypatch.setattr(ingest, "download_plan", lambda *a, **k: (_ for _ in ()).throw(Boom("下到一半被杀")))
    with pytest.raises(Boom):
        fill()
    assert storage.existing_versions(SRC, NOTE_ID) == [1] and not staging_left(tmp)
    assert files_bytes(v1) == before and (obj_dir(tmp) / "meta.json").read_bytes() == meta_before


def test_crash_after_publish_before_meta_then_recovers(env, monkeypatch):
    """续读发布了 v0002、写 meta 前崩：v0001 不动；再跑一次续读得到完整的当前版本，meta 指向完整版本，没有半截版本。"""
    tmp, cdn = env
    serve(monkeypatch, raw_with([floor("c1", "一楼")]))
    ingest.ingest_url(URL)
    v1 = obj_dir(tmp) / "raw" / "v0001"
    before = files_bytes(v1)
    serve(monkeypatch, raw_with([floor("c1", "一楼"), floor("c2", "新楼")]))
    real = ingest._write_meta
    monkeypatch.setattr(ingest, "_write_meta", lambda *a, **k: (_ for _ in ()).throw(Boom("写 meta 前崩了")))
    with pytest.raises(Boom):
        fill()
    monkeypatch.setattr(ingest, "_write_meta", real)
    assert meta(tmp)["current_version"] == 1 and storage.is_complete_version(obj_dir(tmp) / "raw" / "v0002")
    out = fill()
    m = meta(tmp)
    assert storage.is_complete_version(storage.raw_dir(SRC, NOTE_ID, m["current_version"]))
    assert m["current_version"] in m["versions"] and m["current_version"] >= 2
    src = storage.read_json(storage.raw_dir(SRC, NOTE_ID, m["current_version"]) / "source.json")
    assert [c["comment_id"] for c in src["comments"]] == ["c1", "c2"]
    assert files_bytes(v1) == before and not staging_left(tmp)
    assert out["exit_code"] in (ingest.EXIT_OK,)


def test_crash_before_meta_on_first_ingest_is_adopted_not_refetched(env, monkeypatch):
    tmp, _ = env
    calls = []
    serve(monkeypatch, raw_with([floor("c1", "一楼")]), calls)
    real = ingest._write_meta
    monkeypatch.setattr(ingest, "_write_meta", lambda *a, **k: (_ for _ in ()).throw(Boom("写 meta 前崩了")))
    with pytest.raises(Boom):
        ingest.ingest_url(URL)
    monkeypatch.setattr(ingest, "_write_meta", real)
    v1_bytes = files_bytes(obj_dir(tmp) / "raw" / "v0001")
    out = ingest.ingest_url(URL)
    assert len(calls) == 1 and out["adopted"] is True and out["version"] == 1
    assert files_bytes(obj_dir(tmp) / "raw" / "v0001") == v1_bytes and storage.existing_versions(SRC, NOTE_ID) == [1]


def test_crash_before_index_is_reindexed_not_refetched(env, monkeypatch):
    tmp, _ = env
    calls = []
    serve(monkeypatch, raw_with([floor("c1", "一楼")]), calls)
    real = index_mod.add_source_version
    monkeypatch.setattr(index_mod, "add_source_version", lambda *a, **k: (_ for _ in ()).throw(Boom("写索引前崩了")))
    with pytest.raises(Boom):
        ingest.ingest_url(URL)
    monkeypatch.setattr(index_mod, "add_source_version", real)
    assert meta(tmp)["current_version"] == 1
    conn = index_mod.connect()
    try:
        conn.execute("DELETE FROM objects WHERE item_id = ?", (ITEM,))   # 一个事务里写的：崩了就都没落
        conn.commit()
    finally:
        conn.close()
    out = ingest.ingest_url(URL)
    assert len(calls) == 1 and out["adopted"] is True and out["version"] == 1
    conn = index_mod.connect()
    try:
        assert index_mod.get_object(conn, ITEM) is not None
    finally:
        conn.close()


# =========================================================================== §6.9 保全：旧字节 / 引用 / 标签 / 批注 / 归属 / 墓碑


OWNER_FIELDS = {"project": "旅行", "visible_note_pinned": True, "favorited_by": ["acct-a"], "note": "自己写的备注"}


def _seed_owned(tmp: Path) -> tuple[bytes, bytes]:
    storage.update_json(obj_dir(tmp) / "meta.json", lambda m: m.update(OWNER_FIELDS), lock_name=storage.obj_lock_name(ITEM))
    tags = tmp / "_archive" / "post-tags.json"
    tags.write_text(json.dumps({"items": {ITEM: {"manual": ["咖啡", "手冲"]}}}, ensure_ascii=False), encoding="utf-8")
    ann = obj_dir(tmp) / "annotations.md"
    ann.write_text("我的批注：第三张图的配方要试\n", encoding="utf-8")
    return tags.read_bytes(), ann.read_bytes()


def test_fill_preserves_old_raw_refs_tags_annotations_ownership(env, monkeypatch):
    tmp, cdn = env
    cdn.audio[voice("s1")] = (M4A, "audio/mp4")
    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s1", "p-c1-1")]), floor("c2", "语音楼", audio_url=voice("s1"), asr="x")]))
    first = ingest.ingest_url(URL)
    tags_b, ann_b = _seed_owned(tmp)
    m1 = meta(tmp)
    v1 = obj_dir(tmp) / "raw" / "v0001"
    before = files_bytes(v1)
    old_manifest = storage.read_json(v1 / "manifest.json")

    serve(monkeypatch, raw_with([floor("c1", "一楼", pics=[pic("s2", "p-c1-1")]), floor("c2", "语音楼", audio_url=voice("s2"), asr="x"),
                                 floor("c3", "新楼")]))
    cdn.hits.clear()
    out = fill()
    assert out["version"] == 2
    # 旧 RAW：逐字节一样（不比 SHA）
    assert files_bytes(v1) == before
    # 复用的媒体：引用的就是旧文件，旧文件字节没变，字段（尺寸 / 原地址 / 状态）照搬
    new_media = by_key(out["manifest"])
    for key, old in by_key(old_manifest).items():
        if old["download_status"] != "ok":
            continue
        new = new_media[key]
        assert new["file"] == old["file"] and (obj_dir(tmp) / new["file"]).read_bytes() == before[old["file"][len("raw/v0001/"):]]
        for f in ("original_url", "width", "height", "bytes", "download_status"):
            assert new.get(f) == old.get(f), (key, f)
    assert not cdn.hits or all("p-c1-1" not in h and "voice" not in h for h in cdn.hits), "下好的不重下"
    # 标签 / 批注：字节不变；归属类字段：逐个不变
    assert (tmp / "_archive" / "post-tags.json").read_bytes() == tags_b
    assert (obj_dir(tmp) / "annotations.md").read_bytes() == ann_b
    m2 = meta(tmp)
    for k, v in OWNER_FIELDS.items():
        assert m2[k] == v, k
    for k in ("first_archived_at", "origin", "actor", "ingest_kind", "item_id"):
        assert m2[k] == m1[k], k
    assert m2["versions"] == [1, 2] and first["version"] == 1


def test_deleted_during_fill_is_not_published_and_tombstone_kept(env, monkeypatch):
    tmp, _ = env
    serve(monkeypatch, raw_with([floor("c1", "一楼")]))
    ingest.ingest_url(URL)
    v1 = obj_dir(tmp) / "raw" / "v0001"
    before = files_bytes(v1)

    def fetch_then_delete(note_id, token, **kw):
        conn = index_mod.connect()
        try:
            index_mod.write_tombstone(conn, {"source": SRC, "source_id": NOTE_ID, "item_id": ITEM,
                                             "deleted_at": "2026-12-12T00:00:00+11:00", "trash_dir": "_trash/x"})
        finally:
            conn.close()
        return raw_with([floor("c1", "一楼"), floor("c2", "抓的时候删了")])
    monkeypatch.setattr(xhs, "fetch_detail", fetch_then_delete)
    out = fill()
    assert out.get("status") == "trashed"
    assert storage.existing_versions(SRC, NOTE_ID) == [1] and not staging_left(tmp)
    assert files_bytes(v1) == before
    conn = index_mod.connect()
    try:
        t = index_mod.get_tombstone(conn, SRC, NOTE_ID)
    finally:
        conn.close()
    assert t is not None and t["item_id"] == ITEM
