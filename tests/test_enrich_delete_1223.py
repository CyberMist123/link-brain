"""合成库验证后台写回与删除、恢复相遇时的行为。"""
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

from test_llm import summary_model_configured  # noqa: F401
import test_tomb_p0_1024 as tomb_t
from test_tomb_p0_1024 import _ingested, ITEM_ID, NOTE_ID, vault  # noqa: F401
from link_brain import remove, index as idx, storage, enrich, vision, videos, llm as llm_mod, catalog, providers
from link_brain.adapters import xiaohongshu as xhs

NOTE2 = "0000000000000000cafef00d"
ITEM2 = "xhs-" + NOTE2


def _tomb(item=ITEM_ID):
    conn = idx.connect()
    try:
        r = conn.execute("select state from tombstones where item_id=?", (item,)).fetchone()
        o = conn.execute("select count(*) from objects where item_id=?", (item,)).fetchone()[0]
        return (r[0] if r else None), o
    finally:
        conn.close()


def _call(fn, *a):
    conn = idx.connect()
    try:
        return remove._one(fn, conn, *a)
    finally:
        conn.close()


def _visible(v, item=ITEM_ID):
    return [p for p in v.rglob("*.md") if "_archive" not in p.parts and "_trash" not in p.parts
            and item in p.read_text(encoding="utf-8", errors="ignore")]


def _second(vault, monkeypatch):
    """第二篇（验证一篇被删不连累同批其他篇）。"""
    fx = json.loads(tomb_t.FIXTURE.read_text(encoding="utf-8").replace(NOTE_ID, NOTE2).replace("脱敏样例笔记", "脱敏样例笔记二"))
    p = dict(tomb_t._parsed(), note_id=NOTE2, canonical_url=xhs.CANONICAL_FMT.format(note_id=NOTE2))
    with monkeypatch.context() as m:
        m.setattr(xhs, "parse_input", lambda text, client=None: p)
        m.setattr(xhs, "fetch_detail", lambda *a, **k: fx)
        from link_brain import cli
        assert cli.main(["ingest", "https://example.invalid/share2"]) in (0, 2)
    return vault / "_archive" / "xiaohongshu" / NOTE2


def _busy_rename(pred):
    """让「挪这个路径」报被占用：同时拦 os.rename（原型走它）和 shutil.move（现状走它）。"""
    real_rename, real_move = os.rename, shutil.move

    def rn(src, dst, *a, **k):
        if pred(Path(src)):
            raise PermissionError(13, "synthetic: in use")
        return real_rename(src, dst, *a, **k)

    def mv(src, dst, *a, **k):
        if pred(Path(src)):
            raise PermissionError(13, "synthetic: in use")
        return real_move(src, dst, *a, **k)
    return rn, mv


def _make_video(obj):
    meta = storage.read_json(obj / "meta.json")
    sid = obj.name
    raw = storage.raw_dir("xiaohongshu", sid, meta["current_version"])
    (raw / "assets").mkdir(parents=True, exist_ok=True)
    video = raw / "assets" / "video.mp4"
    video.write_bytes(b"\x00\x00\x00\x20ftyp" + b"0" * 4096)
    man = storage.read_json(raw / "manifest.json")
    man["media"] = [{"role": "video", "file": video.relative_to(obj).as_posix()}]
    storage.write_json(raw / "manifest.json", man)
    conn = idx.connect()
    conn.execute("update objects set kind='video' where item_id=?", ("xhs-" + sid,))
    conn.commit()
    conn.close()
    return video


def test_l2f2_enrich_no_resurrect(vault, monkeypatch, summary_model_configured):
    obj = _ingested(vault)
    monkeypatch.setenv("LINK_BRAIN_RENDER_INPROC", "1")
    monkeypatch.setattr(vision, "build_vision", lambda *a, **k: {"images": []})

    from test_llm import GOOD_PAYLOAD, fake_model
    calls = []

    def slow_model(instruction, input_text, cfg):
        calls.append(1)
        assert remove.delete_items([ITEM_ID])["results"][0]["status"] == "deleted"
        return fake_model(GOOD_PAYLOAD)(instruction, input_text)

    monkeypatch.setattr(llm_mod, "call_model", slow_model)
    res = enrich.enrich_items([("xiaohongshu", NOTE_ID)], llm=True)
    print("enrich:", res["done"], res["failed"], "obj:", obj.exists(), "visible:", _visible(vault))
    assert calls == [1]
    assert not obj.exists() and not _visible(vault)
    assert not res["failed"], "被删不算失败"
    assert _call(remove.restore_item, ITEM_ID)["status"] == "restored"


# ---------------- lane2 F3：精细识图途中删除 → 第二张不再花钱、不建回、不中止整步；同晚下一篇照补 ----------------
def _pending_vision(obj):
    storage.write_json(obj / "derived" / "vision.json", {"schema_version": 1, "version": 1, "images": [
        {"asset": "raw/v0001/assets/a.jpg", "status": "ok", "layout": "table", "lines": [], "refine": {"status": "pending", "reason": "表格"}},
        {"asset": "raw/v0001/assets/b.jpg", "status": "ok", "layout": "table", "lines": [], "refine": {"status": "pending", "reason": "表格"}}]})


def _refine_stubs(monkeypatch, hook):
    monkeypatch.setattr(vision, "REFINE_GAP_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(vision, "strong_config", lambda: {"provider": "fake", "model": "m"})
    monkeypatch.setattr(providers, "pool_alive", lambda *a, **k: [])
    calls = []

    def fake_refine(img, lines, kind, cfg):
        calls.append(img.parents[3].name + "/" + img.name)
        hook(calls)
        return {"status": "ok", "text": "表格内容", "model": "m", "cost_yuan": 0.01}, ["m"]
    monkeypatch.setattr(vision, "refine_with_fallbacks", fake_refine)
    return calls


def test_l2f3_refine_delete_midway(vault, monkeypatch):
    obj = _ingested(vault)
    obj2 = _second(vault, monkeypatch)
    _pending_vision(obj)
    _pending_vision(obj2)
    victim = {}

    def hook(c):   # 第一张图在等模型时，删掉正在补的这一篇（哪篇先轮到不重要）
        if len(c) == 1:
            victim["sid"] = c[0].split("/")[0]
            remove.delete_items(["xhs-" + victim["sid"]])
    calls = _refine_stubs(monkeypatch, hook)
    from link_brain import read
    report = {}
    monkeypatch.setattr(read, "dump_json", report.update)
    assert vision.run_refine(SimpleNamespace(limit=0)) == 0
    assert report["refined"] == 2 and report["failed"] == 0
    v = victim["sid"]
    other = NOTE2 if v == NOTE_ID else NOTE_ID
    assert [c for c in calls if c.startswith(v)] == [v + "/a.jpg"], "删了之后不再调付费模型"
    assert len([c for c in calls if c.startswith(other)]) == 2, "同晚下一篇照补"
    assert not (vault / "_archive" / "xiaohongshu" / v).exists()
    assert _call(remove.restore_item, "xhs-" + v)["status"] == "restored"


def test_l2f3b_pending_delete_not_selected(vault, monkeypatch):
    obj = _ingested(vault)
    _pending_vision(obj)
    _make_video(obj)
    rn, mv = _busy_rename(lambda p: p == obj)
    with monkeypatch.context() as m:
        m.setattr(os, "rename", rn)
        m.setattr(remove.shutil, "move", mv)
        remove.delete_items([ITEM_ID])
    assert _tomb()[0] == "pending"
    vids = []
    monkeypatch.setattr(videos, "_run_transcribe", lambda args, rows, started=None: vids.extend(r["item_id"] for r in rows) or 0)
    videos.run(SimpleNamespace(target=None, transcribe=True))
    sel = {
        "vision.pending_refines": vision.pending_refines(),
        "enrich.candidates": [c[:2] for c in enrich.candidates()],
        "videos.run 选材": vids,
        "catalog.collect": [i.get("id") for i in catalog.collect(vault, "xiaohongshu")],
    }
    print("\n", sel)
    assert all(not v for v in sel.values()), sel


# ---------------- 恢复不接受删除前的迟到结果：删除 + 恢复都发生在模型调用期间 ----------------
def test_late_result_after_restore_not_written(vault, monkeypatch):
    obj = _ingested(vault)
    _pending_vision(obj)
    before = (obj / "derived" / "vision.json").read_bytes()

    def hook(c):
        if len(c) == 1:
            remove.delete_items([ITEM_ID])
            print("\nrestore during model:", _call(remove.restore_item, ITEM_ID))
    calls = _refine_stubs(monkeypatch, hook)
    out = {}
    try:
        out["rc"] = vision.run_refine(SimpleNamespace(limit=0))
    except Exception as exc:  # noqa: BLE001
        out["exc"] = repr(exc)
    after = (obj / "derived" / "vision.json").read_bytes()
    print("refine:", out, calls, "vision.json unchanged:", after == before)
    assert "exc" not in out and calls == [NOTE_ID + "/a.jpg"]
    assert after == before, "删除前开工的结果，恢复后不写回（下次按新一轮重跑）"
    assert _tomb() == (None, 1)

def test_restore_in_separate_process_drops_late_summary(vault, monkeypatch, summary_model_configured):
    """真正的子进程在主进程等待模型时删后恢复。使用同一个临时库。"""
    import subprocess
    import sys
    from test_llm import GOOD_PAYLOAD, fake_model
    obj = _ingested(vault)
    target = llm_mod.extracted_path("xiaohongshu", NOTE_ID)
    before = target.read_bytes() if target.exists() else None
    monkeypatch.setenv("LINK_BRAIN_RENDER_INPROC", "1")
    monkeypatch.setattr(vision, "build_vision", lambda *a, **kw: {"images": []})
    calls = []

    def delete_then_restore(instruction, text, cfg):
        child = """
import sys
from pathlib import Path
from link_brain import storage, index, remove
item = sys.argv[2]
if storage.vault_root().resolve() != Path(sys.argv[1]).resolve():
    raise RuntimeError("unexpected vault")
assert remove.delete_items([item])["results"][0]["status"] == "deleted"
conn = index.connect()
try:
    assert remove.restore_item(conn, item)["status"] == "restored"
finally:
    conn.close()
"""
        subprocess.run([sys.executable, "-c", child, str(vault), ITEM_ID], timeout=20, check=True)
        calls.append(1)
        return fake_model(GOOD_PAYLOAD)(instruction, text, cfg)

    monkeypatch.setattr(llm_mod, "call_model", delete_then_restore)
    result = enrich.enrich_items([("xiaohongshu", NOTE_ID)], llm=True)
    assert calls == [1] and not result["failed"] and not result["done"]
    assert obj.exists() and _tomb() == (None, 1)
    assert (target.read_bytes() if target.exists() else None) == before


def test_late_comment_status_does_not_recreate_deleted_item(vault):
    from link_brain.sources.xiaohongshu import comment_fill
    obj = _ingested(vault)
    assert remove.delete_items([ITEM_ID])["results"][0]["status"] == "deleted"
    comment_fill.save_state("xiaohongshu", NOTE_ID, {"attempts": 2})
    assert not obj.exists()
