"""临时库模拟删除时文件被占用、恢复中断和转写迟到。"""
import json, os, shutil, subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest

import test_tomb_p0_1024 as tomb_t
from test_tomb_p0_1024 import _ingested, ITEM_ID, NOTE_ID, vault  # noqa: F401
from link_brain import remove, index as idx, storage, videos, catalog, providers, asr
from link_brain.adapters import xiaohongshu as xhs

BIG = b"V" * 4096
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


# ---------------- lane1 F1：回收站里是旧版本留下的半份 object/（缺大视频），原位完整 ----------------
@pytest.mark.parametrize("then", ["restore", "purge"])
def test_l1f1_partial_trash_copy_is_completed_not_lost(vault, monkeypatch, then):
    obj = _ingested(vault)
    (obj / "media").mkdir(exist_ok=True)
    (obj / "media" / "video.mp4").write_bytes(BIG)
    rn, mv = _busy_rename(lambda p: p == obj)
    with monkeypatch.context() as m:
        m.setattr(os, "rename", rn)
        m.setattr(remove.shutil, "move", mv)
        r1 = remove.delete_items([ITEM_ID])
    assert _tomb()[0] == "pending", r1
    trash = storage.trash_root() / "xiaohongshu" / NOTE_ID
    # 造出旧代码 copytree 中途盘满留下的形态：回收站 object/ 缺视频，原位完整
    shutil.copytree(obj, trash / "object", ignore=lambda d, n: ["video.mp4"] if d.endswith("media") else [])
    r2 = _call(remove.delete_item, ITEM_ID)
    print("\nsecond delete:", r2, _tomb())
    assert r2["status"] == "deleted" and _tomb()[0] == "done"
    assert not obj.exists(), "原位应已清空（逐文件补齐，同内容的删源）"
    assert (trash / "object" / "media" / "video.mp4").read_bytes() == BIG, "回收站那份必须补齐视频"
    if then == "restore":
        out = _call(remove.restore_item, ITEM_ID)
        print("restore:", out)
        assert out["status"] == "restored" and (obj / "media" / "video.mp4").read_bytes() == BIG
    else:
        out = _call(remove.purge_item, ITEM_ID)
        print("purge:", out)
        assert out["status"] == "purged" and not obj.exists() and not trash.exists()


# ---------------- lane1 F1 变体：两侧同路径不同内容 → 不合并、都保留、保持 pending、如实报 ----------------
def test_l1f1_conflict_kept_both_and_reported(vault, monkeypatch):
    obj = _ingested(vault)
    rn, mv = _busy_rename(lambda p: p == obj)
    with monkeypatch.context() as m:
        m.setattr(os, "rename", rn)
        m.setattr(remove.shutil, "move", mv)
        remove.delete_items([ITEM_ID])
    trash = storage.trash_root() / "xiaohongshu" / NOTE_ID
    shutil.copytree(obj, trash / "object")
    (trash / "object" / "derived").mkdir(parents=True, exist_ok=True)
    (obj / "derived").mkdir(exist_ok=True)
    (obj / "derived" / "x.txt").write_text("A", encoding="utf-8")
    (trash / "object" / "derived" / "x.txt").write_text("B", encoding="utf-8")
    r = _call(remove.delete_item, ITEM_ID)
    print("\nconflict delete:", r, _tomb())
    assert r["status"] != "deleted" and _tomb()[0] == "pending"
    assert (obj / "derived" / "x.txt").read_text(encoding="utf-8") == "A"
    assert (trash / "object" / "derived" / "x.txt").read_text(encoding="utf-8") == "B"


# ---------------- lane1 F2：恢复中途笔记被占用 → 可续做；purge 不假报 ----------------
@pytest.mark.parametrize("then", ["retry_restore", "purge", "reindex_then_restore"])
def test_l1f2_restore_resumable(vault, monkeypatch, then):
    obj = _ingested(vault)
    assert remove.delete_items([ITEM_ID])["deleted"] == 1
    trash = storage.trash_root() / "xiaohongshu" / NOTE_ID
    rn, mv = _busy_rename(lambda p: p.parent.name == "notes")
    with monkeypatch.context() as m:
        m.setattr(os, "rename", rn)
        m.setattr(remove.shutil, "move", mv)
        r1 = _call(remove.restore_item, ITEM_ID)
    print("\nrestore#1:", r1, "obj", obj.exists(), _tomb())
    assert r1["status"] != "restored" and obj.exists() and _tomb()[0] == "done"
    if then == "retry_restore":
        r2 = _call(remove.restore_item, ITEM_ID)
        print("restore#2:", r2)
        assert r2["status"] == "restored" and _tomb() == (None, 1) and _visible(vault) and not trash.exists()
    elif then == "purge":
        r2 = _call(remove.purge_item, ITEM_ID)
        print("purge:", r2)
        assert r2["status"] != "purged" and trash.exists() and obj.exists()
    else:
        conn = idx.connect()
        try:
            idx.reindex_all(conn)
        finally:
            conn.close()
        assert _tomb() == ("done", 0)          # 恢复没做完：仍屏蔽、不进目录（和回收站页一致）
        r2 = _call(remove.restore_item, ITEM_ID)
        print("restore after reindex:", r2)
        assert r2["status"] == "restored" and _tomb() == (None, 1)


# ---------------- lane1 F3：restore.json 缺失 ≠ 已彻底删除 ----------------
def test_l1f3_missing_record_not_called_purged(vault):
    obj = _ingested(vault)
    assert remove.delete_items([ITEM_ID])["deleted"] == 1
    trash = storage.trash_root() / "xiaohongshu" / NOTE_ID
    (trash / "restore.json").unlink()
    r = _call(remove.restore_item, ITEM_ID)
    print("\nrestore:", r)
    assert r["status"] != "purged" and (trash / "object" / "meta.json").exists()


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


def _asr_stubs(monkeypatch, on_asr=None):
    def fake_ffmpeg(args, **kw):
        Path(args[-1]).parent.mkdir(parents=True, exist_ok=True)
        open(args[-1], "wb").write(b"RIFF")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def fake_asr(*a, **k):
        if on_asr:
            on_asr()
        return {"status": "ok", "text": "转写文字", "code": "", "error": None}
    monkeypatch.setattr(videos.subprocess, "run", fake_ffmpeg)
    monkeypatch.setattr(providers, "resolve", lambda *a, **k: {"provider": "fake"})
    monkeypatch.setattr(videos, "_asr_ready", lambda cfg: True)
    monkeypatch.setattr(asr, "transcribe", fake_asr)
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: False)
    monkeypatch.setattr(catalog, "build", lambda *a, **k: None)
    return fake_ffmpeg


# ---------------- lane2 F1：转写读着视频时删除 → 删除如实「待完成」、原样不动；转写丢结果不崩；占用解除后续删完成 ----------------
def test_l2f1_delete_while_video_open(vault, monkeypatch):
    obj = _ingested(vault)
    video = _make_video(obj)
    seen = {}
    ff = _asr_stubs(monkeypatch)

    def ffmpeg_reading(args, **kw):
        with open(args[args.index("-i") + 1], "rb"):
            seen["delete"] = remove.delete_items([ITEM_ID])
        return ff(args, **kw)
    monkeypatch.setattr(videos.subprocess, "run", ffmpeg_reading)
    out = {}
    try:
        out["rc"] = videos.run(SimpleNamespace(target=None, transcribe=True))
    except Exception as exc:  # noqa: BLE001
        out["exc"] = repr(exc)
    print("\ndelete:", seen["delete"]["results"], "| transcribe:", out, "|", _tomb())
    assert "exc" not in out, "转写批次不能因这篇被删而整批崩"
    assert seen["delete"]["results"][0]["status"] == "pending", "被占用 = 待完成，不是 deleted 也不是笼统 failed"
    assert (obj / "meta.json").exists() and video.exists(), "原位置原样不动（不再先删掉 meta.json）"
    assert not (obj / "derived" / "transcript.json").exists(), "删除意图已接受：转写结果不写回"
    assert not (storage.trash_root() / "xiaohongshu" / NOTE_ID / "object").exists(), "回收站不留半份"
    fin = remove.delete_items([])                   # 占用解除后任一删除 / 回收站命令顺带收尾
    print("finish:", fin.get("finished"), _tomb())
    assert _tomb() == ("done", 0) and not obj.exists()
    r = _call(remove.restore_item, ITEM_ID)
    assert r["status"] == "restored" and video.exists() and (obj / "meta.json").exists()


# ---------------- C 路交来：读完 meta 后（ASR 进行中）被删除完成 → 本篇放弃、同批下一篇照做 ----------------
def test_c_delete_after_meta_read_does_not_crash_batch(vault, monkeypatch):
    obj = _ingested(vault)
    obj2 = _second(vault, monkeypatch)
    _make_video(obj)
    _make_video(obj2)
    calls = []
    order = []
    real_t = videos._transcribe_one

    def spy(row, **k):
        order.append(row["item_id"])
        return real_t(row, **k)

    def asr_hook():
        calls.append(1)
        if len(calls) == 1:
            print("\ndelete during ASR:", order[0], remove.delete_items([order[0]])["results"])
    _asr_stubs(monkeypatch, asr_hook)
    monkeypatch.setattr(videos, "_transcribe_one", spy)
    out = {}
    try:
        out["rc"] = videos.run(SimpleNamespace(target=None, transcribe=True))
    except Exception as exc:  # noqa: BLE001
        out["exc"] = repr(exc)
    gone, other = order[0], [i for i in (ITEM_ID, ITEM2) if i != order[0]][0]
    gone_dir = obj if gone == ITEM_ID else obj2
    other_dir = obj2 if gone == ITEM_ID else obj
    print("batch:", out, "order:", order)
    assert "exc" not in out
    assert not gone_dir.exists(), "删掉的那篇不被建回"
    assert (other_dir / "derived" / "transcript.json").exists(), "同批下一篇照常转完"
    assert _tomb(gone) == ("done", 0)
    assert _call(remove.restore_item, gone)["status"] == "restored"


def test_delete_restored_during_asr_discards_previous_result(vault, monkeypatch):
    obj = _ingested(vault)
    _make_video(obj)

    def during_asr():
        assert remove.delete_items([ITEM_ID])["deleted"] == 1
        assert _call(remove.restore_item, ITEM_ID)["status"] == "restored"

    _asr_stubs(monkeypatch, during_asr)
    args = SimpleNamespace(target=None, transcribe=True)
    assert videos.run(args) == 0
    assert args.command_result["kinds"]["skipped"] == 1
    assert not (obj / "derived/transcript.json").exists()


def test_pending_with_missing_meta_is_not_a_broken_video(vault, monkeypatch):
    obj = _ingested(vault)
    _make_video(obj)
    rn, _ = _busy_rename(lambda p: p == obj)
    monkeypatch.setattr(os, "rename", rn)
    assert remove.delete_items([ITEM_ID])["results"][0]["status"] == "pending"
    (obj / "meta.json").unlink()
    _asr_stubs(monkeypatch)
    args = SimpleNamespace(target=None, transcribe=True)
    assert videos.run(args) == 0
    assert args.command_result["results"] == []
    row = dict(item_id=ITEM_ID, source="xiaohongshu", source_id=NOTE_ID)
    assert videos.transcribe(row)["status"] == "skipped"
    assert not (obj / "derived/transcript.json").exists()
