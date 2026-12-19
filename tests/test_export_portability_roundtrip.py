"""#100 功能验收：导出收藏后把原库移走，包里的 Markdown / 图片 / 视频 / 附件还能不能离线打开。

来源：PR #103（origin/test/export-portability-roundtrip-100）。
在本地候选基线（d561657）上引入并同步 3 条新版预期（关图仍带附件、资源计数、机读版指路文案），
随后逐项修复 D1–D8 导出便携性缺陷并摘除全部 xfail。

做法（全部真跑，不是看 ZIP 文件名）：

1. 在临时目录造一个合成收藏库（三篇笔记，内容全是自造的）：
   - 甲：图文。三张图里第二张「登记了但文件丢了」；一张评论图；一个下载好的 PDF 附件（文件名带中文、空格、#、括号）
     和它转出的全文；可见笔记里有一条留言；有一条批注。标题带中文、空格、#、圆括号、方括号。
   - 乙：图文。`image-001.png`、`comment-c1a-001.png` 和甲**同名但字节不同**；另有一张下载失败的评论图（file 为空）。
   - 丙：视频。封面 + 视频文件。
2. 走真实的两个入口 `export_bundle`（带图 / 纯文字）和 `export_note_zip`（全量 / 不带视频和 PDF）。
3. 把 ZIP 挪到另一个临时根、解压，再把原合成库**改名隔离**，环境变量指到一个不存在的库。
4. 只在解压出来的目录里核对：解析实际导出的 Markdown / 索引里的引用，把目标字节读出来，和造库时登记的字节逐个比对
   （同名图有没有串、有没有死链、有没有指回原库或残留绝对路径）。外部来源链接（http/https）单独计数，不去请求。

没有验证的东西（别把这份测试当成它们的保证）：
- `笔记页.pdf` 的内容：这里把找浏览器这一步换成了「没找到」，不起真浏览器；只核对了「索引说有 ⇔ 包里真有」。
- 真实看图软件 / 播放器 / PDF 阅读器能不能打开：只比了字节和文件头，没有解码、没有播放。
- Obsidian、Typora 等对百分号编码链接、嵌套方括号链接文字的实际渲染：这里按 CommonMark 的写法自己解析。
- 评论语音、B 站来源、Word / Excel 附件：没造。
- 超长标题 / 超长问题在各系统上的文件名上限。

查看实测数字：`pytest tests/test_export_portability_roundtrip.py -s -k report`
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote
from zipfile import ZipFile

import pytest

from link_brain import archive_layout, answer_cache, note_print, storage
from link_brain import attachments as attachments_mod
from link_brain import export_bundle as eb

# --------------------------------------------------------------------------
# 合成素材（全是自造字节；域名用保留的 .invalid，不会解析）
# --------------------------------------------------------------------------

_PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7V\xbd\xfa\x00\x00\x00\x00IEND\xaeB`\x82")
_MP4_HEAD = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
_PDF_HEAD = b"%PDF-1.4\n"

VAULT_NAME = "原库 vault"          # 带中文和空格；也是「有没有残留原库路径」的搜索标记
OTHER_ROOT = "另一台 电脑"
ANSWER = "合成回答：三篇里只有甲带附件。"
QUESTION = "合成 问题 #1 (测试)"
ASKED_AT = "2026-10-05T10:00:00+11:00"

TITLE_A = "露营 清单 #话题 (上)[精选]"
TITLE_B = "夜骑 路线 #记录 (下)"
TITLE_C = "合成 竖屏 #测试 (短片)"
AUTHOR_A, AUTHOR_B, AUTHOR_C = "合成作者 甲", "合成作者 乙", "合成作者 丙"
ATTACHMENT_NAME = "装备 清单#1 (终版).pdf"
ATTACHMENT_DOC = "doc-a1"
VISIBLE_COMMENT = "合成留言：下次带防潮垫"
ANNOTATION = "合成批注：第三张图最有用"


def _png(tag: str) -> bytes:
    return _PNG + tag.encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_text(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))   # 不走文本模式：Windows 上不要把 \n 悄悄换成 \r\n


def _write_json(path: Path, value) -> None:
    _write_text(path, json.dumps(value, ensure_ascii=False, indent=1))


def _attachment_line(sid: str) -> str:
    """和真实生成器（render.py:1396-1408）同样的写法：链接相对 <对象>/derived/agent.md。"""
    down = quote(f"../attachments/{ATTACHMENT_NAME}", safe="/.")
    return (f"- 附件：{ATTACHMENT_NAME}（已存本地） [下载文件]({down})"
            f" · [附件正文 Markdown](attachments/{ATTACHMENT_DOC}.md)")


def _asset_hint_line(sid: str) -> str:
    return (f"原图在 `_archive/xiaohongshu/{sid}/raw/v0001/assets/`"
            "（image-NNN.webp 按图号；评论图 comment-<评论id>-N.webp），需要看原图用 image。")


def _header_line(url: str, author: str) -> str:
    return f"来源 {url} · 作者 {author} · 发布 2026-10-01 · v1"


def _agent_md(sid, title, author, url, body, figures, comment_line, attachment=False) -> str:
    """手写的机读版。结构行照抄真实生成器的输出格式；`test_synthetic_agent_md_matches_real_generator` 在装齐依赖的
    环境里拿真实 `render_agent_md` 对一遍，免得这里写的是生成器根本不会产出的东西。"""
    lines = [f"# {title}", "", _header_line(url, author), ""]
    if attachment:
        lines += ["## 外链", "", _attachment_line(sid), ""]
    lines += ["## 原文", "", body, ""]
    if figures:
        lines += ["## 图片 OCR", "", _asset_hint_line(sid), ""]
        for k, (file_name, ocr) in enumerate(figures, 1):
            lines += [f"### 第{k}张（图{k} · {file_name}）", "", "图上文字：", "", ocr, ""]
    if comment_line:
        lines += ["## 评论", "", *comment_line, ""]
    return "\n".join(lines)


def _add_note(lib, key, sid, title, author, *, kind="normal", media, figures=(), comment_lines=(),
              attachment=False, visible_comment="", annotation=""):
    """往合成库里放一篇。media: [(role, 文件名|None, 字节|None, 额外字段)]；字节为 None = 文件不落盘。"""
    vault = lib.vault
    obj = vault / "_archive" / "xiaohongshu" / sid
    assets = obj / "raw" / "v0001" / "assets"
    assets.mkdir(parents=True)
    (obj / "derived").mkdir()
    item_id = f"xhs-{sid}"
    url = f"https://example.invalid/explore/{sid}"
    entries = []
    for n, (role, file_name, data, extra) in enumerate(media, 1):
        entry = {"role": role, "index": n, "file": f"raw/v0001/assets/{file_name}" if file_name else None,
                 "original_url": f"https://example.invalid/media/{sid}/{n}", "download_status": "ok" if data else "failed"}
        entry.update(extra)
        if data is not None:
            (assets / file_name).write_bytes(data)
            entry.update({"bytes": len(data), "sha256": _sha(data)})
            label = Path(file_name).stem
            assert _sha(data) not in lib.origin, "合成字节必须两两不同，不然没法判断串没串"
            lib.origin[_sha(data)] = (key, label)
            lib.data[(key, label)] = data
        else:
            entry["error"] = "synthetic: not on disk"
        entries.append(entry)
    declared = []
    if attachment:
        declared = [{"name": ATTACHMENT_NAME, "doc_id": ATTACHMENT_DOC, "status": "metadata_only",
                     "url": f"https://example.invalid/file/{ATTACHMENT_DOC}"}]
        pdf = _PDF_HEAD + f"% synthetic attachment of {sid}\n%%EOF\n".encode("utf-8")
        (obj / "attachments").mkdir()
        (obj / "attachments" / ATTACHMENT_NAME).write_bytes(pdf)
        _write_json(obj / "attachments.json", {"schema_version": 1, "files": [
            {"doc_id": ATTACHMENT_DOC, "name": ATTACHMENT_NAME, "file": ATTACHMENT_NAME, "bytes": len(pdf),
             "sha256": _sha(pdf), "downloaded_at": "2026-10-02T10:05:00+11:00"}]})
        fulltext = f"# {ATTACHMENT_NAME}\n\n合成附件全文：帐篷、睡袋、头灯。\n"
        (obj / "derived" / "attachments").mkdir()
        _write_text(obj / "derived" / "attachments" / f"{ATTACHMENT_DOC}.md", fulltext)
        lib.origin[_sha(pdf)] = (key, "attachment")
        lib.data[(key, "attachment")] = pdf
        lib.data[(key, "attachment-fulltext")] = fulltext.encode("utf-8")
    visible_rel = f"Web/Xiaohongshu/{sid}.md"
    meta = {"item_id": item_id, "source": "xiaohongshu", "source_id": sid, "current_version": 1, "title": title,
            "canonical_url": url, "kind": kind, "author": {"nickname": author, "user_id": f"u-{sid}"},
            "published_at": "2026-10-01T10:00:00+11:00", "first_archived_at": "2026-10-02T10:00:00+11:00",
            "last_checked_at": "2026-10-02T10:00:00+11:00", "visible_note": visible_rel, "images_complete": True,
            "comments_complete": "complete", "attachments_status": "downloaded" if attachment else "none"}
    _write_json(obj / "meta.json", meta)
    body = f"合成正文 {key}：只为测试导出，没有任何真实内容。"
    _write_json(obj / "raw" / "v0001" / "source.json", {
        "source": "xiaohongshu",
        "note": {"title": title, "body": body, "kind": kind, "author": {"nickname": author, "user_id": f"u-{sid}"},
                 "attachments": declared, "hashtags": [], "images": []},
        "comments": []})
    _write_json(obj / "raw" / "v0001" / "manifest.json", {"media": entries})
    _write_text(obj / "derived" / "agent.md", _agent_md(sid, title, author, url, body, figures, comment_lines, attachment))
    visible = vault / visible_rel
    visible.parent.mkdir(parents=True, exist_ok=True)
    text = f"---\ncssclasses: [link-brain]\n---\n# {title}\n\n{body}\n"
    if visible_comment:
        text += ("\n<!-- link-brain:comments:start -->\n> [!link-brain-comment]\n"
                 f"> 「20261003 人」{visible_comment}\n"
                 "<!-- link-brain: id=c1 actor=human target=none status=open -->\n"
                 "<!-- link-brain:comments:end -->\n")
    _write_text(visible, text)
    if annotation:
        _write_json(obj / "notes.json", {"starred": True, "starred_at": "2026-10-03T09:00:00+11:00",
                                         "annotations": [{"id": "n1", "ts": "2026-10-03T09:01:00+11:00", "text": annotation}]})
    item = {"id": item_id, "title": title, "author": author, "source": "xiaohongshu", "note": visible_rel,
            "agent_md": f"_archive/xiaohongshu/{sid}/derived/agent.md", "url": url}
    lib.items[key] = item
    lib.obj[key] = obj
    _write_json(vault / "_archive" / "catalog-data.json", {"items": list(lib.items.values())})
    return item


@pytest.fixture
def lib(tmp_path, monkeypatch):
    """合成收藏库（还没导出）。自己把库和 ~/.link-brain 指到 tmp，不依赖 conftest 的同名保护。"""
    vault = tmp_path / VAULT_NAME
    (vault / "_archive").mkdir(parents=True)
    monkeypatch.setenv("LINK_BRAIN_VAULT", str(vault))
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "lb-home"))
    monkeypatch.setattr(answer_cache, "index_path", lambda: tmp_path / "answers.json")
    monkeypatch.setattr(note_print, "find_browser", lambda: None)   # 不起真浏览器；笔记页.pdf 的内容不在本测试范围
    lib = SimpleNamespace(tmp=tmp_path, vault=vault, items={}, obj={}, origin={}, data={})
    _add_note(lib, "A", "synth-note-a", TITLE_A, AUTHOR_A, attachment=True,
              media=[("note_image", "image-001.png", _png("A-image-1"), {}),
                     ("note_image", "image-002.png", None, {"download_status": "ok"}),   # 登记了，文件丢了
                     ("note_image", "image-003.png", _png("A-image-3"), {}),
                     ("comment_image", "comment-c1a-001.png", _png("A-comment"), {"index": 1, "comment_id": "c1a"})],
              figures=[("image-001.png", "合成图一的字"), ("image-002.png", "合成图二的字"), ("image-003.png", "合成图三的字")],
              comment_lines=["- [c1] 路人：合成评论，带一张图", "  - 评论图1 comment-c1a-001.png：合成评论图的字"],
              visible_comment=VISIBLE_COMMENT, annotation=ANNOTATION)
    _add_note(lib, "B", "synth-note-b", TITLE_B, AUTHOR_B,
              media=[("note_image", "image-001.png", _png("B-image-1"), {}),            # 和甲同名，字节不同
                     ("note_image", "image-002.png", _png("B-image-2"), {}),
                     ("comment_image", "comment-c1a-001.png", _png("B-comment"), {"index": 1, "comment_id": "c1a"}),
                     ("comment_image", None, None, {"index": 1, "comment_id": "c2b"})],   # 下载失败：file 为空
              figures=[("image-001.png", "乙图一的字"), ("image-002.png", "乙图二的字")],
              comment_lines=["- [c1] 路人：乙的合成评论", "  - 评论图1 comment-c1a-001.png：乙评论图的字"])
    _add_note(lib, "C", "synth-note-c", TITLE_C, AUTHOR_C, kind="video",
              media=[("video_cover", "cover-001.png", _png("C-cover"), {}),
                     ("video", "video.mp4", _MP4_HEAD + b"synthetic-video-C" * 240, {"index": 1})])
    # 造库自检：库自己的附件盘点认为甲的附件是「下载好了」。放在 fixture 里，免得缺陷用例的 xfail 把造库错误也吞掉
    report = attachments_mod.inventory(lib.obj["A"])
    assert (report["status"], report["missing"]) == ("downloaded", 0), report
    return lib


# --------------------------------------------------------------------------
# 导出 → 搬走 → 解压 → 隔离原库
# --------------------------------------------------------------------------

def _rename_with_retry(src: Path, dst: Path) -> None:
    last = None
    for _ in range(25):
        try:
            os.rename(src, dst)
            return
        except PermissionError as exc:   # Windows：刚关的句柄偶尔要等一下
            last = exc
            gc.collect()
            time.sleep(0.2)
    raise last


def _relocate(lib, key: str, result: dict) -> SimpleNamespace:
    """把一个导出包搬到「另一台电脑」并解压。成员名先查一遍：不许绝对路径、盘符、反斜杠、.. 。"""
    source = Path(result["path"])
    assert source.is_file() and source.suffix == ".zip", result
    downloads = lib.tmp / OTHER_ROOT / "下载"
    downloads.mkdir(parents=True, exist_ok=True)
    moved = Path(shutil.move(str(source), str(downloads / source.name)))
    root = lib.tmp / OTHER_ROOT / "解压" / key
    with ZipFile(moved) as archive:
        assert archive.testzip() is None, f"{key}: ZIP 校验和不对"
        names = archive.namelist()
        assert len(names) == len(set(names)), f"{key}: 包里有重名成员（后一个会盖掉前一个）: {names}"
        for name in names:
            parts = name.split("/")
            assert not name.startswith("/") and "\\" not in name and ":" not in name and ".." not in parts, name
        archive.extractall(root)
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    assert files == sorted(n for n in names if not n.endswith("/")), f"{key}: 解压出来的文件和成员表对不上"
    return SimpleNamespace(key=key, result=result, zip=moved, root=root, names=names)


@pytest.fixture(params=["visible", "hidden"])
def world(request, lib, monkeypatch):
    """跑完五次真实导出，把包搬走解压，再把原库改名隔离。之后的核对只许碰解压目录。
    hidden = 先用真的迁移命令换成隐藏布局（`._archive` + `_attachments`，作者本机就是这种）再导出，要求完全一样。"""
    if request.param == "hidden":
        moved = archive_layout.migrate("hidden", vault=lib.vault, log_dir=lib.tmp / "migrate-logs")
        assert moved["ok"] and (lib.vault / "._archive").is_dir() and not (lib.vault / "_archive").exists(), moved
        lib.obj = {k: lib.vault / "._archive" / o.relative_to(lib.vault / "_archive") for k, o in lib.obj.items()}
    ids = [lib.items[k]["id"] for k in "ABC"]
    results = {
        "bundle": eb.export_bundle(ids, True, ANSWER, QUESTION, ASKED_AT),
        "bundle_text": eb.export_bundle(ids, False, "", "合成 纯文字 #2"),
        "note_a": eb.export_note_zip(ids[0]),
        "note_b": eb.export_note_zip(ids[1]),
        "note_c": eb.export_note_zip(ids[2]),
        "note_c_lite": eb.export_note_zip(ids[2], include_video=False, include_pdf=False),
    }
    packs = {key: _relocate(lib, key, result) for key, result in results.items()}
    leftovers = sorted(p.name for p in (lib.vault / "收藏导出").iterdir())
    assert leftovers == [], f"导出目录里还有没搬走的东西: {leftovers}"
    isolated = lib.tmp / (VAULT_NAME + "（已隔离）")
    _rename_with_retry(lib.vault, isolated)
    monkeypatch.setenv("LINK_BRAIN_VAULT", str(lib.tmp / "已经不存在的库"))
    assert not lib.vault.exists() and not storage.vault_root().exists()
    return SimpleNamespace(lib=lib, packs=packs, tmp=lib.tmp, origin=lib.origin, data=lib.data, items=lib.items)


# --------------------------------------------------------------------------
# 解析导出物里的引用（只用标准库）
# --------------------------------------------------------------------------

_TEXT_SUFFIXES = {".md", ".markdown", ".html", ".htm", ".json", ".txt", ".csv"}
_MD_TARGET = re.compile(r"\]\((<[^>\n]+>|[^()\s]+)\)")          # [字](目标)、![字](目标)；字里允许嵌套方括号
_WIKI_TARGET = re.compile(r"!?\[\[([^\]\n|#]+)")                   # [[目标]]、![[目标|别名]]
_HTML_TARGET = re.compile(r"""\b(?:src|href)\s*=\s*["']([^"'\n]+)["']""", re.I)
_BARE_URL = re.compile(r"https?://[^\s)>\]`\"']+")
_EXTERNAL = re.compile(r"^(?:https?|mailto|obsidian):", re.I)
_ABSOLUTE = re.compile(r"^(?:/|\\\\|[A-Za-z]:[\\/]|file:)", re.I)
# 正文里出现的本机绝对路径：盘符路径、file://、常见的 POSIX 根目录
_ABS_IN_TEXT = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/](?!/)|file://|(?<![\w:/.-])/(?:tmp|home|Users|private|var|mnt|root)/")


def _text_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in _TEXT_SUFFIXES)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")   # 解不出 UTF-8 本身就是便携性问题，让它直接报错


def _classify(root: Path, holder: Path, target: str) -> SimpleNamespace:
    """一条引用 → external / anchor / absolute / escape / dead / ok（ok 时带上读到的字节）。"""
    raw = target.strip().strip("<>")
    ref = SimpleNamespace(holder=holder.relative_to(root).as_posix(), target=raw, kind="", path=None, data=None)
    if _EXTERNAL.match(raw):
        ref.kind = "external"
    elif raw.startswith("#"):
        ref.kind = "anchor"
    elif _ABSOLUTE.match(raw):
        ref.kind = "absolute"
    else:
        local = unquote(re.split(r"[#?]", raw, maxsplit=1)[0])   # 文件名里的 # 在链接里是 %23，裸 # 之后是锚点
        resolved = Path(os.path.normpath(holder.parent / local))
        ref.path = resolved
        try:
            resolved.relative_to(root)
        except ValueError:
            ref.kind = "escape"      # 指到解压目录外面去了：搬走以后必然打不开
        else:
            if resolved.is_file():
                ref.kind, ref.data = "ok", resolved.read_bytes()
            else:
                ref.kind = "dead"
    return ref


def _refs(root: Path, only: Path | None = None) -> list[SimpleNamespace]:
    out, seen = [], set()
    for holder in ([only] if only else _text_files(root)):
        text = _read(holder)
        targets = [m.group(1) for m in _MD_TARGET.finditer(text)]
        targets += [m.group(1).strip() for m in _WIKI_TARGET.finditer(text)]
        targets += [m.group(1) for m in _HTML_TARGET.finditer(text)]
        targets += [m.group(0).rstrip(".,;，。；") for m in _BARE_URL.finditer(text)]
        for target in targets:
            if (holder, target) not in seen:
                seen.add((holder, target))
                out.append(_classify(root, holder, target))
    return out


def _broken(refs) -> list[str]:
    return sorted(f"{r.holder} -> {r.target} [{r.kind}]" for r in refs if r.kind in {"dead", "escape", "absolute"})


def _leaks(world, root: Path) -> list[str]:
    """包里任何文件（含二进制）出现原库目录名 / 临时根 / 导出用的临时目录前缀；文本里再查一遍通用的本机绝对路径。"""
    tmp = world.tmp
    needles = {VAULT_NAME: "原库目录名", "lb-zip-": "导出临时目录", "lb-print-": "打印临时目录"}
    for form in {str(tmp), str(tmp.resolve()), tmp.as_posix(), tmp.resolve().as_posix()}:
        needles[form] = "临时根绝对路径"
    found = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        blob = path.read_bytes()
        rel = path.relative_to(root).as_posix()
        for needle, what in needles.items():
            if needle.encode("utf-8") in blob:
                found.append(f"{rel}: {what}")
        if path.suffix.lower() in _TEXT_SUFFIXES:
            for line in blob.decode("utf-8").splitlines():
                if _ABS_IN_TEXT.search(line):
                    found.append(f"{rel}: 本机绝对路径 | {line.strip()[:120]}")
    return sorted(set(found))


def _origin(world, path: Path):
    """包里一个文件 → 造库时登记的 (哪篇, 哪个素材)；不认识的字节返回 None。"""
    return world.origin.get(_sha(path.read_bytes()))


def _section(text: str, heading: str) -> list[str]:
    """Markdown 里某个 `## 标题` 下面的列表项（到下一个 ## 为止）。"""
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == heading
        elif inside and line.startswith("- "):
            lines.append(line[2:].strip())
    return lines


def _top(pack) -> Path:
    tops = sorted({name.split("/")[0] for name in pack.names})
    assert len(tops) == 1, f"单篇压缩包应该只有一个顶层文件夹: {tops}"
    return pack.root / tops[0]


def _packed(world, folder: Path) -> list:
    """文件夹里每个文件对应的素材来源，按文件名排序。"""
    return [_origin(world, p) for p in sorted(folder.iterdir())] if folder.is_dir() else []


def _bundle_notes(world, pack) -> dict:
    """索引.md 里「- [标题](文件)」→ {标题: 那篇的 Markdown 路径}。链接必须真的能打开。"""
    index = pack.root / "索引.md"
    notes = {}
    for line in _read(index).splitlines():
        m = re.match(r"^- \[(.*)\]\(([^()\s]+)\)$", line)
        if m:
            ref = _classify(pack.root, index, m.group(2))
            assert ref.kind == "ok", f"索引里的链接打不开: {line} [{ref.kind}]"
            assert m.group(1) not in notes, f"索引里同一个标题出现两次: {m.group(1)}"
            notes[m.group(1)] = ref.path
    return notes


def _image_refs(world, pack, note_md: Path) -> list:
    """一篇 Markdown 里所有 ![..](..) 的目标 → 素材来源；打不开的直接报错。"""
    out = []
    for m in re.finditer(r"!\[[^\]\n]*\]\(([^()\s]+)\)", _read(note_md)):
        ref = _classify(pack.root, note_md, m.group(1))
        assert ref.kind == "ok", f"{note_md.name}: 图片引用打不开 {m.group(1)} [{ref.kind}]"
        assert ref.data.startswith(_PNG[:8]), f"{note_md.name}: {m.group(1)} 不是 PNG 文件头"
        out.append(world.origin.get(_sha(ref.data)))
    return out


EXPECT_IMAGES = {   # 承诺打包、且库里确实有文件的图
    "A": [("A", "image-001"), ("A", "image-003"), ("A", "comment-c1a-001")],
    "B": [("B", "image-001"), ("B", "image-002"), ("B", "comment-c1a-001")],
    "C": [("C", "cover-001")],
}
TITLES = {"A": TITLE_A, "B": TITLE_B, "C": TITLE_C}


# --------------------------------------------------------------------------
# 通过的用例：承诺打包的东西，搬走以后确实打得开
# --------------------------------------------------------------------------

def test_bundle_with_images_opens_offline(world):
    """多篇包（带图）：索引 → 每篇 Markdown → 每张图与附件，逐级读到字节；同名图没有串；缺的图在索引里点了名。"""
    pack = world.packs["bundle"]
    result = pack.result
    notes = _bundle_notes(world, pack)
    assert set(notes) == set(TITLES.values())
    assert _read(pack.root / "回答与摘录.md") == ANSWER
    referenced = []
    for key, title in TITLES.items():
        got = _image_refs(world, pack, notes[title])
        assert sorted(got) == sorted(EXPECT_IMAGES[key]), f"{title}: 这篇引用到的图不对（串图 / 丢图）: {got}"
        referenced += got
        text = _read(notes[title])
        assert world.items[key]["url"] in text and f"合成正文 {key}" in text
    packed = _packed(world, pack.root / "images")
    assert None not in packed and sorted(packed) == sorted(referenced), "images/ 里有没被任何一篇引用的文件，或有认不出的字节"
    assert result["images"] == len(packed) == 7 and result["notes"] == 3 and result["attachments"] == 1
    assert (pack.root / "attachments" / f"01-{ATTACHMENT_NAME}").read_bytes() == world.data[("A", "attachment")]
    assert (pack.root / "attachments" / f"01-{ATTACHMENT_DOC}.md").read_bytes() == world.data[("A", "attachment-fulltext")]
    expected_missing = [f"{TITLE_A}：raw/v0001/assets/image-002.png", f"{TITLE_B}：图片未下载"]
    assert result["missing"] == expected_missing
    assert _section(_read(pack.root / "索引.md"), "## 未能打包的图片") == expected_missing
    refs = _refs(pack.root)
    assert _broken(refs) == [] and _leaks(world, pack.root) == []
    # 外部来源链接单独看：只确认它是 http(s)，不去请求
    external = {r.target for r in refs if r.kind == "external"}
    assert {world.items[k]["url"] for k in "ABC"} <= external
    assert all(t.startswith("https://example.invalid/") for t in external), external


def test_bundle_text_only_excludes_media_and_links_resolve(world):
    """多篇包（关图）：不带任何图片文件和图片引用，但保留附件原件与全文；全部本地链接都能打开；没有把「主动不带图」记成「缺失」。"""
    pack = world.packs["bundle_text"]
    notes = _bundle_notes(world, pack)
    assert set(notes) == set(TITLES.values())
    assert not (pack.root / "images").exists()
    root_files = sorted(p.name for p in pack.root.iterdir() if p.is_file())
    assert len(root_files) == 4 and all(name.endswith(".md") for name in root_files)
    assert (pack.root / "attachments" / f"01-{ATTACHMENT_NAME}").read_bytes() == world.data[("A", "attachment")]
    assert (pack.root / "attachments" / f"01-{ATTACHMENT_DOC}.md").read_bytes() == world.data[("A", "attachment-fulltext")]
    assert sorted(p.suffix for p in pack.root.rglob("*") if p.is_file()) == [".md"] * 5 + [".pdf"]
    for title, path in notes.items():
        assert _image_refs(world, pack, path) == [], f"{title}: 关图包里不该有图片引用"
    assert pack.result["images"] == 0 and pack.result["attachments"] == 1 and pack.result["missing"] == []
    assert _broken(_refs(pack.root)) == [] and _leaks(world, pack.root) == []
    assert "未能打包的图片" not in _read(pack.root / "索引.md")
    assert not (pack.root / "回答与摘录.md").exists()


@pytest.mark.parametrize("key", ["note_a", "note_b", "note_c"])
def test_note_zip_resources_open_offline(world, key):
    """单篇包（全量）：图、评论图、视频、附件原件和全文逐个比对字节；索引里的张数和包里真有的一致；没有残留原库路径。"""
    pack = world.packs[key]
    note = key[-1].upper()
    top = _top(pack)
    index = _read(top / "索引.md")
    counts = pack.result["counts"]
    images = _packed(world, top / "images")
    comments = _packed(world, top / "comments")
    videos = _packed(world, top / "video")
    expected = EXPECT_IMAGES[note]
    assert sorted(images) == sorted(x for x in expected if not x[1].startswith("comment-")), images
    assert sorted(comments) == sorted(x for x in expected if x[1].startswith("comment-")), comments
    assert videos == ([("C", "video")] if note == "C" else []), videos
    for folder in ("images", "comments"):
        for path in sorted((top / folder).iterdir()) if (top / folder).is_dir() else []:
            assert path.read_bytes().startswith(_PNG[:8]), path.name
    assert f"- 原图 {len(images)} 张（images/）" in index and counts["images"] == len(images)
    assert f"- 评论图 {len(comments)} 张、评论语音 0 条（comments/）" in index and counts["comment_images"] == len(comments)
    assert f"- 视频 {len(videos)} 个（video/）" in index and counts["video"] == len(videos)
    if note == "C":
        video = top / "video" / "video.mp4"
        assert video.read_bytes() == world.data[("C", "video")] and video.read_bytes()[4:8] == b"ftyp"
    if note == "A":
        original = top / "attachments" / ATTACHMENT_NAME            # 文件名里的中文、空格、#、括号原样保留
        assert original.read_bytes() == world.data[("A", "attachment")] and original.read_bytes().startswith(b"%PDF-")
        assert (top / "attachments" / f"{ATTACHMENT_DOC}.md").read_bytes() == world.data[("A", "attachment-fulltext")]
        assert "- 附件 1 个（attachments/）" in index and counts["attachments"] == 1
        assert VISIBLE_COMMENT in _read(top / "留言.md") and ANNOTATION in _read(top / "批注.md")
        assert "图片：raw/v0001/assets/image-002.png" in pack.result["missing"]
        assert "图片：raw/v0001/assets/image-002.png" in _section(index, "## 缺什么")
    else:
        assert not (top / "attachments").exists() and "- 附件 0 个（attachments/）" in index
    if note == "B":
        assert pack.result["missing"] == ["评论图：未下载"] == _section(index, "## 缺什么")
    if note == "C":
        assert pack.result["missing"] == [] and "## 缺什么" not in index
    body = top / "正文与识图.md"
    assert f"合成正文 {note}" in _read(body) and world.items[note]["url"] in _read(body)
    assert ("笔记页.pdf（渲染版）" in index) == (top / "笔记页.pdf").is_file()   # 索引说有 ⇔ 包里真有
    refs = _refs(pack.root)
    assert _broken(refs) == []
    assert _leaks(world, pack.root) == []
    if note == "A":   # 附件下载与全文两条链接都通，读到的字节与原库一致
        down_target = quote(f"attachments/{ATTACHMENT_NAME}", safe="/.")
        down = [r for r in refs if r.kind == "ok" and r.target == down_target]
        assert len(down) == 1 and down[0].data == world.data[("A", "attachment")]
        full = [r for r in refs if r.kind == "ok" and r.target == f"attachments/{ATTACHMENT_DOC}.md"]
        assert len(full) == 1 and full[0].data == world.data[("A", "attachment-fulltext")]


def test_note_zip_excluding_video_and_pdf(world):
    """单篇包（不带视频、不带 PDF）：视频和 PDF 确实没进包，其余照旧；主动不带的东西没有被记成「缺什么」。"""
    lite, full = world.packs["note_c_lite"], world.packs["note_c"]
    top = _top(lite)
    index = _read(top / "索引.md")
    assert not (top / "video").exists() and not (top / "笔记页.pdf").exists()
    assert (_top(full) / "video" / "video.mp4").is_file()
    assert _packed(world, top / "images") == [("C", "cover-001")]
    assert lite.result["counts"]["video"] == 0 and "- 视频 0 个（video/）" in index
    assert "这次没放笔记页.pdf" in index
    assert lite.result["missing"] == [] and "## 缺什么" not in index
    assert not any(world.data[("C", "video")] == p.read_bytes() for p in lite.root.rglob("*") if p.is_file())
    assert lite.zip.name != full.zip.name and lite.zip.stat().st_size < full.zip.stat().st_size
    assert _broken(_refs(lite.root)) == [] and _leaks(world, lite.root) == []


def test_same_named_images_never_cross_between_notes(world):
    """甲、乙都有 image-001.png 和 comment-c1a-001.png（字节不同）：每个包里各自的字节只出现在各自那篇下面。"""
    bundle = world.packs["bundle"]
    notes = _bundle_notes(world, bundle)
    for key, other in (("A", "B"), ("B", "A")):
        got = _image_refs(world, bundle, notes[TITLES[key]])
        assert (key, "image-001") in got and (key, "comment-c1a-001") in got
        assert not [x for x in got if x[0] != key], f"{TITLES[key]} 下面出现了别篇的图: {got}"
        top = _top(world.packs[f"note_{key.lower()}"])
        packed = [x for folder in ("images", "comments") for x in _packed(world, top / folder)]
        assert (key, "image-001") in packed and (key, "comment-c1a-001") in packed
        assert not [x for x in packed if x is None or x[0] != key], f"{TITLES[key]} 的单篇包里有别篇的图: {packed}"
        assert not [x for x in packed if x[0] == other]
    assert world.data[("A", "image-001")] != world.data[("B", "image-001")]


def test_same_title_and_author_notes_do_not_overwrite_in_bundle(lib):
    """标题和作者都一样的两篇：多篇包里各有一份 Markdown，各带各的图（后一篇不盖掉前一篇）。"""
    _add_note(lib, "D", "synth-note-d", TITLE_A, AUTHOR_A,
              media=[("note_image", "image-001.png", _png("D-image-1"), {})],
              figures=[("image-001.png", "丁图一的字")])
    result = eb.export_bundle([lib.items["A"]["id"], lib.items["D"]["id"]], True, "", "合成 同名 #3")
    pack = _relocate(lib, "same-title", result)
    world = SimpleNamespace(origin=lib.origin, data=lib.data)
    bodies = sorted(p for p in pack.root.glob("*.md") if p.name != "索引.md")
    assert len(bodies) == 2 and result["notes"] == 2
    owners = sorted({x[0] for x in _image_refs(world, pack, path)} == {"A"} for path in bodies)
    assert owners == [False, True]
    assert sorted(x for path in bodies for x in _image_refs(world, pack, path)) == sorted(
        EXPECT_IMAGES["A"] + [("D", "image-001")])
    links = [line for line in _read(pack.root / "索引.md").splitlines() if line.startswith(f"- [{TITLE_A}](")]
    assert len(links) == len(set(links)) == 2


def test_repeat_export_does_not_overwrite_previous(lib, monkeypatch):
    """同一秒、同样参数再导一次：得到新文件（（2）、（3）），上一份的字节一点没动，也不留 .part 半成品。"""
    class Frozen(eb.datetime):
        @classmethod
        def now(cls, tz=None):
            return eb.datetime(2026, 10, 9, 1, 2, 3)

    monkeypatch.setattr(eb, "datetime", Frozen)
    ids = [lib.items[k]["id"] for k in "ABC"]
    runs = {
        "多篇包": lambda: eb.export_bundle(ids, True, ANSWER, QUESTION, ASKED_AT),
        "单篇包": lambda: eb.export_note_zip(ids[0], include_pdf=False),
    }
    for label, run in runs.items():
        first = Path(run()["path"])
        before = _sha(first.read_bytes())
        second = Path(run()["path"])
        third = Path(run()["path"])
        assert len({first, second, third}) == 3, label
        assert second.name == first.stem + "（2）.zip" and third.name == first.stem + "（3）.zip", label
        assert _sha(first.read_bytes()) == before, f"{label}: 重复导出改动了上一份"
        for path in (first, second, third):
            with ZipFile(path) as archive:
                assert archive.testzip() is None
        with ZipFile(first) as a, ZipFile(second) as b:   # 同样的输入，两份里的每个文件内容一致
            assert a.namelist() == b.namelist()
            assert all(a.read(n) == b.read(n) for n in a.namelist()), label
    folder = lib.vault / "收藏导出"
    assert sorted(p.suffix for p in folder.iterdir()) == [".zip"] * 6


def _survey(world) -> list[dict]:
    rows = []
    for key, pack in world.packs.items():
        refs = _refs(pack.root)
        media = [p for p in pack.root.rglob("*") if p.is_file() and p.suffix.lower() not in _TEXT_SUFFIXES]
        rows.append({
            "export": key,
            "links_ok": sum(r.kind == "ok" for r in refs),
            "bytes_ok": sum(_origin(world, p) is not None for p in media),
            "bytes_unknown": sum(_origin(world, p) is None for p in media),
            "external": len({r.target for r in refs if r.kind == "external"}),
            "missing": list(pack.result["missing"]),
            "broken": _broken(refs),
            "leaks": _leaks(world, pack.root),
        })
    return rows


def test_report_opened_counts(world):
    """实测数字（`-s` 能看到）：每个导出物里读通了多少条本地链接、多少个媒体字节对上了、缺什么、断在哪。
    这里把当前的数字钉住：以后数字变了（多了死链 / 少了文件）这条会先红。"""
    rows = _survey(world)
    print("\n[#100 导出便携性往返] 原库已改名隔离，以下全部来自解压目录")
    for row in rows:
        print(f"- {row['export']}: 本地链接读通 {row['links_ok']} 条；媒体/附件字节对上 {row['bytes_ok']} 个"
              f"（认不出 {row['bytes_unknown']} 个）；外部链接 {row['external']} 个（未请求）")
        leaks = [x for x in row["leaks"] if "本机绝对路径" in x] or row["leaks"]
        for label, items in (("清单列为缺失", row["missing"]), ("打不开", row["broken"]), ("残留路径", leaks)):
            for item in items:
                print(f"    {label}: {item}")
    got = {r["export"]: (r["links_ok"], r["bytes_ok"], r["bytes_unknown"], len(r["missing"]), len(r["broken"])) for r in rows}
    assert got == {
        "bundle": (12, 8, 0, 2, 0),        # 3 条索引链接 + 7 张图 + 2 条甲的附件链接（原件 + 全文）；0 条死链
        "bundle_text": (5, 1, 0, 0, 0),    # 3 条索引链接 + 2 条甲的附件链接；0 条死链
        "note_a": (2, 4, 0, 1, 0),         # 附件下载与全文 2 条链接全通；缺失只有真丢的 image-002.png
        "note_b": (0, 3, 0, 1, 0),
        "note_c": (0, 2, 0, 0, 0),
        "note_c_lite": (0, 1, 0, 0, 0),
    }, got
    assert sum(r["bytes_ok"] for r in rows) == 19 and sum(r["links_ok"] for r in rows) == 19
    assert sum(len(r["broken"]) for r in rows) == 0 and sum(len(r["leaks"]) for r in rows) == 0


def test_synthetic_agent_md_matches_real_generator(lib):
    """缺陷 D3 / D5 依赖机读版里的两行（附件链接、原图位置提示）。这里拿真实生成器对一遍，确认不是手写出来的假象。
    生成器要用到 rapidfuzz / httpx；没装就跳过（CI 装了）。"""
    pytest.importorskip("rapidfuzz")
    pytest.importorskip("httpx")
    from link_brain import render as render_mod

    sid = "synth-note-a"
    source = storage.read_json(lib.obj["A"] / "raw" / "v0001" / "source.json")
    for att in source["note"]["attachments"]:   # render.py:1636-1645 渲染前在内存里做的回填，这里照做
        att.update({"file": f"attachments/{ATTACHMENT_NAME}", "status": "downloaded",
                    "file_rel": f"{storage.attachments_rel('xiaohongshu', sid)}/{ATTACHMENT_NAME}"})
    source["comments"] = [{"comment_id": "c1a", "text": "合成评论，带一张图", "author": {"nickname": "路人", "user_id": "u-x"}}]
    vision = {"images": [
        {"asset": "raw/v0001/assets/image-001.png", "status": "ok", "ocr": "帐篷要选双层防雨的款式"},
        {"asset": "raw/v0001/assets/image-002.png", "status": "ok", "ocr": "睡袋按夜里最低气温来挑"},
        {"asset": "raw/v0001/assets/image-003.png", "status": "ok", "ocr": "头灯记得多带一组电池"}]}
    meta = storage.read_json(lib.obj["A"] / "meta.json")
    real = render_mod.render_agent_md(source=source, vision=vision, meta=meta).splitlines()
    mine = (lib.obj["A"] / "derived" / "agent.md").read_text(encoding="utf-8").splitlines()
    for line in (_attachment_line(sid), _asset_hint_line(sid), f"# {TITLE_A}", _header_line(meta["canonical_url"], AUTHOR_A),
                 "## 外链", "## 原文", "## 图片 OCR", "图上文字：", "## 评论",
                 "### 第1张（图1 · image-001.png）", "### 第3张（图3 · image-003.png）"):
        assert line in mine and line in real, line


# --------------------------------------------------------------------------
# 已修复的缺陷回归（原 PR #103 D1–D8，已全部摘除 xfail）
# --------------------------------------------------------------------------

def test_defect_bundle_md_leaks_original_vault_absolute_path(world):
    """D1：多篇包不泄露原库绝对路径（盘符 / 用户名 / 临时目录）。"""
    leaks = _leaks(world, world.packs["bundle"].root) + _leaks(world, world.packs["bundle_text"].root)
    assert leaks == []


def test_defect_note_zip_lists_packed_attachment_as_missing(world):
    """D2：已下载并打进包的附件不再被误报到 missing / 索引「缺什么」。"""
    pack = world.packs["note_a"]
    top = _top(pack)
    if (top / "attachments" / ATTACHMENT_NAME).read_bytes() != world.data[("A", "attachment")]:
        pytest.fail("前提不成立：附件原件没有完整进包")
    listed = [x for x in pack.result["missing"] + _section(_read(top / "索引.md"), "## 缺什么") if x.startswith("附件")]
    assert listed == []


def test_defect_note_zip_attachment_download_link_is_dead(world):
    """D3：单篇包和多篇包里的附件下载与全文链接改写为包内相对路径，搬走原库后都能点开。"""
    pack = world.packs["note_a"]
    assert _broken(_refs(pack.root, only=_top(pack) / "正文与识图.md")) == []
    assert _broken(_refs(world.packs["bundle"].root)) == []
    assert _broken(_refs(world.packs["bundle_text"].root)) == []


def test_defect_note_zip_image_numbers_do_not_match_figure_numbers(world):
    """D4：缺图后单篇包图片文件名仍与图号一致（图3 仍是 images/03.png，不顺延成 02.png）。"""
    top = _top(world.packs["note_a"])
    told = _read(top / "正文与识图.md") + _read(top / "索引.md")
    unmatched = []
    for path in sorted((top / "images").iterdir()):
        figure = int(_origin(world, path)[1].rsplit("-", 1)[1])      # 这张图在库里的图号
        same_number = path.stem.isdigit() and int(path.stem) == figure
        mapped = any(f"images/{path.name}" in line and f"image-{figure:03d}" in line for line in told.splitlines())
        if not (same_number or mapped):
            unmatched.append(f"images/{path.name} 实际是图{figure}")
    assert unmatched == []


def test_defect_exported_md_points_into_original_archive(world):
    """D5：导出后的 Markdown 不再残留 `_archive/`、`._archive/`、`read_asset` 或「需要看原图用 image」。"""
    hits = []
    for key in ("bundle", "bundle_text", "note_a"):
        root = world.packs[key].root
        for path in _text_files(root):
            hits += [
                f"{key}/{path.relative_to(root).as_posix()}: {line.strip()[:80]}"
                for line in _read(path).splitlines()
                if "_archive/" in line or "read_asset" in line or "需要看原图用 image" in line
            ]
    assert hits == []


def test_defect_text_only_bundle_index_mentions_absent_images_folder(world):
    """D6：关图多篇包的索引不再提到不存在的 images 文件夹。"""
    root = world.packs["bundle_text"].root
    if (root / "images").exists():
        pytest.fail("前提不成立：纯文字包里出现了 images/")
    assert "images" not in _read(root / "索引.md")


def test_defect_excluded_video_indistinguishable_from_no_video(world):
    """D7：单篇包主动不带视频时，索引能和本来就没有视频的笔记区分开。"""
    def video_lines(key):
        lines = _read(_top(world.packs[key]) / "索引.md").splitlines()[1:]   # 第一行是标题，不算
        return [line for line in lines if "视频" in line or "video" in line]

    assert video_lines("note_c_lite") != video_lines("note_a")   # 甲没有视频；丙有视频但这次没带


def test_defect_failed_bundle_export_leaves_partial_zip(lib):
    """D8：多篇包导出中途失败时不留下半成品 .zip 或 .part。"""
    (lib.obj["B"] / "derived" / "agent.md").unlink()   # 第二篇的机读版读不到
    failed = False
    try:
        eb.export_bundle([lib.items["A"]["id"], lib.items["B"]["id"]], True, "", "合成 半截 #4")
    except Exception:   # noqa: BLE001 - 具体异常类型不是这里要钉的
        failed = True
    if not failed:
        pytest.fail("前提变了：缺一篇机读版时导出不再报错，请改写这条用例")
    folder = lib.vault / "收藏导出"
    left = [p.name for p in sorted(folder.iterdir())] if folder.is_dir() else []
    assert left == []


# --------------------------------------------------------------------------
# 补充边界回归：旧版指路文案、真缺失附件、无视频笔记关视频导出
# --------------------------------------------------------------------------

def test_legacy_read_asset_and_doubt_paths_are_rewritten(lib):
    """旧库里带 read_asset 指路与识图存疑原图路径的机读版，导出后都不再指向 _archive/。"""
    agent_path = lib.obj["A"] / "derived" / "agent.md"
    old = agent_path.read_text(encoding="utf-8").replace("需要看原图用 image。", "需要看原图用 read_asset。")
    old += "\n识图存疑（模糊），文字仅供参考，以原图为准。原图：_archive/xiaohongshu/synth-note-a/raw/v0001/assets/image-003.png\n"
    _write_text(agent_path, old)

    note_pack = _relocate(lib, "legacy_note", eb.export_note_zip(lib.items["A"]["id"], include_pdf=False))
    body_note = _read(_top(note_pack) / "正文与识图.md")
    assert "_archive/" not in body_note and "read_asset" not in body_note
    assert "原图：images/03.png" in body_note

    bundle_pack = _relocate(lib, "legacy_bundle", eb.export_bundle([lib.items["A"]["id"]], True, "", "旧文案"))
    md_files = [p for p in bundle_pack.root.glob("*.md") if p.name != "索引.md"]
    assert len(md_files) == 1
    body_bundle = _read(md_files[0])
    assert "_archive/" not in body_bundle and "read_asset" not in body_bundle
    assert "原图：images/01-0002.png" in body_bundle


def test_truly_missing_attachment_still_reported_in_note_zip(lib):
    """确实没下载到本地的附件，单篇包仍如实列在 missing 和索引「缺什么」里。"""
    src_path = lib.obj["B"] / "raw" / "v0001" / "source.json"
    src = storage.read_json(src_path)
    src["note"]["attachments"] = [{"name": "未下附件.pdf", "doc_id": "doc-miss", "status": "metadata_only"}]
    _write_json(src_path, src)

    pack = _relocate(lib, "missing_att", eb.export_note_zip(lib.items["B"]["id"], include_pdf=False))
    assert "附件：未下附件.pdf" in pack.result["missing"]
    assert "附件：未下附件.pdf" in _section(_read(_top(pack) / "索引.md"), "## 缺什么")


def test_no_video_note_with_include_video_false_does_not_claim_excluded(lib):
    """本来就没有视频的笔记传 include_video=False 时，不误报「这次没放视频」。"""
    pack = _relocate(lib, "no_vid_lite", eb.export_note_zip(lib.items["A"]["id"], include_video=False, include_pdf=False))
    idx = _read(_top(pack) / "索引.md")
    assert "这次没放视频" not in idx
    assert "- 视频 0 个（video/）" in idx
