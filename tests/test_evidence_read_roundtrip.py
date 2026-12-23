"""Issue #101：AI 搜得到以后能不能读到原证据——search → read → 分节 / 翻页 → image 的端到端核对。

只验证「证据拿不拿得到、位置对不对」，不验证标题命中，也不重复楼号重排。

怎么搭的：合成临时库。只把抓取、下载、OCR 引擎、ffmpeg 和语音识别这几处「出库」的地方换成假的（等于模拟
已经完成的 OCR / 转写结果），入库 `ingest.ingest_url`、渲染 `render.render_item(vision=True)`、转写落盘
`videos.run(--transcribe)`、建目录 `catalog.build`、检索 `mcp_tools.search`、读取 `mcp_tools.read`、
看图 `mcp_tools.image` 全部走仓库真实实现，进程内调用，不联网、不调模型。

每个场景把链路走到哪一步分清楚（`trace()` 的返回值）：
- 没搜到：search 的命中段里没有这句证据；
- 搜到但读不到：search 命中了，按返回的 id 去 read（整篇 / 分节 / 翻页）却取不回原句；
- 读到：原句取得回；位置（楼号 / 第几张图 / 前后半段）另外单独核对，错了算「读到却定位错」。

这里的命中全部是**词法命中**（conftest 把向量模型关了）：`test_keyword_hits_are_lexical_not_semantic`
专门留了一条换说法的反例，别把本文件的绿当成语义检索成功。

PR #104 原先用 xfail 记下的六处缺口 1219 已修，标记拿掉、断言照留；评论超上限 / 长 OCR 两条「现状」按现在的行为改了预期。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from link_brain import asr, catalog, ingest, mcp_tools as mt, render, screentext, storage, videos, vision
from link_brain.remote.policy import Denied, Policy
from link_brain.sources.xiaohongshu import adapter as xhs

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_raw_sanitized.json"
TINY_VIDEO = Path(__file__).parent / "fixtures" / "tiny-1s.mp4"

# 合成笔记 id：24 位十六进制的形状，内容是序号（0x101 = issue 号），不是任何真笔记
(REPLY, OCR2, VIDEO, DISTRACTOR, FLOORS, LONG_OCR, PARALLEL, SILENT, OCR_FAIL, MANY_IMAGES, ASR_FAIL,
 UNRENDERED) = (f"{0x101000 + i:024x}" for i in range(1, 13))

# 视频文字稿的铺垫句：三组短语按 7 / 11 / 13 轮转，77 句内两两至多重合一组，
# 不会被机读版的「近似句去重」误伤，才能把证据句稳稳垫到后半段
_S1 = ["先说育苗盘的摆放位置", "再聊换盆时根系的处理", "接着看支架要怎么搭", "然后是浇水的频率问题",
       "顺便提一下常见的虫害", "这里补充光照时长的经验", "最后讲讲收果后的整理"]
_S2 = ["阳台朝南的话每天能晒足六个小时", "基质里可以混一些椰糠和珍珠岩", "竹竿要插到盆底才不会被风吹倒",
       "叶片发黄多半是积水造成的烂根", "侧芽长到五厘米左右就可以抹掉", "果子转色的阶段要适当减少水量",
       "蚜虫刚出现时用肥皂水喷两遍", "移栽当天最好选在傍晚阴凉时", "底肥用腐熟的羊粪比化肥更温和",
       "每一穗只留四到五个果子就够了", "气温低于十度要搬回室内过夜"]
_S3 = ["这一点新手特别容易忽略", "我第一年就在这上面吃过亏", "照着做基本不会出大问题", "具体数值可以按自家情况微调",
       "评论区有人问过所以单独说", "不同品种之间差别其实不大", "实在没把握就少量多次地试", "记不住的话可以截图存一下",
       "后面收成的好坏和它关系很大", "这个做法是跟老菜农学来的", "别嫌麻烦这一步真的省不得",
       "镜头里拍的就是处理完的样子", "去年和今年两季都是这样做的"]


def _filler(start: int, stop: int) -> str:
    return "".join(f"{_S1[i % 7]}，{_S2[i % 11]}，{_S3[i % 13]}。" for i in range(start, stop))


REPLY_SENTENCE = "换成钛合金地钉，选二十厘米长的那种就能砸进硬地"
OCR2_SENTENCE = "闷蒸三十五秒后分三段注水"
VIDEO_SENTENCE = "开花以后没有蜜蜂，要拿电动牙刷贴着花序震动几秒帮它授粉。"
FLOORS_SENTENCE = "下山那段碎石坡一定要戴护膝，不然膝盖受不了"
LONG_OCR_SENTENCE = "最后一步：烤箱一百七十度烤二十五分钟，出炉倒扣放凉"
PARALLEL_SENTENCE = "深烘的豆子我一般建议大家用八十二度左右的热水来慢慢冲煮。"

# comments：[(主楼, [楼中楼回复…])]；ocr：{第几张图: 模拟的 OCR 结果}；transcript：模拟的转写结果
NOTES: dict[str, dict] = {
    # 目标 1：唯一关键词「钛合金地钉」只在第 2 楼的第 2 条楼中楼回复里
    REPLY: {"title": "新手露营装备清单", "desc": "第一次露营，把要带的东西列了一遍：帐篷、睡袋、炉头。",
            "images": [(640, 480)], "ocr": {1: "露营清单封面"},
            "comments": [("清单很全，收藏了慢慢看", ["回头照着买"]),
                         ("地面很硬的营地怎么固定帐篷？", ["普通铝钉容易弯", REPLY_SENTENCE, "学到了"]),
                         ("炉头推荐哪个牌子", [])]},
    # 目标 2：唯一关键词「闷蒸」只在第 2 张图的 OCR 里（三张图尺寸各不相同，方便核对拿到的是哪一张）
    OCR2: {"title": "手冲咖啡参数记录", "desc": "最近几包豆子的冲煮记录，参数都写在图里。",
           "images": [(640, 480), (600, 800), (800, 600)],
           "ocr": {1: "手冲记录 第一页\n豆子：水洗耶加雪菲", 2: f"第二页 冲煮参数\n粉水比一比十六\n{OCR2_SENTENCE}\n总时间两分十秒",
                   3: "第三页 风味\n柑橘 花香"},
           "comments": [("参数很细", [])]},
    # 目标 3：唯一关键词「电动牙刷」只在视频文字稿的后半段
    VIDEO: {"title": "阳台种番茄全过程", "desc": "从育苗到收果的视频记录。", "video": True, "images": [(1080, 1920)], "ocr": {},
            "transcript": _filler(0, 60) + VIDEO_SENTENCE + _filler(60, 77), "comments": []},
    # 干扰：标题几乎一样、评论区问了同一个问题，但没有那句证据
    DISTRACTOR: {"title": "新手露营装备清单（第二版）", "desc": "第二次露营补充的清单：多带一张地垫。",
                 "images": [(640, 480)], "ocr": {1: "露营清单第二版"},
                 "comments": [("地面很硬的营地怎么固定帐篷？", ["多压几块石头", "找软一点的地方扎"])]},
    # 探针：14 楼 × 每楼 2 条回复 = 42 条评论，证据在第 13 楼的回复里（机读版评论上限 30 条）
    FLOORS: {"title": "周末徒步路线讨论", "desc": "大家推荐一下周边的徒步路线。", "images": [(640, 480)], "ocr": {1: "徒步"},
             "comments": [(f"第{f}楼推荐一条自己走过的路线，风景不错",
                           [f"第{f}楼的回复一：路况怎么样", FLOORS_SENTENCE if f == 13 else f"第{f}楼的回复二：记得带登山杖"])
                          for f in range(1, 15)]},
    # 探针：第 2 张图的 OCR 有 41 行，证据在最后一行（机读版每图 OCR 上限 600 字）
    LONG_OCR: {"title": "烘焙配方长图", "desc": "配方都在图里。", "images": [(640, 480), (600, 800)],
               "ocr": {1: "配方封面", 2: "\n".join([f"第{i}行：低筋面粉一百克，细砂糖三十克，搅拌均匀备用" for i in range(1, 41)]
                                              + [LONG_OCR_SENTENCE])},
               "comments": []},
    # 探针：文字稿里两句只差关键参数的排比句（九十二度 / 八十二度），证据是后一句
    PARALLEL: {"title": "冲咖啡的水温怎么选", "desc": "聊聊不同烘焙度该用多热的水。", "video": True, "images": [(1080, 1920)], "ocr": {},
               "transcript": ("今天聊一下不同烘焙度的豆子该用多热的水。浅烘的豆子我一般建议大家用九十二度左右的热水来慢慢冲煮。"
                              "因为浅烘豆质地硬，萃取需要更高的温度才能把酸甜感带出来。中间这段先看一下磨豆机的刻度怎么调。"
                              + PARALLEL_SENTENCE + "水太热的话深烘豆容易冲出焦苦味。"),
               "comments": []},
    # 缺派生内容：视频还没转写（没有 transcript.json）；视频里讲的「沥干」哪儿都没有
    SILENT: {"title": "厨余堆肥桶开箱", "desc": "视频里讲了堆肥桶怎么用。", "video": True, "images": [(1080, 1920)], "ocr": {}, "comments": []},
    # 缺派生内容：第 2 张图 OCR 失败；图里写的「违约金」哪儿都没有
    OCR_FAIL: {"title": "租房合同注意事项", "desc": "两页笔记都在图里。", "images": [(640, 480), (600, 800)],
               "ocr": {1: "第一页 押金条款"}, "ocr_fail": {2}, "comments": []},
    # 探针：6 张图每张一行短 OCR，证据在第 5 张
    MANY_IMAGES: {"title": "一周便当菜单", "desc": "六张图，一天一张。", "images": [(640, 480)] * 6,
                  "ocr": {1: "周一 番茄炒蛋", 2: "周二 青椒肉丝", 3: "周三 清炒西兰花", 4: "周四 土豆炖牛腩",
                          5: "周五 照烧鸡腿配溏心蛋", 6: "周六 咖喱饭"},
                  "comments": []},
    # 缺派生内容：转写失败（transcript.json 记了 status=failed 和原因）
    ASR_FAIL: {"title": "磨刀石使用心得", "desc": "视频演示磨刀角度。", "video": True, "images": [(1080, 1920)], "ocr": {},
               "asr_fail": "识别服务没响应", "comments": []},
    # 缺派生内容：入了库但还没渲染（没有 agent.md）
    UNRENDERED: {"title": "还没渲染的收纳笔记", "desc": "抽屉分隔板的尺寸记录。", "images": [(640, 480)], "ocr": {}, "comments": [],
                 "render": False},
}


def _png(note_id: str, k: int, size: tuple[int, int]) -> bytes:
    from PIL import Image
    seed = int(note_id[-2:], 16) * 16 + k
    buf = io.BytesIO()
    Image.new("RGB", size, (seed * 37 % 256, seed * 91 % 256, seed * 151 % 256)).save(buf, "PNG")
    return buf.getvalue()


def _comment(note_id: str, floor: int, text: str, replies: list[str]) -> dict:
    cid = f"c{note_id[-6:]}{floor:03d}"
    return {"id": cid, "noteId": note_id, "content": text, "likeCount": "1", "createTime": 1780000100000 + floor * 60000,
            "ipLocation": "示例", "liked": False,
            "userInfo": {"userId": f"u{floor:04d}", "nickname": f"评论者{floor:02d}", "image": ""},
            "subCommentCount": str(len(replies)), "showTags": [],
            "subComments": [{"id": f"{cid}r{k}", "noteId": note_id, "content": reply, "likeCount": "0",
                             "createTime": 1780000200000 + floor * 100 + k, "ipLocation": "示例", "liked": False,
                             "userInfo": {"userId": f"r{floor:02d}{k:02d}", "nickname": f"回复者{floor}-{k}", "image": ""},
                             "showTags": []} for k, reply in enumerate(replies, start=1)]}


class _NoNet:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def close(self): pass
    def get(self, *a, **k): raise RuntimeError("合成库不联网")
    stream = get


class _HttpxShim:
    Client = _NoNet

    def __getattr__(self, name):
        return getattr(httpx, name)


def _note_of(path: object) -> str:
    return next(n for n in NOTES if n in str(path))


def build_library(monkeypatch, *note_ids: str) -> SimpleNamespace:
    """把选中的合成笔记入库、渲染、（视频）转写、建目录。返回 ctx / vault / images（每张图写进库里的原始字节）。"""
    base = json.loads(FIXTURE.read_text(encoding="utf-8"))
    images: dict[tuple[str, int], bytes] = {}

    def parse_input(text, client=None):
        nid = text.rsplit("/", 1)[-1]
        return {"note_id": nid, "xsec_token": "SYNTH", "canonical_url": xhs.CANONICAL_FMT.format(note_id=nid),
                "input_url": text, "input_kind": "url"}

    def fetch_detail(note_id, *a, **k):
        spec = NOTES[note_id]
        raw = json.loads(json.dumps(base))
        note = raw["data"]["note"]
        raw["feed_id"] = note["noteId"] = note_id
        note["title"], note["desc"] = spec["title"], spec["desc"]
        note["imageList"] = [{"width": w, "height": h, "urlDefault": f"https://example.invalid/{note_id}/{k}"}
                             for k, (w, h) in enumerate(spec["images"], start=1)]
        if spec.get("video"):
            note["type"] = "video"
            note["video"] = {"capa": {"duration": 1}, "media": {"stream": {"h264": [
                {"masterUrl": f"https://example.invalid/{note_id}/video.mp4", "codec": "h264", "width": 64, "height": 64}]}}}
        raw["data"]["comments"].update(
            list=[_comment(note_id, f, text, replies) for f, (text, replies) in enumerate(spec["comments"], start=1)],
            hasMore=False, cursor="")
        note["interactInfo"]["commentCount"] = str(sum(1 + len(replies) for _, replies in spec["comments"]))
        return raw

    def download_image(url, dest_dir, stem, *, client):
        nid, k = url.rsplit("/", 2)[-2:]
        size = NOTES[nid]["images"][int(k) - 1]
        payload = _png(nid, int(k), size)
        images[(nid, int(k))] = payload
        path = Path(dest_dir) / f"{stem}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return {"file": path.name, "requested_url": url, "mime": "image/png", "width": size[0], "height": size[1],
                "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(), "download_status": "ok", "error": None}

    def download_video(video, raw, prefix, client=None):
        assets = Path(raw) / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        shutil.copy2(TINY_VIDEO, assets / "video.mp4")
        return {"role": "video", "index": 1, "file": prefix + "/assets/video.mp4", "original_url": video.get("video_url"),
                "mime": "video/mp4", "bytes": (assets / "video.mp4").stat().st_size, "width": 64, "height": 64,
                "download_status": "ok", "error": None}

    def run_ocr(path, *a, **k):   # 模拟已完成的 OCR：按「哪篇的第几张图」给结果
        spec = NOTES[_note_of(path)]
        m = re.search(r"image-(\d+)", Path(path).name)
        n = int(m.group(1)) if m else 0
        if n in spec.get("ocr_fail", ()):
            return {"status": "failed", "ocr": "", "error": "OCR 引擎没返回结果"}
        return {"status": "ok", "ocr": spec["ocr"].get(n, ""), "error": None}

    audio_owner: dict[str, str] = {}   # 临时音轨路径 → 哪篇（RC1 起音轨抽到临时目录，路径里不再带笔记 id）

    def fake_ffmpeg(args, **kw):   # 抽音轨：只落一个占位文件，并记下这条音轨是从哪篇的视频抽的
        Path(args[-1]).write_bytes(b"RIFF")
        audio_owner[str(args[-1])] = _note_of(args[args.index("-i") + 1])
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def fake_asr(path, cfg=None, *, resume=None, deadline=None, on_progress=None):   # 模拟已完成的转写：按「哪篇」给结果
        spec = NOTES[audio_owner.get(str(path)) or _note_of(path)]
        if spec.get("asr_fail"):
            return {"status": "failed", "text": "", "code": "TRANSIENT.SERVICE_BUSY", "error": spec["asr_fail"],
                    "engine": "CapsWriter-Offline"}
        return {"status": "ok", "text": spec["transcript"], "code": "", "error": None, "engine": "CapsWriter-Offline"}

    monkeypatch.setattr(xhs, "parse_input", parse_input)
    monkeypatch.setattr(xhs, "fetch_detail", fetch_detail)
    monkeypatch.setattr(ingest, "httpx", _HttpxShim())
    monkeypatch.setattr(ingest, "download_image", download_image)
    monkeypatch.setattr(videos, "download", download_video)
    monkeypatch.setattr(vision, "run_ocr", run_ocr)
    monkeypatch.setattr(videos.subprocess, "run", fake_ffmpeg)
    monkeypatch.setattr(asr, "available", lambda cfg: True)
    monkeypatch.setattr(asr, "transcribe", fake_asr)
    monkeypatch.setattr(screentext, "extract", lambda path, duration=None, deadline=None: {"status": "ok", "segments": [], "text": ""})

    for nid in note_ids:
        ingest.ingest_url(f"https://example.invalid/{nid}", origin="synth")
        if NOTES[nid].get("render", True):
            render.render_item(xhs.SOURCE, nid, vision=True)
    for nid in note_ids:
        spec = NOTES[nid]
        if "transcript" in spec or spec.get("asr_fail"):
            code = videos.run(SimpleNamespace(target=f"xhs-{nid}", transcribe=True))   # 真实转写落盘 + 重渲染
            assert code == (2 if spec.get("asr_fail") else 0)
    catalog.build()
    vault = storage.vault_root()
    return SimpleNamespace(ctx=mt.Ctx(policy=Policy.build(vault, ["@xhs"]), local=False, who="测试"), vault=vault, images=images)


@pytest.fixture
def library(monkeypatch):
    return lambda *note_ids: build_library(monkeypatch, *note_ids)


# ---------------------------------------------------------------- 链路小工具（都只调 mcp_tools 的真实入口）

def search(lib, query: str) -> dict:
    return mt.search(lib.ctx, {"query": query})


def evidence(found: dict, keyword: str) -> list[tuple[str, dict]]:
    """命中段里原样出现关键词的 (笔记 id, 命中段)。只认命中段原文，不认「结果里有这篇」。"""
    return [(row["id"], hit) for row in found["results"] for hit in row.get("hits") or [] if keyword in hit["text"]]


def read_pages(lib, note_id: str, part: str | None = None, window: int = mt.READ_MAX) -> list[dict]:
    """按 next_offset 一页页读到头。"""
    pages, offset = [], 0
    while True:
        args = {"id": note_id, "offset": offset, "max_chars": window}
        if part:
            args["part"] = part
        page = mt.read(lib.ctx, args)
        pages.append(page)
        if page["next_offset"] is None:
            return pages
        assert page["next_offset"] > offset, "next_offset 不前进会读成死循环"
        offset = page["next_offset"]


def read_text(lib, note_id: str, part: str | None = None) -> str:
    return "".join(page["text"] for page in read_pages(lib, note_id, part))


def trace(lib, query: str, keyword: str, sentence: str, part: str) -> tuple[str, str | None]:
    """search → 用返回的 id read → 分节读到头。返回（走到哪一步, 笔记 id）。"""
    owners = list(dict.fromkeys(nid for nid, _ in evidence(search(lib, query), keyword)))
    if not owners:
        return "没搜到", None
    assert len(owners) == 1, f"证据命中混进了别篇：{owners}"
    note_id = owners[0]
    if not any(part in name for name in mt.read(lib.ctx, {"id": note_id, "max_chars": 1})["parts"]):
        return "搜到但读不到", note_id
    return ("读到" if sentence in read_text(lib, note_id, part) else "搜到但读不到"), note_id


def subsections(text: str) -> dict[str, str]:
    """「### 小标题」→ 这一小节的正文。"""
    out: dict[str, str] = {}
    for block in re.split(r"(?m)^### ", text)[1:]:
        head, _, body = block.partition("\n")
        out[head.strip()] = body
    return out


TARGETS = [
    pytest.param(REPLY, "钛合金地钉", REPLY_SENTENCE, "评论", "comments", id="楼中楼回复"),
    pytest.param(OCR2, "闷蒸", OCR2_SENTENCE, "图片 OCR", "ocr", id="第2张图OCR"),
    pytest.param(VIDEO, "电动牙刷", VIDEO_SENTENCE, "视频文字稿", "transcript", id="视频文字稿后半段"),
]
CORE = (REPLY, OCR2, VIDEO, DISTRACTOR)


# ---------------------------------------------------------------- 三类证据：search → read → 分节

@pytest.mark.parametrize("target, keyword, sentence, part, hit_type", TARGETS)
def test_search_then_read_returns_the_original_sentence(library, target, keyword, sentence, part, hit_type):
    lib = library(*CORE)
    found = search(lib, keyword)
    hits = evidence(found, keyword)
    assert hits, "没搜到：命中段里没有这个关键词"
    assert {nid for nid, _ in hits} == {target}, "证据命中只该落在目标笔记上"
    assert [hit["type"] for _, hit in hits] == [hit_type], "命中段的来源类型要对得上证据所在的地方"
    assert DISTRACTOR not in [row["id"] for row in found["results"]], "没有证据的干扰笔记不该被这个关键词带出来"

    assert trace(lib, keyword, keyword, sentence, part) == ("读到", target)

    # 用 search 返回的标识去读：整篇里有原句，分节读也有，而且这一节确实是 parts 里列出来的
    row = next(r for r in found["results"] if r["id"] == target)
    whole = mt.read(lib.ctx, {"id": row["id"]})
    assert whole["id"] == target and whole["title"] == NOTES[target]["title"]
    assert part in whole["parts"]
    assert sentence in read_text(lib, target)
    section = mt.read(lib.ctx, {"id": row["id"], "part": part})
    assert section["part"] == part and section["text"].startswith(f"## {part}")
    assert sentence in section["text"]

    # 没有混入别篇：别的笔记的正文、证据句一个字都不该出现在这篇的读取结果里
    text = read_text(lib, target)
    for other, other_sentence in ((REPLY, REPLY_SENTENCE), (OCR2, OCR2_SENTENCE), (VIDEO, VIDEO_SENTENCE)):
        if other != target:
            assert other_sentence not in text and NOTES[other]["desc"] not in text
    assert NOTES[DISTRACTOR]["desc"] not in text and "多压几块石头" not in text


def test_reply_evidence_is_read_back_under_its_own_floor(library):
    lib = library(*CORE)
    lines = mt.read(lib.ctx, {"id": REPLY, "part": "评论"})["text"].splitlines()
    at = next(i for i, line in enumerate(lines) if REPLY_SENTENCE in line)
    assert lines[at] == f"  - [c2.2] 回复者2-2：{REPLY_SENTENCE}", "楼中楼回复要带自己的楼号和说话人"
    parent = next(line for line in reversed(lines[:at]) if line.startswith("- ["))
    assert parent == "- [c2] 评论者02：地面很硬的营地怎么固定帐篷？", "回复要挂在它回答的那一楼下面"
    assert sum(REPLY_SENTENCE in line for line in lines) == 1


def test_ocr_evidence_belongs_to_image_2_and_image_tool_returns_that_image(library):
    lib = library(*CORE)
    hit = evidence(search(lib, "闷蒸"), "闷蒸")[0][1]
    assert hit["loc"] == "图2", "命中段盖住三张图，loc 只报真含关键词的那张"

    section = mt.read(lib.ctx, {"id": OCR2, "part": "图片 OCR"})
    by_image = subsections(section["text"])
    owners = [head for head, body in by_image.items() if OCR2_SENTENCE in body]
    assert owners == ["第2张（图2 · image-002.png）"], "读取分节后，这句只该出现在第 2 张图名下"

    # image 核实：read 给的第 2 张图路径，取回来的就是入库时写进去的第 2 张原图
    entry = next(img for img in section["images"] if img["n"] == 2)
    assert entry["path"].endswith("/raw/v0001/assets/image-002.png")
    got = mt.image(lib.ctx, {"path": entry["path"]})
    assert (got["width"], got["height"]) == NOTES[OCR2]["images"][1] == (600, 800)
    assert got["resized"] is False and got["mime"] == "image/png"
    assert got["_images"][0]["data"] == lib.images[(OCR2, 2)]
    assert got["_images"][0]["data"] not in (lib.images[(OCR2, 1)], lib.images[(OCR2, 3)])


def test_transcript_evidence_sits_in_the_second_half_and_can_be_reread_by_offset(library):
    lib = library(*CORE)
    section = read_text(lib, VIDEO, "视频文字稿")
    at = section.index(VIDEO_SENTENCE)
    assert at > len(section) / 2, "证据句应该在文字稿后半段"
    assert section.count(VIDEO_SENTENCE) == 1
    # 用字符位置定位复读：从这个 offset 起读一句的长度，拿到的就是原句
    again = mt.read(lib.ctx, {"id": VIDEO, "part": "视频文字稿", "offset": at, "max_chars": len(VIDEO_SENTENCE)})
    assert again["text"] == VIDEO_SENTENCE
    # 铺垫句一句没丢（都在，才说明「后半段」不是别的句子被删出来的）
    assert all(s in section.replace("\n", "") for s in re.findall(r"[^。]+。", _filler(0, 77)))


def test_video_position_has_no_timestamp_to_check(library):
    """若支持时间戳则核对视频位置；现在不支持，如实记录成 skip（-rs 能看到原因）。"""
    lib = library(VIDEO)
    obj = storage.object_dir(xhs.SOURCE, VIDEO)
    doc = storage.read_json(obj / "derived" / "transcript.json")
    hit = evidence(search(lib, "电动牙刷"), "电动牙刷")[0][1]
    section = mt.read(lib.ctx, {"id": VIDEO, "part": "视频文字稿"})["text"]
    stamped = (any(k in doc for k in ("segments", "timestamps", "words", "srt"))
               or any(k in hit for k in ("time", "start", "at", "ts"))
               or re.search(r"\d{1,2}:\d{2}", section) is not None)
    assert not stamped, "转写结果里出现时间信息了：把「视频位置对不对」的核对补进这条用例"
    pytest.skip("时间戳缺失：transcript.json 只存纯文本（status / text / engine），search 命中段和 read 结果都不带时间位置，"
                "视频位置只能核对到「文字稿后半段 / 第几个字符」，核对不到秒")


# ---------------------------------------------------------------- 短窗口：证据在第一页之后

@pytest.mark.parametrize("target, sentence, part, window", [
    pytest.param(REPLY, REPLY_SENTENCE, "评论", 60, id="楼中楼回复"),
    pytest.param(OCR2, OCR2_SENTENCE, "图片 OCR", 150, id="第2张图OCR"),
    pytest.param(VIDEO, VIDEO_SENTENCE, "视频文字稿", 400, id="视频文字稿后半段"),
])
def test_short_window_before_the_evidence_recovers_through_next_offset(library, target, sentence, part, window):
    lib = library(*CORE)
    first = mt.read(lib.ctx, {"id": target, "part": part, "max_chars": window})
    assert sentence not in first["text"], "前提：第一页要截在证据之前"
    assert first["next_offset"] == window and first["total_chars"] > window, "没读完要老实给 next_offset"

    pages = read_pages(lib, target, part, window)
    assert len(pages) > 1 and pages[-1]["next_offset"] is None
    joined = "".join(page["text"] for page in pages)
    assert sentence in joined, "顺着 next_offset 翻下去要能把证据找回来"
    assert joined == mt.read(lib.ctx, {"id": target, "part": part})["text"], "翻页拼起来不能多字少字"
    assert all(len(page["text"]) <= window for page in pages)
    # 证据从哪一页开始：不在第一页
    start = joined.index(sentence)
    assert start // window >= 1


# ---------------------------------------------------------------- 干扰笔记、词法命中

def test_similar_title_distractor_is_found_by_title_but_holds_no_evidence(library):
    lib = library(*CORE)
    by_title = [row["id"] for row in search(lib, "新手露营装备清单")["results"]]
    assert {REPLY, DISTRACTOR} <= set(by_title), "按标题搜，两篇都会出来——标题命中说明不了谁有证据"

    # 只有读了才分得清：目标读得到原句，干扰笔记问了同一个问题却没有这句回答
    assert REPLY_SENTENCE in read_text(lib, REPLY, "评论")
    distractor = read_text(lib, DISTRACTOR)
    assert "地面很硬的营地怎么固定帐篷？" in distractor
    assert REPLY_SENTENCE not in distractor and "钛合金" not in distractor
    assert trace(lib, "新手露营装备清单", "钛合金地钉", REPLY_SENTENCE, "评论") == ("读到", REPLY)


def test_keyword_hits_are_lexical_not_semantic(library):
    """本文件所有「搜到」都是字面命中：测试环境里语义一路没有结果（fail-open 退纯词法），
    换一种没有共同词的说法（意思相同）就搜不到这句。所以上面的绿只说明「词法检索 → 读取」这条链是通的，
    不能当成语义检索成功。"""
    from link_brain import retrieval
    lib = library(*CORE)
    for target, keyword in ((REPLY, "钛合金地钉"), (OCR2, "闷蒸"), (VIDEO, "电动牙刷")):
        assert retrieval.semantic_hits(keyword) is None, "语义一路在测试环境里应该是关着的"
        row = next(r for r in search(lib, keyword)["results"] if r["id"] == target)
        assert row["hits"] and all(keyword in hit["text"] for hit in row["hits"]), "每个命中段都是关键词的字面命中"
    paraphrase = "户外扎桩用啥金属"   # 和「换成钛合金地钉…」同一个意思，没有一个共同的词
    assert retrieval.semantic_hits(paraphrase) is None
    assert trace(lib, paraphrase, "钛合金", REPLY_SENTENCE, "评论") == ("没搜到", None)


# ---------------------------------------------------------------- 缺少派生内容：有没有老实说

def test_untranscribed_video_is_not_found_and_read_says_the_part_is_absent(library):
    lib = library(SILENT, VIDEO)
    assert trace(lib, "沥干", "沥干", "厨余要先沥干水分", "视频文字稿") == ("没搜到", None)
    whole = mt.read(lib.ctx, {"id": SILENT})
    assert "视频文字稿" not in whole["parts"] and "沥干" not in whole["text"]
    with pytest.raises(Denied) as err:
        mt.read(lib.ctx, {"id": SILENT, "part": "视频文字稿"})
    assert err.value.code == "NOT_FOUND"
    assert "没有「视频文字稿」这一段" in str(err.value) and "原文" in str(err.value), "要说清没有这一段、现有哪些段"
    # 没有把别篇的文字稿拿来顶替
    assert VIDEO_SENTENCE not in whole["text"]


def test_failed_ocr_is_reported_with_reason_and_the_original_image_stays_reachable(library):
    lib = library(OCR_FAIL)
    assert trace(lib, "违约金", "违约金", "提前退租违约金为一个月租金", "图片 OCR") == ("没搜到", None)
    section = mt.read(lib.ctx, {"id": OCR_FAIL, "part": "图片 OCR"})
    second = subsections(section["text"])["第2张（图2 · image-002.png）"]
    assert "识别失败：OCR 引擎没返回结果" in second, "OCR 失败要写明原因，不能装作这张图没字"
    assert "image-002.png" in second and "违约金" not in section["text"]
    entry = next(img for img in section["images"] if img["n"] == 2)
    assert mt.image(lib.ctx, {"path": entry["path"]})["_images"][0]["data"] == lib.images[(OCR_FAIL, 2)]


def test_unrendered_note_and_unknown_id_are_refused_not_answered(library):
    lib = library(UNRENDERED, REPLY)
    row = evidence(search(lib, "抽屉分隔板"), "抽屉分隔板")
    assert [nid for nid, _ in row] == [UNRENDERED], "前提：正文已入库，搜得到"
    with pytest.raises(Denied) as err:
        mt.read(lib.ctx, {"id": UNRENDERED})
    assert err.value.code == "NOT_FOUND", "没有机读版就拒绝，不拿别的内容顶替"
    with pytest.raises(Denied) as err:
        mt.read(lib.ctx, {"id": f"{0x101fff:024x}"})
    assert err.value.code == "NOT_FOUND" and "没有这篇" in str(err.value)


def test_unrendered_note_read_says_it_is_not_rendered_yet(library):
    lib = library(UNRENDERED)
    with pytest.raises(Denied) as err:
        mt.read(lib.ctx, {"id": UNRENDERED})
    assert "还没有机读版" in str(err.value)


def test_failed_transcription_reason_is_visible_when_reading(library):
    lib = library(ASR_FAIL)
    doc = storage.read_json(storage.object_dir(xhs.SOURCE, ASR_FAIL) / "derived" / "transcript.json")
    assert doc["status"] == "failed" and doc["error"] == "识别服务没响应"   # 前提：失败原因确实落盘了
    text = read_text(lib, ASR_FAIL)
    assert "语音转写失败：识别服务没响应" in text


def test_failed_transcription_reason_does_not_leak_local_paths(library, monkeypatch):
    path = storage.vault_root() / "a" / "video.mp4"
    monkeypatch.setitem(NOTES, ASR_FAIL, {**NOTES[ASR_FAIL], "asr_fail": f"打不开 {path}"})
    text = read_text(library(ASR_FAIL), ASR_FAIL)
    assert "语音转写失败：打不开 <vault>" in text and str(storage.vault_root()) not in text


# ---------------------------------------------------------------- 定位（search 命中段的 loc / speaker）

def test_search_hit_loc_and_speaker_point_at_the_reply_that_holds_the_keyword(library):
    lib = library(*CORE)
    hit = evidence(search(lib, "钛合金地钉"), "钛合金地钉")[0][1]
    assert hit["loc"].split("、")[0] == "c2.2" and "c1" not in hit["loc"].split("、")
    assert "回复者2-2" in hit["speaker"]


def test_search_hit_loc_names_the_image_that_holds_the_keyword(library):
    lib = library(MANY_IMAGES)
    hit = evidence(search(lib, "溏心蛋"), "溏心蛋")[0][1]
    assert hit["loc"] == "图5"


def test_read_and_image_agree_with_the_search_loc(library):
    lib = library(MANY_IMAGES, *CORE)
    assert trace(lib, "溏心蛋", "溏心蛋", "周五 照烧鸡腿配溏心蛋", "图片 OCR") == ("读到", MANY_IMAGES)
    section = mt.read(lib.ctx, {"id": MANY_IMAGES, "part": "图片 OCR"})
    owners = [head for head, body in subsections(section["text"]).items() if "溏心蛋" in body]
    assert owners == ["第5张（图5 · image-005.png）"]
    entry = next(img for img in section["images"] if img["n"] == 5)
    assert mt.image(lib.ctx, {"path": entry["path"]})["_images"][0]["data"] == lib.images[(MANY_IMAGES, 5)]
    assert trace(lib, "钛合金地钉", "钛合金地钉", REPLY_SENTENCE, "评论") == ("读到", REPLY)


# ---------------------------------------------------------------- 精选 / 去重略去的内容，读得回来

def test_reply_beyond_the_comment_budget_is_found_and_read_admits_the_omission(library):
    """「评论」一节只放精选 30 条，略去多少条、去哪儿读都写明（1209 起有 part=全部评论）。"""
    lib = library(FLOORS)
    assert trace(lib, "护膝", "护膝", FLOORS_SENTENCE, "评论") == ("搜到但读不到", FLOORS)
    section = read_text(lib, FLOORS, "评论")
    assert "[c10.2]" in section and "[c11]" not in section
    assert "（另有 12 条评论略去：超出上限 12 条；超出上限的要看：read 取 part=全部评论" in section, "略去了要说，还要说去哪儿读"
    # 原始评论 JSON 仍不开放
    raw = next(f for f in mt.read(lib.ctx, {"id": FLOORS, "max_chars": 1})["raw_files"] if f.endswith("mcp_raw.json"))
    with pytest.raises(Denied) as err:
        mt.read(lib.ctx, {"path": f"_archive/xiaohongshu/{FLOORS}/{raw}"})
    assert err.value.code == "FORBIDDEN"


def test_reply_beyond_the_comment_budget_can_be_read_back(library):
    lib = library(FLOORS)
    hit = evidence(search(lib, "护膝"), "护膝")[0][1]
    assert FLOORS_SENTENCE in hit["text"]   # 前提：搜到了，命中段里就是这句
    assert hit["loc"] == "c13.2" and "回复者13-2" in hit["speaker"]
    assert trace(lib, "护膝", "护膝", FLOORS_SENTENCE, "全部评论") == ("读到", FLOORS)
    floor = mt.read(lib.ctx, {"id": FLOORS, "part": hit["loc"]})["text"]   # search 给的 loc 原样拿来取那一楼
    assert floor.splitlines() == ["## 评论 c13", "", "- [c13] 评论者13：第13楼推荐一条自己走过的路线，风景不错",
                                  "  - [c13.1] 回复者13-1：第13楼的回复一：路况怎么样", f"  - [c13.2] 回复者13-2：{FLOORS_SENTENCE}"]
    with pytest.raises(Denied) as err:
        mt.read(lib.ctx, {"id": FLOORS, "part": "c99"})
    assert "c99" in str(err.value)


def test_reply_dropped_as_chatter_can_be_read_back_by_floor(library):
    """「学到了」算水话，精选和全部评论里都不写——可它在检索里，按楼号要取得回来。"""
    lib = library(REPLY)
    hit = evidence(search(lib, "学到了"), "学到了")[0][1]
    assert hit["loc"].split("、")[0] == "c2.3" and "回复者2-3" in hit["speaker"]
    assert "学到了" not in read_text(lib, REPLY, "全部评论")
    assert "- [c2.3] 回复者2-3：学到了" in mt.read(lib.ctx, {"id": REPLY, "part": "c2.3"})["text"]


def test_reply_that_mentions_someone_keeps_its_own_floor(library, monkeypatch):
    """楼中楼常以「回复 某某：」「@某某」开头；目录检索文字去掉了它们，认楼号时也要用同一份文字。"""
    monkeypatch.setitem(NOTES, REPLY, {**NOTES[REPLY], "comments": [
        ("普通铝钉行不行？", ["回复 评论者01: 用钢钉"]), ("地面很硬怎么办？", ["@评论者02 换钛合金钉"])]})
    lib = library(REPLY)
    hit = evidence(search(lib, "钛合金"), "钛合金")[0][1]
    assert hit["loc"] == "c2.1" and "回复者2-1" in hit["speaker"]
    assert "换钛合金钉" in mt.read(lib.ctx, {"id": REPLY, "part": hit["loc"]})["text"]


def test_long_ocr_is_read_to_the_last_line_and_the_image_is_reachable(library):
    """1209 起图上文字不截：长图最后一行读得到，loc 指对图，image 能拿到原图去核对。"""
    lib = library(LONG_OCR)
    hit = evidence(search(lib, "倒扣放凉"), "倒扣放凉")[0][1]
    assert hit["loc"] == "图2"
    assert trace(lib, "倒扣放凉", "倒扣放凉", LONG_OCR_SENTENCE, "图片 OCR") == ("读到", LONG_OCR)
    section = mt.read(lib.ctx, {"id": LONG_OCR, "part": "图片 OCR"})
    second = subsections(section["text"])["第2张（图2 · image-002.png）"]
    assert "第1行：" in second and second.rstrip().endswith(LONG_OCR_SENTENCE) and "（略）" not in second
    entry = next(img for img in section["images"] if img["n"] == 2)
    assert mt.image(lib.ctx, {"path": entry["path"]})["_images"][0]["data"] == lib.images[(LONG_OCR, 2)]


def test_parallel_sentence_differing_only_in_the_key_number_survives_in_the_transcript(library):
    lib = library(PARALLEL, VIDEO)
    hit = evidence(search(lib, "八十二度"), "八十二度")[0][1]
    assert PARALLEL_SENTENCE in hit["text"]   # 前提：搜到了，命中段里就是这句
    assert trace(lib, "八十二度", "八十二度", PARALLEL_SENTENCE, "视频文字稿") == ("读到", PARALLEL)


def test_search_window_lands_on_the_number_asked_for(library, monkeypatch):
    """长文字稿里「度」字开头就有：命中段要落在「八十二度」那句，不是第一个「度」。"""
    far = "浅烘用九十二度的水。" + _filler(0, 20) + PARALLEL_SENTENCE
    monkeypatch.setitem(NOTES, PARALLEL, {**NOTES[PARALLEL], "transcript": far})
    lib = library(PARALLEL)
    assert "八十二度" in search(lib, "八十二度")["results"][0]["hits"][0]["text"]
