"""1205：夜跑转写不再被 25 分钟硬杀——新视频先转，--budget-min 到点不再开始新的一条，剩下的留到下次、退出码 0。

走生产入口 videos.run(--transcribe)。库里顺序：先一条「已转过、只差补画面文字」的旧视频，再一条没转过的新视频。
"""
from __future__ import annotations

import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from link_brain import asr, render, screentext, storage, videos


class _NoClose:
    def __init__(self, conn): self.conn = conn
    def execute(self, *a): return self.conn.execute(*a)
    def close(self): pass


def _video(sid):
    obj = storage.object_dir("xiaohongshu", sid)
    raw = obj / "raw" / "v0001" / "assets"
    raw.mkdir(parents=True)
    (raw / "video.mp4").write_bytes(b"\x00\x00\x00\x20ftyp" + b"0" * 50)
    storage.write_json(obj / "meta.json", {"item_id": f"xhs-{sid}", "current_version": 1})
    storage.write_json(obj / "raw" / "v0001" / "manifest.json",
                       {"media": [{"role": "video", "file": "raw/v0001/assets/video.mp4"}]})
    return obj


@pytest.fixture
def two_videos(monkeypatch):
    old = _video("old")
    storage.write_json(old / "derived" / "transcript.json", {"status": "ok", "text": "旧的", "error": None})
    _video("new")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE objects(item_id, source, source_id, kind)")
    conn.execute("CREATE TABLE tombstones(source, source_id)")
    conn.execute("INSERT INTO objects VALUES('xhs-old','xiaohongshu','old','video')")
    conn.execute("INSERT INTO objects VALUES('xhs-new','xiaohongshu','new','video')")
    monkeypatch.setattr(videos.index, "connect", lambda: _NoClose(conn))
    monkeypatch.setattr(render, "render_object", lambda *a, **k: None)
    import link_brain.catalog as catalog
    monkeypatch.setattr(catalog, "build", lambda *a, **k: None)
    state = SimpleNamespace(order=[], clock=0.0)

    def fake_extract(path, **kw):  # 每条 OCR 「花」10 分钟
        state.order.append(path.parents[3].name)
        state.clock += 600
        return {"status": "ok", "segments": [], "text": "画面字" * 20}
    monkeypatch.setattr(screentext, "extract", fake_extract)
    monkeypatch.setattr(videos.time, "monotonic", lambda: state.clock)
    monkeypatch.setattr(videos.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, 0, b"", b""))
    monkeypatch.setattr(asr, "available", lambda cfg: True)
    # 1209 起新视频一律转语音（不再「画面字幕够了就跳过」）：语音识别当场完成，不占时间
    monkeypatch.setattr(asr, "transcribe", lambda path, cfg=None, **kw: {"status": "ok", "text": "口播", "engine": "fake"})
    return state


def test_new_video_goes_before_screen_backfill(two_videos):
    assert videos.run(SimpleNamespace(target=None, transcribe=True)) == 0
    assert two_videos.order == ["new", "old"]


def test_budget_defers_the_rest_and_exits_zero(two_videos, capsys):
    rc = videos.run(SimpleNamespace(target=None, transcribe=True, budget_min=5))
    assert rc == 0
    assert two_videos.order == ["new"]  # 新的做完已过 5 分钟：旧的补画面文字留到下次
    old = storage.read_json(storage.object_dir("xiaohongshu", "old") / "derived" / "transcript.json")
    assert "screen" not in old
    err = capsys.readouterr().err
    assert "还有 1 条留到下次" in err and "xhs-old deferred" not in err
