"""Chrome 扩展「LWA 小红书收集」的本机入口（Native Messaging Host）。

Chrome 按注册表 `HKCU\\Software\\Google\\Chrome\\NativeMessagingHosts\\com.lwa.xhs_collector` 找到这里
（`extensions/lwa-xhs-collector/install_host.ps1` 注册），一条消息一来一回：

    4 字节小端长度 + UTF-8 JSON

动作：
- `{"action": "check", "note_ids": [...]}` → `{"ok": true, "in_library": [...], "queued": [...], "failed": [...]}`
- `{"action": "enqueue", "items": [{url, note_id, title, author, source}], "source": "..."}`
  → `{"ok": true, "added": n, "refreshed": n, "duplicate": n, "in_library": n, "invalid": n, "ids": {...}, "runner": "..."}`
- `{"action": "ping"}` → `{"ok": true, "version": 1}`

只读写本机队列和归档目录：不问读取服务、不联网、不碰号。入队后按需拉起后台补抓（`mac_queue.maybe_spawn`，
它自己的进程，不阻塞这里回话）。消息里带 `id` 的原样回带。
"""

from __future__ import annotations

import json
import os
import struct
import sys
from typing import Any, BinaryIO

from .errtext import errtext

PROTOCOL_VERSION = 1
MAX_IN = 1024 * 1024       # Chrome 发给本机入口的单条上限是 4 GB，这里只收 1 MB（一页收藏几百条也够）
MAX_OUT = 1024 * 1024      # 本机入口回给 Chrome 的单条上限就是 1 MB


class FrameError(ValueError):
    pass


def read_message(stream: BinaryIO) -> dict[str, Any] | None:
    """读一条。读到流尾（Chrome 关了这头）= None。"""
    head = stream.read(4)
    if not head:
        return None
    if len(head) < 4:
        raise FrameError("长度头不完整")
    (size,) = struct.unpack("<I", head)
    if size > MAX_IN:
        raise FrameError(f"消息太大（{size} 字节）")
    body = stream.read(size)
    if len(body) < size:
        raise FrameError("消息不完整")
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise FrameError("消息不是对象")
    return data


def encode(obj: dict[str, Any]) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_OUT:
        body = json.dumps({"ok": False, "error": "回话太大", "id": obj.get("id")}, ensure_ascii=False).encode("utf-8")
    return struct.pack("<I", len(body)) + body


def write_message(stream: BinaryIO, obj: dict[str, Any]) -> None:
    stream.write(encode(obj))
    stream.flush()


def handle(msg: dict[str, Any]) -> dict[str, Any]:
    from . import mac_queue
    action = str(msg.get("action") or "")
    try:
        if action == "ping":
            out: dict[str, Any] = {"ok": True, "version": PROTOCOL_VERSION}
        elif action == "check":
            out = {"ok": True, **mac_queue.check(msg.get("note_ids") or [])}
        elif action == "enqueue":
            items = msg.get("items") or []
            if not isinstance(items, list):
                raise ValueError("items 要是列表")
            out = {"ok": True, **mac_queue.enqueue(items, source=str(msg.get("source") or ""))}
            try:
                out["runner"] = mac_queue.maybe_spawn() if (out["added"] or out["refreshed"]) else "nothing_new"
            except Exception as exc:  # noqa: BLE001 - 拉不起补抓不影响已入队（夜跑会抓）
                out["runner"] = f"failed: {errtext(exc)}"
        else:
            out = {"ok": False, "error": f"不认识的动作：{action or '（空）'}"}
    except Exception as exc:  # noqa: BLE001 - 本机入口不能崩：Chrome 那边只会看到断开
        out = {"ok": False, "error": errtext(exc)[:300]}
    if "id" in msg:
        out["id"] = msg["id"]
    return out


def _binary_stdio() -> tuple[BinaryIO, BinaryIO]:
    if os.name == "nt":   # 文本模式会把 \n 换成 \r\n，长度头就对不上了
        import msvcrt
        for fd in (0, 1):
            try:
                msvcrt.setmode(fd, os.O_BINARY)
            except OSError:
                pass
    return sys.stdin.buffer, sys.stdout.buffer


def serve(stdin: BinaryIO, stdout: BinaryIO) -> int:
    """读到流尾为止，一条一回。帧坏了回一条错误后退出（流已经错位，接着读只会乱）。"""
    while True:
        try:
            msg = read_message(stdin)
        except (FrameError, ValueError) as exc:
            write_message(stdout, {"ok": False, "error": f"读不懂这条消息：{errtext(exc)}"})
            return 1
        if msg is None:
            return 0
        write_message(stdout, handle(msg))


def main(argv: list[str] | None = None) -> int:
    # Chrome 会带上扩展来源（chrome-extension://…/）和 --parent-window=…：不用，忽略
    stdin, stdout = _binary_stdio()
    sys.stdout = sys.stderr   # 谁要是 print 了，别混进协议流
    return serve(stdin, stdout)


if __name__ == "__main__":
    sys.exit(main())
