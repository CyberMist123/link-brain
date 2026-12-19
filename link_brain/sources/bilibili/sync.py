"""B 站收藏夹同步（阶段二批次 B 的最短路径，1029 作者：「今晚按收藏夹名当专辑都下载同步了吧；超过 1 小时的只放链接告诉我是啥，之后让我选」）。

流程：登录态 → 列自己全部收藏夹（含私密）→ 逐个收藏夹扫描（favorites.sync_folder：快照 + 关系表）→ 跨收藏夹按 BV 去重 →
分流：失效 / 非视频 / 超过 5 P 的多 P / 超过时长上限 → **只记清单不下载**（1031 起 ≤5 P 的多 P 拆成每 P 一条下）；其余逐条走阶段一的单视频入库（ingest.ingest_url，ingest_kind=favorite）
→ 收藏夹名经 note_albums 成目录里的「专辑」→ 写 `_archive/bilibili-sync/last-sync.json` 和可见的待选清单 `Web/Bilibili/B站待选清单.md`。

不做：取消收藏的处理（关系表已记 active，meta 不动）、定时（批次 C）。
每条视频单独 try；登录失效 / 风控 / 缺依赖 → 整批停下如实报；磁盘余量低于阈值 → 停。再跑一次只补没入库的（索引命中即 HIT）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ... import domain, procs, storage, sync_state
from ...errtext import errtext
from .. import AccountBlocked, NeedsHuman, SourceError
from . import CANONICAL_FMT, favorites, login
from . import name as SOURCE

MAX_DURATION_S = 3600
INGEST_KIND = "favorite"   # 收藏同步进来的（第一次怎么进来的；是不是收藏由 domain 判）
GAP_S = 5.0
MIN_FREE_GB = 10.0
FAIL_STREAK = 5          # 连着这么多条失败 → 多半是风控 / 断网：歇 PAUSE_S 再接着
PAUSE_S = 600.0
MAX_PAUSES = 3           # 歇过这么多次还连败 → 停下如实报，别整夜撞接口
RESCAN_HOURS = 6.0       # 收藏夹的完整快照不到这么久就直接复用，不再扫（1029 实测：71 个收藏夹连扫两遍就 412）
FOLDER_GAP_S = 3.0       # 两个收藏夹之间歇一下；翻页间隔见 PAGE_GAP_S
PAGE_GAP_S = 2.0
PENDING_NOTE = "B站待选清单.md"
PENDING_PAGE = "B站挑选.md"            # 1101：「挑要下的视频」页（仓根，页头 lb-page: bili-pending）；用户改了名按页头找回
PENDING_DATA = "pending-data.json"     # 1101：给那一页读的数据（_archive/bilibili-sync/ 下，只读本地快照算出来）
PENDING_SCRIPT = "bili-pending-page.js"
LAST_SYNC = "last-sync.json"
FOLDER_LIST = "folder-list.json"   # 1031：上次列到的全部收藏夹（含被关掉的），挑选页不连网就靠它列收藏夹
MULTI_P_AUTO = 5         # 1031 作者：多 P 不超过这么多 P 的自动拆开、一个 P 一条下；更多的进挑选页，用户勾了才下
WORKERS_MAX = 8          # 1031 作者：同时下几路放到 8（撞 412/429 照旧自动退回一路）
# 1031：停下来时给用户的下一步（设置页直接显示 message；码是 CONVENTIONS §2 的细分码，裸写，和原来的 NOT_LOGGED_IN 一样）
HINTS = {
    "NOT_LOGGED_IN": "在设置页「账号登录 → B 站」点「扫码登录」重新扫一次，再点「立即同步」（已经下好的不会重下）",
    # 1102：yt-dlp 在 `bilibili` 功能包里（link_brain/extras.py），装进 LWA 用的那个 Python
    "MISSING_DEPENDENCY": ("功能包要装进 LWA 用的那个 Python（装法见上一句；它随带 ffmpeg，不用另装）。"
                           "装好再点「立即同步」，从没下的接着下"),
    "HTTP_429": "B 站限流 / 风控了：先停一停（建议过 1 小时），并行路数调成 1 再同步；已经下好的不会重下",
    "NETWORK": "网络不通或 B 站接口没响应，稍后再试",
    "DISK_LOW": "磁盘快满了：腾出空间后再点「立即同步」，会从没下的接着下",
    "DOWNLOADER_ERROR": "下载器（yt-dlp）连着解析失败，不是限流：多半是 B 站页面改了、yt-dlp 要更新；已经下好的不会重下",
}
TRASHED_REASON = "在回收站里（你删过），不拉回"
UNCONFIRMED_REASON = "收藏夹列表只给了编号、没给详情（可能是私密 / 下架 / 列表漏了），先记着，等它在收藏夹里正常出现再下"
# 合并多个收藏夹里同一 BV 时，「可靠条目」覆盖存根的字段（决定下载资格的都在这里）
_LISTING_FIELDS = ("title", "upper", "duration", "page_count", "fav_time", "kind", "invalid", "invalid_reason", "listed", "cover")
# 保全待办（unsaved.json，见 _load_unsaved）里的状态：unconfirmed 只有存根；queued 本轮排着（进程没了 = 中断）；
# failed 真下载失败；not_reached 没轮到；interrupted 上次排着但进程没收尾
UNSAVED_STATES = ("unconfirmed", "queued", "failed", "not_reached", "interrupted")
# 读收藏夹（列表 / 内容）失败的原因（favorites._err 的 reason）→ 这次同步的故障码；没列的 = SYNC_FAILED
READ_CODES = {"rate_limited": "HTTP_429", "not_logged_in": "NOT_LOGGED_IN", "network": "NETWORK", "timeout": "NETWORK"}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _hms(sec: Any) -> str:
    try:
        s = int(sec or 0)
    except (TypeError, ValueError):
        return "?"
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _gb(n: Any) -> str:
    try:
        b = float(n or 0)
    except (TypeError, ValueError):
        return "?"
    return f"{b / (1 << 30):.1f} GB" if b >= (1 << 30) else f"{b / (1 << 20):.0f} MB"


def _dur(sec: Any) -> str:
    """耗时给人看：3 小时 20 分 / 45 分钟 / 不到 1 分钟。"""
    try:
        m = int(round(float(sec or 0) / 60))
    except (TypeError, ValueError):
        return "?"
    if m < 1:
        return "不到 1 分钟"
    h, m = divmod(m, 60)
    return (f"{h} 小时" + (f" {m} 分" if m else "")) if h else f"{m} 分钟"


def _free_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(str(path)).free / (1024 ** 3)
    except OSError:
        return float("inf")


# ---- 已在库 / 回收站：唯一判断（1212 修复轮 A3）----------------------------------------------------------------------
# 「在库」= 视频主体已保存（storage.lookup → domain.lookup：发布了、manifest 里的 video 文件真在盘上、不是 0 字节）。
# 以前只看索引有没有这行：视频文件丢了 / 只剩元数据的也算 hit，不再进下载队列、待办被删、原下载故障被消。

def _presence(conn, source_id: str):
    from ... import domain
    return storage.lookup(conn, SOURCE, source_id).state if source_id else domain.Presence.NEW


def _in_library(conn) -> Callable[[str], bool]:
    from ... import domain
    return lambda source_id: _presence(conn, source_id) is domain.Presence.IN_LIBRARY


def _in_trash(conn) -> Callable[[str], bool]:
    from ... import domain
    return lambda source_id: _presence(conn, source_id) is domain.Presence.DELETED


# ---- 计划 -----------------------------------------------------------------------------------------------------------

def plan(snaps: list[dict[str, Any]], *, max_duration_s: int = MAX_DURATION_S, allow: set[str] | None = None,
         deny: set[str] | None = None, in_library: Callable[[str], bool] = lambda bvid: False,
         trashed: Callable[[str], bool] = lambda source_id: False) -> dict[str, Any]:
    """多个收藏夹的快照 → 按 BV 去重后的分流。每条 {bvid, title, upper, duration, page_count, folders[], fav_time, url, reason}。

    - download：正常单 P、时长 ≤ 上限（或在 allow 里）、还没入库；
    - hit：已在库（只补关系，不下载）；
    - long：超过上限（用户选了再下：`--allow BV`）；multi_p：超过 MULTI_P_AUTO 个 P、用户还没勾的（勾了 = allow）；
      多 P 的其余情况拆成每 P 一条（page / source_id / url 带 ?p=N，P1 的 source_id 就是 BV 号），按 P 判在不在库；
    - invalid：原站已失效；non_video：音频 / 合集 / 其它类型；
    - trashed（1212）：在回收站里（你删过）——不下、不算失败。以前排进待下、逐条「失败」：12-11 那晚 73 条失败里 53 条是它，
      每晚都把 LinkBrainBiliSync 记成退出码 1。
    - unconfirmed（1212 S3）：合并完所有收藏夹仍只有 ID 存根（listed=false）——不下、不算失败、不当失效，记保全待办。
      12-12 那晚 22 条存根逐条报 yt-dlp KeyError('bvid')，耗掉连败、歇 3 次 × 10 分钟后以 DOWNLOADER_ERROR 收场。"""
    allow = allow or set()
    deny = deny or set()
    by_bv: dict[str, dict[str, Any]] = {}
    others: list[dict[str, Any]] = []
    for s in snaps:
        folder = s.get("title") or str(s.get("media_id"))
        fid = str(s.get("media_id") or "")
        for it in s.get("items") or []:
            row = {"bvid": it.get("bvid") or "", "title": it.get("title") or "", "upper": it.get("upper_name") or "",
                   "duration": it.get("duration"), "page_count": int(it.get("page_count") or 0), "folders": [folder],
                   "folder_ids": [fid] if fid else [],
                   "fav_time": it.get("fav_time"), "kind": it.get("kind"), "invalid": bool(it.get("invalid")),
                   "invalid_reason": it.get("invalid_reason"), "listed": it.get("listed", True), "cover": it.get("cover") or ""}
            if it.get("kind") != "video" or not row["bvid"]:
                row["url"] = ""
                others.append(row)
                continue
            row["url"] = CANONICAL_FMT.format(bvid=row["bvid"])
            got = by_bv.get(row["bvid"])
            if got is None:
                by_bv[row["bvid"]] = row
            else:
                if folder not in got["folders"]:
                    got["folders"].append(folder)
                if fid and fid not in got.setdefault("folder_ids", []):
                    got["folder_ids"].append(fid)
                if row["listed"] is not False and (got.get("listed") is False or (got["invalid"] and not row["invalid"])):
                    # 1212 S3：先遇到 ID 存根、后遇到正常条目 → 下载资格全按正常条目（以前只补标题，listed 等留着存根的错值）
                    # 第二修复轮 N12：两条正式记录一失效一有效 → 按有效的（有一个收藏夹正常列出就不凭另一份失效销账、撤故障），
                    # 和收藏夹遍历顺序无关
                    got.update({k: row[k] for k in _LISTING_FIELDS})
                else:
                    if not got["title"] and row["title"]:
                        got.update(title=row["title"], upper=row["upper"], duration=row["duration"], page_count=row["page_count"])
                    if not got.get("cover") and row["cover"]:
                        got["cover"] = row["cover"]
    buckets: dict[str, list[dict[str, Any]]] = {"download": [], "hit": [], "long": [], "multi_p": [], "invalid": [],
                                                "non_video": others, "denied": [], "trashed": [], "unconfirmed": []}
    for bv, row in by_bv.items():
        if bv in deny:
            row["reason"] = "你删了：任何情况下都不保存（已写删除屏蔽）"
            buckets["denied"].append(row)
        elif row["invalid"]:
            buckets["invalid"].append(row)
        elif row.get("listed") is False:
            # 1212 S3：合并完所有收藏夹仍只有 ID 存根（分页列表不给详情）→ 不进正常下载队列、不耗连败、不当失效；
            # 在库 / 回收站照旧按已有决定，其余记「待确认」（保全待办见 _track_unsaved），等它在列表里重新出现自动恢复资格
            if in_library(bv):
                buckets["hit"].append(row)
            elif trashed(bv):
                row["reason"] = TRASHED_REASON
                buckets["trashed"].append(row)
            else:
                row["reason"] = UNCONFIRMED_REASON
                buckets["unconfirmed"].append(row)
        elif row["page_count"] > 1 and all(in_library(part["source_id"]) for part in _parts(row)):
            buckets["hit"] += _parts(row)   # 各 P 都在库了：不管分 P 多少、总时长多长，都没什么要挑的（#99）
        elif row["page_count"] > 1 and bv not in allow and row["page_count"] > MULTI_P_AUTO:
            row["reason"] = f"共 {row['page_count']} P，超过 {MULTI_P_AUTO} P：在「挑选要同步的…」里勾了才下"
            buckets["multi_p"].append(row)
        elif row["page_count"] > 1 and bv not in allow and max_duration_s and (row["duration"] or 0) > max_duration_s:
            row["reason"] = f"{row['page_count']} P 共 {_hms(row['duration'])}，超过 {_hms(max_duration_s)}"
            buckets["long"].append(row)
        elif row["page_count"] > 1:
            for part in _parts(row):
                if in_library(part["source_id"]):
                    buckets["hit"].append(part)
                elif trashed(part["source_id"]):
                    part["reason"] = TRASHED_REASON
                    buckets["trashed"].append(part)
                else:
                    buckets["download"].append(part)
        elif in_library(bv):
            buckets["hit"].append(row)
        elif trashed(bv):
            row["reason"] = TRASHED_REASON
            buckets["trashed"].append(row)
        elif bv not in allow and max_duration_s and (row["duration"] or 0) > max_duration_s:   # 1031：0 = 不限时长
            row["reason"] = f"时长 {_hms(row['duration'])}，超过 {_hms(max_duration_s)}"
            buckets["long"].append(row)
        else:
            buckets["download"].append(row)
    # 收藏时间新的先下（用户最近收的最想看）；同一个多 P 按 P 号排
    for k in ("download", "long", "multi_p"):
        buckets[k].sort(key=lambda r: (-(r.get("fav_time") or 0), r.get("page") or 1))
    return {"buckets": buckets, "bv_total": len(by_bv),
            "counts": {k: len(v) for k, v in buckets.items()}}


def _parts(row: dict[str, Any]) -> list[dict[str, Any]]:
    """多 P → 每 P 一条。收藏列表只给总时长和 P 数：每 P 时长按平均估（预估用，duration_estimated）；标题入库时按 yt-dlp 的分 P 标题。"""
    n = int(row["page_count"])
    per = int((row.get("duration") or 0) / n) or None
    out = []
    for page in range(1, n + 1):
        out.append({**row, "folders": list(row["folders"]), "folder_ids": list(row.get("folder_ids") or []), "page": page,
                    "source_id": row["bvid"] if page == 1 else f"{row['bvid']}_p{page}",
                    "url": CANONICAL_FMT.format(bvid=row["bvid"]) + (f"?p={page}" if page > 1 else ""),
                    "title": f"{row['title']} · P{page}", "duration": per, "duration_estimated": True})
    return out


# ---- 待选清单（可见笔记，纯 Markdown，不是 LWA 对象）---------------------------------------------------------------
# 1101 作者「打了勾划掉了，是删还是要下呢，很迷惑；而且不能默认用户会用命令行」：清单里不再列条目、不让打勾，
# 只留一句话 + 指向「挑要下的视频」页（bili-pending-view.js），在那一页每条点「下载」/「不下」。

def render_pending_note(result: dict[str, Any], *, page: str = PENDING_PAGE) -> str:
    b = result.get("buckets") or {}
    c = result.get("counts") or {}
    waiting = len(b.get("long") or []) + len(b.get("multi_p") or [])
    failed = len(b.get("failed") or [])
    unread = result.get("unread") or ""
    link = f"[[{Path(page).stem}|挑要下的视频]]"
    lines = ["---", "cssclasses: [link-brain]", "tags: [bilibili]", "---", "",
             f"> [!info] B 站收藏同步 · {result.get('finished_at') or _now()}",
             f"> 本次新下 {c.get('downloaded', 0)} 条 · 已在库 {c.get('hit', 0)} 条" + (f" · 没下成 {failed} 条" if failed else ""), ""]
    limit = (result.get("options") or {}).get("max_duration_s", MAX_DURATION_S)
    rule = (f"超过 {_dur(limit)}或" if limit else "") + f"分 P 超过 {MULTI_P_AUTO} 个"
    if waiting:
        lines.append(f"有 {waiting} 个视频{rule}，先只记了链接、没下载。打开 {link}，选中想要的点「下载」；不要的选中点「删除」（放进回收站，以后不再同步）。")
    else:
        lines.append(("读到的收藏夹里没有要挑的视频。" if unread else "这次没有要挑的视频：收藏里的都自动下了。") + f"以后{rule}的视频会列在 {link} 里。")
    if failed:
        lines += ["", f"没下成的 {failed} 条不用管，下次同步会自动再试。"]
    if unread:
        lines += ["", f"{unread}。"]
    unconfirmed = int(c.get("unconfirmed") or 0)
    if unconfirmed:
        lines += ["", f"另有 {unconfirmed} 条收藏夹列表只给了编号、没给详情，已经记下（不算失败）；它在收藏夹里正常出现时会自动下载。"]
    return "\n".join(lines) + "\n"


def pending_note_path() -> Path:
    return storage.visible_dir(SOURCE) / PENDING_NOTE


# ---- 用户的选择（持久）：allow = 放行（不看时长上限）；deny = 删 = 任何情况下都不保存（同小红书回收站：写删除屏蔽，本地留一条记录）--------

CHOICES = "choices.json"


def choices_path() -> Path:
    return favorites.sync_root() / CHOICES


def load_choices() -> dict[str, dict[str, Any]]:
    try:
        data = storage.read_json(choices_path())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {"allow": dict(data.get("allow") or {}), "deny": dict(data.get("deny") or {})}


def _known(bvid: str) -> dict[str, Any]:
    """待选清单 / 关系表里这条的标题等（给屏蔽记录和选择表留一条看得懂的记录）。"""
    try:
        last = storage.read_json(favorites.sync_root() / LAST_SYNC)
        for rows in (last.get("buckets") or {}).values():
            for r in rows or []:
                if isinstance(r, dict) and r.get("bvid") == bvid:
                    return {"title": r.get("title"), "upper": r.get("upper"), "duration": r.get("duration"), "folders": r.get("folders")}
    except (OSError, ValueError, AttributeError):
        pass
    try:   # 收藏夹快照里有标题 / UP / 时长（last-sync.json 还没写出来时靠它）
        for sp in sorted((favorites.sync_root() / "folders").glob("*.json")):
            snap = storage.read_json(sp)
            for it in (snap.get("items") or []) if isinstance(snap, dict) else []:
                if isinstance(it, dict) and it.get("bvid") == bvid and it.get("title"):
                    return {"title": it.get("title"), "upper": it.get("upper_name"), "duration": it.get("duration"),
                            "folders": [snap.get("title") or ""]}
    except (OSError, ValueError):
        pass
    for row in favorites.load_relations().values():
        if row.get("bvid") == bvid:
            return {"title": None, "folders": [row.get("folder_title")]}
    return {}


def choose(*, allow: list[str] | None = None, deny: list[str] | None = None, undo: list[str] | None = None) -> dict[str, Any]:
    """记下用户的选择。deny 的同时写删除屏蔽（index.write_tombstone，source=bilibili）：以后 ingest / catch / sync 一律不再保存；
    已经在库的不动（删库走现有 delete 命令）。undo 从两张表里拿掉（屏蔽本身用 trash --forget 解除，这里不代劳）。"""
    from ... import domain, index as index_mod
    now = _now()
    out: dict[str, list[str]] = {"allowed": [], "denied": [], "undone": [], "already_in_library": []}
    conn = index_mod.connect()
    try:
        def apply(data: dict[str, Any]) -> None:
            data.setdefault("allow", {})
            data.setdefault("deny", {})
            for bv in undo or []:
                if data["allow"].pop(bv, None) is not None or data["deny"].pop(bv, None) is not None:
                    out["undone"].append(bv)
            for bv in allow or []:
                data["deny"].pop(bv, None)
                data["allow"][bv] = {**_known(bv), "chosen_at": now}
                out["allowed"].append(bv)
            for bv in deny or []:
                data["allow"].pop(bv, None)
                info = _known(bv)
                data["deny"][bv] = {**info, "chosen_at": now}
                out["denied"].append(bv)
                if index_mod.find_object(conn, SOURCE, bv) is not None:
                    out["already_in_library"].append(bv)
                    continue
                tomb = index_mod.get_tombstone(conn, SOURCE, bv)
                if tomb is None or (info.get("title") and (tomb["title"] or bv) == bv):   # 没屏蔽过，或上次只记了 BV 号现在有标题了
                    index_mod.write_tombstone(conn, {"source": SOURCE, "source_id": bv, "item_id": domain.item_id(SOURCE, bv),
                                                     "title": info.get("title") or bv, "url": CANONICAL_FMT.format(bvid=bv),
                                                     "cover": None, "deleted_at": now, "trash_dir": f"{storage.archive_rel()}/bilibili-sync/denied/{bv}",
                                                     "state": "done"})
            data["updated_at"] = now
        storage.update_json(choices_path(), apply, lock_name="bilibili-choices", missing_ok=True)
    finally:
        conn.close()
    return out


# ---- 预估（1031 作者：点「立即同步」前先看要下多少、多大、多久）--------------------------------------------------------
# 全是估计：体积 = 总时长 × 每分钟体积（按画质档取已入库的实测）；耗时 = 体积 ÷ 下载速度（已入库的 yt-dlp 实测耗时，没有就按 STATE.md
# 记的单连接 130–430 KB/s）× 并行路数，再加上每条之间歇的秒数和入库的几秒。只读 RAW 里的 manifest / source.json，不联网。

FALLBACK_SPEED_BPS = (130 * 1024, 430 * 1024)    # 1029 实测：单连接拉 B 站 CDN 130–430 KB/s
# 这一档和 1080 档都没有实测时，每分钟多少字节（B 站常见码率的粗估）：(低, 高)
FALLBACK_BYTES_PER_MIN = {"720": (6 << 20, 12 << 20), "1080": (12 << 20, 25 << 20), "max": (12 << 20, 30 << 20)}
# 只有 1080 档的实测时换算到别的档：720 ≈ 1080 的一半；max 没大会员 ≈ 1080 上下（同为 1080p，HEVC / AV1 还更小）；
# 有大会员可能出 4K，大约 1080 的 2–4 倍
QUALITY_FROM_1080 = {"720": (0.45, 0.7), "max": (0.8, 1.3), "max_vip": (0.8, 4.0)}
INGEST_OVERHEAD_S = 5.0   # 入库（挪文件 / 算 sha / 渲染）每条大约几秒，串行
MIN_SAMPLES = 3


def _pct(vals: list[float], q: float) -> float:
    vals = sorted(vals)
    if not vals:
        return 0.0
    k = (len(vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def library_samples() -> list[dict[str, Any]]:
    """已入库 B 站对象的实测：每条 {bytes, duration_s, seconds（yt-dlp 下载耗时，可能缺）, quality（1031 前入库的都是 1080 档）}。"""
    root = storage.archive_root() / SOURCE
    out: list[dict[str, Any]] = []
    try:
        objs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return out
    for obj in objs:
        try:
            versions = storage.existing_versions(SOURCE, obj.name)
            if not versions:
                continue
            raw = storage.raw_dir(SOURCE, obj.name, versions[-1])
            manifest = storage.read_json(raw / "manifest.json")
            video = next((m for m in manifest.get("media") or [] if m.get("role") == "video" and m.get("download_status") == "ok"), None)
            if not video or not video.get("bytes") or not video.get("duration_sec"):
                continue
            dl: dict[str, Any] = {}
            try:
                dl = (storage.read_json(raw / "source.json").get("capture") or {}).get("downloader") or {}
            except (OSError, ValueError, AttributeError):
                pass
            out.append({"bytes": int(video["bytes"]), "duration_s": float(video["duration_sec"]),
                        "seconds": float(dl["seconds"]) if dl.get("seconds") else None,
                        "quality": dl.get("quality") or "1080"})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return out


def estimate(rows: list[dict[str, Any]], *, quality: str = "max", workers: int = 1, gap_s: float = GAP_S, vip: bool = False,
             samples: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """本轮要下的 rows → {count, total_duration_s, size_bytes{low,high}, speed_bps{low,high}, eta_s{low,high}, basis{size,speed}, note}。"""
    from . import ytdlp
    quality = ytdlp.normalize_quality(quality)
    workers = max(1, int(workers or 1))
    samples = library_samples() if samples is None else samples
    durs = [float(r.get("duration") or 0) for r in rows]
    total = sum(durs)
    unknown = sum(1 for d in durs if d <= 0)

    def per_min(rows_: list[dict[str, Any]]) -> tuple[float, float]:
        rates = [s["bytes"] / (s["duration_s"] / 60) for s in rows_ if s["duration_s"] > 0]
        return _pct(rates, 0.25), _pct(rates, 0.75)

    label = ytdlp.QUALITY_LABELS[quality]
    same = [s for s in samples if s.get("quality") == quality]
    base = [s for s in samples if s.get("quality") == "1080"]
    if len(same) >= MIN_SAMPLES:
        bpm = per_min(same)
        bpm_basis = f"已入库 {len(same)} 条「{label}」的实测（取中间一半）"
    elif len(base) >= MIN_SAMPLES:
        lo, hi = per_min(base)
        f = (1.0, 1.0) if quality == "1080" else QUALITY_FROM_1080["max_vip" if quality == "max" and vip else quality]
        bpm = (lo * f[0], hi * f[1])
        bpm_basis = f"已入库 {len(base)} 条 1080p 的实测（取中间一半）" + ("" if quality == "1080" else f"，按「{label}」换算")
        if quality == "max":
            bpm_basis += "；有大会员可能出 4K，上限放宽" if vip else "；没大会员时最高一般就是 1080p"
    else:
        bpm = FALLBACK_BYTES_PER_MIN[quality]
        bpm_basis = "库里实测太少，按 B 站常见码率粗估"
    timed = [s["bytes"] / s["seconds"] for s in samples if s.get("seconds") and s["seconds"] > 0]
    if len(timed) >= MIN_SAMPLES:
        one = (_pct(timed, 0.25), _pct(timed, 0.75))
        speed_basis = f"已入库 {len(timed)} 条的下载耗时实测（单路，取中间一半）× {workers} 路"
    else:
        one = FALLBACK_SPEED_BPS
        speed_basis = f"单连接 130–430 KB/s（10-29 实测）× {workers} 路"
    speed = (one[0] * workers, one[1] * workers)
    size = (total / 60 * bpm[0], total / 60 * bpm[1])
    fixed = len(rows) * (gap_s + INGEST_OVERHEAD_S)
    eta = ((size[0] / speed[1] if speed[1] else 0) + fixed, (size[1] / speed[0] if speed[0] else 0) + fixed)
    note = "都是估计：体积按时长 × 每分钟体积，耗时按下载速度算，实际看 B 站给的码率和网速"
    if unknown:
        note += f"；{unknown} 条不知道时长，没算进去"
    if workers > 1:
        note += "；并行按路数线性估，带宽不够时会更慢"
    return {"count": len(rows), "total_duration_s": int(total), "unknown_duration": unknown, "quality": quality, "workers": workers,
            "bytes_per_min": {"low": int(bpm[0]), "high": int(bpm[1])},
            "size_bytes": {"low": int(size[0]), "high": int(size[1])},
            "speed_bps": {"low": int(speed[0]), "high": int(speed[1])},
            "eta_s": {"low": int(eta[0]), "high": int(eta[1])},
            "basis": {"size": bpm_basis, "speed": speed_basis, "samples": len(samples)},
            "estimated": True, "note": note}


# ---- 跑 ------------------------------------------------------------------------------------------------------------

def _fresh_snapshot(owner_mid: int, media_id: int, media_count: int, rescan_hours: float) -> dict[str, Any] | None:
    """上次完整快照够新、总数没变 → 直接用它（不联网）。"""
    snap = favorites.load_last_complete(owner_mid, media_id)
    if not snap or not snap.get("complete") or snap.get("media_count") != media_count:
        return None
    try:
        age_h = (datetime.now().astimezone() - datetime.fromisoformat(str(snap.get("fetched_at")))).total_seconds() / 3600
    except (TypeError, ValueError):
        return None
    return snap if 0 <= age_h <= rescan_hours else None


def sync_lock_name() -> str:
    """B 站真实同步的整批互斥锁名：按库（vault 路径）分（同首装 setup 的 RUN_LOCK 取名法），不同库各跑各的。"""
    import hashlib
    return f"bilibili-sync-{hashlib.sha1(str(storage.vault_root()).encode('utf-8')).hexdigest()[:10]}"


def run_sync(*, dry_run: bool = False, **kw) -> dict[str, Any]:
    """真实同步整批在一把按库的锁里跑（1212 第二修复轮 N2）：扫描、待办初始化、逐条进度、结算、摘要写回只有一个写入者。
    以前计划任务和手动同步各读一份 unsaved.json 进内存、各自整份写回，后写的抹掉先写的新增待办（每次写都完整、原子）。
    第二个入口拿不到锁：如实返回占用（code=BUSY），不读不写待办和摘要。预演只读不写，不拿锁。参数见 _run_sync。"""
    if dry_run:
        return _run_sync(dry_run=True, **kw)
    name = sync_lock_name()
    try:
        with storage.file_lock(name, wait_s=0, owner="B 站收藏同步"):
            return _run_sync(dry_run=False, **kw)
    except storage.LockBusy as exc:
        if exc.name != name:
            raise
        started = _now()
        msg = f"另一个 B 站同步正在跑（{(exc.holder or {}).get('owner') or '别的任务'}），这次没开始：等它跑完再点"
        return {"started_at": started, "finished_at": started, "dry_run": False, "counts": {}, "buckets": {},
                "stopped": None, "ok": False, "code": "BUSY", "message": msg}


def _run_sync(*, dry_run: bool = False, limit: int | None = None, max_duration_s: int = MAX_DURATION_S, gap_s: float = GAP_S,
             min_free_gb: float = MIN_FREE_GB, folders: list[str] | None = None, allow: list[str] | None = None,
             rescan_hours: float = RESCAN_HOURS, folder_gap_s: float = FOLDER_GAP_S, workers: int = 1,
             quality: str | None = None, danmaku: bool = True, tv: bool = True,
             skip_folders: list[str] | None = None, toview: bool = True,
             log: Callable[[str], None] | None = None, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """返回 {ok, code, message, counts, buckets, folders, estimate, options, ...}；stdout 不碰（调用方打 JSON），人话走 log。
    1031：quality = max | 1080 | 720（不传 = ytdlp.DEFAULT_QUALITY）；danmaku=False 不存弹幕。这一趟 ytdlp.OPTIONS 改成这两样，结束复原。
    1031 作者（挑选页）：skip_folders = 关掉的收藏夹 id（"toview" = 稍后再看），整个跳过——不扫、不下；toview=True 时稍后再看
    当成一个「稍后再看」收藏夹一起走 plan / 下载。"""
    from . import ytdlp
    say = log or (lambda m: print(m, file=sys.stderr, flush=True))
    started = _now()
    quality = ytdlp.normalize_quality(quality or ytdlp.DEFAULT_QUALITY)
    workers = max(1, min(WORKERS_MAX, int(workers or 1)))
    skip = {str(x).strip() for x in (skip_folders or []) if str(x).strip()}
    if not dry_run:
        # 1031：缺下载器就别去扫收藏夹了（10-31 那趟扫完 71 个收藏夹才在第 1 条撞上 No module named yt_dlp）
        lacking = ytdlp.missing_tools()
        if lacking:
            return _stop_before_start(started, dry_run, "MISSING_DEPENDENCY", ytdlp.missing_text(lacking))
    prev_opts = ytdlp.configure(quality=quality, danmaku=danmaku, tv=tv)
    try:
        client, st = favorites.default_client()
    except BaseException:
        ytdlp.configure(**prev_opts)
        raise
    from . import tvapi
    out: dict[str, Any] = {"started_at": started, "login": st.get("state"), "dry_run": dry_run, "folders": [],
                           "counts": {}, "buckets": {}, "stopped": None, "pid": os.getpid(), "pid_created": procs.created_of(os.getpid()),
                           "options": {"quality": quality, "danmaku": bool(danmaku), "workers": workers,
                                       "max_duration_s": max_duration_s, "vip": bool(st.get("vip")),
                                       "skip_folders": sorted(skip),
                                       "tv": bool(tv) and tvapi.usable_token() is not None}}
    if not dry_run:
        # 1031：上次被关机 / 注销 / 「停止」杀掉的那一趟，临时目录里留着半截的下载——不管多新，进程没了的都清掉，那条这次重下
        cleared = sweep_dead_tmp()
        if cleared:
            say(f"清掉上次中断留下的 {cleared} 个半截下载目录（那几条这次重下）")
    def _early_stop(code: str, message: str) -> dict[str, Any]:
        out.update(ok=False, code=code, message=message)
        if not dry_run:
            _record_stop(out, code=code, message=message, stopped=f"要人处理：{message.split('；', 1)[0].split('：', 1)[0]}")
        return out

    try:
        if st.get("state") == "unknown":
            # 1031：查不到 ≠ 没登录（断网 / 接口抽风），别叫用户去重新扫码
            return _early_stop("NETWORK", f"查不到 B 站登录状态（{st.get('detail') or st.get('reason') or '网络不通'}）：{HINTS['NETWORK']}")
        if st.get("state") != "logged_in":
            return _early_stop("NOT_LOGGED_IN", f"B 站没登录或登录已失效：{HINTS['NOT_LOGGED_IN']}")
        mid = login.my_mid(client)
        if not mid:
            return _early_stop("UNKNOWN", "查不到自己的 mid，没法列收藏夹（多半是登录刚失效或网络抖了一下，稍后再试）")
        res = favorites.list_folders(client, mid)
        if res["status"] not in ("ok", "empty"):
            code = READ_CODES.get(str((res.get("error") or {}).get("reason")), "SYNC_FAILED")
            msg = f"列收藏夹失败：{(res.get('error') or {}).get('message') or res['status']}"
            return _early_stop(code, msg + (f"；{HINTS[code]}" if code in HINTS else ""))
        rows = res["folders"]
        from . import note_albums
        albums_before = note_albums()
        if not dry_run:
            _retire_deleted_folders(client, mid, res, say)
        _write_folder_list(mid, rows)
        want = {f.strip() for f in folders if f.strip()} if folders else set()
        if want:
            rows = [f for f in rows if f["title"] in want or str(f["media_id"]) in want or str(f["fid"]) in want]
        skipped = [f for f in rows if str(f["media_id"]) in skip]
        rows = [f for f in rows if str(f["media_id"]) not in skip]
        if skipped:
            say(f"跳过你关掉的收藏夹 {len(skipped)} 个：" + "、".join(f["title"] for f in skipped))
        say(f"收藏夹 {len(rows)} 个：" + "、".join(f"{f['title']}({f['media_count']})" for f in rows))
        snaps: list[dict[str, Any]] = []
        reused = 0
        for n, f in enumerate(rows):
            fresh = _fresh_snapshot(mid, f["media_id"], f["media_count"], rescan_hours)
            if fresh is not None:
                snap, reused = fresh, reused + 1
                if (favorites.load_snapshot(mid, f["media_id"]) or {}).get("complete") is not True:
                    # 中间有过一次没读全的扫描：「最近一次扫描」那份换回这份完整的，待选页和这次同步看同一份（#99）
                    storage.write_json(favorites.snapshot_path(mid, f["media_id"]), fresh)
            else:
                if n and folder_gap_s:
                    sleep(folder_gap_s)
                r = favorites.sync_folder(client, f["media_id"], owner_mid=mid, log=say, page_gap_s=PAGE_GAP_S)
                snap = r["snapshot"]
            snaps.append(snap)
            out["folders"].append({"title": f["title"], "media_id_masked": favorites.mask_mid(f["media_id"]),
                                   "private": f["private"], "media_count": f["media_count"], "status": snap.get("status"),
                                   "complete": bool(snap.get("complete")), "items": len(snap.get("items") or []),
                                   "reused": fresh is not None, "error": (snap.get("error") or {}).get("message"),
                                   "reason": (snap.get("error") or {}).get("reason")})
        if reused:
            say(f"{reused} 个收藏夹复用了 {rescan_hours:g} 小时内的完整快照，没重扫")
        out["counts"]["folders"] = len(rows)
        out["counts"]["skipped_folders"] = len(skipped)
        # 1031 作者：稍后再看一起同步，当成「稍后再看」专辑（关掉了 / 只同步指定收藏夹且没点名它 → 不读）
        from . import toview as toview_mod
        if toview and toview_mod.TOVIEW_ID not in skip and (not want or want & {toview_mod.TOVIEW_ID, toview_mod.TITLE}):
            if rows and folder_gap_s:
                sleep(folder_gap_s)
            try:
                tv_r = toview_mod.sync_toview(client, mid, log=say)
            except Exception as exc:  # noqa: BLE001 - 稍后再看出岔子不耽误收藏夹那边
                say(f"稍后再看没读到：{errtext(exc)[:200]}")
                tv_r = {"snapshot": {"owner_mid": mid, "media_id": toview_mod.TOVIEW_ID, "items": [], "status": "error", "complete": False}, "stale": False,
                        "error": {"reason": "error", "message": errtext(exc)[:200]}}
            snap = tv_r["snapshot"]
            snaps.append(snap)
            out["folders"].append({"title": toview_mod.TITLE, "media_id_masked": toview_mod.TOVIEW_ID, "kind": "toview",
                                   "private": True, "media_count": snap.get("media_count"), "status": snap.get("status"),
                                   "complete": bool(snap.get("complete")) and not tv_r["error"], "items": len(snap.get("items") or []),
                                   "reused": bool(tv_r["stale"]), "error": (tv_r["error"] or snap.get("error") or {}).get("message"),
                                   "reason": (tv_r["error"] or snap.get("error") or {}).get("reason")})
            out["counts"]["toview"] = len(snap.get("items") or [])
        elif toview_mod.TOVIEW_ID in skip:
            out["counts"]["skipped_folders"] += 1
        if note_albums() != albums_before:   # 归属变了但一条都没下时，目录也得重建（收尾的 ensure_fresh 只认这个记号）
            from ...catalog import mark_dirty
            mark_dirty("B 站收藏夹归属变了")
        unread = [f for f in out["folders"] if not f["complete"]]
        out["counts"]["unread_folders"] = len(unread)
        nothing_read, out["unread"] = _unread_text(out["folders"])
        out["nothing_read"] = nothing_read
        if unread:
            say(out["unread"])

        from ... import index as index_mod
        conn = index_mod.connect()
        try:
            ch = load_choices()
            sort = dict(max_duration_s=max_duration_s, allow=set(allow or []) | set(ch["allow"]), deny=set(ch["deny"]),
                        in_library=_in_library(conn), trashed=_in_trash(conn))
            pl = plan(snaps, **sort)
            if unread:   # 没读全的收藏夹不触发下载，但里面等用户挑的还在等：只有这两类按「上次读全的 + 这次读到的」算（同待选页）
                waiting = plan([favorites.usable_snapshot(s) for s in snaps], **sort)
                for k in ("long", "multi_p"):
                    pl["buckets"][k], pl["counts"][k] = waiting["buckets"][k], waiting["counts"][k]
        finally:
            conn.close()
        out["bv_total"] = pl["bv_total"]
        b = pl["buckets"]
        out["counts"].update(pl["counts"])
        say(f"去重后 {pl['bv_total']} 个 BV：待下 {len(b['download'])}，已在库 {len(b['hit'])}，超时长 {len(b['long'])}，"
            f"多 P {len(b['multi_p'])}，失效 {len(b['invalid'])}，非视频 {len(b['non_video'])}，已排除 {len(b['denied'])}"
            + (f"，在回收站 {len(b['trashed'])}" if b.get("trashed") else "")
            + (f"，只有编号待确认 {len(b['unconfirmed'])}" if b.get("unconfirmed") else ""))
        queue = b["download"][: limit] if limit else b["download"]
        b["downloaded"], b["failed"] = [], []
        handled = 0   # 1212：按顺序处理到第几条（下好 / 失败 / 回收站 / 原站没了都算），没轮到的 = queue[handled:]
        try:
            out["estimate"] = estimate(queue, quality=quality, workers=workers, gap_s=gap_s, vip=bool(st.get("vip")))
        except Exception as exc:  # noqa: BLE001 - 估不出来不耽误同步
            out["estimate"] = {"count": len(queue), "estimated": True, "error": errtext(exc)[:200]}
        if dry_run:
            b["skipped_by_limit"] = b["download"][len(queue):]
            out["buckets"] = b
            out["counts"].update(downloaded=0, failed=0)
            e = out["estimate"]
            msg = f"预演：会下载 {len(queue)} 条" + (f"，多于 {MULTI_P_AUTO} P 的多 P {len(b['multi_p'])} 条等你在挑选页勾" if b["multi_p"] else "")
            if e.get("size_bytes"):
                msg += (f"；估计 {_gb(e['size_bytes']['low'])}–{_gb(e['size_bytes']['high'])}、"
                        f"{_dur(e['eta_s']['low'])}–{_dur(e['eta_s']['high'])}（{ytdlp.QUALITY_LABELS[quality]}，{workers} 路）")
            if out["unread"]:
                msg = f"{out['unread']}；{msg}"
            code = _unread_code(unread) if nothing_read else ""
            out.update(ok=not nothing_read, code=code, message=msg, finished_at=_now())
            return out

        from ... import ingest as ingest_mod
        vault = storage.vault_root()
        say(f"画质：{ytdlp.QUALITY_LABELS[quality]}；弹幕：{'存' if danmaku else '不存'}")
        # 1212 S3：保全待办 = 上次没保全的 + 这次的待确认 / 排队，逐条记成功（移出）/ 失败 / 没轮到 / 中断
        prev_pend, store = _load_unsaved()
        if store == "corrupt":
            say(f"保全待办（{UNSAVED_FILE}，或升级前 {LAST_SYNC} 里的旧待办）读不出来 / 有解释不了的条目："
                "原文件不动，这次的待办只记在本次结果里")
        pend = out["unsaved"] = _track_unsaved(prev_pend, b, now=started)
        out["unsaved_store"] = store
        out["unsaved_saved"] = False
        streak, pauses = 0, 0
        stop_code, last_fail_code = "", ""
        # 1031：设置页的「停止」是杀进程树，走不到结尾的 _persist——每条做完先把进度写进 last-sync.json（state=running），
        # 设置页看到 running 但进程已经没了，就说「上次中途停了」
        out["buckets"] = b
        out["state"] = "running"
        _progress(out, b, done=0, total=len(queue))   # 第 1 条就被杀也留得下这次的保全待办
        # 1029 作者：workers>1 时后面几条的 yt-dlp 先在后台下（瓶颈是单连接拉 CDN）；入库照旧一条一条。撞限流就退回一条一条下
        parallel = workers > 1
        ytdlp.prefetch_start(workers if parallel else 1)
        if parallel:
            say(f"并行下载 {workers} 路（入库仍一条一条）")
        for i, r in enumerate(queue, start=1):
            if parallel:
                for nxt in queue[i - 1:i - 1 + workers + 1]:
                    ytdlp.prefetch(ytdlp.download_url(nxt["bvid"], int(nxt.get("page") or 1)))
            if streak >= FAIL_STREAK:
                pauses += 1
                if pauses > MAX_PAUSES:
                    # 1212：只有真报了 412 / 429 / 断网才说「限流 / 风控」。12-11 那晚连着的是 yt-dlp 解析 B 站页面
                    # 报 KeyError('bvid')，却被报成「B 站限流 / 风控了」
                    stop_code = last_fail_code if last_fail_code in ("HTTP_429", "NETWORK") else "DOWNLOADER_ERROR"
                    why = "疑似风控 / 断网" if stop_code in ("HTTP_429", "NETWORK") else "下载器连着报错"
                    out["stopped"] = f"连着 {streak} 条失败、歇了 {MAX_PAUSES} 次还不行（{why}），停在第 {i} 条"
                    say(out["stopped"])
                    break
                say(f"连着 {streak} 条失败，歇 {int(PAUSE_S // 60)} 分钟再继续（第 {pauses}/{MAX_PAUSES} 次）")
                sleep(PAUSE_S)
                streak = 0
            free = _free_gb(vault)
            if free < min_free_gb:
                out["stopped"] = f"磁盘只剩 {free:.1f} GB（阈值 {min_free_gb} GB），停在第 {i} 条"
                stop_code = "DISK_LOW"
                say(out["stopped"])
                break
            say(f"[{i}/{len(queue)}] {r['bvid']} {r['title'][:40]} ({_hms(r['duration'])}) …")
            try:
                summary = ingest_mod.ingest_url(r["url"], origin="cli", actor="human", ingest_kind=INGEST_KIND,
                                                note=None, verbose=False)
                if summary.get("status") == "trashed":   # 计划之后才删的（计划时已经在回收站的不会排进来）
                    r["reason"] = TRASHED_REASON
                    b["trashed"].append(r)
                    pend.pop(_ukey(r), None)
                    handled = i
                    continue
                fresh = not (summary.get("hit") or summary.get("refreshed_unchanged"))
                err = ingest_mod.after_commit(SOURCE, r.get("source_id") or r["bvid"], fresh=fresh, reason="收藏同步")
                r["item_id"] = summary.get("item_id")
                failed_media = [m.get("role") for m in (summary.get("manifest") or {}).get("media") or [] if m.get("download_status") == "failed"]
                if err:
                    r["render_error"] = err
                handled = i
                if _presence(None, r.get("source_id") or r["bvid"]) is not domain.Presence.IN_LIBRARY:
                    # 1212 修复轮 A3：视频主体没下成 = 没下好（以前记 partial 仍进 downloaded、删待办），留在待办里、登记下载故障。
                    # 第二修复轮 N8：下载后是否已保存也只问 storage.lookup（和计划阶段同一个判断）；以前按「失败角色列表」单独裁决，
                    # 清单里没有视频角色 / 文件不在 / 0 字节时列表是空的，照样进 downloaded、删待办、消原故障。
                    # failed_media 只用来说明具体缺了什么
                    r["reason"] = ("视频主体没下成（只存了元数据 / 封面）" if "video" in failed_media
                                   else "视频主体不在盘上（入库后清单里没有可用的视频文件）")
                    r["code"] = "VIDEO_MISSING"
                    b["failed"].append(r)
                    _set_unsaved(pend, r, "failed")
                    streak += 1
                    last_fail_code = "VIDEO_MISSING"
                    say(f"    失败：{r['reason']}")
                else:
                    if failed_media:
                        r["partial"] = failed_media   # 封面 / 字幕 / 弹幕这类非主体缺口：视频已在，单独记
                    b["downloaded"].append(r)
                    pend.pop(_ukey(r), None)
                    streak = 0
                    say(f"    入库 {r.get('item_id')}" + (f"，没拿到：{'、'.join(failed_media)}" if failed_media else ""))
            except (AccountBlocked, NeedsHuman) as exc:
                r["reason"] = errtext(exc)
                b["failed"].append(r)
                _set_unsaved(pend, r, "failed")
                handled = i
                out["stopped"] = f"要人处理：{str(exc) or errtext(exc)}"   # 1031：码在 code 里，卡片上只放人话
                stop_code = str(getattr(exc, "code", "") or "NEEDS_HUMAN").split(".")[-1]
                say(out["stopped"])
                break
            except (SourceError, Exception) as exc:  # noqa: BLE001 - 一条坏了不带走整批
                r["reason"] = errtext(exc)[:200]
                r["code"] = str(getattr(exc, "code", "") or "")
                handled = i
                gone = getattr(exc, "code", "") == "NOTE_GONE"
                # 1212：原站没了（已删 / 地区限制）= 失效，不是这次没下成；不算连败、不让整晚记成失败
                (b["invalid"] if gone else b["failed"]).append(r)
                if gone:
                    pend.pop(_ukey(r), None)   # 原站没了：失效证据在 invalid 里，不再算待保全
                else:
                    _set_unsaved(pend, r, "failed")
                    streak += 1
                    last_fail_code = str(getattr(exc, "code", "") or "")
                if getattr(exc, "code", "") in ("HTTP_429", "NETWORK"):
                    streak = FAIL_STREAK   # 限流 / 断网：不用等连败，下一条前就歇
                    if parallel:
                        parallel = False
                        ytdlp.prefetch_stop()
                        say("    限流 / 断网：退回一条一条下")
                say(f"    {'原站没了' if gone else '失败'}：{r['reason']}")
            _progress(out, b, done=i, total=len(queue))
            if gap_s and i < len(queue):
                sleep(gap_s)
        ytdlp.prefetch_stop()
        b["skipped_by_limit"] = b["download"][len(queue):]
        b["not_reached"] = queue[handled:]
        for r in b["not_reached"] + b["skipped_by_limit"]:
            _set_unsaved(pend, r, "not_reached")
        out["buckets"] = b
        out["counts"].update(downloaded=len(b["downloaded"]), failed=len(b["failed"]), not_reached=len(b["not_reached"]),
                             invalid=len(b["invalid"]), trashed=len(b["trashed"]), **_unsaved_counts(pend))
        # 1212 修复轮 B7：待办真写进 unsaved.json 才算「记下了」；读坏了的不覆盖（原文件留着），写不上的如实说
        kept = store != "corrupt" and _save_unsaved(pend)
        out["unsaved_saved"] = kept
        out["unsaved_store"] = store if kept else ("corrupt" if store == "corrupt" else "write_failed")
        out["finished_at"] = _now()
        out["state"] = "stopped" if out["stopped"] else "failed" if nothing_read else "done"
        if out["stopped"]:   # 1031：停在第几条（设置页「上次停在第 N 条、为什么」）
            out["progress"] = {**(out.get("progress") or {}), "done": handled, "total": len(queue)}
        else:
            out.pop("progress", None)
        # #99：收藏夹没读到也算没同步成。一个都没读到 = 失败（码按读失败的原因）；读到一部分 = 部分完成（退出码 3，见 run）
        ok = out["stopped"] is None and not b["failed"] and kept and not unread
        code = "" if ok else (stop_code or ("" if kept else "PENDING_NOT_SAVED") or (_unread_code(unread) if nothing_read else "")
                              or ("SYNC_FAILED" if b["failed"] or not unread else PARTIAL_CODE))
        unconfirmed = out["counts"].get("unconfirmed")
        # 1031 作者：超时长 / 失效的不用管，结束提示里不再提；多 P 照旧只记清单
        lead = "同步完" if not unread else "没同步成：" + out["unread"] if nothing_read else out["unread"]
        msg = (f"{lead}{'；' if unread else '：'}新下 {len(b['downloaded'])} 条、已在库 {len(b['hit'])} 条、失败 {len(b['failed'])} 条"
               + (f"；多于 {MULTI_P_AUTO} P 的多 P {len(b['multi_p'])} 条等你在「挑选要同步的…」里勾，也列在「{PENDING_NOTE}」" if b["multi_p"] else "")
               + (f"；{unconfirmed} 条收藏夹列表只给了编号（待确认，已记下，不算失败；它在收藏夹里正常出现就会下）"
                  if unconfirmed and kept else ""))
        if not kept:
            why = (f"保全待办文件 {UNSAVED_FILE}（或升级前 {LAST_SYNC} 里的旧待办）读不出来 / 有解释不了的条目"
                   "（原文件没动，请修复或删掉后再同步）" if store == "corrupt"
                   else f"保全待办没写进 {UNSAVED_FILE}（磁盘满 / 文件被占用？）")
            msg += f"；{why}：这次没下好的 {len(pend)} 条没记下" + (f"（含只有编号的 {unconfirmed} 条）" if unconfirmed else "")
        if out["stopped"]:
            msg = out["stopped"] + "；" + (HINTS[stop_code] + "。" if stop_code in HINTS else "") + msg
        # 1212 S3：走到这里 = 这次同步正常到了业务结算（个别下载失败也算）；早停 / 预演 / 崩溃都到不了。
        # 给 cli（S7）判「这次 bilibili sync 能不能解决上次的解释器崩溃」用，见 DEROT-S3-HANDOFF.md
        out["settled"] = True
        out.update(ok=ok, code=code, message=msg)
        _persist(out)
        return out
    finally:
        ytdlp.prefetch_stop()   # 半路炸了也别留着后台下载拖住进程退出
        ytdlp.configure(**prev_opts)
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


PARTIAL_CODE = "FAVORITES_SUSPICIOUS"   # 收藏只读到一截（小红书同步同一个码、同一个退出码 3）


def _unread_code(unread: list[dict[str, Any]]) -> str:
    return next((READ_CODES[f["reason"]] for f in unread if f.get("reason") in READ_CODES), "SYNC_FAILED")


def _unread_text(folders: list[dict[str, Any]]) -> tuple[bool, str]:
    """(收藏夹是不是一个都没读到, 给用户看的一句)；都读全了 = (False, "")。稍后再看读到了不算读到收藏夹。"""
    unread = [f for f in folders if not f["complete"]]
    if not unread:
        return False, ""
    real = [f for f in folders if f.get("kind") != "toview"] or folders
    missed = lambda f: not f["complete"] and (f["reused"] or not f["items"])   # noqa: E731 - reused = 稍后再看退回的旧快照
    why = next((f["error"] for f in unread if f.get("error")), "")
    if all(missed(f) for f in real):
        hint = HINTS.get(_unread_code(unread))
        return True, (f"{len(real)} 个收藏夹这次一个都没读到" + (f"（{why}）" if why else "") + (f"；{hint}" if hint else "")
                      + "；已经下好的和等你挑的都没动，下次同步会再读")

    def some(rows: list[dict[str, Any]], what: str) -> str:
        return f"{len(rows)} 个{what}（{'、'.join(f['title'] for f in rows[:3])}{'…' if len(rows) > 3 else ''}）" if rows else ""
    parts = [some([f for f in unread if missed(f)], "没读到"), some([f for f in unread if not missed(f)], "没读全")]
    scope = f"{len(real)} 个收藏夹" + ("和稍后再看" if len(real) < len(folders) else "")
    return False, (f"{scope}里有 " + "、".join(p for p in parts if p) + (f"，原因：{why}" if why else "")
                   + "；它们的归属和等你挑的先按上次读到的算，下次同步会再读")


def _retire_deleted_folders(client, mid: Any, res: dict[str, Any], say: Callable[[str], None]) -> None:
    """收藏夹整个在 B 站删掉了 → 解除它的归属、不再算待选（favorites.retire_folders；已下载的不动）。（#99）
    只认可信的完整列表，拿不准就什么都不动、下次再看：
    - 列表非空、条数和接口说的总数一致；
    - 发现少了收藏夹时再确认一次还登着（登录半路失效时接口照样成功，只是不给私密的）；
    - 一下少了一半以上（原来 ≥ SUSPICIOUS_MIN 个）→ 上一次**可信的**列表里也没有它才算。这份依据单独记在 folder-missing.json，
      只有走到这里、过了前面几关的列表才写得进（1219 GPT 验收：以前拿 folder-list.json 当「上一次」，不完整的列表和设置页刷新
      都会写它，一次残缺列表就成了下一次误删的证据）。"""
    listed = {str(f["media_id"]) for f in res["folders"] if f.get("media_id")}
    if res["status"] != "ok" or not listed or res.get("count") != len(listed):
        return
    known = favorites.known_folders(mid)
    gone = known - listed
    if gone and login.my_mid(client) != mid:
        return
    missing_path = favorites.sync_root() / "folder-missing.json"
    try:
        if len(known) >= favorites.SUSPICIOUS_MIN and len(gone) > len(known) * favorites.SUSPICIOUS_DROP:
            before = favorites._read(missing_path) or {}
            seen = {str(x) for x in before.get("missing") or []} if str(before.get("owner_mid")) == str(mid) else set()
            storage.write_json(missing_path, {"owner_mid": mid, "at": _now(), "missing": sorted(gone)})
            gone &= seen
            if not gone:
                say("收藏夹列表比上次少了一半以上：先不当成删了，下次同步还是这样再解除归属")
                return
        else:
            missing_path.unlink(missing_ok=True)   # 列表恢复正常：以前记的「少了」作废
    except OSError as exc:
        say(f"收藏夹少没少没记上（{errtext(exc)[:200]}）：这次先不解除归属")
        return
    if not gone:
        return
    try:
        favorites.retire_folders(mid, gone)
        say(f"{len(gone)} 个收藏夹在 B 站已经删了：解除归属，已下载的视频不动")
    except OSError as exc:
        say(f"删掉的收藏夹没清理完（{errtext(exc)[:200]}），下次同步再清")


# ---- 断点续跑（1031：10-29 那轮 --workers 8 下到 349/849 时被 Windows 关机 / 注销结束，之后没人接着跑）------------------
# 续跑本来就成立：plan 用索引判「已入库」，再点一次只补没入库的；被打断的那条没发布（manifest 没写）就不算入库，下次重下。
# 这里补两件：①进程没了的临时下载目录不等 6 小时、开跑就清；②设置页要说清「上次停在第几条、为什么停」（last_summary）。

_TMP_PID_RE = re.compile(r"^dl-\d{8}T\d{6}-(?P<pid>\d+)-[0-9a-f]+$")


def sweep_dead_tmp() -> int:
    """清 `~/.link-brain/bilibili/tmp/dl-<时间>-<pid>-<随机>`：那个 pid 已经不在（不是本进程）的整目录删掉。返回清了几个。"""
    from . import ytdlp
    n = 0
    try:
        dirs = list(ytdlp.tmp_root().iterdir())
    except OSError:
        return 0
    for p in dirs:
        m = _TMP_PID_RE.match(p.name)
        if not p.is_dir() or not m or int(m.group("pid")) == os.getpid():
            continue
        if storage.pid_state(int(m.group("pid"))) == "dead":
            shutil.rmtree(p, ignore_errors=True)
            n += 0 if p.exists() else 1
    return n


INTERRUPTED_REASON = "进程被结束了（关机 / 注销 / 点了「停止」/ Obsidian 关掉），没来得及收尾"


def last_summary() -> dict[str, Any]:
    """上次同步的摘要（设置页 B 站卡用）。running 但进程已经没了 = 被打断：说停在第几条、为什么，提示再点会接着下。
    超时长 / 失效的只给数字放在明细里（用户不用管）；待处理只算多 P 和失败。"""
    # 1212 第二修复轮 N14：先读保全待办（unsaved.json 是待办唯一载体），再看本轮摘要——摘要缺 / 坏不能遮住真实待办
    pend_map, store = _load_unsaved()
    pend = list(pend_map.values())
    try:
        last = storage.read_json(favorites.sync_root() / LAST_SYNC)
    except (OSError, ValueError):
        last = None
    if not isinstance(last, dict) or not last:
        if not pend and store != "corrupt":
            return {"exists": False, "message": "还没同步过 B 站收藏"}
        unconfirmed = sum(1 for e in pend if e.get("state") == "unconfirmed")
        interrupted = sum(1 for e in pend if e.get("state") in ("interrupted", "queued"))
        msg = ("上次同步的记录不可用；保全待办也读不出来（原文件没动，请修复或删掉后再同步）" if store == "corrupt" else
               f"上次同步的记录不可用；还有 {len(pend)} 条没保全（只有编号待确认 {unconfirmed} 条、上次没跑完 {interrupted} 条），"
               "再同步会接着处理")
        return {"exists": True, "state": "unknown", "running": False, "downloaded": 0, "failed": 0, "hit": 0, "multi_p": 0,
                "not_reached": 0, "unconfirmed": unconfirmed, "interrupted": interrupted, "unsaved": len(pend), "details": {},
                "progress": None, "stopped": None, "code": "", "unsaved_store": store, "message": msg}
    c = last.get("counts") or {}
    state = last.get("state") or ("done" if last.get("finished_at") else "unknown")
    # 1212 集成 C1：判活只有一处（sync_state._alive：PID + 创建时间，查不清 = 当活着）；目录页经 `bilibili last` 消费这里的结论
    running = state == "running" and sync_state._alive(last.get("pid"), last.get("pid_created"))
    if state == "running" and not running:
        state = "interrupted"
    prog = last.get("progress") or {}
    # 1212 S3：保全待办里的待确认 / 中断（进程没了时本轮还排着的 queued 也算中断）；修复轮：只认 unsaved.json
    if store != "corrupt" and state in ("running", "interrupted") and last.get("unsaved_store") == "write_failed":
        store = "write_failed"   # 第二修复轮 B7：这一轮写待办时没写上（unsaved.json 还是更早的内容）
    unconfirmed = sum(1 for e in pend if e.get("state") == "unconfirmed")
    interrupted = sum(1 for e in pend if e.get("state") == "interrupted" or (state == "interrupted" and e.get("state") == "queued"))
    try:
        pending_note = pending_note_path().relative_to(storage.vault_root()).as_posix()
    except (ValueError, OSError):
        pending_note = None
    out = {"exists": True, "state": state, "running": running, "started_at": last.get("started_at"),
           "finished_at": last.get("finished_at"), "options": last.get("options") or {},
           "downloaded": int(c.get("downloaded") or 0), "failed": int(c.get("failed") or 0), "hit": int(c.get("hit") or 0),
           "multi_p": int(c.get("multi_p") or 0), "not_reached": int(c.get("not_reached") or 0),
           "unconfirmed": unconfirmed, "interrupted": interrupted, "unsaved": len(pend),
           "details": {"long": int(c.get("long") or 0), "invalid": int(c.get("invalid") or 0),
                       "non_video": int(c.get("non_video") or 0), "denied": int(c.get("denied") or 0)},
           "progress": prog or None, "stopped": last.get("stopped"), "code": last.get("code") or "",
           "pending_note": pending_note, "unsaved_store": store}
    if state == "interrupted":
        out["stop_reason"] = INTERRUPTED_REASON
        out["code"] = "INTERRUPTED"
        # 1101 作者「最好是没有电脑经验的小白看得懂的话」
        out["message"] = (f"上次同步没跑完：下到第 {prog.get('done', '?')} 条（一共 {prog.get('total', '?')} 条）时停了，"
                          f"多半是关了电脑或 Obsidian。已经下好的都在，点「立即同步」会接着下剩下的。"
                          + ("那一轮的保全待办没写上（磁盘满 / 文件被占用？），没下好的可能没记下。" if store == "write_failed" else ""))
    elif running:
        out["message"] = f"正在同步：第 {prog.get('done', 0)}/{prog.get('total', '?')} 条"
    elif state == "stopped":
        out["stop_reason"] = last.get("stopped")
        out["message"] = last.get("message") or f"上次同步中途停了：{last.get('stopped')}"
    else:
        out["message"] = last.get("message") or "上次同步完成"
    return out


def long_list(*, max_duration_s: int = MAX_DURATION_S) -> dict[str, Any]:
    """1031 作者：超过时长上限、还没入库的收藏列成清单，用户在设置页自己勾哪些要下。只读本地收藏夹快照，不连 B 站。
    每条 {bvid, title, upper, duration, folders, url, chosen, done（多 P 已入库几 P）}；chosen = 已经放行（下次同步就下）。
    失效不列；超过 MULTI_P_AUTO 个 P 的见 multi_list；多 P 各 P 都入库了不再列。"""
    snaps = _local_snapshots()
    ch = load_choices()
    from ... import index as index_mod
    conn = index_mod.connect()
    try:
        have = _in_library(conn)
        pl = plan(snaps, max_duration_s=max_duration_s, deny=set(ch["deny"]), in_library=have)
        done = {r["bvid"]: sum(1 for part in _parts(r) if have(part["source_id"])) for r in pl["buckets"]["long"] if r["page_count"] > 1}
    finally:
        conn.close()
    rows = [{"bvid": r["bvid"], "title": r["title"], "upper": r["upper"], "duration": r["duration"], "duration_text": _hms(r["duration"]),
             "page_count": r["page_count"], "folders": r["folders"], "folder_ids": r.get("folder_ids") or [], "url": r["url"],
             "cover": r.get("cover") or "", "fav_time": r.get("fav_time"), "done": done.get(r["bvid"], 0),
             "chosen": r["bvid"] in ch["allow"]} for r in pl["buckets"]["long"]]
    rows.sort(key=lambda r: (r["chosen"], -(r["duration"] or 0)))
    return {"items": rows, "total": len(rows), "chosen": sum(1 for r in rows if r["chosen"]), "max_duration": max_duration_s}


def multi_list() -> dict[str, Any]:
    """1031 作者：超过 MULTI_P_AUTO 个 P 的多 P 收藏列成清单，用户在挑选页勾哪些要下（勾 = allow，下次同步拆成每 P 一条下）。
    只读本地快照，不连 B 站。每条 {bvid, title, upper, page_count, duration, folders, url, chosen, done（已入库几 P）}。"""
    snaps = _local_snapshots()
    ch = load_choices()
    from ... import index as index_mod
    conn = index_mod.connect()
    try:
        have = _in_library(conn)
        pl = plan(snaps, max_duration_s=0, deny=set(ch["deny"]))   # 不带 in_library：各 P 都下好的照列，页面标「已经下好了」
        rows = []
        for r in pl["buckets"]["multi_p"]:
            done = sum(1 for part in _parts(r) if have(part["source_id"]))
            rows.append({"bvid": r["bvid"], "title": r["title"], "upper": r["upper"], "page_count": r["page_count"],
                         "duration": r["duration"], "duration_text": _hms(r["duration"]), "folders": r["folders"],
                         "folder_ids": r.get("folder_ids") or [], "url": r["url"], "cover": r.get("cover") or "",
                         "fav_time": r.get("fav_time"), "chosen": r["bvid"] in ch["allow"], "done": done})
    finally:
        conn.close()
    rows.sort(key=lambda r: (r["chosen"], r["page_count"]))
    return {"items": rows, "total": len(rows), "chosen": sum(1 for r in rows if r["chosen"]), "auto_max": MULTI_P_AUTO}


# ---- 挑选页（1031 作者：「没有让我选哪些下载」）：收藏夹开关 + 超长视频逐条勾选。只读本地，不连 B 站 --------------------------

def folder_list_path() -> Path:
    return favorites.sync_root() / FOLDER_LIST


def _write_folder_list(mid: Any, rows: list[dict[str, Any]]) -> None:
    """列到的全部收藏夹（含关掉的）落盘：挑选页列收藏夹用。写不上不耽误同步。"""
    try:
        storage.write_json(folder_list_path(), {"owner_mid": mid, "fetched_at": _now(), "folders": [
            {"id": str(f["media_id"]), "title": f["title"], "private": bool(f.get("private")), "media_count": f.get("media_count")}
            for f in rows]})
    except OSError as exc:
        print(f"[bilibili sync] 收藏夹列表没写上：{errtext(exc)}", file=sys.stderr)


def refresh_folder_list(*, client_state=None) -> dict[str, Any]:
    """1103 作者：「登录 B 站后就在后台把收藏夹列表读好，让用户直接勾选」——只列自己的收藏夹（一次请求，不扫内容、不下载），
    写 folder-list.json，回挑选页同一份数据（picker）。没登录 / 查不到 → ok=False + code + 一句人话，本地已有的照样回。"""
    client, st = client_state or favorites.default_client()
    out: dict[str, Any] = {"ok": False, "code": "", "message": ""}
    if st.get("state") == "unknown":
        out.update(code="NETWORK", message=f"查不到 B 站登录状态：{HINTS['NETWORK']}")
    elif st.get("state") != "logged_in":
        out.update(code="NOT_LOGGED_IN", message="B 站还没登录：扫码登录后自动读收藏夹")
    else:
        mid = login.my_mid(client)
        res = favorites.list_folders(client, mid) if mid else {"status": "error", "error": {"reason": "unknown", "message": "查不到自己的 mid"}}
        if res["status"] in ("ok", "empty"):
            _write_folder_list(mid, res["folders"])
            out.update(ok=True)
        else:
            kind = str((res.get("error") or {}).get("reason"))
            out.update(code=READ_CODES.get(kind, "SYNC_FAILED"),
                       message=f"收藏夹没读到：{(res.get('error') or {}).get('message') or res['status']}")
    pick = picker(max_duration_s=0)
    return {**pick, **out, "message": out["message"] or pick["message"]}


def run_folders(args) -> int:
    from ... import read as read_mod
    from ...cli import EXIT_OK
    out = refresh_folder_list()
    read_mod.dump_json(read_mod.outcome(out, ok=out["ok"], message=out["message"], code=out["code"]))
    return EXIT_OK


def _local_snapshots() -> list[dict[str, Any]]:
    """本地还有的收藏夹，每个一份：最近一次扫描；那次没读全就用「上次读全的 + 那次读到的」（favorites.usable_snapshot）。"""
    out = []
    for sp in sorted((favorites.sync_root() / "folders").glob("*.json")):
        if sp.name.endswith((".last-complete.json", favorites.DELETED_SUFFIX)):
            continue
        try:
            snap = storage.read_json(sp)
        except (OSError, ValueError):
            continue
        if isinstance(snap, dict):
            out.append(favorites.usable_snapshot(snap))
    return out


def picker(*, max_duration_s: int = MAX_DURATION_S) -> dict[str, Any]:
    """挑选页的数据：{folders: [{id, title, media_count, private, kind, scanned}], long: long_list(...), message}。
    收藏夹 = 上次列到的全部（folder-list.json）+ 本地快照里有的；稍后再看排第一。一个都没有 → 叫用户先预估 / 同步一次。"""
    from . import toview as toview_mod
    try:
        listed = storage.read_json(folder_list_path())
    except (OSError, ValueError):
        listed = {}
    listed = listed if isinstance(listed, dict) else {}
    owner = listed.get("owner_mid")
    by_id: dict[str, dict[str, Any]] = {}
    for f in listed.get("folders") or []:
        if isinstance(f, dict) and f.get("id"):
            by_id[str(f["id"])] = {"id": str(f["id"]), "title": f.get("title") or "", "media_count": f.get("media_count"),
                                   "private": bool(f.get("private")), "kind": "folder", "scanned": False}
    for snap in _local_snapshots():
        if owner and snap.get("owner_mid") and str(snap.get("owner_mid")) != str(owner):
            continue   # 别人的公开收藏夹（单独扫过的）不算用户的
        fid = str(snap.get("media_id") or "")
        if not fid:
            continue
        is_tv = fid == toview_mod.TOVIEW_ID
        row = by_id.setdefault(fid, {"id": fid, "title": snap.get("title") or "", "media_count": snap.get("media_count"),
                                     "private": bool(snap.get("private")), "kind": "folder"})
        row["scanned"] = True
        if is_tv:
            row["kind"] = "toview"
        if row.get("media_count") is None:
            row["media_count"] = snap.get("media_count") if snap.get("media_count") is not None else len(snap.get("items") or [])
    folders = list(by_id.values())
    if folders and toview_mod.TOVIEW_ID not in by_id:
        # 列到过收藏夹但还没读过稍后再看（旧版本同步的）：照样给一行开关，条数等下次同步
        folders.insert(0, {"id": toview_mod.TOVIEW_ID, "title": toview_mod.TITLE, "media_count": None, "private": True,
                           "kind": "toview", "scanned": False})
    folders.sort(key=lambda f: 0 if f["kind"] == "toview" else 1)
    lo = long_list(max_duration_s=max_duration_s)
    mp = multi_list()
    if not folders:
        msg = "还没扫过收藏夹：先点一次「预估」或「立即同步」，扫一遍收藏夹"
    else:
        msg = f"收藏夹 {len(folders)} 个" + (f"；超过 {_hms(max_duration_s)} 还没入库的 {lo['total']} 条，已选 {lo['chosen']} 条"
                                             if max_duration_s else "；没设时长上限，长视频不用挑")
        if mp["total"]:
            msg += f"；超过 {MULTI_P_AUTO} P 的多 P {mp['total']} 条，已选 {mp['chosen']} 条"
    return {"folders": folders, "long": lo, "multi": mp, "fetched_at": listed.get("fetched_at"), "empty": not folders, "message": msg}


# ---- 「挑要下的视频」页（1101 作者：做成目录页那样一张张封面卡片，每条「下载」/「不下」，可切封面 / 列表）-----------------
# 数据只读本地快照（同 picker），写成 `_archive/bilibili-sync/pending-data.json` 给页面读；页面脚本照目录页的做法放
# `_archive/bili-pending-page.js`，仓根那份 md 只放引导（页头 lb-page: bili-pending）。下载 = choose --allow，不下 = choose --undo。

def _duration_limit(max_duration_s: int | None) -> int:
    """给了就用；没给按上次同步用的上限（插件设置每次同步都传过来），再没有用默认。"""
    if max_duration_s is not None:
        return max(0, int(max_duration_s))
    try:
        opts = (storage.read_json(favorites.sync_root() / LAST_SYNC) or {}).get("options") or {}
        if opts.get("max_duration_s") is not None:
            return max(0, int(opts["max_duration_s"]))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return MAX_DURATION_S


def pending_data(*, max_duration_s: int | None = None) -> dict[str, Any]:
    """页面要的：{items: [...], folders: [{id, title}], max_duration, auto_max, synced, message}。
    每条 {bvid, title, upper, cover, duration, duration_text, page_count, done, folders, folder_ids, fav_time, url, kind, chosen}；
    kind = long（太长）/ multi（分 P 太多）；chosen = 点过「下载」（下次同步就下）。按收藏时间新的在前。"""
    limit = _duration_limit(max_duration_s)
    items: list[dict[str, Any]] = []
    if limit:
        items += [{**r, "kind": "long"} for r in long_list(max_duration_s=limit)["items"]]
    items += [{**r, "kind": "multi"} for r in multi_list()["items"]]
    items.sort(key=lambda r: (-(r.get("fav_time") or 0), r["bvid"]))
    folders: dict[str, str] = {}
    for r in items:
        for fid, title in zip(r.get("folder_ids") or [], r.get("folders") or []):
            folders.setdefault(str(fid), title or str(fid))
    synced = any(s.get("complete") is not False or s.get("items") for s in _local_snapshots())   # 只有没读到的 = 还没同步过
    todo = [r for r in items if not (r["page_count"] > 1 and r["done"] >= r["page_count"])]   # 各 P 都下好的不算还要挑的
    n = len(todo)
    msg = (f"{n} 个视频等你挑，点过「下载」的 {sum(1 for r in todo if r['chosen'])} 个" if n
           else ("没有要挑的视频" if synced else "还没同步过 B 站收藏"))
    return {"items": items, "folders": [{"id": k, "title": v} for k, v in folders.items()], "max_duration": limit,
            "auto_max": MULTI_P_AUTO, "synced": synced, "message": msg}


def pending_page_name(vault: Path | None = None) -> str:
    from ...catalog import library_pages
    return library_pages(vault or storage.vault_root())["bili-pending"]


def publish_pending(vault: Path | None = None, *, max_duration_s: int | None = None) -> dict[str, Any]:
    """写数据 + 页面脚本 + 仓根的页（内容没变不写，免得 Dataview 重画）。返回 pending_data。写不上只记日志。"""
    from ...catalog import _PAGE_LIB, _page_bootstrap, _write_if_changed, _ASSETS
    vault = vault or storage.vault_root()
    data = pending_data(max_duration_s=max_duration_s)
    try:
        sync_dir = storage.archive_root(vault) / favorites.SYNC_DIRNAME
        sync_dir.mkdir(parents=True, exist_ok=True)
        _write_if_changed(sync_dir / PENDING_DATA, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
        _write_if_changed(storage.archive_root(vault) / PENDING_SCRIPT,
                          _PAGE_LIB + "\n" + (_ASSETS / "bili-pending-view.js").read_text(encoding="utf-8") + "\n")
        _write_if_changed(vault / pending_page_name(vault),
                          "---\nlb-page: bili-pending\ncssclasses: [lb-bilipage]\n---\n\n" + _page_bootstrap(PENDING_SCRIPT) + "\n")
    except OSError as exc:
        print(f"[bilibili] 「挑要下的视频」页没写上：{errtext(exc)}", file=sys.stderr)
    return data


def run_pending(args) -> int:
    from ... import read as read_mod
    from ...cli import EXIT_OK
    md = getattr(args, "max_duration", None)
    out = publish_pending(max_duration_s=None if md is None else max(0, int(md)))
    out["page"] = pending_page_name()
    read_mod.dump_json(read_mod.outcome(out, ok=True, message=out["message"]))
    return EXIT_OK


def run_pick(args) -> int:
    from ... import read as read_mod
    from ...cli import EXIT_OK
    out = picker(max_duration_s=max(0, int(getattr(args, "max_duration", MAX_DURATION_S) or 0)))
    read_mod.dump_json(read_mod.outcome(out, ok=True, message=out["message"]))
    return EXIT_OK


def run_long(args) -> int:
    from ... import read as read_mod
    from ...cli import EXIT_OK
    out = long_list(max_duration_s=int(getattr(args, "max_duration", MAX_DURATION_S) or 0))
    msg = f"超过 {_hms(out['max_duration'])} 的收藏 {out['total']} 条，已选 {out['chosen']} 条" if out["max_duration"] else "没设时长上限：没有要挑的"
    read_mod.dump_json(read_mod.outcome(out, ok=True, message=msg))
    return EXIT_OK


def run_last(args) -> int:
    from ... import read as read_mod
    from ...cli import EXIT_OK
    s = last_summary()
    read_mod.dump_json(read_mod.outcome(s, ok=True, message=s.get("message") or ""))
    return EXIT_OK


# ---- 保全待办（1212 S3，astra-design §4.2）：发现了、还没保全的对象跨晚保留 -------------------------------------------------
# 收藏夹快照每次扫描整份覆盖（全部 id 接口没对上时存根就不在快照里），last-sync.json 也整份覆盖：
# 只靠它们，某晚没扫全就把「发现了还没保全」的对象丢了。保全待办单独一份 `_archive/bilibili-sync/unsaved.json`：
#   {version: 1, items: {source_id: {bvid, source_id, title, folders, folder_ids, listed, state, reason, first_seen, last_seen, present}}}
# 这次在别的桶里有了归宿（在库 / 回收站 / 屏蔽 / 失效 / 待挑）就移出；这次没出现的保留（present=false），
# 只有关系表里它的每个收藏夹都已 active=false（完整扫描确认取消收藏）才不再追。关系表本身从不删行。
# 1212 修复轮 A2 / B7 / §5.4：以前它是 last-sync.json 的 unsaved 字段——旧版 d300051 每次写 last-sync.json 都整份覆盖、没有这个字段，
# 回滚 / 旧驻留进程写一次待办就全丢；读坏了当空集、写不上也照说「已记下」。现在：last-sync.json 只留本轮摘要和展示副本，
# 待办只认这一份；没有文件（第一次 / 刚升级，从旧 last-sync.json 的 unsaved 接过来）、读坏了、写不上三种分开说。

UNSAVED_FILE = "unsaved.json"


def unsaved_path() -> Path:
    return favorites.sync_root() / UNSAVED_FILE


def _ukey(r: dict[str, Any]) -> str:
    return str(r.get("source_id") or r.get("bvid") or "")


def _entries(items: Any) -> dict[str, dict[str, Any]] | None:
    """待办条目每一条都解释得了（是对象、state 是认识的）才返回；有一条解释不了 → None。
    1212 第二修复轮 N3：以前把解释不了的几条静默丢掉，再拿剩下的子集当完整事实整份覆盖原文件——原始证据和可恢复的编号一起没了
    （回滚后旧版不认识新版写的状态也一样）。"""
    if not isinstance(items, dict) or not all(isinstance(v, dict) and v.get("state") in UNSAVED_STATES for v in items.values()):
        return None
    return {str(k): v for k, v in items.items()}


def _load_unsaved() -> tuple[dict[str, dict[str, Any]], str]:
    """(上次的保全待办, 状态)。状态："ok" 读到了；"missing" 还没有这份文件（第一次 / 刚升级：从旧 last-sync.json 的 unsaved 接过来，
    旧文件不在 / 没有这个字段 = 确实没有旧待办）；"corrupt" 待办载体（这份文件，或还没有它时的旧 last-sync.json）在但读不出 /
    结构不对 / 有解释不了的条目——这时返回空集，调用方**不得**拿这次的局部结果覆盖它（原文件留给人看，见 _write_last）。"""
    path = unsaved_path()
    if not path.exists():
        legacy_path = favorites.sync_root() / LAST_SYNC
        if not legacy_path.exists():
            return {}, "missing"
        try:
            legacy = storage.read_json(legacy_path)
        except (OSError, ValueError):
            return {}, "corrupt"
        if not isinstance(legacy, dict):
            return {}, "corrupt"
        if "unsaved" not in legacy:   # 升级前的旧版从没写过这个字段 = 确实没有旧待办
            return {}, "missing"
        got = _entries(legacy["unsaved"])   # 字段在但结构不对（[] / null / 坏条目）≠ 没有待办
        return (got, "missing") if got is not None else ({}, "corrupt")
    try:
        data = storage.read_json(path)
    except (OSError, ValueError):
        return {}, "corrupt"
    got = _entries(data.get("items")) if isinstance(data, dict) else None
    return (got, "ok") if got is not None else ({}, "corrupt")


def _save_unsaved(pend: dict[str, dict[str, Any]]) -> bool:
    """写保全待办（原子写）；写不上返回 False（调用方不能再说「已记下」）。"""
    try:
        storage.write_json(unsaved_path(), {"version": 1, "updated_at": _now(), "items": pend})
        return True
    except OSError as exc:
        print(f"[bilibili sync] 保全待办没写上：{errtext(exc)}", file=sys.stderr)
        return False


def _track_unsaved(prev: dict[str, dict[str, Any]], buckets: dict[str, list[dict[str, Any]]], *, now: str,
                   relations: Callable[[], dict[str, dict[str, Any]]] | None = None) -> dict[str, dict[str, Any]]:
    """上次的保全待办 + 这次的计划 → 这次的保全待办（见上）。纯函数，不落盘。"""
    rel_cache: list[dict[str, dict[str, Any]]] = []

    def rels() -> dict[str, dict[str, Any]]:
        if not rel_cache:
            try:
                rel_cache.append((relations or favorites.load_relations)() or {})
            except (OSError, ValueError):
                rel_cache.append({})
        return rel_cache[0]

    def first_seen(key: str, bv: str) -> str:
        if (prev.get(key) or {}).get("first_seen"):
            return prev[key]["first_seen"]
        seen = sorted(str(r["first_seen"]) for r in rels().values() if r.get("bvid") == bv and r.get("first_seen"))
        return seen[0] if seen else now

    out: dict[str, dict[str, Any]] = {}
    for state, rows in (("unconfirmed", buckets.get("unconfirmed") or []), ("queued", buckets.get("download") or [])):
        for r in rows:
            key = _ukey(r)
            out[key] = {"bvid": r.get("bvid"), "source_id": key, "title": r.get("title") or (prev.get(key) or {}).get("title") or "",
                        "folders": list(r.get("folders") or []), "folder_ids": list(r.get("folder_ids") or []),
                        "listed": r.get("listed") is not False, "state": state, "reason": r.get("reason") or "",
                        "first_seen": first_seen(key, str(r.get("bvid") or "")), "last_seen": now, "present": True}
    settled_keys: set[str] = set()
    settled_bv: set[str] = set()   # 整条 BV 的决定（待挑 / 屏蔽 / 失效）：它的分 P 待办一起消
    for name, rows in buckets.items():
        if name in ("download", "unconfirmed"):
            continue
        for r in rows or []:
            settled_keys.add(_ukey(r))
            if name in ("long", "multi_p", "denied", "invalid"):
                settled_bv.add(str(r.get("bvid") or ""))
    for key, e in prev.items():
        if key in out or key in settled_keys or str(e.get("bvid") or "") in settled_bv or e.get("state") not in UNSAVED_STATES:
            continue
        mine = [r for r in rels().values() if r.get("bvid") == e.get("bvid")]
        if mine and not any(r.get("active") for r in mine):
            continue
        out[key] = {**e, "present": False, "state": "interrupted" if e.get("state") == "queued" else e["state"]}
    return out


def _set_unsaved(pend: dict[str, dict[str, Any]], r: dict[str, Any], state: str) -> None:
    e = pend.get(_ukey(r))
    if e is not None:
        e.update(state=state, reason=str(r.get("reason") or e.get("reason") or ""))
        if r.get("code"):
            e["code"] = str(r["code"])


def _unsaved_counts(pend: dict[str, dict[str, Any]]) -> dict[str, int]:
    return {"unconfirmed": sum(1 for e in pend.values() if e.get("state") == "unconfirmed"),
            "interrupted": sum(1 for e in pend.values() if e.get("state") == "interrupted"),
            "unsaved": len(pend)}


def _progress(out: dict[str, Any], b: dict[str, Any], *, done: int, total: int) -> None:
    """每条做完写一次 last-sync.json（state=running + 进度）：被「停止」杀掉时设置页还能说出已经下了几条。
    保全待办先写进 unsaved.json（读坏了的不碰）：第 1 条就被杀也留得下。1212 第二修复轮（B7 剩余）：这次写没写上记进
    unsaved_saved / unsaved_store 再落 last-sync.json——进程被杀后设置页看的就是它，不能当「已记下」；后面写上了就改回来。"""
    out["progress"] = {"done": done, "total": total, "at": _now()}
    out["counts"].update(downloaded=len(b["downloaded"]), failed=len(b["failed"]))
    if out.get("unsaved_store") != "corrupt":
        out["unsaved_saved"] = _save_unsaved(out.get("unsaved") or {})
        if not out["unsaved_saved"]:
            out["unsaved_store"] = "write_failed"
        elif out.get("unsaved_store") == "write_failed":
            out["unsaved_store"] = "ok"
    _write_last(out)


def _write_last(rec: dict[str, Any]) -> bool:
    """last-sync.json 的唯一写入口（逐条进度 / 提前停 / 收尾）。写不上只记日志、返回 False。
    1212 第二修复轮 N3：还没有 unsaved.json、而 last-sync.json 里升级前的旧待办读不出来时不覆盖它——那是旧待办唯一的证据
    （以前读不出当「没有旧待办」，本轮摘要一写就没了）。"""
    # 本轮开头已判旧载体损坏（rec 带着当时的结论）就不覆盖：之后再读成功（比如当时只是被占用）不能证明本轮集合含旧待办。
    if not unsaved_path().exists() and (rec.get("unsaved_store") == "corrupt" or _load_unsaved()[1] == "corrupt"):
        print(f"[bilibili sync] {LAST_SYNC} 里升级前的保全待办读不出来：不覆盖它（修复或删掉后再同步）", file=sys.stderr)
        return False
    try:
        storage.write_json(favorites.sync_root() / LAST_SYNC, rec)
        return True
    except OSError as exc:
        print(f"[bilibili sync] {LAST_SYNC} 没写上：{errtext(exc)}", file=sys.stderr)
        return False


def _stop_before_start(started: str, dry_run: bool, code: str, reason: str) -> dict[str, Any]:
    """开跑前就停（没连网、没动队列）：只把上次记录的「为什么停」换成这次的，计数 / 进度 / 待选清单都不碰，
    侧栏 SYNC 和设置页照旧说「停在第几条」，原因是这次的人话。"""
    msg = f"{reason}；{HINTS[code]}" if code in HINTS else reason
    out = {"started_at": started, "finished_at": _now(), "dry_run": dry_run, "counts": {}, "buckets": {},
           "stopped": f"要人处理：{reason}", "ok": False, "code": code, "message": msg}
    if not dry_run:
        _record_stop(out, code=code, message=msg, stopped=out["stopped"])
    return out


def _record_stop(out: dict[str, Any], *, code: str, message: str, stopped: str) -> None:
    """提前停（没到业务结算）的唯一写回（1212 修复轮 C4：以前开跑前停 / 扫描中停各写一份，细节已经不一样）：
    沿用上次记录（计数 / 进度 / 明细照旧，上次没有就用这次的 out），只换本次的停止原因、清掉 settled、pid。
    保全待办不在这里（在 unsaved.json，早停不动它）。写不上只记日志。"""
    try:
        prev = storage.read_json(favorites.sync_root() / LAST_SYNC)
    except (OSError, ValueError):
        prev = None
    rec = dict(prev) if isinstance(prev, dict) and prev else dict(out)
    rec.update(state="stopped", stopped=stopped, ok=False, code=code, message=message,
               started_at=out.get("started_at"), finished_at=_now(), pid=None)
    rec.pop("settled", None)   # 这次没到业务结算
    _write_last(rec)


def _persist(out: dict[str, Any]) -> None:
    """结果落两处：机读 `_archive/bilibili-sync/last-sync.json`；人看的待选清单 `Web/Bilibili/B站待选清单.md`。
    都不含 Cookie；写不上只记日志。"""
    _write_last(out)
    try:
        publish_pending(max_duration_s=(out.get("options") or {}).get("max_duration_s"))
        p = pending_note_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        storage.atomic_write_text(p, render_pending_note(out, page=pending_page_name()))
    except Exception as exc:  # noqa: BLE001 - 人看的页写不上不耽误同步结果
        print(f"[bilibili sync] 待选清单没写上：{errtext(exc)}", file=sys.stderr)
    try:
        from ...catalog import ensure_fresh
        ensure_fresh(wait_s=120)
        if (out.get("counts") or {}).get("downloaded"):
            from ... import indextree
            vroot = storage.vault_root()
            indextree.maybe_classify(vroot, indextree.load(vroot, fresh=False))
    except Exception as exc:  # noqa: BLE001
        print(f"[bilibili sync] 目录没重建：{errtext(exc)}", file=sys.stderr)


def run_choose(args) -> int:
    from ... import read as read_mod
    from ...cli import EXIT_OK
    out = choose(allow=getattr(args, "allow", None) or [], deny=getattr(args, "deny", None) or [], undo=getattr(args, "undo", None) or [])
    md = getattr(args, "max_duration", None)
    publish_pending(max_duration_s=None if md is None else max(0, int(md)))   # 1101：「挑要下的视频」页跟着变
    if out["denied"]:   # 删了的在回收站「记录」里（屏蔽记录），回收站页跟着刷新
        try:
            from ...remove import publish_trash
            publish_trash()
        except Exception as exc:  # noqa: BLE001
            print(f"[bilibili] 回收站页没刷新：{errtext(exc)}", file=sys.stderr)
    ch = load_choices()
    msg = (f"放行 {len(out['allowed'])} 条、删 {len(out['denied'])} 条、撤销 {len(out['undone'])} 条；"
           f"现在放行表 {len(ch['allow'])} 条、屏蔽表 {len(ch['deny'])} 条")
    if out["already_in_library"]:
        msg += f"；{len(out['already_in_library'])} 条已经在库里，没动（要删走 delete）"
    read_mod.dump_json(read_mod.outcome({**out, "allow": sorted(ch["allow"]), "deny": sorted(ch["deny"])}, ok=True, message=msg))
    return EXIT_OK


def run(args) -> int:
    import os
    from ... import ai_config, read as read_mod
    from ...cli import EXIT_ACCOUNT_BUSY, EXIT_ERROR, EXIT_NEEDS_HUMAN, EXIT_OK, EXIT_PARTIAL
    if getattr(args, "vault", None):
        os.environ["LINK_BRAIN_VAULT"] = str(args.vault)
    max_duration_s = max(0, int(MAX_DURATION_S if getattr(args, "max_duration", None) is None else args.max_duration))
    workers = max(1, min(WORKERS_MAX, int(getattr(args, "workers", 1) or 1)))
    skip_folders = getattr(args, "skip_folder", None) or None
    quality = getattr(args, "quality", None)
    danmaku = not bool(getattr(args, "no_danmaku", False))
    tv = not bool(getattr(args, "no_tv", False))
    if getattr(args, "from_settings", False):
        # 1218：定时任务拉起的（--from-settings）先看插件还在不在：停用 / 卸载了就什么都不跑、不用号
        allowed, why = ai_config.background_allowed()
        if not allowed:
            print(f"没跑：{why}", file=sys.stderr)
            read_mod.dump_json(read_mod.outcome({"stopped": "plugin_off", "end_reason": "plugin_off"}, ok=True, message=why))
            return EXIT_OK
        bcfg = (ai_config.load().get("bilibili") or {})
        if "maxDuration" in bcfg:
            max_duration_s = max(0, int(bcfg.get("maxDuration") or 0))
        if "workers" in bcfg:
            workers = max(1, min(WORKERS_MAX, int(bcfg.get("workers") or 1)))
        if bcfg.get("skipFolders") and not skip_folders:
            skip_folders = [str(x) for x in bcfg["skipFolders"] if str(x).strip()]
        if bcfg.get("quality") and not quality:
            quality = str(bcfg["quality"])
        if "danmaku" in bcfg:
            danmaku = bool(bcfg["danmaku"])
        if "tv" in bcfg:
            tv = bool(bcfg["tv"])
    out = run_sync(dry_run=bool(getattr(args, "dry_run", False)), limit=getattr(args, "limit", None),
                   max_duration_s=max_duration_s,
                   gap_s=float(getattr(args, "gap", GAP_S) or 0), min_free_gb=float(getattr(args, "min_free_gb", MIN_FREE_GB) or 0),
                   folders=getattr(args, "folder", None) or None, allow=getattr(args, "allow", None) or None,
                   workers=workers, skip_folders=skip_folders, quality=quality, danmaku=danmaku, tv=tv)
    payload = {k: v for k, v in out.items() if k not in ("buckets", "unsaved")}   # 逐条明细只落 last-sync.json，stdout 只给摘要
    payload["pending"] = {k: [{"bvid": r.get("bvid"), "title": r.get("title"), "duration": r.get("duration"), "reason": r.get("reason")}
                              for r in v] for k, v in (out.get("buckets") or {}).items() if k in ("long", "multi_p", "failed", "denied", "unconfirmed")}
    try:   # 1031：设置页「待选清单」链接用库内相对路径打开
        payload["pending_note"] = pending_note_path().relative_to(storage.vault_root()).as_posix()
    except (ValueError, OSError):
        payload["pending_note"] = None
    # 1101：同步完的提示「挑要下的视频」按这两个数决定出不出
    payload["waiting"] = len((out.get("buckets") or {}).get("long") or []) + len((out.get("buckets") or {}).get("multi_p") or [])
    read_mod.dump_json(read_mod.outcome(payload, ok=bool(out.get("ok")), message=out.get("message") or "", code=out.get("code") or ""))
    try:   # 1212 S3：给 cli（S7）判「这次同步到了业务结算」：只有 settled 才能解决上次的解释器崩溃
        args.bili_settled = bool(out.get("settled"))
    except AttributeError:
        pass
    if out.get("settled") and not out.get("dry_run"):
        record_download_problems(out.get("buckets") or {})
        if not getattr(args, "folder", None):   # 只同步指定收藏夹的那种，说明不了其余收藏夹读没读到
            record_read_problem(out)
    if out.get("ok"):
        return EXIT_OK
    if out.get("code") == "BUSY":   # 第二修复轮 N2：同一个库另一个 B 站同步在跑（同插件 runBili 自己的占用码）
        return EXIT_ACCOUNT_BUSY
    if out.get("code") == PARTIAL_CODE:   # CONVENTIONS §1.2：只读到一截 = 3，原因已登记（record_read_problem）
        return EXIT_PARTIAL
    return EXIT_NEEDS_HUMAN if out.get("code") in NEEDS_HUMAN_CODES else EXIT_ERROR


NEEDS_HUMAN_CODES = ("NOT_LOGGED_IN", "NEEDS_HUMAN", "MISSING_DEPENDENCY", "DISK_LOW")

# 1212 S7（astra-design §6.4「B 站旧红标」）：到了业务结算的这一趟，真实下载失败按 BV 各登记一条（问题记录 step=bilibili.sync，
# item_id=bili-<source_id>）；之后这一条真下好 / 已在库 / 进回收站 / 原站没了才消。待确认的存根不是失败，不登记。
# 不复用 TRANSIENT.DOWNLOAD_FAILED（那是「附件没下好」，repair 会去重下附件）。
PROBLEM_STEP = "bilibili.sync"
DOWNLOAD_FAILED = "TRANSIENT.VIDEO_DOWNLOAD_FAILED"
READ_FAILED, READ_PARTIAL = "TRANSIENT.SYNC_FAILED", "TRANSIENT.FAVORITES_SUSPICIOUS"


def record_read_problem(out: dict[str, Any]) -> None:
    """收藏夹没读到 / 没读全登记一条（step=bilibili.sync，不分篇）；下次都读全了就消。定时跑的没人看提示，靠它进问题面板。"""
    from ... import problems
    now = None if not out.get("unread") else READ_FAILED if out.get("nothing_read") else READ_PARTIAL
    try:
        if now:
            problems.report(PROBLEM_STEP, now, out["unread"])
        for code in {READ_FAILED, READ_PARTIAL} - {now}:
            problems.resolve(PROBLEM_STEP, None, code)
    except Exception as exc:  # noqa: BLE001 - 问题记录写不上不改变这次同步的结果
        print(f"[bilibili sync] 收藏夹没读到这件事没登记上：{errtext(exc)}", file=sys.stderr)


def record_download_problems(buckets: dict[str, list[dict[str, Any]]]) -> None:
    from ... import domain, problems

    def iid(r: dict[str, Any]) -> str | None:
        sid = str(r.get("source_id") or r.get("bvid") or "").strip()
        return domain.item_id(SOURCE, sid) if sid else None
    try:
        for r in buckets.get("failed") or []:
            i = iid(r)
            if i:
                why = str(r.get("reason") or "没下成") + (f"（{r['code']}）" if r.get("code") else "")
                problems.report(PROBLEM_STEP, DOWNLOAD_FAILED, why, item_id=i, title=r.get("title"))
        saved = {iid(r) for k in ("downloaded", "hit", "trashed", "invalid") for r in buckets.get(k) or []} - {None}
        if saved:
            open_ids = {r.get("item_id") for r in problems._fold(problems._read_rows()).values()
                        if r.get("step") == PROBLEM_STEP and not r.get("resolved_at")}
            for i in sorted(saved & open_ids):
                problems.resolve(PROBLEM_STEP, i, DOWNLOAD_FAILED)
    except Exception as exc:  # noqa: BLE001 - 问题记录写不上不改变这次同步的结果
        print(f"[bilibili sync] 下载失败没登记上：{errtext(exc)}", file=sys.stderr)
