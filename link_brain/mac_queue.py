"""Chrome 里看到的小红书笔记 → 本机待抓队列 → 用主号按单篇导入的老路慢慢补抓（`mac-queue` 子命令）。

来路：第二个号在自己的 Chrome 里点「↓」/「记录收藏」，扩展经 Native Messaging（`mac_native_host`）把
完整链接（带 xsec_token）、note_id、标题、作者推进这里。扩展和第二个号不碰任何抓取；抓取一律走主号的
单链接导入（`catch._catch_one`：ingest → 渲染 → 附件），和导入网址同一套号锁、准入、开页间隔、风控停车。

队列文件：`~/.link-brain/mac-queue.json`（`LWA_MAC_QUEUE_PATH` 可改，测试用），读改写都在文件锁里、原子写。

    {"version": 1,
     "items": {"<note_id>": {note_id, url, title, author, source, added_at, updated_at,
                             status: pending|done|failed, attempts, last_error, last_attempt_at}},
     "daily": {"date": "YYYY-MM-DD", "fetched": N},   # 今天真开页抓了几篇（单日限额）
     "next_at": "<iso>",                              # 上一篇抓完后要歇到什么时候（跨进程也认）
     "spawned_at": "<iso>"}                           # 扩展最近一次拉起后台补抓的时刻（防连点拉起一串）

护号规矩（run）：
- 单例：同一时刻只有一个补抓进程（`<队列>.run.lock`），拿不到就退出，不排队；
- 开工前问一次号能不能用（释放围栏 / 号锁有人用 / 掉登录 / 限制冷却）——不能用就让出，退出 0，队列留给下次；
- 每篇之间随机歇 60–180 秒（`--min-sleep/--max-sleep`），每次最多 `--limit` 篇、每天最多 `--daily-limit` 篇，
  另外占用收藏同步的每日新抓额度（`_archive/sync-quota.json`，和收藏同步同一个数）；
- 撞到要人处理的（验证码 / 掉登录 / 服务挂了）立刻停，这篇留在队列里记下 last_error，退出 5；
- 已在库（含回收站）的入队和开抓前都先查，直接销账，不联网、不花模型额度。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from . import storage
from .errtext import errtext

QUEUE_ENV = "LWA_MAC_QUEUE_PATH"
AUTORUN_ENV = "LWA_MAC_AUTORUN"         # 0 = 扩展入队后不自动拉起后台补抓（只等夜跑）
DAILY_ENV = "LWA_MAC_DAILY_LIMIT"
SOURCE = "xiaohongshu"
OWNER = "mac-queue"

DEFAULT_LIMIT = 15        # 一趟最多抓几篇
DEFAULT_DAILY_LIMIT = 30  # 一天最多真开页抓几篇（第一次导入一百多篇也分几天慢慢来）
MIN_SLEEP, MAX_SLEEP = 60.0, 180.0
MAX_ATTEMPTS = 3          # 失败满这么多次不再自动重试（扩展再推来新链接会重回待抓）
RETRY_GAP_H = 6           # 失败的过这么久才重试
FAIL_STREAK_STOP = 3      # 连着这么多篇抓失败：先停，别一直刷
SPAWN_GAP_S = 30          # 扩展连点：这么久之内只拉起一次
ITEM_EST_S = 90           # 估一篇抓取（不含歇）要多久，预算判断用
TEXT_MAX = 200
URL_MAX = 2048
XHS_HOSTS = ("xiaohongshu.com", "rednote.com")
NOTE_ID_RE = re.compile(r"^[0-9a-fA-F]{16,32}$")
# 和读取侧 adapter.NOTE_ID_RE 同一个形状：/explore/<id>、/discovery/item/<id>、/user/profile/<作者>/<id>
URL_NOTE_RE = re.compile(r"/user/profile/[0-9a-fA-F]{16,32}/([0-9a-fA-F]{16,32})"
                         r"|/(?:explore|discovery/item|item)/([0-9a-fA-F]{16,32})")
SEARCH_RE = re.compile(r"^/search_result/([0-9a-fA-F]{16,32})/?$")
STATUSES = ("pending", "done", "failed")

EXIT_OK, EXIT_ERROR, EXIT_NEEDS_HUMAN = 0, 1, 5


# --------------------------------------------------------------------------- 路径 / 读写

def queue_path() -> Path:
    raw = os.environ.get(QUEUE_ENV)
    return Path(raw).expanduser() if raw else storage.link_brain_home() / "mac-queue.json"


def _side(suffix: str) -> Path:
    p = queue_path()
    return p.with_name(p.name + suffix)


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def _parse_ts(text) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.astimezone()


def _empty() -> dict[str, Any]:
    return {"version": 1, "items": {}, "daily": {"date": date.today().isoformat(), "fetched": 0}}


def load() -> dict[str, Any]:
    """读队列（不加锁，只读用）。没有文件 = 空队列；文件坏了 = 空队列（坏文件留着别动，写的时候另存一份）。"""
    try:
        data = storage.read_json(queue_path())
    except FileNotFoundError:
        return _empty()
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        return _empty()
    data.setdefault("version", 1)
    data.setdefault("daily", {"date": date.today().isoformat(), "fetched": 0})
    return data


@contextlib.contextmanager
def edit(wait_s: float = 10):
    """读改写一次队列：`with edit() as q: ...`，退出时原子写回。跨进程（扩展的本机入口 / 补抓 / 命令行）互斥。"""
    path = queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with storage.file_lock("mac-queue", wait_s=wait_s, owner=OWNER, path=_side(".lock")):
        if path.exists():
            try:
                raw = storage.read_json(path)
                ok = isinstance(raw, dict) and isinstance(raw.get("items"), dict)
            except (OSError, ValueError):
                ok = False
            if not ok:   # 坏文件另存一份再从空队列开始，别把人家推来的链接悄悄丢了
                with contextlib.suppress(OSError):
                    os.replace(path, path.with_name(f"{path.name}.bad-{datetime.now():%Y%m%d-%H%M%S}"))
        q = load()
        yield q
        storage.write_json(path, q)


def _daily(q: dict[str, Any]) -> dict[str, Any]:
    today = date.today().isoformat()
    d = q.get("daily") if isinstance(q.get("daily"), dict) else {}
    if d.get("date") != today:
        d = {"date": today, "fetched": 0}
    q["daily"] = d
    return d


def daily_limit(value: int | None = None) -> int:
    if value is not None:
        return int(value)
    try:
        return int(os.environ.get(DAILY_ENV) or _config().get("daily_limit") or DEFAULT_DAILY_LIMIT)
    except (TypeError, ValueError):
        return DEFAULT_DAILY_LIMIT


def _config() -> dict[str, Any]:
    """`~/.link-brain/config.json` 的 `mac_queue` 段：{"auto_run": true, "daily_limit": 30}。"""
    cfg = storage.user_config().get("mac_queue")
    return cfg if isinstance(cfg, dict) else {}


def autorun_enabled() -> bool:
    env = (os.environ.get(AUTORUN_ENV) or "").strip().lower()
    if env:
        return env not in ("0", "false", "no", "off")
    return _config().get("auto_run", True) is not False


# --------------------------------------------------------------------------- 在库判断（纯本地）

def library_state(note_ids: Iterable[str]) -> set[str]:
    """这些 note_id 里哪些已经不用抓：正文已保存，或在回收站（用户删过的不拉回）。只读本机，不联网。
    口径同收藏名单销账：storage.lookup → domain.settled。索引库还没建 = 只按磁盘判。"""
    from . import domain
    ids = [i for i in dict.fromkeys(note_ids) if i]
    if not ids:
        return set()
    conn = None
    try:
        if storage.index_db_path().exists():
            from . import index as index_mod
            conn = index_mod.connect()
    except Exception:  # noqa: BLE001 - 连不上索引：只按磁盘判（不看墓碑 = 少销，不会多销）
        conn = None
    try:
        out = set()
        for nid in ids:
            try:
                if domain.settled(storage.lookup(conn, SOURCE, nid)):
                    out.add(nid)
            except OSError:
                continue
        return out
    finally:
        if conn is not None:
            conn.close()


# --------------------------------------------------------------------------- 入队

def note_id_from_url(url: str) -> str:
    m = URL_NOTE_RE.search(urlsplit(url).path or "")
    return (m.group(1) or m.group(2)).lower() if m else ""


def has_token(url: str) -> bool:
    return any(k == "xsec_token" and v for k, _, v in (p.partition("=") for p in urlsplit(url).query.split("&")))


def _text(value) -> str:
    return " ".join(str(value or "").split())[:TEXT_MAX] if isinstance(value, (str, int, float)) else ""


def normalize(raw: Any) -> tuple[dict[str, Any] | None, str]:
    """扩展 / 命令行推来的一条 → (干净的条目, '') 或 (None, 不收的原因)。链接原样保留（xsec_token 等参数一个不动）。"""
    if not isinstance(raw, dict):
        return None, "不是对象"
    url = str(raw.get("url") or "").strip()
    if not url or len(url) > URL_MAX:
        return None, "没有链接"
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not any(host == h or host.endswith("." + h) for h in XHS_HOSTS):
        return None, "不是小红书笔记链接"
    m = SEARCH_RE.match(parts.path or "")
    if m:   # 搜索页卡片的 /search_result/<id>?xsec_token=…：读取侧不认这个形状，换成 /explore/<id>，参数原样带上
        url = f"{parts.scheme}://{parts.netloc}/explore/{m.group(1)}" + (f"?{parts.query}" if parts.query else "")
    from_url = note_id_from_url(url)
    given = str(raw.get("note_id") or "").strip().lower()
    if given and not NOTE_ID_RE.match(given):
        return None, "笔记 id 不对"
    if not from_url:
        return None, "链接里没有笔记 id"
    if given and given != from_url:
        return None, "笔记 id 和链接对不上"
    return {"note_id": from_url, "url": url, "title": _text(raw.get("title")), "author": _text(raw.get("author")),
            "source": _text(raw.get("source")) or "chrome", "has_token": has_token(url)}, ""


def enqueue(entries: Iterable[Any], *, source: str = "") -> dict[str, Any]:
    """入队 + 去重 + 刷新口令。返回各类 note_id 清单和计数（扩展据此显示「已入队 X 篇（跳过已存 Y 篇）」）。

    - 已在库（含回收站）→ in_library，不入队；队列里还挂着的顺手销账成 done；
    - 新的、带 xsec_token → added（pending）；没有 xsec_token 的链接抓不了，不收（invalid）；
    - 队列里已有且没抓完（pending / failed）：链接变了（新口令）→ 换成新链接并重回 pending（refreshed），
      一样的 → duplicate；已 done 却又不在库（被挪走了）→ 重回 pending。
    """
    cleaned, invalid = [], []
    for raw in entries or []:
        item, why = normalize(raw)
        if item is None:
            invalid.append({"note_id": str((raw or {}).get("note_id") or "") if isinstance(raw, dict) else "",
                            "reason": why})
            continue
        if source:
            item["source"] = _text(source)
        cleaned.append(item)
    settled = library_state(i["note_id"] for i in cleaned)
    out: dict[str, list] = {"added": [], "refreshed": [], "duplicate": [], "in_library": [], "invalid": invalid}
    now = _iso()
    with edit() as q:
        items = q["items"]
        for it in cleaned:
            nid = it["note_id"]
            cur = items.get(nid)
            if nid in settled:
                out["in_library"].append(nid)
                if cur and cur.get("status") != "done":
                    cur.update(status="done", updated_at=now, last_error="已在库")
                continue
            if not it["has_token"]:
                if cur and cur.get("status") != "done":   # 已排着的（带口令）不受影响
                    out["duplicate"].append(nid)
                else:
                    invalid.append({"note_id": nid, "reason": "链接里没有 xsec_token"})
                continue
            if cur is None:
                items[nid] = {"note_id": nid, "url": it["url"], "title": it["title"], "author": it["author"],
                              "source": it["source"], "added_at": now, "updated_at": now, "status": "pending",
                              "attempts": 0, "last_error": "", "last_attempt_at": None}
                out["added"].append(nid)
                continue
            for k in ("title", "author"):
                if it[k] and not cur.get(k):
                    cur[k] = it[k]
            if cur.get("status") == "done" or cur.get("url") != it["url"]:
                cur.update(url=it["url"], status="pending", updated_at=now)
                out["refreshed"].append(nid)
            else:
                out["duplicate"].append(nid)
        counts = _counts(items)
        failed_duplicates = [nid for nid in out["duplicate"] if items[nid]["status"] == "failed"]
    return {**{k: len(v) for k, v in out.items()}, "ids": out, "failed_duplicates": failed_duplicates,
            "pending": counts["pending"], "counts": counts}


def check(note_ids: Iterable[Any]) -> dict[str, Any]:
    """扩展问「这些看过的笔记哪些已在库 / 在排队」：纯本地，不联网。"""
    ids = [str(i).strip().lower() for i in note_ids or [] if NOTE_ID_RE.match(str(i or "").strip())][:500]
    settled = library_state(ids)
    items = load()["items"]
    queued = [i for i in ids if i not in settled and (items.get(i) or {}).get("status") == "pending"]
    failed = [i for i in ids if i not in settled and (items.get(i) or {}).get("status") == "failed"]
    return {"in_library": [i for i in ids if i in settled], "queued": queued, "failed": failed}


def _counts(items: dict[str, Any]) -> dict[str, int]:
    c = {s: 0 for s in STATUSES}
    for it in items.values():
        s = it.get("status")
        if s in c:
            c[s] += 1
    return c


def status() -> dict[str, Any]:
    q = load()
    d = _daily(q)
    counts = _counts(q["items"])
    failed = [{"note_id": i["note_id"], "title": i.get("title") or "", "attempts": i.get("attempts") or 0,
               "last_error": i.get("last_error") or ""} for i in q["items"].values() if i.get("status") == "failed"]
    return {"path": str(queue_path()), "counts": counts, "total": len(q["items"]),
            "today_fetched": d["fetched"], "daily_limit": daily_limit(), "eligible": len(_eligible(q)),
            "failed_items": failed[:50], "next_at": q.get("next_at"), "running": _run_lock().holder() is not None}


# --------------------------------------------------------------------------- 选题

def _eligible(q: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """这一趟能抓的：pending 里没抓过的先、抓失败过又被推回来的后（各按入队先后）；之后是失败次数没满、
    离上次已过 RETRY_GAP_H 的 failed。
    1222：旧坏篇被扩展再推一次就重回 pending，按入队时间排在新篇前面，连撞 FAIL_STREAK_STOP 篇就停，新篇一篇没动。"""
    now = now or _now()
    items = list(q["items"].values())
    pending = sorted((i for i in items if i.get("status") == "pending"),
                     key=lambda i: (int(i.get("attempts") or 0) > 0, str(i.get("added_at") or "")))
    retry = []
    for i in items:
        if i.get("status") != "failed" or int(i.get("attempts") or 0) >= MAX_ATTEMPTS:
            continue
        last = _parse_ts(i.get("last_attempt_at"))
        if last is None or now - last >= timedelta(hours=RETRY_GAP_H):
            retry.append(i)
    retry.sort(key=lambda i: str(i.get("last_attempt_at") or ""))
    return pending + retry


def has_work() -> bool:
    """夜跑用：队列里有没有这一趟能抓的（没有就整步跳过，不起子进程）。"""
    try:
        return bool(_eligible(load()))
    except Exception:  # noqa: BLE001 - 读不了就当有，交给子命令自己判
        return True


# --------------------------------------------------------------------------- 号能不能用 / 抓一篇（默认实现，测试替换）

def _run_lock() -> storage.FileLock:
    return storage.FileLock(_side(".run.lock"), name="补抓 Chrome 队列")


def admission() -> tuple[str, str]:
    """开工前问一次：('', '') 能用；否则 (码, 原因)。只经 accounts（释放围栏 / 号锁 / 登录与限制），不开页。"""
    from . import ingest
    from .sources.xiaohongshu import accounts
    try:
        accounts.check_release_fence()
        holder = accounts.lock_holder()
        if holder:
            return "BUSY", f"号正被「{ingest.owner_text(holder)}」使用"
        return accounts.account_state("general")
    except accounts.AccountBusyError as exc:
        return "BUSY", str(exc) or "账号释放未确认"
    except Exception as exc:  # noqa: BLE001 - 判断不了就不碰号（失败即关）
        return "UNKNOWN", f"号的状态问不到：{errtext(exc)}"


def fetch_one(url: str) -> dict[str, Any]:
    """主号抓一篇：拿号锁（后台礼让）→ 单链接导入（catch._catch_one：抓正文 → 落盘 → 渲染 → 附件）。
    返回 {status: new|hit|trashed|busy|blocked|error, error?, code?, item_id?}。"""
    from . import catch
    from .sources.xiaohongshu import accounts
    try:
        with accounts.account_session(OWNER, wait_s=0, polite=True):
            return catch._catch_one(url, message=None, origin="cli", actor="human", verbose=False, lock=None)
    except accounts.AccountBusyError as exc:
        return {"status": "busy", "error": f"{catch.BUSY_MESSAGE}（{exc}）", "code": "ACCOUNT_BUSY"}


def _reserve(quota, nid: str) -> bool:
    """共享额度占位（老的替身 / 旧对象没有 reserve 就当占到了）。"""
    fn = getattr(quota, "reserve", None)
    return True if fn is None else bool(fn(nid))


class _QuotaUnavailable:
    """共享额度起不来时的替身：一篇都不放（1218 复验退回：以前返回 None，扩展队列就绕过共享额度照抓）。"""

    broken_code = "QUOTA_UNAVAILABLE"
    held = ""

    def __init__(self, why: str):
        self.broken = why

    def exhausted(self) -> bool:
        return True

    def reserve(self, note_id: str) -> bool:
        return False

    def release(self, note_id: str) -> None:
        pass

    def add(self, note_id: str | None = None) -> bool:
        return False


def _shared_quota():
    """收藏同步的每日新抓额度（插件 / 夜跑 / 这里共用一个数）。拿不到 → 不可用的替身：暂停新增、说清原因。"""
    try:
        from .sources.xiaohongshu import favorites
        return favorites._Quota()
    except Exception as exc:  # noqa: BLE001
        return _QuotaUnavailable(f"每日额度记录读不出（{errtext(exc)}），先停掉新增；"
                                 "改好或删掉收藏库里的 sync-quota.json 再抓")


def _log(text: str) -> None:
    print(f"[mac-queue] {text}", file=sys.stderr)


# --------------------------------------------------------------------------- 补抓

def _rest(seconds: float, sleep: Callable[[float], None]) -> None:
    """歇的时候不攥着号；夜跑 / 插件发了停止就停（每秒看一次）。"""
    from .sources.xiaohongshu import accounts
    from . import procs
    if seconds <= 0:
        return
    _log(f"歇 {seconds:.0f} 秒再抓下一篇")
    if os.environ.get(procs.TASK_ENV):
        left = seconds
        while left > 1:
            accounts.check_stop()
            sleep(1)
            left -= 1
        sleep(left)
    else:
        sleep(seconds)


def run_queue(*, limit: int = DEFAULT_LIMIT, min_sleep: float = MIN_SLEEP, max_sleep: float = MAX_SLEEP,
              budget_min: float | None = None, daily: int | None = None, dry_run: bool = False,
              sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
              uniform: Callable[[float, float], float] = random.uniform,
              fetch: Callable[[str], dict] | None = None, admit: Callable[[], tuple[str, str]] | None = None,
              quota=None, completed: list | None = None) -> dict[str, Any]:
    """消费队列一趟（单例）。返回 outcome 形状的 dict，`exit` = 退出码（0 / 1 / 5）。"""
    fetch = fetch or fetch_one
    admit = admit or admission
    lo, hi = sorted((max(0.0, float(min_sleep)), max(0.0, float(max_sleep))))
    started = clock()
    res: dict[str, Any] = {"fetched": 0, "new": 0, "done": 0, "failed_items": 0, "skipped_in_library": 0,
                           "stopped": "", "items": completed if completed is not None else [], "exit": EXIT_OK}

    def finish(message: str, *, ok: bool = True, code: str = "", end_reason: str = "") -> dict[str, Any]:
        q = load()
        left = len(_eligible(q))
        res.update(ok=ok, code=code, message=message, pending_left=left, deferred=left,
                   counts=_counts(q["items"]), end_reason=end_reason or ("deferred" if left else "completed"))
        return res

    single = contextlib.ExitStack()
    try:
        single.enter_context(_run_lock().hold(OWNER, 0))
    except storage.LockBusy:
        res["stopped"] = "running"
        return finish("已有一个补抓在跑，这次不起", end_reason="busy")
    with single:
        # ① 已在库的先销账（收藏同步 / 手动导入可能已经收了），不联网
        with edit() as q:
            todo = [i for i in q["items"].values() if i.get("status") in ("pending", "failed")]
            settled = library_state(i["note_id"] for i in todo)
            now = _iso()
            for i in todo:
                if i["note_id"] in settled:
                    i.update(status="done", updated_at=now, last_error="已在库")
                    res["skipped_in_library"] += 1
            picks = _eligible(q)
            d = _daily(q)
        limit = max(0, int(limit))
        cap = daily_limit(daily)
        room = max(0, cap - int(d.get("fetched") or 0)) if cap > 0 else len(picks)
        if not picks:
            return finish("队列里没有要抓的")
        if dry_run:
            res["plan"] = [{"note_id": i["note_id"], "title": i.get("title") or "", "status": i.get("status")}
                           for i in picks[:min(limit, room)]]
            res["stopped"] = "dry_run"
            return finish(f"只看计划：这一趟会抓 {len(res['plan'])} 篇（没联网）")
        if room <= 0:
            res["stopped"] = "daily_limit"
            return finish(f"今天已抓满 {cap} 篇，剩下的明天 / 夜跑再抓", end_reason="quota")
        quota = _shared_quota() if quota is None else quota
        if quota is not None and quota.exhausted():
            if getattr(quota, "broken", ""):
                res["stopped"] = "quota_unavailable"
                res["error"] = quota.broken
                return finish(f"每日额度现在用不了，先不抓：{quota.broken}", ok=False,
                              code=getattr(quota, "broken_code", "") or "QUOTA_UNAVAILABLE", end_reason="quota")
            res["stopped"] = "quota"
            return finish("今天的新抓额度（和收藏同步共用）用完了，剩下的明天再抓", end_reason="quota")
        code, why = admit()
        if code:
            # 号不能用（掉登录 / 限制冷却 / 有别的任务在用号）：让出，不硬撞；队列留给下次 / 夜跑
            res["stopped"] = "account"
            res["account_code"] = code
            return finish(f"号现在不能用，先不抓：{why}", end_reason="busy" if code == "BUSY" else "deferred")
        # ② 上一趟（可能是别的进程）抓完要歇到的时刻还没到：先歇够
        wait_until = _parse_ts(load().get("next_at"))
        if wait_until is not None:
            gap = min((wait_until - _now()).total_seconds(), hi)
            if gap > 0:
                _rest(gap, sleep)
        streak = 0
        for n, pick in enumerate(picks[:min(limit, room)]):
            if budget_min is not None and n and (clock() - started) + ITEM_EST_S > budget_min * 60:
                res["stopped"] = "budget"
                break
            nid = pick["note_id"]
            if library_state([nid]):
                with edit() as q:
                    q["items"][nid].update(status="done", updated_at=_iso(), last_error="已在库")
                res["skipped_in_library"] += 1
                continue
            if quota is not None and (quota.exhausted() or not _reserve(quota, nid)):
                # 1218 验收退回：开抓前在共享额度锁里占一个名额（别的任务刚用掉最后一个就不开）
                if getattr(quota, "held", "") == nid:
                    continue   # 1218 复验退回：别的任务正在抓这一篇——不占、不放回，留在队列里下次看
                if getattr(quota, "broken", ""):
                    res["stopped"] = "quota_unavailable"
                    res["error"] = quota.broken
                else:
                    res["stopped"] = "quota"
                break
            with edit() as q:   # 先记这次尝试再开页：中途崩了也算数（单日限额不会被崩溃绕过去）
                it = q["items"][nid]
                it.update(attempts=int(it.get("attempts") or 0) + 1, last_attempt_at=_iso())
                _daily(q)["fetched"] += 1
                url = it["url"]
            _log(f"抓 {nid} {pick.get('title') or ''}".rstrip())
            try:
                got = fetch(url) or {}
            except Exception as exc:  # noqa: BLE001 - 一篇抓挂了不该带走整个队列
                got = {"status": "error", "error": errtext(exc)}
            st = got.get("status")
            if st == "busy":
                if quota is not None and hasattr(quota, "release"):
                    quota.release(nid)
                # 号被别的任务拿走了：这次没开页，退还这次尝试，留到下次
                with edit() as q:
                    it = q["items"][nid]
                    it["attempts"] = max(0, int(it.get("attempts") or 0) - 1)
                    _daily(q)["fetched"] = max(0, _daily(q)["fetched"] - 1)
                res["stopped"] = "busy"
                break
            res["fetched"] += 1
            if st != "new" and quota is not None and hasattr(quota, "release"):
                quota.release(nid)   # 没新存成：放回占的名额
            saved = st in ("new", "hit", "trashed") or bool(library_state([nid]))
            err = str(got.get("error") or "")[:300]
            with edit() as q:
                it = q["items"][nid]
                if saved:
                    it.update(status="done", updated_at=_iso(), last_error="")
                else:
                    it.update(status="failed", updated_at=_iso(), last_error=err or str(st or "没抓成"))
                rest = uniform(lo, hi) if hi > 0 else 0.0
                q["next_at"] = _iso(_now() + timedelta(seconds=rest))
            entry = {"note_id": nid, "status": st, "url": url, "item_id": got.get("item_id"),
                     "title": pick.get("title") or "", "error": err, "code": got.get("code") or ""}
            res["items"].append(entry)
            if saved:
                res["done"] += 1
                streak = 0
                if st == "new":
                    res["new"] += 1
                    if quota is not None and not quota.add(nid):
                        # 1218：共享额度记不上（库写不进 / 锁一直被占）：这篇照算存好，后面的先不抓
                        res["stopped"] = "quota_unavailable"
                        res["error"] = quota.broken
                        break
            else:
                res["failed_items"] += 1
                streak += 1
            blocked = st == "blocked" or got.get("_blocked_code")
            if blocked:
                # 撞验证码 / 掉登录 / 服务挂了：立刻停（问题已由导入那边登记），这篇留着下次再抓
                code = str(got.get("code") or got.get("_blocked_code") or "")
                res["stopped"] = "blocked"
                res["exit"] = EXIT_NEEDS_HUMAN
                _log(f"号要处理（{code or '风控'}），停下：{err}")
                return finish(f"号要处理，已停下：{err or code}", ok=False, code=code, end_reason="blocked")
            if streak >= FAIL_STREAK_STOP:
                res["stopped"] = "fail_streak"
                break
            if n + 1 < min(limit, room, len(picks)):
                if budget_min is not None and (clock() - started) + rest + ITEM_EST_S > budget_min * 60:
                    res["stopped"] = "budget"   # 歇完再抓一篇就超时了：现在就收手，别白歇
                    break
                _rest(rest, sleep)
        else:
            res["stopped"] = res["stopped"] or ("limit" if len(picks) > min(limit, room) else "")
    msg = f"抓了 {res['fetched']} 篇，入库 {res['done']} 篇"
    if res["failed_items"]:
        msg += f"，没抓成 {res['failed_items']} 篇（留在队列里）"
    msg += {"busy": "；号被别的任务拿走了，剩下的下次再抓", "budget": "；时间到了，剩下的下次再抓",
            "quota": "；今天的新抓额度用完了", "fail_streak": f"；连着 {FAIL_STREAK_STOP} 篇没抓成，先停下",
            "limit": "；这一趟抓够了，剩下的下次再抓",
            "quota_unavailable": f"；每日额度记不上（{res.get('error') or '收藏库写不进'}），剩下的先不抓"}.get(res["stopped"], "")
    return finish(msg, end_reason="busy" if res["stopped"] == "busy" else "")


# --------------------------------------------------------------------------- 后台拉起（扩展入队后）

def _spawn_runner() -> str:
    """拉起 `python -m link_brain mac-queue run`（脱离调用方：Chrome 关掉本机入口也不带走它）。不等它。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "skipped-test"
    log = storage.link_brain_home() / "mac-queue.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        if log.stat().st_size > 2 * 1024 * 1024:
            os.replace(log, log.with_name(log.name + ".1"))
    argv = [sys.executable, "-m", "link_brain", "mac-queue", "run"]
    base = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000) if os.name == "nt" else 0
    env = {**os.environ, "LWA_PRIORITY": "background"}
    with open(log, "ab") as out:
        for flags in ((base | breakaway, base) if breakaway else (base,)):
            try:
                # 长驻补抓：自己按 --budget / 限额收手，不在这里等（CONVENTIONS §6.6 的成对超时在 run 内部的预算里）
                subprocess.Popen(argv, cwd=str(storage.repo_root()), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=out, creationflags=flags, close_fds=True,
                                 start_new_session=(os.name != "nt"))
                return "spawned"
            except OSError as exc:
                last = errtext(exc)
    return f"failed: {last}"


def maybe_spawn() -> str:
    """扩展入队之后：配置开着、有要抓的、今天没抓满、没在跑、号没被别人拿着、本机没记着限制 → 拉起后台补抓。
    只看本机文件，不问读取服务、不联网。返回为什么拉 / 没拉（扩展不显示，排查用）。"""
    if not autorun_enabled():
        return "off"
    q = load()
    if not _eligible(q):
        return "empty"
    cap = daily_limit()
    if cap > 0 and int(_daily(q).get("fetched") or 0) >= cap:
        return "daily_limit"
    if _run_lock().holder() is not None:
        return "running"
    last = _parse_ts(q.get("spawned_at"))
    if last is not None and (_now() - last).total_seconds() < SPAWN_GAP_S:
        return "recent"
    try:
        from .sources.xiaohongshu import accounts
        if accounts.lock_holder():
            return "account_busy"
        if accounts._pick(accounts.restrictions_from_files(), "general"):
            return "restricted"
    except Exception:  # noqa: BLE001 - 看不了本机状态：交给补抓开工前自己问
        pass
    with edit() as q:
        q["spawned_at"] = _iso()
    return _spawn_runner()


# --------------------------------------------------------------------------- 命令行

def add_parser(sub) -> None:
    p = sub.add_parser("mac-queue", help="Chrome 扩展推来的小红书笔记待抓队列：status 看 / enqueue 入队 / run 用主号慢慢补抓")
    qs = p.add_subparsers(dest="mac_cmd")
    qs.add_parser("status", help="待抓 / 失败 / 已完成各几篇（只读本机）")
    pe = qs.add_parser("enqueue", help="入队（带 xsec_token 的完整链接）；已在库的直接跳过")
    pe.add_argument("--url", action="append", default=[], help="笔记完整链接（可给多次）")
    pe.add_argument("--title", default="")
    pe.add_argument("--author", default="")
    pe.add_argument("--json", dest="json_file", help="从 JSON 文件读条目列表（- = 标准输入）：[{url, note_id, title, author}]")
    pe.add_argument("--source", default="cli")
    pr = qs.add_parser("run", help="单例补抓一趟：每篇之间随机歇，号不能用就让出，撞验证立刻停")
    pr.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"这一趟最多抓几篇（默认 {DEFAULT_LIMIT}）")
    pr.add_argument("--min-sleep", dest="min_sleep", type=float, default=MIN_SLEEP, help="篇间最少歇几秒（默认 60）")
    pr.add_argument("--max-sleep", dest="max_sleep", type=float, default=MAX_SLEEP, help="篇间最多歇几秒（默认 180）")
    pr.add_argument("--budget-min", dest="budget_min", type=float, default=None, help="这一趟最多跑几分钟")
    pr.add_argument("--daily-limit", dest="daily_limit", type=int, default=None,
                    help=f"一天最多真开页抓几篇（默认 {DEFAULT_DAILY_LIMIT}，0 = 不限；也可设 {DAILY_ENV}）")
    pr.add_argument("--dry-run", dest="dry_run", action="store_true", help="只列出这一趟会抓哪些，不碰号")


def _read_entries(args) -> list[dict[str, Any]]:
    entries = [{"url": u, "title": args.title, "author": args.author} for u in args.url]
    if args.json_file:
        text = sys.stdin.read() if args.json_file == "-" else Path(args.json_file).read_text("utf-8-sig")
        data = json.loads(text)
        data = data.get("items", data) if isinstance(data, dict) else data
        entries += [d for d in data if isinstance(d, dict)]
    return entries


def run(args) -> int:
    from .read import dump_json, outcome
    cmd = getattr(args, "mac_cmd", None)
    if cmd == "enqueue":
        try:
            entries = _read_entries(args)
        except (OSError, ValueError) as exc:
            dump_json(outcome({}, ok=False, message=f"读不了条目：{errtext(exc)}"))
            return EXIT_ERROR
        got = enqueue(entries, source=args.source)
        dump_json(outcome(got, ok=True, message=f"入队 {got['added'] + got['refreshed']} 篇，"
                                                 f"已在库 {got['in_library']} 篇，不收 {got['invalid']} 篇"))
        return EXIT_OK
    if cmd == "run":
        # 取消会直接跳到 CLI 的异常处理，先把已落盘的条目交给同步记录与目录。
        completed = []
        try:
            got = run_queue(limit=args.limit, min_sleep=args.min_sleep, max_sleep=args.max_sleep,
                            budget_min=args.budget_min, daily=args.daily_limit, dry_run=args.dry_run,
                            completed=completed)
        finally:
            if completed:
                with contextlib.suppress(Exception):
                    from . import catch
                    catch._log_import({"items": completed}, via="queue")
                if any(i["status"] == "new" for i in completed) and not os.environ.get("LINK_BRAIN_DEFER_CATALOG"):
                    with contextlib.suppress(Exception):
                        from .catalog import ensure_fresh
                        ensure_fresh(wait_s=60)
        code = int(got.pop("exit", EXIT_OK))
        args.command_result = got
        print(got["message"], file=sys.stderr)
        dump_json(got)
        return code
    s = status()
    c = s["counts"]
    print(f"待抓 {c['pending']} · 失败 {c['failed']} · 已完成 {c['done']}（今天抓了 {s['today_fetched']}/{s['daily_limit']}）",
          file=sys.stderr)
    dump_json(outcome(s, ok=True, message=f"待抓 {c['pending']} 篇，失败 {c['failed']} 篇，已完成 {c['done']} 篇"))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m link_brain")
    add_parser(parser.add_subparsers(dest="command"))
    return run(parser.parse_args(["mac-queue", *(argv or [])]))
