"""S4 去屎山（astra-design §5.1 / §5.3 / §5.4 / §8.5）：转写预算进入真正花时间的函数、新旧选材优先级、enrich 来源 ID。

全部用假时钟 / 假 websocket / 假 httpx / 假 OCR，不连 CapsWriter、不调模型、不联网。

1. 整批 deadline 不被单段超时覆盖（CapsWriter 与 http 两个执行器）；
2. 新归档视频排在大量旧无字幕视频之前，旧首次缺口仍拿到约四分之一时间，重做只用剩余时间；
3. enrich 对 B 站条目生成 bili- ID（进度、结果、问题记录、同步记录）；
4. 首次缺失与已有概要失效分开（失效 = 重做，排最后）；
5. 语音完成后 OCR 被预算停掉，语音不丢、画面单独待补。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from link_brain import asr, domain, enrich, problems, providers, render, screentext, storage, videos

T0 = datetime(2026, 12, 12, 4, 0, tzinfo=timezone(timedelta(hours=11)))
NEW_AT = (T0 - timedelta(hours=2)).isoformat()
OLD_AT = (T0 - timedelta(days=60)).isoformat()
RECENT_AT = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()   # enrich 按真实时钟算「7 天内算新」，写死日期过一周就挂


# --------------------------------------------------------------------------- ① 整批截止不被单段超时覆盖


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class _FakeWS:
    """每段 100 秒后回结果；recv(timeout) 等不到就把时钟推 timeout 秒再抛 TimeoutError。"""

    def __init__(self, clock, reply_after=100.0):
        self.clock, self.reply_after = clock, reply_after
        self.sent: list[float] = []
        self.timeouts: list[float] = []
        self.pending = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(self.clock.t)
        self.pending = (msg["task_id"], self.clock.t + self.reply_after)

    def recv(self, timeout=None):
        self.timeouts.append(timeout)
        task_id, due = self.pending
        if self.clock.t + timeout >= due:
            self.clock.t = due
            return json.dumps({"task_id": task_id, "is_final": True, "text": f"段{len(self.sent)}"})
        self.clock.t += timeout
        raise TimeoutError


def test_capswriter_batch_deadline_survives_per_segment_timeout(monkeypatch):
    clock = _Clock()
    ws = _FakeWS(clock)
    monkeypatch.setattr(asr.time, "monotonic", clock)
    monkeypatch.setattr(asr, "_connect", lambda url, timeout: ws)
    pcm = b"\x01\x00" * 300
    segments = [(0, 100), (100, 200), (200, 300)]
    saved = []
    out = asr._capswriter(pcm, segments, {"mode": "capswriter", "port": 1, "timeoutSec": 300}, [],
                          deadline=150.0, on_segment=lambda t: saved.append(list(t)))
    assert all(t < 150 for t in ws.sent), f"过了整批截止还在发段：{ws.sent}"
    assert clock.t <= 150.0 + 1e-6, f"整批 150 秒截止，实际等到 {clock.t}"
    assert max(ws.timeouts) <= 150, "单段等待不能超过整批剩余"
    assert out["status"] == "partial" and out["done_segments"] == 1, "到整批截止是待续，不是失败"
    assert saved[-1] == ["段1"]


def test_capswriter_single_segment_timeout_still_fails_as_transient(monkeypatch):
    clock = _Clock()
    ws = _FakeWS(clock, reply_after=10_000)
    monkeypatch.setattr(asr.time, "monotonic", clock)
    monkeypatch.setattr(asr, "_connect", lambda url, timeout: ws)
    out = asr._capswriter(b"\x01\x00" * 100, [(0, 100)], {"mode": "capswriter", "port": 1, "timeoutSec": 300}, [],
                          deadline=5_000.0)
    assert out["status"] == "failed" and out["code"] == "TRANSIENT.STEP_TIMEOUT"
    assert clock.t == pytest.approx(300.0)


def test_http_asr_waits_no_longer_than_batch_deadline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(asr.time, "monotonic", clock)
    timeouts = []

    def fake_post(url, *, timeout, **kw):
        timeouts.append(timeout)
        if clock.t + 100 > 150:          # 这一段会拖过整批截止：httpx 按我们给的 timeout 超时
            clock.t += timeout
            raise httpx.ReadTimeout("slow", request=httpx.Request("POST", url))
        clock.t += 100
        return httpx.Response(200, json={"text": f"段{len(timeouts)}"}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake_post)
    pcm = b"\x01\x00" * 300
    out = asr._http(pcm, [(0, 100), (100, 200), (200, 300)],
                    {"mode": "http", "endpoint": "http://127.0.0.1:9/asr", "timeoutSec": 300}, [], deadline=150.0)
    assert timeouts == [150.0, 50.0], "第二段只等整批剩下的 50 秒"
    assert out["status"] == "partial" and out["done_segments"] == 1, "整批到点是待续，不算网络失败"


# --------------------------------------------------------------------------- 视频库（真文件 + 内存 objects 表）


class _NoClose:
    def __init__(self, conn): self.conn = conn
    def execute(self, *a): return self.conn.execute(*a)
    def close(self): pass


def _video(source, sid, transcript=None):
    obj = storage.object_dir(source, sid)
    raw = obj / "raw" / "v0001" / "assets"
    raw.mkdir(parents=True)
    (raw / "video.mp4").write_bytes(b"\x00\x00\x00\x20ftyp" + b"0" * 50)
    storage.write_json(obj / "meta.json", {"item_id": domain.item_id(source, sid), "current_version": 1})
    storage.write_json(obj / "raw" / "v0001" / "manifest.json",
                       {"media": [{"role": "video", "file": "raw/v0001/assets/video.mp4"}]})
    storage.write_json(obj / "raw" / "v0001" / "source.json", {"note": {"video": {"duration_sec": 600}}})
    if transcript is not None:
        storage.write_json(obj / "derived" / "transcript.json", transcript)
    return obj


@pytest.fixture
def lib(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE objects(item_id, source, source_id, kind, first_archived_at)")
    conn.execute("CREATE TABLE tombstones(source, source_id)")
    monkeypatch.setattr(videos.index, "connect", lambda: _NoClose(conn))
    monkeypatch.setattr(videos, "_now", lambda: T0)
    monkeypatch.setattr(render, "render_object", lambda *a, **k: None)
    import link_brain.catalog as catalog
    monkeypatch.setattr(catalog, "build", lambda *a, **k: None)
    clock = _Clock()
    monkeypatch.setattr(videos.time, "monotonic", clock)
    state = SimpleNamespace(clock=clock, asr=[], ocr=[], asr_cost=60.0, ocr_cost=60.0, conn=conn)

    def add(source, sid, at, transcript=None):
        _video(source, sid, transcript)
        conn.execute("INSERT INTO objects VALUES(?,?,?,?,?)", (domain.item_id(source, sid), source, sid, "video", at))
    state.add = add
    audio_sources = {}

    def fake_run(args, **kw):
        audio_sources[args[-1]] = Path(args[args.index("-i") + 1]).parents[3].name
        open(args[-1], "wb").write(b"RIFF")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    monkeypatch.setattr(videos.subprocess, "run", fake_run)
    monkeypatch.setattr(asr, "available", lambda cfg: True)
    monkeypatch.setattr(providers, "resolve", lambda name, *a, **k: {"mode": "capswriter", "port": 1})

    def fake_asr(path, cfg=None, **kw):
        state.asr.append(audio_sources[str(path)])
        clock.t += state.asr_cost
        return {"status": "ok", "text": "口播", "engine": "fake"}
    monkeypatch.setattr(asr, "transcribe", fake_asr)

    def fake_extract(path, duration=None, deadline=None):
        state.ocr.append(path.parents[3].name)
        clock.t += state.ocr_cost
        return {"status": "ok", "v": screentext.VERSION, "segments": [], "text": "画面字"}
    monkeypatch.setattr(screentext, "extract", fake_extract)
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: False)   # 只看语音这一层的排序
    return state


def _run(**kw):
    return videos.run(SimpleNamespace(target=None, transcribe=True, **kw))


# --------------------------------------------------------------------------- ② 新视频不排在大量旧无字幕视频后面


def test_new_videos_go_before_hundreds_of_old_no_subtitle_videos(lib, capsys):
    for i in range(40):   # item_id 字典序在新视频前面，也比新视频先入表
        lib.add("bilibili", f"BVold{i:03d}", OLD_AT, {"status": "no_subtitle", "text": "", "engine": "bilibili-cc"})
    for i in range(3):
        lib.add("xiaohongshu", f"znew{i}", NEW_AT)
    assert _run(budget_min=10) == 0
    assert set(lib.asr[:3]) == {"znew0", "znew1", "znew2"}, f"新视频要先转：{lib.asr[:5]}"
    assert len(lib.asr) == 10 and all(x.startswith("BVold") for x in lib.asr[3:]), "新的做完，剩下时间给旧缺口"
    out = json.loads(capsys.readouterr().out)
    assert out["kinds"]["first_new"] == 3 and out["kinds"]["old_first"] == 7 and out["kinds"]["deferred"] == 33


def test_old_first_gaps_keep_about_a_quarter_while_new_keep_arriving(lib, capsys):
    for i in range(20):
        lib.add("bilibili", f"BVold{i:03d}", OLD_AT, {"status": "no_subtitle", "text": ""})
    for i in range(20):
        lib.add("xiaohongshu", f"znew{i:02d}", NEW_AT)
    assert _run(budget_min=20) == 0
    new = [x for x in lib.asr if x.startswith("znew")]
    old = [x for x in lib.asr if x.startswith("BVold")]
    assert lib.asr[:len(new)] == new, "新的先做"
    assert len(new) == 15 and len(old) == 5, f"20 分钟：新 3/4、旧首次缺口 1/4（新 {len(new)}、旧 {len(old)}）"


def test_old_side_without_candidates_returns_its_time_to_new(lib):
    for i in range(30):
        lib.add("xiaohongshu", f"znew{i:02d}", NEW_AT)
    assert _run(budget_min=20) == 0
    assert len(lib.asr) == 20, "没有旧缺口：整段预算都给新的"


def test_redo_screen_rescan_only_uses_time_nobody_else_needs(lib, monkeypatch):
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: True)
    lib.ocr_cost = 60.0
    v2 = {"status": "ok", "text": "口播", "screen": {"status": "ok", "v": 2, "segments": [], "text": "前三分钟"}}
    for i in range(5):
        lib.add("xiaohongshu", f"aredo{i}", NEW_AT, dict(v2))        # 很新，但只是重扫 = 重做
    lib.add("bilibili", "BVold", OLD_AT, {"status": "ok", "text": "口播"})   # 旧，从没扫过画面 = 首次缺口
    lib.add("xiaohongshu", "znew", NEW_AT)                            # 新，缺语音
    assert _run(budget_min=4) == 0
    assert lib.asr == ["znew"]
    assert lib.ocr[:2] == ["znew", "BVold"], f"重做排在首次缺口之后：{lib.ocr}"
    assert all(x.startswith("aredo") for x in lib.ocr[2:])


def test_named_target_runs_only_that_item(lib):
    lib.add("bilibili", "BVold", OLD_AT, {"status": "no_subtitle", "text": ""})
    lib.add("xiaohongshu", "znew", NEW_AT)
    assert videos.run(SimpleNamespace(target="bili-BVold", transcribe=True)) == 0
    assert lib.asr == ["BVold"]


def test_only_new_scope_leaves_old_share_and_reports_used_time(lib, capsys):
    for i in range(10):
        lib.add("bilibili", f"BVold{i}", OLD_AT, {"status": "no_subtitle", "text": ""})
    for i in range(30):
        lib.add("xiaohongshu", f"znew{i:02d}", NEW_AT)
    assert _run(budget_min=20, only_new=True) == 0
    assert len(lib.asr) == 15 and all(x.startswith("znew") for x in lib.asr), "只取新内容：用到 3/4 就停，旧的那份留给第二次调用"
    out = json.loads(capsys.readouterr().out)
    assert out["used_s"] == pytest.approx(900.0)
    lib.asr.clear()
    lib.clock.t = 0.0
    assert _run(budget_min=(1200 - out["used_s"]) / 60) == 0   # 第二次调用：剩余候选 + 当晚剩下的预算
    assert len(lib.asr) == 5
    assert any(x.startswith("BVold") for x in lib.asr), "第二次调用里旧首次缺口有实际推进"


# --------------------------------------------------------------------------- ⑤ 语音完成后 OCR 被预算停掉


def test_speech_is_persisted_before_ocr_and_survives_ocr_cut(lib, monkeypatch, capsys):
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: True)
    lib.add("xiaohongshu", "znew", NEW_AT)
    partial = storage.object_dir("xiaohongshu", "znew") / "derived" / "transcript-partial.json"
    storage.write_json(partial, {"segments": 3, "bytes": 9, "texts": ["a"]})

    def ocr_hits_deadline(path, duration=None, deadline=None):
        assert deadline is not None, "抽帧 / OCR 要拿到剩余预算"
        lib.clock.t = deadline
        return {"status": "deferred"}
    monkeypatch.setattr(screentext, "extract", ocr_hits_deadline)
    assert _run(budget_min=5) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["deferred"] == out["screen_pending"] == 1 and out["end_reason"] == "deferred"
    doc = storage.read_json(storage.object_dir("xiaohongshu", "znew") / "derived" / "transcript.json")
    assert doc["status"] == "ok" and doc["text"] == "口播", "语音已完成就落盘"
    assert "screen" not in doc, "画面没扫完不写半截，单独待补"
    assert not partial.exists(), "语音转完断点作废"
    # 下一晚：只补画面，不重转语音
    lib.asr.clear()
    monkeypatch.setattr(screentext, "extract", lambda path, duration=None, deadline=None:
                        {"status": "ok", "v": screentext.VERSION, "segments": [], "text": "画面字"})
    assert _run(budget_min=5) == 0
    doc = storage.read_json(storage.object_dir("xiaohongshu", "znew") / "derived" / "transcript.json")
    assert json.loads(capsys.readouterr().out)["deferred"] == 0
    assert lib.asr == [] and doc["text"] == "口播" and doc["screen"]["text"] == "画面字"


def test_old_screen_text_is_kept_when_rescan_after_speech_is_cut(lib, monkeypatch):
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: True)
    lib.add("xiaohongshu", "znew", NEW_AT, {"status": "failed", "text": "", "error": "断了", "fail_count": 1,
                                             "screen": {"status": "ok", "v": 2, "segments": [], "text": "前三分钟"}})
    monkeypatch.setattr(screentext, "extract", lambda path, duration=None, deadline=None: {"status": "deferred"})
    assert _run(budget_min=5) == 0
    doc = storage.read_json(storage.object_dir("xiaohongshu", "znew") / "derived" / "transcript.json")
    assert doc["status"] == "ok" and doc["screen"]["text"] == "前三分钟", "重扫没做完，旧画面文字不能丢"


def test_screentext_frame_extraction_obeys_remaining_budget(tmp_path, monkeypatch):
    from link_brain import visual
    clock = _Clock()
    monkeypatch.setattr(screentext.time, "monotonic", clock)
    monkeypatch.setattr(visual, "available", lambda: True)
    got = {}

    def fake_run(args, *, timeout, **kw):
        got["timeout"] = timeout
        raise subprocess.TimeoutExpired(args, timeout)
    monkeypatch.setattr(screentext.subprocess, "run", fake_run)
    out = screentext.extract(tmp_path / "v.mp4", duration=60, deadline=120.0)
    assert got["timeout"] == pytest.approx(120.0) and out["status"] == "deferred", "预算到点停抽帧 = 待续，不是失败"
    clock.t = 500.0
    assert screentext.extract(tmp_path / "v.mp4", duration=60, deadline=120.0)["status"] == "deferred"


def test_audio_extraction_cut_by_budget_is_deferred_not_failure(lib, monkeypatch):
    lib.add("xiaohongshu", "znew", NEW_AT)
    seen = {}

    def slow_ffmpeg(args, *, timeout, **kw):
        seen["timeout"] = timeout
        lib.clock.t += timeout
        raise subprocess.TimeoutExpired(args, timeout)
    monkeypatch.setattr(videos.subprocess, "run", slow_ffmpeg)
    lib.clock.t = 0.0
    assert _run(budget_min=2) == 0
    assert seen["timeout"] == pytest.approx(120.0), "抽音轨最多等到整批剩余"
    assert not (storage.object_dir("xiaohongshu", "znew") / "derived" / "transcript.json").exists()
    assert not [r for r in problems.load() if r["step"] == "videos.transcribe"], "预算到点不登记失败"


# --------------------------------------------------------------------------- ③ enrich 用实际来源生成 ID


def _note(source, sid, at, *, extracted=None, transcript=None, index_conn=None):
    obj = storage.object_dir(source, sid)
    storage.write_json(obj / "meta.json", {"item_id": domain.item_id(source, sid), "current_version": 1, "title": sid})
    storage.write_json(obj / "raw" / "v0001" / "manifest.json", {"media": []})
    if extracted is not None:
        storage.write_json(obj / "derived" / "extracted.json", extracted)
    if transcript is not None:
        storage.write_json(obj / "derived" / "transcript.json", transcript)


@pytest.fixture
def notes(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE objects(item_id, source, source_id, kind, first_archived_at)")
    conn.execute("CREATE TABLE tombstones(source, source_id)")
    from link_brain import index as index_mod
    monkeypatch.setattr(index_mod, "connect", lambda *a, **k: _NoClose(conn))
    monkeypatch.setattr(enrich, "_summary_configured", lambda: True)

    def add(source, sid, at, **kw):
        _note(source, sid, at, **kw)
        conn.execute("INSERT INTO objects VALUES(?,?,?,?,?)", (domain.item_id(source, sid), source, sid, "note", at))
    return SimpleNamespace(add=add, conn=conn)


def test_enrich_bilibili_failure_uses_bili_id_everywhere(notes, monkeypatch, capsys):
    from link_brain import synclog
    notes.add("bilibili", "BV1abc", NEW_AT)
    monkeypatch.setenv("LINK_BRAIN_RENDER_INPROC", "1")
    monkeypatch.setattr(enrich, "_child", lambda key, sid, llm: enrich._CHILD_INCOMPLETE)
    monkeypatch.setattr(enrich, "retry_after_for", lambda fails, now=None: "2099-01-01T00:00:00+11:00")
    noted = []
    monkeypatch.setattr(synclog, "note", lambda kind, item_id, ok, **kw: noted.append(item_id))
    out = enrich.enrich_items([("bilibili", "BV1abc")], deadline=None)
    err = capsys.readouterr().err
    assert out["failed"][0]["item_id"] == "bili-BV1abc"
    assert "bili-BV1abc" in err and "xhs-BV" not in err, err
    assert noted and set(noted) == {"bili-BV1abc"}
    rows = [r for r in problems.load() if r["step"] == "enrich.summary"]
    assert rows and all(r.get("item_id") == "bili-BV1abc" for r in rows)


def test_enrich_source_constant_is_gone():
    assert not hasattr(enrich, "SOURCE"), "不再有把实际来源替换成固定小红书的常量"


# --------------------------------------------------------------------------- ④ 首次缺失 vs 已有概要失效


def test_enrich_candidates_separate_first_missing_from_stale_redo(notes):
    stale = {"status": "ok", "version": 1, "data": {"summary": "旧"}}          # 1209 前的概要，后来有了文字稿
    notes.add("xiaohongshu", "a_new_stale", RECENT_AT, extracted=dict(stale), transcript={"status": "ok", "text": "口播"})
    notes.add("bilibili", "b_old_missing", OLD_AT)
    notes.add("xiaohongshu", "c_new_missing", RECENT_AT)
    got = enrich.candidates(tiers=True)
    order = [(sid, tier) for _, sid, _, _, tier in got]
    assert order == [("c_new_missing", enrich.NEW_FIRST), ("b_old_missing", enrich.OLD_FIRST),
                     ("a_new_stale", enrich.REDO)]
    assert [sid for _, sid, _, _ in enrich.candidates()] == ["c_new_missing", "b_old_missing", "a_new_stale"], \
        "旧调用方仍拿四元组"
    why: dict = {}
    assert enrich.needs("xiaohongshu", "a_new_stale", why=why) == ["summary"] and why == {"summary": "stale"}


def test_enrich_run_reports_kinds_and_budget_deferral_is_not_failure(notes, monkeypatch, capsys):
    notes.add("xiaohongshu", "c_new_missing", RECENT_AT)
    notes.add("bilibili", "b_old_missing", OLD_AT)
    notes.add("xiaohongshu", "a_new_stale", RECENT_AT, extracted={"status": "ok", "version": 1, "data": {}},
              transcript={"status": "ok", "text": "口播"})
    clock = _Clock()
    monkeypatch.setattr(enrich.time, "monotonic", clock)
    calls = []

    def fake_one(key, sid, *, llm=True, timeout=None):
        calls.append((sid, timeout))
        clock.t += 600
        return {"item_id": domain.item_id(key, sid), "status": "done"}
    monkeypatch.setattr(enrich, "enrich_one", fake_one)
    monkeypatch.setattr(enrich.storage, "file_lock", lambda *a, **k: __import__("contextlib").nullcontext())

    class Args:
        pending, item, limit, budget_min = True, None, 0, 20
    assert enrich.run(Args()) == enrich.EXIT_OK
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert [c[0] for c in calls] == ["c_new_missing", "b_old_missing"], "重做排在首次缺口之后、到点不做"
    assert calls[0][1] == pytest.approx(900.0), "新的这侧给旧首次缺口留出 1/4"
    assert out["kinds"] == {"first_new": 1, "old_first": 1, "redo": 0, "deferred": 1, "failed": 0, "skipped": 0}
    assert out["done"] == ["xhs-c_new_missing", "bili-b_old_missing"]


def test_probe_and_single_frame_share_remaining_time(tmp_path, monkeypatch):
    from link_brain import visual
    clock = _Clock()
    monkeypatch.setattr(screentext.time, "monotonic", clock)
    monkeypatch.setattr(visual, "available", lambda: True)
    monkeypatch.setattr(visual, "local_ocr", lambda *a: pytest.fail("不足一帧启动余量"))
    monkeypatch.setattr(screentext, "_ffmpeg_cmd", lambda: "ffmpeg")
    limits = []

    def fake_run(args, *, timeout, **kwargs):
        limits.append(timeout)
        if "-hide_banner" in args:
            clock.t += 2
            return SimpleNamespace(stderr=b"Duration: 00:00:30.0")
        Path(args[-1].replace("%04d", "0001")).touch()

    monkeypatch.setattr(screentext.subprocess, "run", fake_run)
    assert screentext.extract(tmp_path / "test.mp4", deadline=12)["status"] == "deferred"
    assert limits == [12, 10]


@pytest.mark.parametrize("existing", [True, False])
def test_c2_failed_screen_retries_without_repeating_speech(existing, lib, monkeypatch, capsys):
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: True)
    lib.add("xiaohongshu", "znew", NEW_AT, {"status": "ok", "text": "口播"} if existing else None)
    monkeypatch.setattr(screentext, "extract", lambda *a, **kw: {"status": "failed", "error": "抽帧失败"})
    assert _run(budget_min=5) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["end_reason"] == "failed" and out["kinds"]["failed"] == 1
    lib.asr.clear()
    monkeypatch.setattr(screentext, "extract", lambda *a, **kw: {"status": "ok", "text": "字幕", "v": screentext.VERSION})
    assert _run(budget_min=5) == 0
    doc = storage.read_json(storage.object_dir("xiaohongshu", "znew") / "derived/transcript.json")
    assert not lib.asr and doc["text"] == "口播" and doc["screen"]["text"] == "字幕"


@pytest.mark.parametrize("late", [True, False])
def test_c2_last_ocr_frame_deadline_or_failure(tmp_path, monkeypatch, late):
    from link_brain import visual
    clock = _Clock()
    monkeypatch.setattr(screentext.time, "monotonic", clock)
    monkeypatch.setattr(visual, "available", lambda: True)
    monkeypatch.setattr(screentext.subprocess, "run", lambda args, **kw: Path(args[-1].replace("%04d", "0001")).touch())

    def ocr(frame):
        clock.t = 121 if late else 1
        return {"status": "failed", "error": "OCR 超时"}
    monkeypatch.setattr(visual, "local_ocr", ocr)
    out = screentext.extract(tmp_path / "v.mp4", duration=60, deadline=120)
    assert out["status"] == ("deferred" if late else "failed")


def test_c2_parent_reserve_before_ocr(lib, monkeypatch, capsys):
    monkeypatch.setenv(storage.ENV_STEP_LIMIT, "2")
    monkeypatch.setattr(videos, "screen_text_enabled", lambda: True)
    lib.asr_cost = 45
    lib.add("xiaohongshu", "znew", NEW_AT)
    assert _run() == 0
    assert not lib.ocr and json.loads(capsys.readouterr().out)["screen_pending"] == 1
