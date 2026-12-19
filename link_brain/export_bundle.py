"""Portable Markdown and optional original images, without modifying archived notes."""
import json
import os
import re
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from urllib.parse import quote, unquote
from . import layout, storage
from .mdsafe import neutralize  # 1001 C-2：导出包里的回答/机读版解压后常被拖回 vault

_ARCHIVE = "(?:" + "|".join(map(re.escape, layout.ARCHIVE_NAMES)) + ")"   # 两种归档布局的目录名
_ARCHIVE_HINT_RE = re.compile(
    rf"^原图在 `{_ARCHIVE}/[^`\n]+`（[^）\n]*），需要看原图用 (?:read_asset|image)。$",
    re.M,
)
_DOUBT_ARCHIVE_RE = re.compile(rf"原图：({_ARCHIVE}/[^\s]+/raw/v\d+/assets/([^\s）)]+))")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^()\s]+)\)")
_FIG_NO_RE = re.compile(r"(?:image|cover)-(\d+)")


def _figure_number(entry, source_name, seq, used):
    """为导出图片确定与机读版图号一致的编号：优先文件名里的图号，其次 manifest.index，最后按槽位顺延。"""
    num = None
    for cand in (entry.get("file"), source_name):
        if cand:
            m = _FIG_NO_RE.search(str(cand))
            if m and int(m.group(1)) > 0:
                num = int(m.group(1))
                break
    if num is None:
        raw_idx = entry.get("index")
        if isinstance(raw_idx, int) and raw_idx > 0:
            num = raw_idx
    if num is None or num in used:
        num = seq
        while num in used:
            num += 1
    used.add(num)
    return num


def _rewrite_agent_md_for_export(
    text,
    *,
    image_hint,
    img_map=None,
    att_orig_map=None,
    att_md_map=None,
):
    """改写机读版里指向原库的路径与工具名，让导出包搬走后链接都能离线打开。"""
    img_map = img_map or {}
    att_orig_map = att_orig_map or {}
    att_md_map = att_md_map or {}

    text = _ARCHIVE_HINT_RE.sub(image_hint, text)

    def _replace_doubt(m):
        basename = m.group(2)
        packed = img_map.get(basename)
        return f"原图：{packed}" if packed else f"原图：{basename}（未随包导出）"

    text = _DOUBT_ARCHIVE_RE.sub(_replace_doubt, text)

    def _replace_link(m):
        label, raw_target = m.group(1), m.group(2)
        if re.match(r"^(?:https?|mailto|obsidian):", raw_target, re.I) or raw_target.startswith("#"):
            return m.group(0)
        local = unquote(raw_target.split("#", 1)[0].split("?", 1)[0])
        is_att = (
            label in ("下载文件", "附件正文 Markdown")
            or "/attachments/" in f"/{local}"
            or "/_attachments/" in f"/{local}"
        )
        if not is_att:
            return m.group(0)
        basename = local.rsplit("/", 1)[-1]
        mapped = None
        if label == "附件正文 Markdown":
            mapped = att_md_map.get(basename)
        else:
            mapped = att_orig_map.get(basename) or att_md_map.get(basename)
        if mapped:
            return f"[{label}]({quote(mapped, safe='/.')})"
        return m.group(0)

    return _MD_LINK_RE.sub(_replace_link, text)


def _bundle_intro(include_images, has_images, has_attachments):
    parts = ["Markdown"]
    if has_images:
        parts.append("images")
    if has_attachments:
        parts.append("attachments")
    if len(parts) == 1:
        if not include_images:
            return "本次导出仅含文字（未打包原图），解压后可将 Markdown 文件直接交给 AI 工具。"
        return "解压后可将 Markdown 文件直接交给 AI 工具。"
    joined = f"{'、'.join(parts[:-1])} 与 {parts[-1]}"
    if not include_images:
        return f"本次导出未打包原图，解压后可将 {joined} 文件夹一起交给 AI 工具。"
    return f"解压后可将 {joined} 文件夹一起交给 AI 工具。"


def export_bundle(ids, include_images=True, answer="", question="选中收藏", asked_at=None):
    vault = storage.vault_root()
    data = json.loads((storage.archive_root(vault) / "catalog-data.json").read_text(encoding="utf-8"))
    by_id = {item["id"]: item for item in data["items"]}
    selected = [by_id[key] for key in dict.fromkeys(ids) if key in by_id]
    if not selected and not answer:
        raise ValueError("没有找到选中的收藏，请刷新目录")
    folder = vault / "收藏导出"
    folder.mkdir(exist_ok=True)
    def safe(value):
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value)).strip(" .")[:90] or "未命名"
    stamp = datetime.fromisoformat(asked_at.replace("Z", "+00:00")).astimezone() if asked_at and asked_at != "unknown" else datetime.now()
    time_label = "提问时间未记录" if asked_at == "unknown" else stamp.strftime("%Y%m%d-%H%M%S")
    stem = f"{safe(question)}_{len(selected)}篇_{time_label}"
    destination = folder / (stem + ".zip")
    repeat = 2
    while destination.exists() or destination.with_name(destination.name + ".part").exists():
        destination = folder / f"{stem}（{repeat}）.zip"
        repeat += 1
    part = destination.with_name(destination.name + ".part")
    missing, note_links, count, att_count, att_files_packed = [], [], 0, 0, 0
    try:
        with ZipFile(part, "w", ZIP_DEFLATED) as archive:
            if answer:
                archive.writestr("回答与摘录.md", neutralize(answer))
            names = set()
            att_names = set()
            for n, item in enumerate(selected, 1):
                channel = {"xiaohongshu": "小红书"}.get(item.get("source"), item.get("source") or "小红书")
                base = safe(item["title"]) + "_" + safe(item.get("author") or "未知作者") + "_" + safe(channel)
                name = base + ".md"
                if name in names:
                    name = base + f"_{n}.md"
                names.add(name)
                note_links.append(f"- [{item['title']}]({quote(name)})")
                agent_path = storage.vault_path(item["agent_md"], vault)
                obj = agent_path.parent.parent
                body = agent_path.read_text(encoding="utf-8")
                img_map = {}
                img_lines = []
                if include_images:
                    meta = json.loads((obj / "meta.json").read_text(encoding="utf-8"))
                    raw = obj / "raw" / f"v{meta['current_version']:04d}"
                    manifest = json.loads((raw / "manifest.json").read_text(encoding="utf-8"))
                    note_img_seq = 0
                    used_figs = set()
                    for media in manifest.get("media", []):
                        role = media.get("role")
                        if role not in {"note_image", "video_cover", "comment_image"}:
                            continue
                        if role in ("note_image", "video_cover"):
                            note_img_seq += 1
                        file = media.get("file")
                        source = obj / file if file and file.startswith("raw/") else raw / (file or "")
                        if not file or not source.is_file():
                            missing.append(f"{item['title']}：{file or '图片未下载'}")
                            continue
                        count += 1
                        target = f"images/{n:02d}-{count:04d}{source.suffix}"
                        archive.write(source, target)
                        img_map[source.name] = target
                        safe_sname = source.name.replace("]", "")
                        if role == "note_image":
                            fig = _figure_number(media, source.name, note_img_seq, used_figs)
                            alt = f"图{fig} · {safe_sname}"
                        elif role == "video_cover":
                            alt = f"视频封面 · {safe_sname}"
                        else:
                            alt = f"评论图 · {safe_sname}"
                        img_lines.append(f"\n![{alt}]({target})\n")
                # 附件：原件 + 转出的全文（不随 include_images 关闭）
                item_atts = []
                att_orig_map = {}
                att_md_map = {}
                att_dir = storage.attachments_dir_of(obj)
                if att_dir.is_dir():
                    for f in sorted(att_dir.iterdir()):
                        if f.is_file() and not f.name.endswith((".json", ".part")):
                            target = f"attachments/{n:02d}-{f.name}"
                            if target in att_names:
                                target = f"attachments/{n:02d}-{att_count + 1}-{f.name}"
                            att_names.add(target)
                            archive.write(f, target)
                            att_count += 1
                            att_files_packed += 1
                            att_orig_map[f.name] = target
                            item_atts.append((f.name, target))
                dmd = storage.attachments_dir_of(obj, fulltext=True)
                if dmd.is_dir():
                    for f in sorted(dmd.glob("*.md")):
                        target = f"attachments/{n:02d}-{f.name}"
                        if target in att_names:
                            target = f"attachments/{n:02d}-全文-{f.name}"
                        att_names.add(target)
                        archive.writestr(target, neutralize(f.read_text(encoding="utf-8")))
                        att_files_packed += 1
                        att_md_map[f.name] = target
                        item_atts.append((f.name, target))
                image_hint = (
                    "原图见文末「## 原图」（文件在 `images/` 目录）。"
                    if include_images
                    else "（本次导出未包含原图文件。）"
                )
                body = _rewrite_agent_md_for_export(
                    body,
                    image_hint=image_hint,
                    img_map=img_map,
                    att_orig_map=att_orig_map,
                    att_md_map=att_md_map,
                )
                # 1218：导出包会被拿去给别的 AI / 别人，只写收藏库内的相对路径，不露本机绝对路径（用户名、盘符）
                note_rel = str(item.get("note") or "").replace("\\", "/")
                body += f"\n\n## 来源\n\n{item.get('url', '')}\n" + (f"\n本地原文（收藏库内）：{note_rel}\n" if note_rel else "")
                if include_images:
                    body += "\n## 原图\n" + "".join(img_lines)
                if item_atts:
                    body += "\n## 附件\n"
                    for fname, target in item_atts:
                        body += f"\n- [{fname}]({quote(target, safe='/.')})\n"
                archive.writestr(name, neutralize(body))
            index = ["# 收藏资料", "", _bundle_intro(include_images, count > 0, att_files_packed > 0), "", *note_links]
            if missing:
                index.extend(["", "## 未能打包的图片", *[f"- {x}" for x in missing]])
            archive.writestr("索引.md", "\n".join(index))
        os.replace(part, destination)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
    if answer:
        from . import answer_cache  # Lot D：回填答案索引的 export_path；失败不挡导出
        answer_cache.attach_export(question, asked_at, destination)
    return {"path": str(destination), "notes": len(selected), "images": count, "attachments": att_count, "missing": missing}


def run(args):
    import sys
    request = json.load(sys.stdin)
    result = export_bundle(request.get("ids", []), request.get("images", True), request.get("answer", ""), request.get("question", "选中收藏"), request.get("asked_at"))
    print(json.dumps(result, ensure_ascii=False))
    return 0


# --------------------------------------------------------------------------
# 批次 D · F3-c：单篇压缩包（这一篇的全部本地资料）
# --------------------------------------------------------------------------

def _safe_name(value, n=90):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "")).strip(" .")[:n].strip(" .") or "未命名"


def _object_media(obj, meta, roles):
    """按 manifest 顺序给出 (role, 源文件路径|None, 条目)。file 以 raw/ 开头按对象目录，否则按 raw/vNNNN。"""
    raw = obj / "raw" / f"v{int(meta['current_version']):04d}"
    manifest = json.loads((raw / "manifest.json").read_text(encoding="utf-8"))
    for media in manifest.get("media", []):
        role = media.get("role")
        if role not in roles:
            continue
        file = media.get("file")
        src = (obj / file if file.startswith("raw/") else raw / file) if file else None
        yield role, (src if src is not None and src.is_file() else None), media


def _fmt_size(size):
    return f"{size / 1024 / 1024:.0f} MB" if size >= 1024 * 1024 else f"{max(1, size // 1024)} KB"


def export_note_zip(item_id, *, include_video=True, include_pdf=True):
    import os
    import shutil
    import sys
    import tempfile
    from zipfile import ZIP_STORED
    from . import comments as comments_mod
    from . import note as note_mod
    from . import note_print
    from . import render as render_mod

    d = note_print.load_object(item_id)
    obj, meta, note = d["dir"], d["meta"], d["note"]
    title = d["title"]
    author = (note.get("author") or {}).get("nickname") or "未知作者"
    folder = storage.vault_root() / "收藏导出"
    folder.mkdir(exist_ok=True)
    stem = f"{_safe_name(title, 60)}_{_safe_name(author, 30)}_{datetime.now():%Y%m%d-%H%M%S}"
    destination = folder / (stem + ".zip")
    repeat = 2
    while destination.exists() or destination.with_name(destination.name + ".part").exists():
        destination = folder / f"{stem}（{repeat}）.zip"
        repeat += 1
    top = _safe_name(title, 60)
    part = destination.with_name(destination.name + ".part")
    counts = {"images": 0, "comment_images": 0, "comment_audio": 0, "video": 0, "attachments": 0}
    missing, have = [], []
    tmp = Path(tempfile.mkdtemp(prefix="lb-zip-"))
    try:
        with ZipFile(part, "w", ZIP_DEFLATED) as zf:
            img_seq = 0
            used_figs = set()
            img_map = {}
            per_comment = {}
            excluded_videos = 0
            roles = {"note_image", "video_cover", "comment_image", "comment_audio", "video"}
            for role, src, entry in _object_media(obj, meta, roles):
                if role in ("note_image", "video_cover"):
                    img_seq += 1
                    if src is None:
                        missing.append(f"图片：{entry.get('file') or '未下载'}")
                        continue
                    fig = _figure_number(entry, src.name, img_seq, used_figs)
                    rel_img = f"images/{fig:02d}{src.suffix}"
                    zf.write(src, f"{top}/{rel_img}")
                    img_map[src.name] = rel_img
                    counts["images"] += 1
                elif role in ("comment_image", "comment_audio"):
                    kind = "图" if role == "comment_image" else "语音"
                    if src is None:
                        missing.append(f"评论{kind}：{entry.get('file') or '未下载'}")
                        continue
                    floor = re.sub(r"[^0-9A-Za-z_-]", "", str(entry.get("floor") or entry.get("comment_id") or "x"))[:24] or "x"
                    per_comment[floor] = per_comment.get(floor, 0) + 1
                    rel_cmt = f"comments/c{floor}-{per_comment[floor]}{src.suffix}"
                    zf.write(src, f"{top}/{rel_cmt}")
                    img_map[src.name] = rel_cmt
                    counts["comment_images" if role == "comment_image" else "comment_audio"] += 1
                elif role == "video":
                    if not include_video:
                        excluded_videos += 1
                        continue
                    if src is None or entry.get("download_status") != "ok":
                        missing.append("视频：没下载")
                        continue
                    print(f"[export] 打包视频（{_fmt_size(src.stat().st_size)}）", file=sys.stderr, flush=True)
                    zf.write(src, f"{top}/video/video{src.suffix or '.mp4'}", compress_type=ZIP_STORED)
                    counts["video"] += 1
            # 附件：原件 + 转出的全文
            att_orig_map = {}
            att_md_map = {}
            packed_att_names = set()
            used_att_targets = set()
            att_dir = storage.attachments_dir_of(obj)
            if att_dir.is_dir():
                for f in sorted(att_dir.iterdir()):
                    if f.is_file() and not f.name.endswith((".json", ".part")):
                        rel_att = f"attachments/{f.name}"
                        zf.write(f, f"{top}/{rel_att}")
                        att_orig_map[f.name] = rel_att
                        packed_att_names.add(f.name)
                        used_att_targets.add(rel_att)
                        counts["attachments"] += 1
            dmd = storage.attachments_dir_of(obj, fulltext=True)
            if dmd.is_dir():
                for f in sorted(dmd.glob("*.md")):
                    rel_md = f"attachments/{f.name}"
                    if rel_md in used_att_targets:
                        rel_md = f"attachments/全文-{f.name}"
                    zf.writestr(f"{top}/{rel_md}", neutralize(f.read_text(encoding="utf-8")))
                    att_md_map[f.name] = rel_md
                    used_att_targets.add(rel_md)
            for a in note.get("attachments") or []:
                if a.get("status") != "downloaded" and a.get("name") not in packed_att_names:
                    missing.append(f"附件：{a.get('name') or a.get('hint') or a.get('doc_id') or '未下载'}")
            # 正文与识图（不放 raw JSON：里面有 xsec_token，压缩包常被转发）
            agent = obj / "derived" / "agent.md"
            if agent.is_file():
                body = _rewrite_agent_md_for_export(
                    agent.read_text(encoding="utf-8"),
                    image_hint="原图在 `images/`（按图号编号，如 01 对应图1）；评论图在 `comments/`。",
                    img_map=img_map,
                    att_orig_map=att_orig_map,
                    att_md_map=att_md_map,
                )
                body += f"\n\n## 来源\n\n{meta.get('canonical_url') or ''}\n"
                zf.writestr(f"{top}/正文与识图.md", neutralize(body))
            # 批注
            lives = sorted(note_mod.live_annotations(d["notes"]), key=lambda a: str(a.get("ts") or ""))
            if lives or d["notes"].get("starred"):
                lines = [f"# 批注 · {title}", ""]
                if d["notes"].get("starred"):
                    lines += [f"★ 已加星（{d['notes'].get('starred_at') or ''}）", ""]
                for a in lives:
                    bits = [str(a.get("ts") or "")[:16].replace("T", " "), str(a.get("author") or a.get("by") or ""),
                            str(a.get("text") or "")]
                    lines.append("- " + " · ".join(x for x in bits if x))
                zf.writestr(f"{top}/批注.md", neutralize("\n".join(lines) + "\n"))
            # 留言
            block, _ = render_mod.split_layers(d["visible_text"])
            got = comments_mod.parse_block(block) if block else []
            if got:
                lines = [f"# 留言 · {title}", ""] + [f"- {c.date} {comments_mod.display_name(c.actor)}：{c.text}" for c in got]
                zf.writestr(f"{top}/留言.md", neutralize("\n".join(lines) + "\n"))
            # 渲染版 PDF：有浏览器才有，没有就在索引里写一句，不算失败
            video_note = "这次没放视频（原帖含视频，本次导出未包含）" if excluded_videos else ""
            pdf_note = ""
            if include_pdf:
                try:
                    pdf = note_print.render_pdf_file(item_id, data=d, tmp_root=tmp)[0]
                except Exception as exc:  # noqa: BLE001
                    pdf, pdf_note = None, f"笔记页.pdf 没生成（{type(exc).__name__}）"
                if pdf is not None:
                    zf.write(pdf, f"{top}/笔记页.pdf")
                    have.append("笔记页.pdf（渲染版）")
                elif not pdf_note:
                    pdf_note = "笔记页.pdf 没生成：这台电脑没找到 Edge / Chrome（或打印失败）"
            else:
                pdf_note = "这次没放笔记页.pdf"
            idx = [f"# {title}", "", f"- 作者：{author}", f"- 原文：{meta.get('canonical_url') or ''}",
                   f"- 导出时间：{datetime.now():%Y-%m-%d %H:%M}", "", "## 包里有什么", "",
                   f"- 原图 {counts['images']} 张（images/）",
                   f"- 评论图 {counts['comment_images']} 张、评论语音 {counts['comment_audio']} 条（comments/）",
                   f"- 视频 {counts['video']} 个（video/）", f"- 附件 {counts['attachments']} 个（attachments/）",
                   "- 正文与识图.md", *(f"- {x}" for x in have)]
            extra_notes = [x for x in (video_note, pdf_note) if x]
            if extra_notes:
                idx += ["", *extra_notes]
            if missing:
                idx += ["", "## 缺什么", "", *[f"- {x}" for x in missing]]
            zf.writestr(f"{top}/索引.md", "\n".join(idx) + "\n")
        os.replace(part, destination)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
    size = destination.stat().st_size
    bits = [f"{counts['images']} 张原图"]
    if counts["video"]:
        bits.append(f"{counts['video']} 个视频")
    if counts["attachments"]:
        bits.append(f"{counts['attachments']} 个附件")
    rel = str(destination.relative_to(storage.vault_root())).replace("\\", "/")
    return {"ok": True, "code": "", "message": f"已打包：{'、'.join(bits)}（{_fmt_size(size)}）", "path": str(destination),
            "rel": rel, "counts": counts, "missing": missing, "bytes": size, "results": []}
