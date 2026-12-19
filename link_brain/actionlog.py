"""用号账本（1016 → 1212 契约 §3）：每一次经读取服务碰小红书的动作记一行，撞了什么、在哪个接口撞的，一眼看得出。

1212 起**读取组件（Go）是唯一记录者**：拿到 profile 锁、启动浏览器之前写一行 `phase=attempt`，结束 / 取消 / 报错补一行
`phase=outcome`（带 operation_id / trigger / priority / account）。Python 不再为经过读取组件的同一次操作重复记行；
`record()` 只给 Python 自己的本地动作用。路径由 `accounts.reader_env()` 的 XHS_ACTION_LOG 告诉读取组件，两边写同一份。

落在 `~/.link-brain/account-actions.jsonl`（本机，不进 vault、不进 git），一行一条。跨进程互斥：同目录
`account-actions.jsonl.lock`（独占创建，30 秒陈旧接管，和读取组件同一把）；行内剔除 `\\x00`。

这份账本只用来**看**（实时终端、问题面板、「今天读了几次收藏」的计数），不再是准入控制源：
1212 删掉了 collect_pause / collect_quiet_left / repeat_pause / consecutive_fail_pause / note_collect_hold——
能不能用号只问读取组件的 restrictions（accounts.check_admission）。

写不进去绝不影响主流程。超过 5 MB 轮转成 .1（只留一份）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import sources, storage

FILE = "account-actions.jsonl"
LOCK_SUFFIX = ".lock"
MAX_BYTES = 5 * 1024 * 1024
LOCK_WAIT_S = 2.0
LOCK_STALE_S = 30.0

# 读取服务报错里算「号被小红书拦了」的码（不含刚同步过 RATE_LIMITED / 服务忙 BUSY 这类本地码）
RISK_CODES = {"ACCOUNT_RISK", "XHS_RATE_LIMITED", "CAPTCHA_REQUIRED", "NOT_LOGGED_IN"}

_ERR_CODE = re.compile(r"error_code[=:]\s*(\d{4,8})")
_REJECT = re.compile(r"触发接口=([a-z_]+)")
_BRACKET = re.compile(r"\[([A-Z][A-Z_]{3,})\]")


def path() -> Path:
    return sources.get(sources.names()[0]).action_home() / FILE


def lock_path() -> Path:
    p = path()
    return p.with_name(p.name + LOCK_SUFFIX)


def _now() -> datetime:
    return datetime.now().astimezone()


def trigger() -> str:
    t = os.environ.get("LWA_TRIGGER", "").strip()
    if t:
        return t
    # 1212：插件「立即同步」只带 LINK_BRAIN_SYNC_TRIGGER=manual（12-11 18:15 那行记成「sync-favorites 0」，分不出是人点的）
    sync_t = os.environ.get("LINK_BRAIN_SYNC_TRIGGER", "").strip()
    base = ""
    try:
        h = sources.get(sources.names()[0]).action_lock_holder() or {}
        if h.get("owner"):
            base = str(h["owner"])
    except Exception:  # noqa: BLE001 - 只是标注
        pass
    if not base:
        args = [a for a in sys.argv[1:] if not a.startswith("-")][:2]
        base = " ".join(args) or "manual"
    return f"{sync_t}: {base}" if sync_t else base


def parse(text: str) -> dict[str, str]:
    """从报错文本里取 code / error_code / reject（取不到为空）。只给人看的标注，不做任何控制判断。"""
    text = text or ""
    out = {"code": "", "error_code": "", "reject": ""}
    m = _BRACKET.search(text)
    if m:
        out["code"] = m.group(1)
    m = _ERR_CODE.search(text)
    if m:
        out["error_code"] = m.group(1)
    m = _REJECT.search(text)
    if m:
        out["reject"] = m.group(1)
    elif "comment/sub/page" in text:
        out["reject"] = "sub_comments"
    return out


def _take_lock(lp: Path, wait_s: float = LOCK_WAIT_S) -> bool:
    """独占创建 .lock（和读取组件同一把）：拿到回 True；等 wait_s 还拿不到回 False（调用方照样追加，宁可不互斥也不丢行）。
    锁文件超过 LOCK_STALE_S 秒没动 = 上一个写的人死了，接管。"""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lp.stat().st_mtime > LOCK_STALE_S:
                    lp.unlink()
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
            continue
        except OSError:
            return False
        try:
            os.write(fd, f"{os.getpid()} python {_now().isoformat(timespec='seconds')}".encode())
        finally:
            os.close(fd)
        return True


def _strip_nul(v: Any) -> Any:
    """账本行内剔除 \x00（契约 §3：和读取组件同口径，免得一行坏掉整份读不下去）。"""
    if isinstance(v, str):
        return v.replace("\x00", "")
    if isinstance(v, dict):
        return {_strip_nul(k): _strip_nul(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_strip_nul(x) for x in v]
    return v


def append_line(row: dict[str, Any]) -> bool:
    """在 .lock 互斥下追加一行（剔除 \\x00；上次写到一半先补换行；超 5 MB 轮转）。成功回 True。永不抛。"""
    try:
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        lp = lock_path()
        held = _take_lock(lp)
        try:
            try:
                if p.stat().st_size > MAX_BYTES:
                    os.replace(p, p.with_name(FILE + ".1"))
            except FileNotFoundError:
                pass
            line = json.dumps(_strip_nul(row), ensure_ascii=False) + "\n"
            with p.open("a+b") as f:
                # 上次写到行尾前被打断：先补个换行，别让新行粘在半行后面一起坏掉
                if f.seek(0, os.SEEK_END) > 0:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        line = "\n" + line
                f.write(line.encode("utf-8"))
            return True
        finally:
            if held:
                try:
                    lp.unlink()
                except OSError:
                    pass
    except Exception:  # noqa: BLE001 - 日志写不进去不影响主流程
        return False


def record(action: str, *, ok: bool, item: str = "", code: str = "", detail: str = "", secs: float | None = None,
           **extra: Any) -> dict[str, Any] | None:
    """记一行 Python 自己的本地动作（经读取组件的操作由读取组件记，这里别重复）。code 没给就从 detail 里的 [CODE] 取。
    返回写下的那行（写失败返回 None）。"""
    try:
        got = parse(detail)
        row: dict[str, Any] = {"ts": _now().isoformat(timespec="seconds"), "source": "python", "action": action,
                               "trigger": trigger(), "item": item or "", "ok": bool(ok), "code": code or got["code"],
                               "error_code": got["error_code"], "reject": got["reject"]}
        if secs is not None:
            row["secs"] = round(float(secs), 1)
        if detail and not ok:
            row["detail"] = str(detail)[:300]
        row.update({k: v for k, v in extra.items() if v not in (None, "", [], {})})
        return row if append_line(row) else None
    except Exception:  # noqa: BLE001 - 日志写不进去不影响主流程
        return None


def read(*, since: datetime | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    """读日志（旧在前）。limit = 只要最后几行。剔除行内 \\x00（修复并发落盘残留）；坏行跳过，读不到返回 []。"""
    rows: list[dict[str, Any]] = []
    try:
        raw_text = path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    lines: list[dict[str, Any]] = []
    for raw_line in raw_text.splitlines():
        s = raw_line.replace("\x00", "").strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            lines.append(obj)
    if limit:
        lines = lines[-max(limit * 4, limit):] if since else lines[-limit:]
    for r in lines:
        if since is not None:
            t = _ts(r)
            if t is None or t < since:
                continue
        rows.append(r)
    return rows[-limit:] if limit else rows


def read_checked(*, since: datetime | None = None) -> tuple[list[dict[str, Any]], bool]:
    """读日志（旧在前）并说清楚读全了没有：(行, complete)。给「今天读过几次收藏」这类准入计数用（Phase 3b，GPT P0-3）——
    「不知道」不能当「没读过」。

    - 文件不存在 → ([], True)（确实一次没记过）；
    - 文件存在但读不出（PermissionError 等 OSError）→ ([], False)；
    - 有坏行（不是 JSON / 不是对象）→ complete=False——但只算可能落在窗口里的坏行：账本按时间追加，坏行后面还有一行
      早于 since 的好行，说明它更老，不影响窗口内的计数（不然一行历史残行会让上限永久失效 / 永久拒绝）。
    read() 的老行为（坏行跳过、读不到返回 []）不变，别的调用方照旧。"""
    p = path()
    try:
        raw_text = p.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return [], True
    except OSError:
        return [], False
    rows: list[dict[str, Any]] = []
    last_bad = -1          # 最后一行坏行的序号
    last_old = -1          # 最后一行「早于 since」的好行的序号
    for i, raw_line in enumerate(raw_text.splitlines()):
        s = raw_line.replace("\x00", "").strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            last_bad = i
            continue
        if not isinstance(obj, dict):
            last_bad = i
            continue
        if since is not None:
            t = _ts(obj)
            if t is None:
                if obj.get("action") == "favorites":
                    last_bad = i   # 读不出时刻的读收藏行：数不清它在不在窗口里
                continue
            if t < since:
                last_old = i
                continue
        rows.append(obj)
    complete = last_bad < 0 or (since is not None and last_bad < last_old)
    return rows, complete


def _ts(r: dict[str, Any]) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(r.get("ts")))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


def attempts(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """读取组件开浏览器前记的那几行（phase=attempt）。"""
    return [r for r in rows if r.get("phase") == "attempt"]


def outcomes(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """有结果的行：读取组件的 phase=outcome，加上没有 phase 的老行（老 Python / 老读取组件记的就是结果）。"""
    return [r for r in rows if r.get("phase") in (None, "", "outcome")]


def is_risk(r: dict[str, Any]) -> bool:
    return r.get("phase") != "attempt" and not r.get("ok") and str(r.get("code") or "") in RISK_CODES


ACTION_CN = {"favorites": "读收藏列表", "note": "开笔记", "comments": "读评论 / 楼中楼", "attachments": "下附件",
             "related_file": "下附件", "search_token": "搜标题找口令", "login_check": "查登录", "probe": "冷却后自查",
             "boards": "读专辑列表", "board_notes": "开专辑", "verify": "验证窗口", "profile": "开主页", "other": "其他"}


def action_for_tool(tool: str, arguments: dict[str, Any]) -> str:
    if tool == "get_feed_detail":
        return "comments" if arguments.get("load_all_comments") or arguments.get("expand_floors") else "note"
    if tool == "check_login_status":
        return "login_check"
    return tool


def action_for_route(route: str) -> str:
    for name in sources.names():
        action = sources.get(name).action_for_route(route)
        if action:
            return action
    return ""
