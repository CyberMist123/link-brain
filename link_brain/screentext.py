"""视频画面文字（2026-09-26）：小红书视频的信息多半烧在画面上（字幕、文字卡），
背景音乐转写出来常是歌词。参考 video-subtitle-extractor 的思路：

- 定时抽帧而不是只按场景切换——字幕换了画面不一定变。
- 每帧本地 OCR（rapidocr），记下每段首次出现的秒数。
- 10-08（v2）：帧内保留 OCR 的行结构（不再用空格拼成一行）；每行和**之前所有已留下的行**比（相似度 ≥ 85 算重复，
  以前只和上一帧比，同一页来回出现就重复写）；乱码行（UI 控件、二进制装饰、≤2 个有效字符）丢掉。
  一帧里有新行才记一段，段的 text 是这些新行（换行分开）。
- 1209（v3）：抽帧铺满整条视频。以前每 2 秒一帧、最多 90 帧，只看了前 3 分钟，后面的字幕 / 文字卡全没了。
  现在 10 分钟以内照旧每 2 秒一帧；更长的视频把 MAX_FRAMES 帧均匀铺满全片（只解关键帧，长片不至于整片解码超时）。
- 全程本地、免费；放在夜跑里做，不挡导入。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

FRAME_EVERY_SECONDS = 2
MAX_FRAMES = 300
LEGACY_COVER_S = 180   # v2 及以前只抽到这么多秒（90 帧 × 2 秒）：比这长的视频要按 v3 重扫
SIMILAR = 85
VERSION = 3


def frame_interval(duration: float | None) -> float:
    """每隔几秒抽一帧：10 分钟以内 2 秒；更长的按 MAX_FRAMES 帧铺满全片。时长不知道就按 2 秒、抽满 MAX_FRAMES 帧。"""
    if not duration or duration <= FRAME_EVERY_SECONDS * MAX_FRAMES:
        return float(FRAME_EVERY_SECONDS)
    return float(duration) / MAX_FRAMES


def probe_duration(video: Path, deadline=None) -> float | None:
    """视频时长（秒）：读 ffmpeg -i 的「Duration: 00:01:23.45」。读不出 = None。"""
    try:
        remaining = 60 if deadline is None else min(60, deadline - time.monotonic())
        if remaining <= 0:
            return None
        out = subprocess.run([_ffmpeg_cmd(), "-hide_banner", "-i", str(video)], capture_output=True, timeout=remaining)
    except (subprocess.SubprocessError, OSError):
        return None
    m = re.search(rb"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", getattr(out, "stderr", None) or b"")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def _ffmpeg_cmd() -> str:
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:  # noqa: BLE001
        pass
    return "ffmpeg"


FRAME_TIMEOUT_S = 600   # 抽帧命令自身的上限


def extract(video: Path, duration: float | None = None, deadline: float | None = None) -> dict[str, Any]:
    """duration（秒）调用方知道就传（源数据里的 duration_sec），不传就当场读。

    deadline（time.monotonic 时刻，S4 §5.3）：抽帧最多等到它、逐帧 OCR 到它就停，返回 {"status": "deferred"}——
    预算到点是待续，不是失败；调用方不写半截画面文字，下次整条重扫（本地 OCR，不花钱）。"""

    from . import visual
    from .videos import MIN_START_S
    from .agentmd import junk_line, near_dup, norm
    if not visual.available():
        from . import extras
        return {"status": "skipped", "error": "未安装本地 OCR：" + extras.missing_text("ocr")}
    if deadline is not None and time.monotonic() >= deadline:
        return {"status": "deferred"}
    ff = _ffmpeg_cmd()
    duration = duration or probe_duration(video, deadline)
    if deadline is not None and time.monotonic() >= deadline:
        return {"status": "deferred"}
    step = frame_interval(duration)
    # 长片只解关键帧再按间隔取（整片逐帧解码几小时的视频要十几分钟）；10 分钟以内照旧逐帧解码、取点准
    keyframes = ["-skip_frame", "nokey"] if step > FRAME_EVERY_SECONDS else []
    timeout = float(FRAME_TIMEOUT_S)
    if deadline is not None:
        timeout = min(timeout, max(0.1, deadline - time.monotonic()))
    with tempfile.TemporaryDirectory(prefix="lb-frames-") as tmp:
        try:
            subprocess.run([ff, "-v", "error", *keyframes, "-i", str(video), "-vf", f"fps=1/{step:g},scale=720:-2",
                            "-frames:v", str(MAX_FRAMES), str(Path(tmp) / "f%04d.jpg")],
                           check=True, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            if timeout < FRAME_TIMEOUT_S:
                return {"status": "deferred"}
            return {"status": "failed", "error": "抽帧失败: TimeoutExpired"}
        except (subprocess.SubprocessError, OSError) as exc:
            return {"status": "failed", "error": f"抽帧失败: {type(exc).__name__}"}
        segments: list[dict[str, Any]] = []
        kept: list[str] = []   # 已留下的行（归一化后），帧级去重和全部已留下的比
        ocr_failed, last_fail, frames = 0, None, 0
        for i, frame in enumerate(sorted(Path(tmp).glob("f*.jpg"))):
            frames += 1
            # 本地 OCR 无法中断，沿用视频慢操作的启动余量。
            if deadline is not None and deadline - time.monotonic() < MIN_START_S:
                return {"status": "deferred"}
            result = visual.local_ocr(frame)
            # 单帧调用不能抢占，末帧返回也要核对整批预算。
            if deadline is not None and time.monotonic() >= deadline:
                return {"status": "deferred"}
            if result.get("status") == "failed":
                # 单帧识别失败当这一帧没字（坏帧不能让整条视频每晚失败）；只有全部帧都失败才算识别本身坏了（见循环后）。
                ocr_failed += 1
                last_fail = result
                continue
            fresh = []
            for line in result.get("lines") or []:
                text = str(line.get("text") or "").strip()
                key = norm(text)
                if line.get("score", 0) < 0.6 or not key or junk_line(text):
                    continue
                if near_dup(key, kept, SIMILAR):   # 1219：和机读版同一条规则，只差数字 / 否定词的两行字幕都留
                    continue
                kept.append(key)
                fresh.append(text)
            if fresh:
                segments.append({"t": round(i * step), "text": "\n".join(fresh)})
    if not frames and not (duration and duration < 2 * step):
        # ffmpeg 正常退出却一张帧都没抽到：除非已知视频短于两个抽帧间隔（确实可能抽不出），不能当「没有画面文字」，
        # 按失败结算、之后还能自动重选（1213 复核 N9）。
        return {"status": "failed", "error": "抽帧失败: 没有抽到任何帧"}
    if frames and ocr_failed == frames:
        return {"status": "failed", "error": (last_fail or {}).get("error") or f"画面识别全部失败（{frames} 帧）"}
    return {"status": "ok", "v": VERSION, "every_s": round(step, 1), "duration_s": round(duration) if duration else None,
            "segments": segments, "text": "\n".join(s["text"] for s in segments)}
