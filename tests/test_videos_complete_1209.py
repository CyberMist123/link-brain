"""1209 作者：信息获取 / 原始保存 / 去噪 / 呈现分开——不在获取时丢信息来减轻阅读负担。

- B 站「没站点字幕」（no_subtitle）和小红书「画面字幕够了就不转语音」（screen_only）不再算语音有结论，夜跑接着转语音；
- 长音频可续：到时限在段与段之间停，进度存 transcript-partial.json，下次从断点接着转；
- 画面文字抽帧铺满全片（以前只看前 3 分钟），旧版只抽了前 3 分钟的长视频重扫；
- 同一条视频一次只让一个进程转。
"""
from __future__ import annotations
from pathlib import Path

import json
import os
import time
import wave
from types import SimpleNamespace

from link_brain import asr, render, screentext, storage, videos
from test_videos_transcribe_1001 import run_once, video_vault  # noqa: F401 - pytest fixture

OBJ = ("xiaohongshu", "v1")


def _obj():
    return storage.object_dir(*OBJ)


def _set_duration(seconds):
    storage.write_json(_obj() / "raw" / "v0001" / "source.json", {"note": {"video": {"duration_sec": seconds}}})


def test_bilibili_style_no_subtitle_now_gets_speech(video_vault):
    storage.write_json(_obj() / "derived" / "transcript.json", {"status": "no_subtitle", "text": "", "engine": "bilibili-cc"})
    assert run_once() == 0
    doc = video_vault.doc()
    assert doc["status"] == "ok" and doc["text"] == "转写文字" and "asr" in video_vault.calls


def test_old_screen_only_record_gets_speech_and_keeps_its_screen_text(video_vault, monkeypatch):
    storage.write_json(_obj() / "derived" / "transcript.json",
                       {"status": "ok", "text": "", "engine": "screentext", "screen_only": True,
                        "screen": {"status": "ok", "v": 2, "segments": [], "text": "画面上的字幕"}})
    monkeypatch.setattr(screentext, "extract", lambda path, **kw: (_ for _ in ()).throw(AssertionError("短视频不该重扫")))
    assert run_once() == 0
    doc = video_vault.doc()
    assert doc["text"] == "转写文字" and doc["screen"]["text"] == "画面上的字幕" and not doc.get("screen_only")


def test_long_audio_resumes_from_where_it_stopped(video_vault, monkeypatch):
    seen = []

    def fake_asr(path, cfg=None, *, resume=None, deadline=None, on_progress=None):
        seen.append(resume)
        if resume is None:   # 第一晚：转了 1 段就到点
            on_progress({"segments": 3, "bytes": 96000, "texts": ["第一段"]})
            return {"status": "partial", "text": "第一段", "segments": 3, "done_segments": 1}
        return {"status": "ok", "text": "第一段 第二段 第三段", "engine": "fake"}
    monkeypatch.setattr(asr, "transcribe", fake_asr)
    partial = _obj() / "derived" / "transcript-partial.json"

    assert videos.run(SimpleNamespace(target=None, transcribe=True, budget_min=20)) == 0
    assert not (_obj() / "derived" / "transcript.json").exists(), "没转完不写结论，读的人看不到半截"
    assert storage.read_json(partial)["texts"] == ["第一段"]

    assert videos.run(SimpleNamespace(target=None, transcribe=True, budget_min=20)) == 0
    assert seen[1] == {"segments": 3, "bytes": 96000, "texts": ["第一段"]}, "第二晚从断点接着转"
    assert video_vault.doc()["text"] == "第一段 第二段 第三段" and not partial.exists()


def test_v2_screen_text_on_long_video_is_rescanned_over_the_whole_video(video_vault, monkeypatch):
    _set_duration(600)
    storage.write_json(_obj() / "derived" / "transcript.json",
                       {"status": "ok", "text": "口播", "screen": {"status": "ok", "v": 2, "segments": [], "text": "前三分钟"}})
    got = {}
    monkeypatch.setattr(screentext, "extract",
                        lambda path, duration=None, deadline=None: got.update(duration=duration) or {"status": "ok", "v": 3, "segments": [], "text": "全片"})
    assert run_once() == 0
    assert got["duration"] == 600 and video_vault.doc()["screen"]["text"] == "全片"
    assert run_once() == 0 and got["duration"] == 600, "v3 扫过就不再重扫"


def test_short_v2_screen_text_is_not_rescanned(video_vault, monkeypatch):
    _set_duration(120)
    storage.write_json(_obj() / "derived" / "transcript.json",
                       {"status": "ok", "text": "口播", "screen": {"status": "ok", "v": 2, "segments": [], "text": "整条"}})
    monkeypatch.setattr(screentext, "extract", lambda path, **kw: (_ for _ in ()).throw(AssertionError("3 分钟内 v2 已经扫全")))
    assert run_once() == 0


def test_video_another_process_is_transcribing_is_skipped_as_busy(video_vault):
    lock = storage.locks_dir() / "transcribe-xhs-v1.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": os.getppid(), "owner": "videos.transcribe", "started": "x",
                                "heartbeat": "x", "heartbeat_ts": time.time()}), encoding="utf-8")
    try:
        assert run_once() == 0
        assert "asr" not in video_vault.calls and not (_obj() / "derived" / "transcript.json").exists()
    finally:
        lock.unlink()


# ---------------------------------------------------------------- 语音识别：断点续转（走 http 执行器，不连真服务）


def _wav(path, seconds):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(asr.RATE)
        w.writeframes(b"\x01\x00" * asr.RATE * seconds)


def test_asr_stops_between_segments_at_deadline_and_resumes(tmp_path, monkeypatch):
    import httpx
    _wav(tmp_path / "a.wav", 50)   # 切段最短 20 秒（静音搜索窗 ×2）：50 秒切成 3 段
    clock = {"t": 0.0}
    posts = []

    def fake_post(url, **kw):
        posts.append(url)
        clock["t"] += 1
        return httpx.Response(200, json={"text": f"段{len(posts)}"}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(asr.time, "monotonic", lambda: clock["t"])
    cfg = {"mode": "http", "endpoint": "http://127.0.0.1:9/asr", "segmentSec": 1}
    saved = []
    first = asr.transcribe(tmp_path / "a.wav", cfg, deadline=1.5, on_progress=saved.append)
    assert first["status"] == "partial" and first["done_segments"] == 2 and saved[-1]["texts"] == ["段1", "段2"]
    total = saved[-1]["segments"]
    again = asr.transcribe(tmp_path / "a.wav", cfg, resume=saved[-1])
    assert again["status"] == "ok" and len(posts) == total, "接着转剩下的段，转过的不重转"
    assert again["text"].startswith("段1") and again["text"].endswith(f"段{total}")
    other = asr.transcribe(tmp_path / "a.wav", cfg, resume={**saved[-1], "bytes": 1})
    assert other["status"] == "ok" and len(posts) == 2 * total, "不是同一份音频就从头转"


# ---------------------------------------------------------------- 画面文字：抽帧铺满全片


def test_frame_interval_covers_the_whole_video():
    assert screentext.frame_interval(None) == 2 and screentext.frame_interval(300) == 2
    assert screentext.frame_interval(600) == 2                     # 10 分钟以内每 2 秒
    assert screentext.frame_interval(3600) == 3600 / screentext.MAX_FRAMES
    assert screentext.frame_interval(3600) * screentext.MAX_FRAMES >= 3600


def test_long_video_extract_decodes_keyframes_across_the_whole_video(tmp_path, monkeypatch):
    from link_brain import visual
    calls = []
    monkeypatch.setattr(visual, "available", lambda: True)
    def fake_run(args, **kw):   # 记下参数，并像真抽帧一样出一帧（1213：零帧按失败结算）
        calls.append(args)
        (Path(args[-1]).parent / "f0001.jpg").write_bytes(b"x")
    monkeypatch.setattr(screentext.subprocess, "run", fake_run)
    monkeypatch.setattr(visual, "local_ocr", lambda p: {"status": "ok", "lines": []})
    out = screentext.extract(tmp_path / "v.mp4", duration=3600)
    args = calls[0]
    assert "-skip_frame" in args and f"fps=1/{3600 / screentext.MAX_FRAMES:g},scale=720:-2" in args
    assert out["v"] == screentext.VERSION and out["every_s"] == 12.0 and out["duration_s"] == 3600
    calls.clear()
    screentext.extract(tmp_path / "v.mp4", duration=90)
    assert "-skip_frame" not in calls[0] and "fps=1/2,scale=720:-2" in calls[0]


# ---------------------------------------------------------------- 呈现：配乐歌词混进转写时提示，不丢


def _agent(transcript, screen):
    return render.render_agent_md(source={"note": {"title": "t", "transcript": transcript, "screen_text": screen,
                                                   "screen_v": 3}},
                                  vision={"images": []}, meta={"item_id": "xhs-t", "source_id": "t", "current_version": 1},
                                  extracted={})


def test_lyrics_hint_when_screen_subtitles_are_missing_from_transcript():
    lyrics = "爱你在每个夜晚 风吹过的街角 我们说好不分离 啦啦啦啦"
    subs = "\n".join(["第一步把牛肉切成薄片", "第二步加生抽和淀粉抓匀", "第三步热锅凉油下锅滑散", "最后撒葱花出锅"])
    text = _agent(lyrics, subs)
    tr = text.split("## 视频文字稿", 1)[1].split("## 视频画面文字", 1)[0]
    assert "可能是配乐 / 歌词混进了转写" in tr and lyrics in tr
    assert "第二步加生抽和淀粉抓匀" in text.split("## 视频画面文字", 1)[1]


def test_no_lyrics_hint_when_transcript_matches_screen_subtitles():
    said = "第一步把牛肉切成薄片 第二步加生抽和淀粉抓匀 第三步热锅凉油下锅滑散 最后撒葱花出锅"
    subs = "\n".join(["第一步把牛肉切成薄片", "第二步加生抽和淀粉抓匀", "第三步热锅凉油下锅滑散", "最后撒葱花出锅"])
    assert "混进了转写" not in _agent(said, subs)
