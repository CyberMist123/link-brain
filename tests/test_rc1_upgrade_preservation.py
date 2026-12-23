"""RC1 合成库回归用例。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import test_evidence_read_roundtrip as base
import test_rc1_core_evidence as core
from link_brain import archive_layout, catalog, cli, layout, mcp_tools as mt, render, storage
from link_brain.remote.policy import Policy
from link_brain.sources.xiaohongshu import adapter as xhs

MARKER = "升级前我手写的一行留言-RC1"
PDF_BYTES = b"%PDF-1.4\n% synthetic attachment for RC1 review\n" + bytes(range(256)) * 8
QUERIES = [("小火慢炖九十分钟", core.A), ("郫县", core.B), ("冷水下锅", core.C), ("八分熟", core.D)]


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _cli(capsys, *argv) -> dict:
    code = cli.main(list(argv))
    lines = capsys.readouterr().out.strip().splitlines()
    assert code == 0, lines[-1:] if lines else code
    return json.loads(lines[-1]) if lines else {}


@pytest.fixture
def lib(monkeypatch, capsys):
    lib = core.build(monkeypatch, *core.SAME_BODY)
    vault = Path(lib.vault)
    # 附件原件（PDF 字节）放进 C 的附件目录
    att = storage.attachments_dir_of(storage.object_dir(xhs.SOURCE, core.C))
    att.mkdir(parents=True, exist_ok=True)
    (att / "牛肉面配方.pdf").write_bytes(PDF_BYTES)
    # 批注（B）、星标（C）、手写留言（A 的可见笔记留言层）
    _cli(capsys, "note", "add", core.full_id(core.B), "升级前写的批注：豆瓣酱下次换一个牌子")
    _cli(capsys, "note", "star", core.full_id(core.C))
    a_note = vault / core.note_of(core.A)
    text = a_note.read_text(encoding="utf-8")
    a_note.write_text(text.replace(render.COMMENTS_START, render.COMMENTS_START + "\n" + MARKER, 1), encoding="utf-8")
    catalog.build()
    return lib


def _ctx(vault: Path):
    return mt.Ctx(policy=Policy.build(vault, ["@xhs"]), local=False, who="测试")


def facts(lib, capsys) -> dict:
    """用户看得见的那些东西，和路径无关的形式。"""
    vault = Path(lib.vault)
    layout.invalidate(vault)
    lib.ctx = _ctx(vault)
    out: dict = {"body": {}, "evidence": {}, "notes": {}, "search": {}, "media": {}}
    for nid in core.SAME_BODY:
        out["body"][nid] = base.read_text(lib, nid, "原文")
        out["notes"][nid] = _cli(capsys, "note", "list", core.full_id(nid))
    out["evidence"] = {core.A: core.S_A in base.read_text(lib, core.A, "评论"), core.B: core.S_B in base.read_text(lib, core.B, "图片 OCR"),
                       core.C: core.S_C in base.read_text(lib, core.C, "附件全文"), core.D: core.S_D in base.read_text(lib, core.D, "视频文字稿")}
    for q, _ in QUERIES:
        out["search"][q] = mt.search(lib.ctx, {"query": q})["results"][0]["id"]
    # 媒体与附件字节：按文件名 + 内容摘要记（不记所在目录，目录本来就会变）
    for nid in core.SAME_BODY:
        obj = storage.object_dir(xhs.SOURCE, nid)
        files = [p for p in obj.rglob("*") if p.is_file() and p.suffix.lower() in (".png", ".mp4")]
        for d, tag in ((storage.attachments_dir_of(obj), "附件原件"), (storage.attachments_dir_of(obj, fulltext=True), "附件全文")):
            files += [p for p in d.iterdir() if p.is_file()] if d.is_dir() else []     # 只看这一层：两种布局下全文目录的位置不同
        out["media"][nid] = sorted({(p.name, _sha(p)) for p in files})
    a_notes = [p for p in (vault / "Web" / "Xiaohongshu").glob("*.md") if core.owner(p) == core.A]
    out["handwritten"] = [MARKER in p.read_text(encoding="utf-8") for p in a_notes]
    out["starred_copy"] = sorted(p.name for p in vault.glob("*.md") if core.TITLE in p.name)
    return out


def _strip_volatile(f: dict) -> dict:
    """note list 的输出里带路径字段（notes.json 在归档目录下）：只比批注和星标本身。"""
    g = json.loads(json.dumps(f, ensure_ascii=False))
    for nid, doc in g["notes"].items():
        g["notes"][nid] = {"starred": doc.get("starred"), "annotations": [(a.get("text"), a.get("id")) for a in doc.get("annotations") or doc.get("notes") or []]}
    return g


def test_baseline_has_what_we_planted(lib, capsys):
    f = _strip_volatile(facts(lib, capsys))
    assert all(f["evidence"].values()) and f["handwritten"] == [True]
    assert f["notes"][core.C]["starred"] is True, f["notes"][core.C]
    assert any("豆瓣酱下次换一个牌子" in (t or "") for t, _ in f["notes"][core.B]["annotations"]), f["notes"][core.B]
    assert ["牛肉面配方.pdf", hashlib.sha256(PDF_BYTES).hexdigest()] in f["media"][core.C]
    assert any(name == "牛肉面配方.pdf.md" for name, _ in f["media"][core.C])
    assert {q: nid for q, nid in QUERIES} == f["search"]


def test_migrate_to_hidden_and_back_keeps_everything(lib, capsys, tmp_path):
    vault = Path(lib.vault)
    before = _strip_volatile(facts(lib, capsys))
    res = archive_layout.migrate("hidden", vault=vault, log_dir=tmp_path / "logs")
    assert res["ok"], res
    catalog.build()
    assert layout.detect(vault) == layout.HIDDEN
    assert _strip_volatile(facts(lib, capsys)) == before, "迁到隐藏布局后，用户可见内容变了"
    res = archive_layout.migrate("visible", vault=vault, log_dir=tmp_path / "logs")
    assert res["ok"], res
    catalog.build()
    assert _strip_volatile(facts(lib, capsys)) == before, "迁回可见布局后，用户可见内容变了"


@pytest.mark.parametrize("fail_step", ["rename_dirs", "move_attachments", "rewrite_notes"])
def test_interrupted_migration_resumes_without_loss(lib, capsys, tmp_path, fail_step):
    vault = Path(lib.vault)
    before = _strip_volatile(facts(lib, capsys))
    with pytest.raises(RuntimeError):
        archive_layout.migrate("hidden", vault=vault, log_dir=tmp_path / "logs", _fail_after_step=fail_step)
    marker = vault / storage.MIGRATING_MARKER
    assert marker.is_file(), "中断后应留下迁移中的标记"
    mk = json.loads(marker.read_text(encoding="utf-8"))
    mk["pid"] = 99999999                      # 上次那个进程已经不在了
    marker.write_text(json.dumps(mk), encoding="utf-8")
    res = archive_layout.migrate("hidden", vault=vault, log_dir=tmp_path / "logs")   # 重开：同方向再跑一次
    assert res["ok"] and res.get("resumed"), res
    assert not marker.exists()
    catalog.build()
    assert _strip_volatile(facts(lib, capsys)) == before, f"在 {fail_step} 中断后续跑，用户可见内容变了"
