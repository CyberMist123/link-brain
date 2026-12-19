"""语音识别执行器（CONVENTIONS §4）：`transcribe(wav_path, cfg)` → R。视频转写和问 AI 的麦克风都走这里。

设置 asrAI.mode 三选一：
- capswriter：本机 CapsWriter-Offline（开源 HaujetZhao/CapsWriter-Offline）的识别服务端，websocket，免费、离线、声音不出电脑。
  协议照它的 core/protocol.py：客户端发 JSON `AudioMessage`（base64 的 float32 / 16kHz / 单声道 PCM，`is_final` 收尾），
  服务端回 JSON `RecognitionMessage`（`is_final=true` 那条带整段 `text`）。连接要带子协议 `binary`。
  服务端没开 → skipped（SKIPPED.NOT_CONFIGURED「语音识别没开」），不算失败。
- http：OpenAI 兼容 `/audio/transcriptions`（云端或本地 whisper 服务都行），HTTP 状态翻成故障码。
- off：关。

长音频先按静音点切段（每段不超过 asrAI.segmentSec，默认 50 秒；切点挑最后 10 秒里最安静的 0.3 秒），一段一段识别再拼。
输入固定是 16kHz 单声道 16 位 wav（调用方用 ffmpeg 转好）。
"""

from __future__ import annotations

import base64
import io
import json
import socket
import time
import uuid
import wave
from pathlib import Path

from .errtext import errtext
from typing import Any

from . import providers

RATE = 16000
SEARCH_SEC = 10.0  # 在每段最后这么多秒里找切点
FRAME_SEC = 0.3
STEP_SEC = 0.1


# --------------------------------------------------------------------------
# 读 wav + 切段
# --------------------------------------------------------------------------

def read_pcm16(path: Path) -> bytes:
    """16kHz 单声道 16 位 wav 的 PCM 字节；格式不对抛 ValueError。"""
    with wave.open(str(path), "rb") as w:
        if w.getframerate() != RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"音频要 16kHz 单声道 16 位（拿到 {w.getframerate()}Hz / {w.getnchannels()} 声道 / "
                             f"{w.getsampwidth() * 8} 位）")
        return w.readframes(w.getnframes())


def split_points(pcm: bytes, max_sec: float) -> list[tuple[int, int]]:
    """按静音切段，返回 [(起, 止)] 样本下标。每段 ≤ max_sec；切点在段尾 SEARCH_SEC 秒里最安静的地方。"""
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    total = len(samples)
    limit = max(int(max_sec * RATE), int(2 * SEARCH_SEC * RATE))
    if total <= limit:
        return [(0, total)] if total else []
    frame, step = int(FRAME_SEC * RATE), int(STEP_SEC * RATE)
    out: list[tuple[int, int]] = []
    start = 0
    while total - start > limit:
        lo = start + limit - int(SEARCH_SEC * RATE)
        hi = start + limit - frame
        best, best_energy = start + limit, None
        for pos in range(lo, hi + 1, step):
            energy = float(np.mean(samples[pos:pos + frame] ** 2))
            if best_energy is None or energy < best_energy:
                best, best_energy = pos + frame // 2, energy
        out.append((start, best))
        start = best
    out.append((start, total))
    return out


def _join(parts: list[str]) -> str:
    text = ""
    for part in (p.strip() for p in parts):
        if not part:
            continue
        if text and (text[-1].isascii() and text[-1].isalnum()) and (part[0].isascii() and part[0].isalnum()):
            text += " "
        text += part
    return text


# --------------------------------------------------------------------------
# CapsWriter websocket
# --------------------------------------------------------------------------

def capswriter_url(cfg: dict[str, Any]) -> str:
    return f"ws://{cfg.get('host') or '127.0.0.1'}:{int(cfg.get('port') or providers.capswriter_port(cfg))}"


def available(cfg: dict[str, Any] | None) -> bool:
    """capswriter：端口能连上才算开着（1 秒探一下，抽音轨之前先看，别白跑 ffmpeg）；其他方式只看配没配。"""
    if not cfg:
        return False
    if cfg.get("mode") != "capswriter":
        return True
    try:
        with socket.create_connection((cfg.get("host") or "127.0.0.1", int(cfg.get("port") or 0)), timeout=1.0):
            return True
    except (OSError, ValueError):
        return False


START_WAIT_S = 120  # 当场拉起 CapsWriter 服务端后最多等它加载模型这么久


def ensure_running(cfg: dict[str, Any] | None, *, wait_s: float = START_WAIT_S) -> tuple[bool, str]:
    """10-04 当场自愈：转写服务没起 → 试着拉起来再等它开好端口。返回 (现在能不能用, 一句说明)。

    只管 capswriter：找到本机装的 CapsWriter（setup.capswriter.detect，只读）就按插件同一规则拉起
    （有计划任务「CapsWriter Server」就运行它，否则经 cmd start 中转启动 exe——不是 Python 的子孙）。
    其它方式（http / 关）不在本机起服务，原样返回。永不抛异常。"""
    if available(cfg):
        return True, ""
    if not cfg or cfg.get("mode") != "capswriter":
        return False, "语音识别不是本机 CapsWriter，没法当场拉起"
    try:
        from .setup import capswriter, sysinfo
        det = capswriter.detect()
        if not det.get("dir"):
            return False, "本机没找到 CapsWriter-Offline（设置 → 开始 里装一次）"
        how = capswriter._start_server(Path(det["dir"]), ours=bool(det.get("ours")))
        deadline = time.monotonic() + max(0.0, wait_s)
        host, port = cfg.get("host") or "127.0.0.1", int(cfg.get("port") or det.get("port") or 0)
        while time.monotonic() < deadline:
            if sysinfo.port_open(host, port):
                return True, f"已拉起转写服务（{how}）"
            time.sleep(2.0)
        return False, f"拉起了转写服务（{how}），{int(wait_s)} 秒内端口 {host}:{port} 还没开"
    except Exception as exc:  # noqa: BLE001 - 拉不起来就如实说，转写照旧记「没开」
        return False, f"拉起转写服务没成：{errtext(exc)}"[:200]


def not_running(cfg: dict[str, Any]) -> dict[str, Any]:
    return providers.skipped("asrAI", f"语音识别没开：连不上本机 CapsWriter 服务端（{capswriter_url(cfg)}）。"
                                      "打开 CapsWriter-Offline 的服务端，或在设置里改端口 / 换方式")


def _connect(url: str, timeout: float):
    from websockets.sync.client import connect
    kwargs: dict[str, Any] = dict(subprotocols=["binary"], max_size=None, open_timeout=min(timeout, 10))
    try:
        return connect(url, proxy=None, **kwargs)  # 本机连接不走系统代理（websockets ≥ 15 默认会读代理设置）
    except TypeError:
        return connect(url, **kwargs)


def _out_of_time(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _wait_s(limit: float, deadline: float | None) -> float:
    """这一下最多等多久：单段超时和整批剩余取较小者（S4 §5.3）。"""
    if deadline is None:
        return limit
    return max(0.1, min(limit, deadline - time.monotonic()))


def _partial(texts: list[str], segments: list[tuple[int, int]], engine: str) -> dict[str, Any] | None:
    """1209：到了 deadline 还有段没转——交回已转的段（调用方存进度，下次从这一段接着转）。"""
    if len(texts) >= len(segments):
        return None
    return providers.result("partial", _join(texts), engine=engine, segments=len(segments), done_segments=len(texts))


def _capswriter(pcm: bytes, segments: list[tuple[int, int]], cfg: dict[str, Any], texts: list[str],
                deadline: float | None = None, on_segment=None) -> dict[str, Any]:
    import numpy as np
    from websockets.exceptions import ConnectionClosed, InvalidHandshake

    url = capswriter_url(cfg)
    limit = float(cfg.get("timeoutSec") or 300)
    if _out_of_time(deadline):
        return _partial(texts, segments, "CapsWriter-Offline") or \
            providers.result("ok", _join(texts), engine="CapsWriter-Offline", segments=len(segments))
    try:
        ws = _connect(url, _wait_s(limit, deadline))
    except (OSError, TimeoutError, InvalidHandshake):
        return not_running(cfg)
    samples = np.frombuffer(pcm, dtype="<i2")
    try:
        with ws:
            for a, b in segments[len(texts):]:
                if _out_of_time(deadline):
                    break
                floats = (samples[a:b].astype(np.float32) / 32768.0).astype("<f4").tobytes()
                task_id = str(uuid.uuid1())
                ws.send(json.dumps({
                    "task_id": task_id, "source": "file", "data": base64.b64encode(floats).decode("ascii"),
                    "is_final": True, "time_start": time.time(), "seg_duration": 60.0, "seg_overlap": 4.0,
                    "context": str(cfg.get("context") or ""), "language": str(cfg.get("language") or "auto"),
                }, ensure_ascii=False))
                # S4（astra-design §5.3）：整批截止 deadline 始终保留；单段超时局部算，实际等待取两者较早者。
                # 以前这里把 deadline 改写成「本段超时点」，后面的段就不再服从整批截止（20 分钟预算形同虚设）。
                seg_deadline = time.monotonic() + limit
                while True:
                    now = time.monotonic()
                    if deadline is not None and now >= deadline and seg_deadline > deadline:
                        # 整批到点、这一段还没回：交回已转完的段（调用方已逐段存了断点），是待续不是失败
                        return _partial(texts, segments, "CapsWriter-Offline")
                    left = min(seg_deadline, deadline) - now if deadline is not None else seg_deadline - now
                    if left <= 0:
                        return providers.result("failed", code="TRANSIENT.STEP_TIMEOUT", api_error=True,
                                                error=f"CapsWriter 超过 {limit:.0f} 秒没回结果")
                    try:
                        raw = ws.recv(timeout=left)
                    except TimeoutError:
                        continue
                    try:
                        msg = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if msg.get("task_id") == task_id and msg.get("is_final"):
                        texts.append(str(msg.get("text") or ""))
                        if on_segment:
                            on_segment(texts)
                        break
    except ConnectionClosed:
        return providers.result("failed", code="TRANSIENT.NETWORK", api_error=True,
                                error="CapsWriter 服务端中途断开了，下次自动再试")
    except OSError as exc:
        return providers.result("failed", code="TRANSIENT.NETWORK", api_error=True,
                                error=f"和 CapsWriter 服务端通信出错：{type(exc).__name__}")
    return _partial(texts, segments, "CapsWriter-Offline") or \
        providers.result("ok", _join(texts), engine="CapsWriter-Offline", segments=len(segments))


# --------------------------------------------------------------------------
# OpenAI 兼容 /audio/transcriptions
# --------------------------------------------------------------------------

def _wav_bytes(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def _http(pcm: bytes, segments: list[tuple[int, int]], cfg: dict[str, Any], texts: list[str],
          deadline: float | None = None, on_segment=None) -> dict[str, Any]:
    import httpx

    if cfg.get("keyError") and not cfg.get("apiKey"):
        return providers.result("failed", code="NEEDS_HUMAN.AUTH_FAILED", error=cfg["keyError"], api_error=True)
    headers = {"Authorization": "Bearer " + str(cfg["apiKey"]).strip()} if cfg.get("apiKey") else {}
    limit = float(cfg.get("timeoutSec") or 300)
    engine = f"http:{cfg.get('model') or 'whisper-1'}"
    for a, b in segments[len(texts):]:
        if _out_of_time(deadline):
            break
        body = _wav_bytes(pcm[a * 2:b * 2])
        wait = _wait_s(limit, deadline)   # S4：这一段最多等到整批截止
        try:
            response = httpx.post(cfg["endpoint"], headers=headers, timeout=wait,
                                  data={"model": cfg.get("model") or "whisper-1"},
                                  files={"file": ("audio.wav", body, "audio/wav")})
        except httpx.TimeoutException as exc:
            if wait < limit:   # 是整批预算截的、不是接口慢过单段上限：待续（已转的段已存断点）
                return _partial(texts, segments, engine) or providers.network_failure(exc)
            return providers.network_failure(exc)
        except httpx.HTTPError as exc:
            return providers.network_failure(exc)
        from . import usage as ledger
        if response.status_code >= 400:
            ledger.record("asrAI", cfg, None, ok=False)
            return providers.http_failure(response.status_code, response.text[:2000])
        ledger.record("asrAI", {**cfg, "model": cfg.get("model") or "whisper-1"}, None, seconds=(b - a) / RATE)
        try:
            texts.append(str(response.json().get("text") or ""))
        except (ValueError, AttributeError):
            return providers.result("failed", code="TRANSIENT.HTTP_5XX", api_error=True, error="语音识别接口回包坏了")
        if on_segment:
            on_segment(texts)
    return _partial(texts, segments, engine) or providers.result("ok", _join(texts), engine=engine, segments=len(segments))


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def transcribe(wav_path: Path, cfg: dict[str, Any] | None = None, *, resume: dict[str, Any] | None = None,
               deadline: float | None = None, on_progress=None) -> dict[str, Any]:
    """一段 16kHz 单声道 wav → 文字。cfg 缺省 = providers.resolve('asrAI')。返回 R（text 可能是空串 = 没听出字）。

    1209 长音频可续：deadline（time.monotonic 时刻）到了就在段与段之间停，返回 status=partial；每转完一段调
    on_progress({"segments", "bytes", "texts"})，调用方存下来，下次当 resume 传回——同一份音频（切段数和字节数都对得上）
    从断点接着转，对不上就从头。"""
    cfg = cfg if cfg is not None else providers.resolve("asrAI")
    if cfg is None:
        return providers.skipped_for("asrAI")
    try:
        pcm = read_pcm16(Path(wav_path))
    except (OSError, EOFError, wave.Error, ValueError) as exc:
        return providers.result("failed", code="PERMANENT.NO_AUDIO", error=f"音频读不了：{exc}")
    if not pcm:
        return providers.result("ok", "", engine=cfg.get("mode"), segments=0)
    try:
        max_sec = float(cfg.get("segmentSec") or 50)
    except (TypeError, ValueError):
        max_sec = 50.0
    segments = split_points(pcm, max_sec)
    texts: list[str] = []
    if resume and resume.get("segments") == len(segments) and resume.get("bytes") == len(pcm):
        texts = [str(t) for t in resume.get("texts") or []][:len(segments)]
    progress = (lambda done: on_progress({"segments": len(segments), "bytes": len(pcm), "texts": list(done)})) \
        if on_progress else None
    if cfg.get("mode") == "capswriter":
        return _capswriter(pcm, segments, cfg, texts, deadline, progress)
    return _http(pcm, segments, cfg, texts, deadline, progress)
