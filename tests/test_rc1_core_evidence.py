"""RC1 合成库回归用例。"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest

import test_evidence_read_roundtrip as base
from link_brain import ask, catalog, cli, export_bundle, mcp_tools as mt, render, storage
from link_brain.remote.policy import Denied
from link_brain.sources.xiaohongshu import adapter as xhs

BODY = "周末做了一锅红烧牛肉面，汤头用牛骨和番茄，配方和火候都记在下面。"
TITLE, EP_TITLE = "红烧牛肉面做法", "牛肉面教学"
A, B, C, D, E1, E2, E3 = (f"{0xC10000 + i:024x}" for i in range(1, 8))
S_A = "楼主说过小火慢炖九十分钟，花椒用汉源贡椒三克"
S_B = "小火慢炖七十分钟"
S_C = "小火慢炖一百二十分钟，中途不要开盖。"
S_D = "这一锅要小火慢炖四十分钟，面条煮到八分熟就捞出过冷水。"
S_E1 = "第一集讲选肉，牛腩和牛腱各买一半。"
S_E2 = "第二集讲炒料，冰糖先炒出糖色再下豆瓣。"
S_E3 = "第三集讲煮面，碱水面下锅煮九十秒。"
NOTES = {
    A: {"title": TITLE, "desc": BODY, "images": [(640, 480)], "ocr": {1: "牛肉面封面"},
        "comments": [("看着就香", ["周末试试"]), ("火候怎么掌握？", ["我一般大火煮开", S_A, "记下了"])]},
    B: {"title": TITLE, "desc": BODY, "images": [(640, 480), (600, 800)],
        "ocr": {1: "牛肉面封面", 2: f"第二页 火候\n{S_B}\n豆瓣酱选郫县三年陈酿"}, "comments": [("收藏了", [])]},
    C: {"title": TITLE, "desc": BODY, "images": [(640, 480)], "ocr": {1: "牛肉面封面"}, "comments": [],
        "attachment": ("牛肉面配方.pdf", f"# 牛肉面配方.pdf（2 页）\n\n## 第 1 页\n\n牛腱子焯水要冷水下锅。\n\n## 第 2 页\n\n{S_C}\n")},
    D: {"title": TITLE, "desc": BODY, "video": True, "images": [(1080, 1920)], "ocr": {},
        "transcript": base._filler(0, 20) + S_D + base._filler(20, 30), "comments": []},
    E1: {"title": EP_TITLE, "desc": "系列视频，一集讲一步。", "video": True, "images": [(1080, 1920)], "ocr": {},
         "transcript": base._filler(0, 6) + S_E1 + base._filler(6, 10), "comments": []},
    E2: {"title": EP_TITLE, "desc": "系列视频，一集讲一步。", "video": True, "images": [(1080, 1920)], "ocr": {},
         "transcript": base._filler(10, 16) + S_E2 + base._filler(16, 20), "comments": []},
    E3: {"title": EP_TITLE, "desc": "系列视频，一集讲一步。", "video": True, "images": [(1080, 1920)], "ocr": {},
         "transcript": base._filler(20, 26) + S_E3 + base._filler(26, 30), "comments": []},
}
# 先写的预期：查询 → (该指向哪篇, 命中类型, read 用的分节名, 原句)
EXPECT = [
    pytest.param("小火慢炖九十分钟", A, "comments", "评论", S_A, id="A-楼中楼回复"),
    pytest.param("汉源贡椒", A, "comments", "评论", S_A, id="A-唯一词"),
    pytest.param("小火慢炖七十分钟", B, "ocr", "图片 OCR", S_B, id="B-第2张图OCR"),
    pytest.param("郫县", B, "ocr", "图片 OCR", "豆瓣酱选郫县三年陈酿", id="B-唯一词"),
    pytest.param("小火慢炖一百二十分钟", C, "attachments", "附件全文", S_C, id="C-附件全文"),
    pytest.param("冷水下锅", C, "attachments", "附件全文", "牛腱子焯水要冷水下锅。", id="C-唯一词"),
    pytest.param("小火慢炖四十分钟", D, "transcript", "视频文字稿", S_D, id="D-视频文字稿"),
    pytest.param("八分熟", D, "transcript", "视频文字稿", S_D, id="D-唯一词"),
    pytest.param("牛腩和牛腱", E1, "transcript", "视频文字稿", S_E1, id="同名第1集"),
    pytest.param("糖色", E2, "transcript", "视频文字稿", S_E2, id="同名第2集"),
    pytest.param("碱水面", E3, "transcript", "视频文字稿", S_E3, id="同名第3集"),
]
ALL = (A, B, C, D, E1, E2, E3)
SAME_BODY = (A, B, C, D)


def build(monkeypatch, *ids):
    monkeypatch.setattr(base, "NOTES", NOTES)
    lib = base.build_library(monkeypatch, *ids)
    wrote = False
    for nid in ids:
        att = NOTES[nid].get("attachment")
        if att:   # 附件全文：模拟「PDF 已下载并转好文字」的落盘结果
            d = storage.attachments_dir_of(storage.object_dir(xhs.SOURCE, nid), fulltext=True)
            d.mkdir(parents=True, exist_ok=True)
            (d / (att[0] + ".md")).write_text(att[1], encoding="utf-8")
            wrote = True
    if wrote:
        catalog.build()
    return lib


def full_id(nid: str) -> str:
    return next(it["id"] for it in mt._items() if mt._short_id(it["id"]) == nid)


def note_of(nid: str) -> str | None:
    return next((it.get("note") for it in mt._items() if mt._short_id(it["id"]) == nid), None)


def owner(path: Path) -> str | None:
    """这个可见笔记文件属于哪篇（读 frontmatter 的 item_id）。"""
    return mt._short_id(render.owner_item_id(path) or "") or None


def run_cli(capsys, *argv) -> tuple[int, dict]:
    code = cli.main(list(argv))
    lines = capsys.readouterr().out.strip().splitlines()
    return code, (json.loads(lines[-1]) if lines else {})


def visible_dir(lib) -> Path:
    return Path(lib.vault) / "Web" / "Xiaohongshu"


# ------------------------------------------------------------------ 1. 搜索 → 读取：指向正确的篇和段

@pytest.mark.parametrize("query, target, hit_type, part, sentence", EXPECT)
def test_query_lands_on_the_expected_note_and_section(monkeypatch, query, target, hit_type, part, sentence):
    lib = build(monkeypatch, *ALL)
    found = mt.search(lib.ctx, {"query": query})
    rows = [r for r in found["results"] if "id" in r]
    assert rows and rows[0]["id"] == target, f"第一条不是预期那篇：{[r['id'][-2:] for r in rows]}"
    hits = [h for h in rows[0].get("hits") or [] if sentence in h["text"]]
    assert hits and hits[0]["type"] == hit_type, f"命中段里没有原句或类型不对：{[(h['type'], h['text'][:30]) for h in rows[0].get('hits') or []]}"
    # 用返回的 id 去读：原句在预期的分节里
    assert sentence in base.read_text(lib, target, part)
    # 评论 / 图片命中带 loc，原样拿去 read 能取到那一楼
    if hit_type == "comments":
        assert hits[0].get("loc") and sentence in mt.read(lib.ctx, {"id": target, "part": hits[0]["loc"]})["text"]
    # 「读错篇」反向核对：其它同正文的几篇，无论读哪一节都读不到这句
    for other in (set(SAME_BODY) if target in SAME_BODY else {E1, E2, E3}) - {target}:
        assert sentence not in base.read_text(lib, other), f"{other[-2:]} 里读到了别篇的证据"


def test_same_title_notes_keep_separate_files_owned_by_the_right_item(monkeypatch):
    lib = build(monkeypatch, *ALL)
    paths = {nid: note_of(nid) for nid in ALL}
    assert len(set(paths.values())) == len(ALL), f"同名笔记的可见文件撞了：{paths}"
    for nid, rel in paths.items():
        assert owner(Path(lib.vault) / rel) == nid
        assert mt.read(lib.ctx, {"id": nid, "max_chars": 1})["agent_md"].split("/")[-3] == nid   # 机读版各在各的对象目录


# ------------------------------------------------------------------ 2. 问答（固定假响应）与引用跳转

ASKS = [("牛肉面要小火慢炖九十分钟吗", A, S_A), ("附件里说牛腱子怎么焯水", C, "牛腱子焯水要冷水下锅"),
        ("第二集炒料怎么炒糖色", E2, S_E2), ("面条煮到几分熟", D, S_D)]


@pytest.mark.parametrize("question, target, sentence", ASKS)
def test_cited_source_is_the_expected_note_and_its_link_opens_that_note(monkeypatch, question, target, sentence):
    lib = build(monkeypatch, *ALL)
    monkeypatch.setattr(ask.ai_config, "load", lambda: ask.ai_config._deep_merge(ask.ai_config.DEFAULTS, {"retrieval": {"judgeSelect": False}}))
    seen: list[str] = []
    monkeypatch.setattr(ask, "call_text", lambda p, text, s: seen.append(text) or {"status": "ok", "text": "固定假回答：按收藏里的说法做。[来源1]"})
    r = ask.answer(question, mode="direct")
    assert r["status"] == "ok" and seen, "问答没走到模型这一步"
    first = r["sources"][0]
    assert mt._short_id(first["id"]) == target, "[来源1] 不是预期那篇"
    material = seen[-1]
    block = material[material.index("来源1"):material.index("来源2") if "来源2" in material else None]
    assert sentence in block, "给模型的 [来源1] 材料里没有那句证据"
    # 引用跳转按 sources[].note 这个路径打开文件：这个文件必须属于被引用的那篇
    assert owner(Path(lib.vault) / first["note"]) == target


# ------------------------------------------------------------------ 3. 删除 → 搜索 → 恢复

def test_delete_hides_from_search_and_read_then_restore_brings_evidence_back(monkeypatch, capsys):
    lib = build(monkeypatch, *SAME_BODY)
    code, out = run_cli(capsys, "delete", full_id(B))
    assert code == 0 and out["ok"]
    assert all(r.get("id") != B for r in mt.search(lib.ctx, {"query": "郫县"})["results"]), "删掉的那篇还搜得到"
    with pytest.raises(Denied):
        mt.read(lib.ctx, {"id": B})
    assert not (Path(lib.vault) / "Web/Xiaohongshu" / f"{TITLE}__{B[-8:]}.md").exists()
    code, out = run_cli(capsys, "trash", "restore", f"xhs-{B}")
    assert code == 0 and out["ok"]
    rows = mt.search(lib.ctx, {"query": "郫县"})["results"]
    assert rows and rows[0]["id"] == B
    assert "豆瓣酱选郫县三年陈酿" in base.read_text(lib, B, "图片 OCR")
    assert owner(Path(lib.vault) / note_of(B)) == B


def test_deleted_note_text_leaves_the_search_index_file(monkeypatch, capsys):
    """回归：删除只把这篇从 catalog-data.json 摘掉，catalog-search-index.json 里它的全文要等下次整份重建才消失。"""
    lib = build(monkeypatch, *SAME_BODY)
    index_file = storage.archive_root(Path(lib.vault)) / "catalog-search-index.json"
    assert "郫县" in index_file.read_text(encoding="utf-8")
    run_cli(capsys, "delete", full_id(B))
    assert "郫县" not in index_file.read_text(encoding="utf-8"), "删掉的那篇的正文还留在检索索引文件里"


# ------------------------------------------------------------------ 4. 同名笔记：删除 / 重渲染 / 恢复

def _delete_a_then_rerender_c(monkeypatch, capsys):
    """A 占着不带后缀的文件名「<标题>.md」。删掉 A 后重渲染同名的 C（同步、补评论、识图都会触发重渲染）。"""
    lib = build(monkeypatch, *SAME_BODY)
    a_id = full_id(A)
    assert note_of(A) == f"Web/Xiaohongshu/{TITLE}.md"
    assert run_cli(capsys, "delete", a_id)[0] == 0
    render.render_item(xhs.SOURCE, C, vision=True)
    catalog.build()
    return lib, a_id


def test_restore_after_same_title_sibling_took_the_bare_filename(monkeypatch, capsys):
    """回归：C 重渲染时被程序改名成「<标题>.md」，占了 A 的原位置，恢复 A 报「原位置已有内容不同的同名文件」。"""
    lib, a_id = _delete_a_then_rerender_c(monkeypatch, capsys)
    code, out = run_cli(capsys, "trash", "restore", a_id)
    assert code == 0 and out.get("ok"), f"恢复被挡：{out.get('message')}"
    assert owner(Path(lib.vault) / note_of(A)) == A and owner(Path(lib.vault) / note_of(C)) == C


def _restore_a_after_moving_the_blocker(monkeypatch, capsys):
    """照提示「处理后再点恢复」：用户把挡路的那个文件（其实是 C 的笔记）改个名，再恢复 A。"""
    lib, a_id = _delete_a_then_rerender_c(monkeypatch, capsys)
    nd = visible_dir(lib)
    if run_cli(capsys, "trash", "restore", a_id)[0] != 0:
        (nd / f"{TITLE}.md").rename(nd / f"{TITLE}（挪开）.md")
        assert run_cli(capsys, "trash", "restore", a_id)[0] == 0
    return lib, nd


def test_catalog_note_paths_are_owned_by_their_items_after_restore(monkeypatch, capsys):
    """回归：恢复 A 之后，目录里 A 和 C 两行的 note 都是「<标题>.md」——点 C 的卡片打开的是 A。"""
    lib, nd = _restore_a_after_moving_the_blocker(monkeypatch, capsys)
    paths = {nid: note_of(nid) for nid in SAME_BODY}
    assert len(set(paths.values())) == len(paths), f"两篇指向同一个可见文件：{paths}"
    for nid, rel in paths.items():
        assert owner(Path(lib.vault) / rel) == nid, f"{nid[-2:]} 的目录行指向别篇的文件 {rel}"


def test_rerender_must_not_delete_another_notes_visible_file(monkeypatch, capsys):
    """回归：接上一步，C 再重渲染一次——render 把 meta 里记的旧路径（现在是 A 的笔记）当成自己的旧文件，
    读走其中的手写留言、把文件删掉。结果 A 的可见笔记没了，A 的留言出现在 C 的笔记里。"""
    lib, nd = _restore_a_after_moving_the_blocker(monkeypatch, capsys)
    a_note = nd / f"{TITLE}.md"
    assert owner(a_note) == A
    marker = "这是我手写在 A 这篇里的留言-RC1"
    text = a_note.read_text(encoding="utf-8")
    assert render.COMMENTS_START in text
    a_note.write_text(text.replace(render.COMMENTS_START, render.COMMENTS_START + "\n" + marker, 1), encoding="utf-8")
    render.render_item(xhs.SOURCE, C, vision=True)   # 任何一次重渲染 C
    assert a_note.exists() and owner(a_note) == A, "A 的可见笔记被重渲染 C 删掉了"
    assert marker in a_note.read_text(encoding="utf-8"), "A 的手写留言不在 A 的笔记里了"
    for p in nd.glob("*.md"):
        if owner(p) == C:
            assert marker not in p.read_text(encoding="utf-8"), f"A 的手写留言被并进了 C 的笔记 {p.name}"


# ------------------------------------------------------------------ 5. 在 Obsidian 里改名后刷新目录

def test_catalog_refresh_follows_a_rename_made_in_obsidian(monkeypatch):
    """回归：用户把 D 的可见笔记改名后刷新目录（catalog.build），目录行和 read 返回的 note 仍是旧路径（文件已不存在）；
    要等这篇下一次重渲染才跟上。目录卡片、问答引用都按这个路径打开。"""
    lib = build(monkeypatch, *SAME_BODY)
    old = Path(lib.vault) / note_of(D)
    new = old.with_name("我改过名的牛肉面视频.md")
    old.rename(new)
    catalog.build()
    rel = note_of(D)
    assert (Path(lib.vault) / rel).exists(), f"刷新目录后 D 仍指向不存在的旧路径 {rel}"
    assert owner(Path(lib.vault) / rel) == D
    assert mt.read(lib.ctx, {"id": D, "max_chars": 1})["note"] == rel
    # 搜索和证据读取按 id 走，不受改名影响（这一半现在就是好的）
    assert mt.search(lib.ctx, {"query": "八分熟"})["results"][0]["id"] == D
    assert S_D in base.read_text(lib, D, "视频文字稿")


def test_rename_is_followed_once_the_note_is_rerendered(monkeypatch):
    """现状（通过）：改名后只要这篇重渲染一次，程序按 frontmatter 的 item_id 找回文件、沿用用户起的名字，不另写一份。"""
    lib = build(monkeypatch, *SAME_BODY)
    old = Path(lib.vault) / note_of(D)
    new = old.with_name("我改过名的牛肉面视频.md")
    old.rename(new)
    render.render_item(xhs.SOURCE, D, vision=True)
    catalog.build()
    assert note_of(D) == "Web/Xiaohongshu/我改过名的牛肉面视频.md" and not old.exists()
    assert [p.name for p in visible_dir(lib).glob("*.md") if owner(p) == D] == [new.name]


# ------------------------------------------------------------------ 6. 离线导出：把原库移走后还能打开

_LINK = re.compile(r"!?\[[^\]]*\]\((<[^>]+>|[^)\s]+)\)|!\[\[([^\]|#]+)")


def test_export_bundle_opens_after_the_library_is_moved_away(monkeypatch, tmp_path):
    from urllib.parse import unquote
    lib = build(monkeypatch, *SAME_BODY)
    vault = Path(lib.vault)
    result = export_bundle.export_bundle([full_id(n) for n in SAME_BODY], True, "固定假回答：按收藏里的说法做。[来源1]", "牛肉面怎么炖")
    zip_path = next(Path(v) for v in result.values() if isinstance(v, str) and v.endswith(".zip")) if not isinstance(result, str) else Path(result)
    if not zip_path.is_absolute():
        zip_path = vault / zip_path
    out = tmp_path / "别处"
    out.mkdir()
    moved = shutil.move(str(zip_path), str(out / zip_path.name))
    with ZipFile(moved) as z:
        z.extractall(out / "x")
    shutil.move(str(vault), str(tmp_path / "原库已移走"))          # 原库不在了
    mds = list((out / "x").rglob("*.md"))
    assert mds
    blob = "\n".join(p.read_text(encoding="utf-8") for p in mds)
    for s in (S_A, S_B, S_C, S_D):
        assert s in blob, f"导出包里找不到证据原句：{s[:12]}"
    assert str(vault) not in blob, "导出的 Markdown 里残留原库的绝对路径"
    dead = []
    for md in mds:
        for m in _LINK.finditer(md.read_text(encoding="utf-8")):
            target = (m.group(1) or m.group(2) or "").strip("<>")
            if not target or re.match(r"[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
                continue   # 外部链接 / 页内锚点不查
            if not (md.parent / unquote(target.split("#")[0])).exists():
                dead.append((md.name, target))
    assert not dead, f"导出包里有打不开的相对链接：{dead[:5]}"

def test_stale_metadata_does_not_steal_another_note(monkeypatch):
    lib = build(monkeypatch, *SAME_BODY)
    a = Path(lib.vault) / note_of(A)
    c = Path(lib.vault) / note_of(C)
    before = a.read_bytes()
    meta = storage.object_dir(xhs.SOURCE, C) / "meta.json"
    storage.update_json(meta, lambda data: data.update(visible_note=note_of(A)), lock_name=storage.obj_lock_name(full_id(C)))
    render.render_item(xhs.SOURCE, C, vision=True)
    assert a.read_bytes() == before and owner(c) == C
