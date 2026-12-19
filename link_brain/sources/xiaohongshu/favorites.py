"""`sync-favorites` 子命令（Lot 6）：把主号的**私密收藏**同步进归档。

小红书没有"列出我的收藏"的公开接口；私密收藏只有**登录态自己看自己**才读得到。
读取服务（`accounts.py`，一个号一个持久浏览器目录）的 `/api/v1/favorites` 负责这一步，
吐出 `{items:[{note_id, xsec_token, url, ...}]}`。

拿到 note_id 列表之后，逐条走**和 `catch` 一样**的 `ingest_url`：命中索引就是 HIT（不联网、
不下载），未命中才经同一个读取服务抓正文 / 图 / 评论。去重只认 `xiaohongshu:<note_id>`（硬约束 7）。

硬约束 8：stdout 只许有一个 JSON，日志一律走 stderr。未登录 / 安全验证时**停车 + 报警**，
由界面给出「扫码登录」或「打开验证」按钮；绝不自动重试。

1001 护号 + 夜跑不被砍（审计 A-1/A-2/A-4/B-1/B-3/B-6）：
- 开工前先看风控熔断（有就一页不开，退出 5），再拿账号锁（被别的任务占着 → 退出 6）；
- 只有「抓取阶段」用号：新收藏抓原文 + 本地渲染（不调模型、不识图），标成待 enrich；
  每次联网抓取后（成功失败都算）随机歇 60–180 秒；连续 3 篇抓取失败就停批（退出 1）并报警；
- 已在库的收藏不再重渲染（只有可见 md 丢了才本地补一份）；
- 每天新抓上限读插件 data.json 的 sync.dailyNewLimit（缺省 50，0 = 不限），插件和夜跑共用；
- `--budget-min N` 到点优雅收尾；`--extract` = 抓完后对本次新收的跑 enrich（不碰号、受剩余预算约束）；
- 收藏读回 0 条或比上次少一半以上：照常处理读到的，但状态标失败并报警。

10-04 F1（读收藏读不全）：
- 把上次正常读到的条数当基准传给读取服务（`?expect=N`，没有基准就不带，旧读取服务不认也没事）；
- 新读取服务回 `partial` / `stop_reason` / `has_more`：partial = 只读到一截。这一截里的新收藏照抓（不浪费），
  同步结果如实标「只读到一截（原因）」，**当晚不再重读收藏列表**（退出码 3：夜跑不重试、也不另登记「步骤出错」——
  10-04 就是一晚读三次撞上滑块）；
- 旧读取服务没这些字段：和以前一样（0 条 / 少一半以上算可疑）。

1011 增量读（作者本机：每晚把 1230 条收藏整份滚一遍，隔一晚撞一次滑块）：
- 平时只读最新那一段：`POST /api/v1/favorites` 带已知 id（上次全量名单 + 已在库的 + 回收站里的），读取服务从最新往下
  连着碰到 `LWA_FAV_STOP_KNOWN`（默认 30）篇已知的就停（stop_reason=known_streak，`incremental=true`）；
- 全量（滚到底）只在：默认取消按天自动全量（`FULL_MAX_DAYS=0`，1202 起；设 `LWA_FAV_FULL_MAX_DAYS>0` 才启用）、
  每周那天（`LWA_FAV_FULL_WEEKDAY`，1126 起默认 -1 = 不按星期）、
  没有全量名单（每账号首次）、或她手动明确要（`--full`；没人看着时带 --full 仍受「部分全量 3 天内不重跑」约束）。
  1213：取消「按名单抓连着 3 篇失败 → 下次全量」（三篇失败证明不了整份名单口令过期，Astra §2②）。全量负责：名单（判删除 / 补积压）、
  口令刷新、条数基准；
- 全量名单存在 `_archive/fav-list.json`（最新在前）：增量那晚的待抓清单 = 读到的最新一段 + 名单里其余的（积压从这里接着补，
  用名单里的口令，7 天内有效）；增量读不动基准、不当「只读到一截」、口令只合并读到的那段（attachments.remember_fav_tokens）；
- `--from-snapshot`：不读收藏列表，只按名单补抓（夜里撞验证、冷却后自查恢复之后用：不再去碰刚弹过滑块的收藏页）；
- 老读取服务不认 POST（404 / 405）：退回 GET 读全量（那次没开页、不吃限频）。
"""

from __future__ import annotations
from ...errtext import errtext

import contextlib
import os
import random
import sys
import time
from datetime import datetime, timedelta
from typing import Any

from ... import domain, procs, sync_state, synclog
from ... import storage as _storage
from ... import ingest as ingest_mod, read as read_mod
from . import adapter as xhs
from . import accounts
from . import night_captcha

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 3  # 只读到一截 / 条数可疑：读到的已照常入档、原因已登记（sync.favorites）；今晚别再重读列表
EXIT_NEEDS_HUMAN = 5
EXIT_ACCOUNT_BUSY = 6

MAX_CONSECUTIVE_FAILURES = 3
# 已知坏篇（以前抓失败过：已删 / 仅作者可见）排在最后抓，它们再失败不算「服务出事」的信号；
# 但也得有闸：一晚里已知坏篇连着失败 3 篇，余下的已知坏篇今晚不再开（小红书软限流时回的就是「笔记不可用」）。
MAX_KNOWN_BAD_STREAK = 3
FAILED_NOTE_SKIP_AFTER = 3  # 同一篇抓失败 3 晚（已删 / 仅作者可见）就先跳过，免得它每晚把整批卡在同一处
FAILED_NOTE_RETRY_DAYS = 7

# 时间预算（--budget-min）：开一篇新的抓取前，剩下的时间至少要装得下它的最坏耗时
# （开页间隔 ≤40 秒 + 抓详情超时 600 秒 + 登录号补看 150 秒 + 本地渲染），不然这一篇会拖过预算、撞上夜跑外层的限时被整棵杀。
FETCH_RESERVE_SECONDS = 15 * 60
# 新收藏顺手下附件至少要剩这么多；不够就留给 4 点的 attachments --all
GRAB_RESERVE_SECONDS = 20 * 60
# 插件点的同步带 --extract 但不带 --budget-min：补识图 / 概要最多跑这么久，剩下的交给夜里的 enrich --pending
ENRICH_DEFAULT_BUDGET_MIN = 30
# 1218：插件「立即同步」（LINK_BRAIN_SYNC_TRIGGER=manual）没给 --budget-min 时的单次上限，和夜跑收藏那一步一样长。
# 每天上限可设到 200，没有这条时白天点一次就可能连续用号十几个小时；没收完的留在待办里，下次接着收
MANUAL_BUDGET_MIN = 150


# 1008（读取组件 d7）：读收藏「这次先停、下次照常」的两种（503，不写熔断）——登记 TRANSIENT、退出 3（读到一截那一类：
# 夜跑今晚不再重读收藏，但不算要人处理，当晚其它碰号步骤照跑）
SOFT_STOP_CODES = ("HIDDEN_WIDGET", "FAV_TAB_STUCK")
SOFT_STOP_TEXT = {
    "HIDDEN_WIDGET": "页面里有验证组件但没显示滑块，这次先停，下次照常读",
    "FAV_TAB_STUCK": "收藏页签点不动，疑似小红书在限流，今晚先不读收藏",
}


FAV_LIST_NAME = "fav-list.json"
STOP_KNOWN_DEFAULT = 30
# 1212：恢复低频全量对账（蓝图 §5.4）：健康无限制时每 14 天一次预算内全量（LWA_FAV_FULL_MAX_DAYS 可调，0 = 关）。
# partial=True 不刷新 full_at；读全量只读到一截之后 FULL_RETRY_DAYS 天内不再重跑全量（当晚绝不第二次；
# 收藏很多、预算内永远滚不到底的号也不会每晚整份滚一遍——1202 那种第 6 分钟撞滑块的情形）。
# 1202 她定（1475b32）：取消默认按天自动全量——全量滚到底开页多、风控风险高；平时走 30 篇已知缓冲的增量。
# 1212 减法重构误改回 14，1213 夜跑实测撞到（「上次全量超过 14 天」），恢复为 0。要临时开：设 LWA_FAV_FULL_MAX_DAYS>0。
FULL_MAX_DAYS = 0
FULL_RETRY_DAYS = 3
FULL_WEEKDAY_DEFAULT = -1           # 不按星期（设 0–6 = 每周那天再加一次，datetime.weekday()：周一 = 0）
SNAPSHOT_FRESH_DAYS = 7
# 1126：一天（24 小时）里最多读几次收藏列表（不管谁点的；限频挡回来的不算）。11-01 那天 3 个半小时读了 6 次，之后就一切就弹验证。
READS_PER_DAY_DEFAULT = 4
SNAPSHOT_FIELDS = ("note_id", "xsec_token", "url", "title", "type", "author", "author_id")
# 1212：fav-list.json v2（蓝图 §5.4「收藏发现与永久待办分离」）：
#   {"schema_version": 2, "active": <号>, "accounts": {<号>: {account, full_at, at, full_tried_at?, full_next?,
#       items: [当前收藏成员，最新在前], pending_preserve: {note_id: {discovered_at, last_seen_at, xsec_token, url, title, …}},
#       unavailable: {note_id: {…, confirmed_at}}}},
#    以及顶层 full_at / at / account / items 镜像当前号（旧代码回滚时仍读得懂）}
# <号> = user_id；没有 user_id 时退昵称（domain.account_key），拿到 user_id 后把同昵称的旧分区并过去。
SCHEMA_VERSION = 2
UNKNOWN_ACCOUNT = "_unknown"
# 明确永久不可获取才出待办：报错像「已删除 / 不存在」、不像软拦截，失败横跨 ≥ UNAVAILABLE_DAYS 个不同日子、首末相隔 ≥ UNAVAILABLE_SPAN_DAYS 天
UNAVAILABLE_DAYS = 3
UNAVAILABLE_SPAN_DAYS = 7
GONE_MARKERS = ("笔记不存在", "已被删除", "已删除", "内容已删除", "note not found", "已失效")
SOFT_MARKERS = ("暂时无法浏览", "验证", "受限", "RISK", "CAPTCHA", "noteDetailMap", "空壳", "登录", "频繁", "限流",
                "NOT_LOGGED_IN", "DISCONNECTED", "TIMEOUT", "超时", "BUSY", "restricted", "网页版")


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name) or default).strip())
    except ValueError:
        return default


def stop_after_known() -> int:
    return max(5, min(200, _env_int("LWA_FAV_STOP_KNOWN", STOP_KNOWN_DEFAULT)))


def fav_list_path():
    from ... import storage
    return storage.archive_root() / FAV_LIST_NAME


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _account_key(account: dict[str, Any] | None) -> str:
    return domain.account_key(account or {}) or UNKNOWN_ACCOUNT


def _new_part(account: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"account": dict(account or {}), "items": [], "pending_preserve": {}, "unavailable": {}}


def _migrate(data: Any) -> dict[str, Any]:
    """读到的任何样子 → v2 结构（只在内存里；下次写盘时落成 v2）。旧 v1 = 一个号的整份名单。"""
    if not isinstance(data, dict):
        return {"schema_version": SCHEMA_VERSION, "active": "", "accounts": {}}
    if data.get("schema_version") == SCHEMA_VERSION and isinstance(data.get("accounts"), dict):
        for part in data["accounts"].values():
            part.setdefault("items", [])
            part.setdefault("pending_preserve", {})
            part.setdefault("unavailable", {})
        return data
    if not isinstance(data.get("items"), list):
        return {"schema_version": SCHEMA_VERSION, "active": "", "accounts": {}}
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    key = _account_key(account)
    part = _new_part(account)
    part["items"] = [x for x in data["items"] if isinstance(x, dict)]
    for k in ("full_at", "at", "full_next"):
        if data.get(k):
            part[k] = data[k]
    return {"schema_version": SCHEMA_VERSION, "active": key, "accounts": {key: part}}


class FavoritesLedgerError(RuntimeError):
    """fav-list.json（收藏名单 + 永久待办）存在却读不出 / 已损坏，或这次写不进去（Phase 3b，CC P0-1 / GPT P0-4）。
    读失败时绝不能当「空账本」再写回去（那会把所有号的 pending_preserve 抹掉）；写失败时这一轮同步立刻停，不接着入库。"""

    code = "FAV_LEDGER_UNAVAILABLE"


LEDGER_LOCK = "fav-list"
LEDGER_LOCK_WAIT_S = 10


def _ledger_lock():
    """fav-list.json 的读改写锁（跨进程；同进程可重入）：插件白天的同步、夜跑、按名单补抓不会互相覆盖。"""
    from ... import storage
    return storage.file_lock(LEDGER_LOCK, wait_s=LEDGER_LOCK_WAIT_S, owner="link_brain.favorites.ledger")


def _load_raw() -> dict[str, Any]:
    """读 fav-list.json → v2 结构。只有「文件不存在」算空账本；读不出（PermissionError 等）/ JSON 坏了 / 不是对象
    → FavoritesLedgerError（调用方停手，绝不拿空结构覆盖原文件）。"""
    from ... import storage
    path = fav_list_path()
    try:
        data = storage.read_json(path)
    except FileNotFoundError:
        return _migrate({})
    except OSError as exc:
        raise FavoritesLedgerError(f"收藏名单 / 永久待办（{path.name}）读不出来：{errtext(exc)}") from exc
    except ValueError as exc:
        raise FavoritesLedgerError(f"收藏名单 / 永久待办（{path.name}）已损坏（同目录 {path.name}.bak 是上一次的备份）："
                                   f"{errtext(exc)}") from exc
    if not isinstance(data, dict):
        raise FavoritesLedgerError(f"收藏名单 / 永久待办（{path.name}）格式不对（不是 JSON 对象），没动它")
    return _migrate(data)


def _save_raw(data: dict[str, Any]) -> bool:
    """落盘（原子写，先把原文件留一份 fav-list.json.bak）。顶层另镜像当前号的名单，旧代码回滚时还读得懂。
    写不上（含备份写不上）返回 False——调用方必须当失败处理。"""
    from ... import storage
    part = (data.get("accounts") or {}).get(data.get("active") or "")
    out = {"schema_version": SCHEMA_VERSION, "active": data.get("active") or "", "accounts": data.get("accounts") or {}}
    if part:
        out.update({k: part[k] for k in ("full_at", "at", "account", "items") if k in part})
    path = fav_list_path()
    try:
        try:
            current = path.read_text("utf-8")
        except FileNotFoundError:
            current = None
        if current is not None and current.strip():
            storage.atomic_write_text(path.with_name(path.name + ".bak"), current)
        storage.write_json(path, out)
        return True
    except OSError as exc:
        print(f"[sync-favorites] 收藏名单 / 待办没存上：{errtext(exc)}", file=sys.stderr)
        return False


def load_snapshot(account_key: str | None = None) -> dict[str, Any]:
    """当前号（或指定号）的分区：{full_at, at, account, items:[当前收藏成员…], pending_preserve, unavailable, full_next?}；
    没有 = {}。账本存在却读不出 / 坏了 → FavoritesLedgerError（同步路径要停手）；只看不写的展示用 load_snapshot_safe。
    （fav_counts、read_mode 只看 items / full_at，和 v1 的样子一样。）"""
    data = _load_raw()
    key = data.get("active") if account_key is None else account_key
    part = (data.get("accounts") or {}).get(key or "")
    return dict(part) if isinstance(part, dict) else {}


def load_snapshot_safe(account_key: str | None = None) -> dict[str, Any] | None:
    """只读展示用（进度条 / 状态面板）：账本读不出 → None（界面不显示那一项），绝不抛、绝不写。"""
    try:
        return load_snapshot(account_key)
    except FavoritesLedgerError as exc:
        print(f"[sync-favorites] {exc}", file=sys.stderr)
        return None


def pending_preserve(account_key: str | None = None) -> dict[str, dict[str, Any]]:
    """当前号（或指定号）已发现、还没保存进库的收藏（永久待办）。"""
    return dict(load_snapshot(account_key).get("pending_preserve") or {})


def _slim(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item[k] for k in SNAPSHOT_FIELDS if item.get(k) not in (None, "")}


def _parse_ts(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)).astimezone()
    except (TypeError, ValueError):
        return None


def _part_for(data: dict[str, Any], account: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """这个号的分区（没有就建）；有 user_id 时把「同昵称、没记 user_id」的旧分区并进来（老名单只记了昵称）。"""
    accounts_ = data.setdefault("accounts", {})
    key = _account_key(account)
    part = accounts_.get(key)
    if part is None:
        part = _new_part(account)
        accounts_[key] = part
    nick = str((account or {}).get("nickname") or "").strip()
    aliases = []
    if (account or {}).get("user_id") and nick and nick != key:
        aliases.append(nick)
    if key != UNKNOWN_ACCOUNT:
        # v1 老名单没记是哪个号（迁移后落在 _unknown）：第一次认出号时整份归它，不丢老名单 / 待办
        aliases.append(UNKNOWN_ACCOUNT)
    for name in aliases:
        alias = accounts_.get(name)
        if not isinstance(alias, dict) or (alias.get("account") or {}).get("user_id"):
            continue
        for nid, rec in (alias.get("pending_preserve") or {}).items():
            part["pending_preserve"].setdefault(nid, rec)
        for nid, rec in (alias.get("unavailable") or {}).items():
            part["unavailable"].setdefault(nid, rec)
        if not part.get("items"):
            part["items"] = alias.get("items") or []
            for k in ("full_at", "at", "full_next", "full_tried_at"):
                if alias.get(k) and not part.get(k):
                    part[k] = alias[k]
        accounts_.pop(name, None)
        if data.get("active") == name:
            data["active"] = key
    if account:
        part["account"] = {k: v for k, v in account.items() if k in ("nickname", "user_id") and v}
    return key, part


def _pend(part: dict[str, Any], item: dict[str, Any], now: str, **extra: Any) -> None:
    nid = str(item.get("note_id") or "")
    if not nid:
        return
    rec = dict(part["pending_preserve"].get(nid) or {})
    rec.update({k: v for k, v in _slim(item).items() if k != "note_id"})
    rec.setdefault("discovered_at", now)
    rec["last_seen_at"] = now
    rec.update({k: v for k, v in extra.items() if v})
    part["pending_preserve"][nid] = rec


def _remember_list(items: list[dict[str, Any]], *, full: bool, clear_full_next: bool = False,
                   full_attempt: bool = False, library: set[str] | None = None) -> bool:
    """读回收藏列表后**立即**落盘（蓝图 §5.4：每个实际发现的 ID 立即持久保存，包括 partial / 首次就是一截）：
    - 读到的、库里（含回收站）还没有的 → pending_preserve（永久待办，口令 / 标题跟着刷新）；
    - 全量读全：当前成员整份换掉（full_at = 现在）；被换掉的旧成员只要还没入库，挪进 pending_preserve（不删待办）；
    - 增量 / 一截：读到的合进成员最前面，其余原样，full_at 不动；读全量只读到一截记 full_tried_at（几天内不重跑全量）。
    写在当前号的分区里；换号时别的号的分区原样留着。
    Phase 3b：读改写在 fav-list 文件锁里；返回 True = 已落盘。原文件读不出 → FavoritesLedgerError（不写）；
    锁拿不到 / 写不上 → False。调用方（fetch_favorites）拿到失败必须中止这一轮。"""
    from ... import storage
    now = _now_iso()
    account = {k: v for k, v in _CURRENT_ACCOUNT.items() if k in ("nickname", "user_id") and v}
    lib = _library_ids() if library is None else library
    try:
        with _ledger_lock():
            data = _load_raw()
            _remember_into(data, items, account, lib, now, full=full, clear_full_next=clear_full_next,
                           full_attempt=full_attempt)
            return _save_raw(data)
    except storage.LockBusy as exc:
        print(f"[sync-favorites] 收藏名单 / 待办正被别的进程写，没存上：{errtext(exc)}", file=sys.stderr)
        return False


def _remember_into(data: dict[str, Any], items: list[dict[str, Any]], account: dict[str, Any], lib: set[str], now: str,
                   *, full: bool, clear_full_next: bool, full_attempt: bool) -> None:
    key, part = _part_for(data, account)
    data["active"] = key
    for x in items:
        nid = str(x.get("note_id") or "")
        if not nid:
            continue
        if nid in lib:
            part["pending_preserve"].pop(nid, None)
        else:
            _pend(part, x, now)
    if full:
        new_ids = {str(x.get("note_id")) for x in items if x.get("note_id")}
        for old in part.get("items") or []:
            nid = str(old.get("note_id") or "")
            if nid and nid not in new_ids and nid not in lib and nid not in part["pending_preserve"]:
                _pend(part, old, now, left_favorites_at=now)
                part["pending_preserve"][nid]["discovered_at"] = old.get("discovered_at") or part.get("full_at") or now
        part["items"] = [_slim(x) for x in items if x.get("note_id")]
        part["full_at"] = part["at"] = now
        part.pop("full_next", None)
        part.pop("full_tried_at", None)
    else:
        merged = [_slim({k: v for k, v in x.items() if k != "_src"}) for x in merge_with_snapshot(items, part)]
        part["items"] = merged
        part["at"] = now
        if clear_full_next and items:
            part.pop("full_next", None)
        if full_attempt:
            part["full_tried_at"] = now


class _PendingBook:
    """这一趟同步对当前号永久待办的增减（入库 / 进回收站 / 明确不可获取才移出；失败只记次数）。攒着，save() 一次写回。"""

    def __init__(self, account_key: str | None = None, login_key: str | None = None):
        self.key = account_key
        # 1218 作者：收藏共库、不按账号分库——换了号照样补旧名单里的帖（不算失败）。但「抓不到」只有在用名单主人自己的号
        # 抓的时候才能拿来判永久不可获取：别的号 / 认不出现在是哪个号时，只记失败次数，不移出待办（A 才看得到的帖不被 B 划掉）
        self.login_key = login_key
        self.done: set[str] = set()
        self.fails: dict[str, str] = {}
        self.dirty = False

    def mark_done(self, note_id: str | None) -> None:
        if note_id:
            self.done.add(str(note_id))
            self.dirty = True

    def mark_failed(self, note_id: str | None, error: str) -> None:
        if note_id:
            self.fails[str(note_id)] = str(error or "")[:200]
            self.dirty = True

    def save(self) -> int | None:
        """写回；返回当前号还剩几篇待办（写不上 / 没有分区 / 账本读不出 = None）。
        Phase 3b：读改写在 fav-list 文件锁里；原文件读不出（_load_raw 抛）绝不写回、原文件原样留着。"""
        from ... import storage
        try:
            with _ledger_lock():
                return self._save_locked()
        except (FavoritesLedgerError, storage.LockBusy) as exc:
            print(f"[sync-favorites] 永久待办这次没写回（原文件没动）：{errtext(exc)}", file=sys.stderr)
            return None

    def _save_locked(self) -> int | None:
        data = _load_raw()
        key = self.key if self.key is not None else data.get("active")
        part = (data.get("accounts") or {}).get(key or "")
        if not isinstance(part, dict):
            return None
        if self.dirty:
            now = datetime.now().astimezone()
            pend, gone = part["pending_preserve"], part["unavailable"]
            for nid in self.done:
                pend.pop(nid, None)
            for nid, err in self.fails.items():
                rec = pend.get(nid)
                if rec is None:
                    continue
                days = sorted(set(rec.get("fail_days") or []) | {now.date().isoformat()})
                rec.update(fail_count=int(rec.get("fail_count") or 0) + 1, fail_days=days[-10:], last_error=err)
                owner_login = self.login_key is not None and self.login_key == key
                if not owner_login:
                    rec["failed_as_other"] = True   # 照实记：这几次是别的号 / 认不出的号抓的
                if owner_login and _confirmed_gone(rec):
                    gone[nid] = {**rec, "confirmed_at": now.isoformat(timespec="seconds")}
                    pend.pop(nid, None)
            if not _save_raw(data):
                return None
            self.dirty = False
        return len(part["pending_preserve"])


def _login_key_quiet() -> str | None:
    """现在登录的号在名单账本里的分区（认不出 = None）。只用于「抓不到能不能判永久不可获取」，出错一律当认不出。"""
    try:
        return login_partition_key()
    except Exception:  # noqa: BLE001
        return None


def _confirmed_gone(rec: dict[str, Any]) -> bool:
    """明确永久不可获取：报错像已删除、不像软拦截 / 空壳 / 受限 / 号的事，且失败横跨够多天。"""
    err = str(rec.get("last_error") or "")
    if not any(m in err for m in GONE_MARKERS) or any(m in err for m in SOFT_MARKERS):
        return False
    days = [d for d in (rec.get("fail_days") or []) if d]
    if len(days) < UNAVAILABLE_DAYS:
        return False
    try:
        span = (datetime.fromisoformat(days[-1]) - datetime.fromisoformat(days[0])).days
    except ValueError:
        return False
    return span >= UNAVAILABLE_SPAN_DAYS


def _with_pending(favs: list[dict[str, Any]], snap: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """这一趟的处理池 = 读到 / 名单里的 + 永久待办里其余的（最早发现的在前；口令是当时记下的，标 _src=pending）。"""
    snap = load_snapshot() if snap is None else snap
    seen = {str(x.get("note_id")) for x in favs if x.get("note_id")}
    pend = snap.get("pending_preserve") or {}
    rest = sorted(((nid, rec) for nid, rec in pend.items() if nid not in seen),
                  key=lambda kv: str(kv[1].get("discovered_at") or ""))
    return [*favs, *({"note_id": nid, **{k: v for k, v in rec.items() if k in SNAPSHOT_FIELDS}, "_src": "pending"}
                     for nid, rec in rest)]


def login_partition_key() -> str | None:
    """1213 复核：现在登录的是哪个号（读取组件的登录事实）→ 它在名单账本里的分区。先认号、再定读法——
    A 读全过、切到 B，B 要按自己的分区（第一次 = 全量），不能借 A 的名单增量判停。认不出号 → None（照旧看 active）。
    别名规则同 _part_for：只记了昵称的旧分区、v1 迁来的 _unknown 分区算同一个号。"""
    try:
        live = _session_account(accounts.ensure_reader())
    except Exception:  # noqa: BLE001 - 认不出就照旧；真读收藏时读取组件的错误另有出口
        return None
    if not (live.get("user_id") or live.get("nickname")):
        return None
    accts = _load_raw().get("accounts") or {}
    key = _account_key(live)
    if key in accts:
        return key
    for alias in (live.get("nickname"), UNKNOWN_ACCOUNT):
        part = accts.get(alias or "")
        if isinstance(part, dict) and not (part.get("account") or {}).get("user_id"):
            return alias
    return key


def read_mode(*, force_full: bool = False, now: datetime | None = None,
              account_key: str | None = None) -> tuple[str, str]:
    """这次读收藏读全量还是增量：('full' | 'incremental', 为什么)。"""
    now = now or datetime.now().astimezone()
    if force_full and not night_captcha.unattended():
        # 1213：只有她手动明确要求（有人看着的 `--full`）才绕过下面「部分全量 3 天内不重跑」
        return "full", "明确要读全量"
    snap = load_snapshot(account_key)
    full_at = _parse_ts(snap.get("full_at"))
    tried = _parse_ts(snap.get("full_tried_at"))
    retry_days = max(1, _env_int("LWA_FAV_FULL_RETRY_DAYS", FULL_RETRY_DAYS))
    recently_tried = tried is not None and (full_at is None or tried > full_at) and now - tried < timedelta(days=retry_days)
    want = ""
    if force_full:
        want = "带了 --full（没人看着）"
    elif not snap.get("items") and full_at is None:
        want = "还没有全量名单"
    elif full_at is None:   # 1213 她定：第一次读全量，之后都增量（换号后只有增量留下的几条也算第一次）
        want = "还没读全过收藏列表"
    # 1213（Astra §2②）：删「上一晚按名单抓连着失败 → full_next → 读全量」——旧账本里残留的 full_next 也不再触发
    else:
        max_days = _env_int("LWA_FAV_FULL_MAX_DAYS", FULL_MAX_DAYS)
        if max_days > 0 and (full_at is None or now - full_at >= timedelta(days=max_days)):
            want = f"上次全量超过 {max_days} 天" if full_at is not None else "还没读全过收藏列表"
        else:
            weekday = _env_int("LWA_FAV_FULL_WEEKDAY", FULL_WEEKDAY_DEFAULT)
            if 0 <= weekday <= 6 and now.weekday() == weekday and (full_at is None or full_at.date() != now.date()):
                want = "每周一次的全量"
    if not want:
        return "incremental", ""
    if recently_tried:
        return "incremental", f"该读全量（{want}），但 {tried:%m-%d %H:%M} 读全量只读到一截，{retry_days} 天内不重跑全量"
    return "full", want


def reads_today(now: datetime | None = None) -> int | None:
    """过去 24 小时读了几次收藏列表（用号账本）。读取组件（1212 起账本唯一记录者）每次读写一行 phase=attempt；
    新旧账本混着时按 accounts.tab_attempt_rows 的同一条规则数（新 attempt、老格式结果行各算一次，宁多不少；最近时间也用它）。
    1212：账本读不了 → None（「不知道」不当「没读过」，调用方按读够了处理）。
    Phase 3b（GPT P0-3）：两个来源取大——用号账本（actionlog.read_checked：读不出 / 窗口里有坏行 = 不完整 → None）和读取组件的
    准入计数（<profile>/admission.json 今天的 actions.favorites.day_count；文件坏了 → None）。没有 admission.json（旧读取组件）
    只看账本。"""
    now = now or datetime.now().astimezone()
    try:
        from ... import actionlog
        rows, complete = actionlog.read_checked(since=now - timedelta(hours=24))
    except Exception:  # noqa: BLE001
        return None
    if not complete:
        return None
    n = len(accounts.tab_attempt_rows(rows, "favorites"))
    try:
        adm = accounts.admission_info()
    except Exception:  # noqa: BLE001
        return None
    if adm is None:
        return n
    if adm.get("status") == "corrupt":
        return None
    entry = (adm.get("actions") or {}).get("favorites")
    if isinstance(entry, dict):
        today = _admission_today(entry, now)
        if today is None:
            return None
        n = max(n, today)
    return n


def _admission_today(entry: dict[str, Any], now: datetime) -> int | None:
    """admission.json 里 favorites 那条的「今天」次数：day 是今天才认 day_count；没写 day 时最近一次在 24 小时内才认。
    1212 修复轮 B12：有这条却解释不了（day_count 不是数 / 没 day 时 last_at 读不出）→ None（不知道），不当 0。"""
    raw = entry.get("day_count")
    try:
        count = int(raw) if raw not in (None, "") else 0
    except (TypeError, ValueError):
        return None
    day = str(entry.get("day") or "")[:10]
    if day:
        return count if day == now.date().isoformat() else 0
    if not count:
        return 0
    last = _parse_ts(entry.get("last_at"))
    if last is None:
        return None
    return count if now - last < timedelta(hours=24) else 0


def read_cap_reason(now: datetime | None = None) -> str:
    """一天的读收藏次数用完了就回一句原因；没用完回 ""。账本读不了也先不读（fail-closed）。"""
    cap = _env_int("LWA_FAV_READS_PER_DAY", READS_PER_DAY_DEFAULT)
    now = now or datetime.now().astimezone()
    n = reads_today(now)
    if n is None:
        return "用号账本 / 准入计数读不出来（或有损坏），不知道今天读过几次收藏列表，这次先不读（按名单补抓照常）"
    if cap > 0 and n >= cap:
        return f"24 小时内已经读过 {n} 次收藏列表（上限 {cap} 次，读多了容易弹验证），这次先不读"
    from ...repair import LIST_REREAD_MIN
    since = now - timedelta(minutes=LIST_REREAD_MIN)
    try:
        last = accounts.tab_attempts(since)
    except (ValueError, KeyError, TypeError, OSError):
        return "用号账本 / 准入计数读不出来，先不读列表"
    if last and max(last.values()) > since:
        return f"刚进过收藏或专辑页签，间隔至少 {LIST_REREAD_MIN} 分钟再读"
    return ""


def known_ids(account_key: str | None = None) -> set[str]:
    """读取服务判「读到已知处」用的已知 id：当前成员 + 永久待办 + 已在库的 + 回收站里（屏蔽同步）的。
    只管发现时滚到哪儿停；保全完没完成看永久待办（pending_preserve），不看它。account_key：这次登录的号的分区（1213 复核）。"""
    snap = load_snapshot(account_key)
    ids = {str(x.get("note_id")) for x in snap.get("items") or [] if x.get("note_id")}
    ids.update(str(k) for k in (snap.get("pending_preserve") or {}))
    try:
        from ... import index as index_mod
        conn = index_mod.connect()
        try:
            ids.update(str(r[0]) for r in conn.execute("SELECT source_id FROM tombstones WHERE source = ?", (xhs.SOURCE,)))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 读不到回收站只是少几个已知 id
        pass
    try:
        from ... import storage
        root = storage.archive_root() / xhs.SOURCE
        if root.is_dir():
            ids.update(p.name for p in root.iterdir() if p.is_dir())
    except OSError:
        pass
    return {i for i in ids if i}


def merge_with_snapshot(items: list[dict[str, Any]], snap: dict[str, Any]) -> list[dict[str, Any]]:
    """增量读到的最新一段 + 名单里其余的（名单顺序，标 _src=snapshot：口令是名单里的）。"""
    seen = {str(x.get("note_id")) for x in items if x.get("note_id")}
    rest = [{**x, "_src": "snapshot"} for x in snap.get("items") or []
            if x.get("note_id") and str(x.get("note_id")) not in seen]
    return [*items, *rest]


class FavoritesSoftStop(RuntimeError):
    """读收藏这次先停（不熔断、不要人处理）：带 .code（HIDDEN_WIDGET / FAV_TAB_STUCK）。"""

    code = ""


def _post_incremental(known: set[str]) -> dict[str, Any] | None:
    """1011 增量读：POST 带已知 id。老读取服务不认这个路由（404 / 405）→ None（调用方退回 GET 全量）。"""
    try:
        expect = int(sync_state.load().get("last_favorites") or 0)
    except (TypeError, ValueError):
        expect = 0
    body = {"known_ids": sorted(known), "stop_after_known": stop_after_known()}
    if expect > 0:
        body["expect"] = expect
    try:
        return accounts.api("POST", "/api/v1/favorites", timeout=780, body=body)
    except accounts.ReaderError as exc:
        if exc.code in ("HTTP_404", "HTTP_405"):
            print("[sync-favorites] 读取组件还不认增量读，这次退回读全量", file=sys.stderr)
            return None
        raise


def _session_account(session: Any) -> dict[str, str]:
    """读取组件的登录事实（契约 v2 的 auth）里的号；老读取组件没有就空。"""
    auth = (session or {}).get("auth") if isinstance(session, dict) else None
    if not isinstance(auth, dict):
        return {}
    return {"nickname": str(auth.get("nickname") or ""), "user_id": str(auth.get("account_id") or "")}


def fetch_favorites(*, limit: int = 0, verbose: bool = False, mode: str = "full",
                    account_key: str | None = None) -> list[dict[str, Any]]:
    """经读取服务 `/api/v1/favorites` 读当前登录账号的收藏（与评论/附件同一个号、同一个会话）。

    要人处理的（未登录 / 安全验证 / 风控 / 组件未装）→ `AccountBlockedError`，带 `.code`；
    其余（服务不在 / 超时 / 限频）→ `ServiceDownError`。一律停车，不在这里重试——
    重试会撞风控验证码（2026-09-25 实测）。

    mode='incremental'（1011）：只读最新那一段，返回「读到的 + 全量名单里其余的」（积压照补）；_LAST_READ 带 incremental。
    1212：账号锁只包住真正调读取组件的那一下（开页间隔的等待在锁外）；读回来**立刻**把发现的写进永久待办（含一截 /
    首次就是一截）。limit 不再在这里截（那会在查出哪些没入库之前就截掉，头部已入库的长期挤占名额）——由 sync_favorites
    在逐 ID 差集之后再按新抓篇数算；参数留着兼容旧调用。
    """
    global _LAST_TOTAL, _LAST_READ, _CURRENT_ACCOUNT
    _LAST_TOTAL = None
    _LAST_READ = {}
    list_spec: dict[str, Any] = {}
    session = None
    try:
        session = accounts.ensure_reader()
        accounts.pace("读收藏")
        known = known_ids(account_key) if mode == "incremental" else set()
        # Phase 3b：lease 不拿锁；accounts.api 碰 /api/v1/favorites 时自动短进 browser_turn（拿账号锁、按 favorites 范围重查准入、
        # 后台可被让路取消并等 released）
        with _lease("favorites", scope="favorites") as list_spec:
            # 读取服务：滚动预算 420 秒、单次请求上限 10 分钟（含启动浏览器 / 关浏览器）；客户端 780 秒比它长，
            # 别把「慢」当成「号出事」
            data = None
            if mode == "incremental" and known:
                data = _post_incremental(known)
            if data is None:
                data = accounts.api("GET", favorites_route(), timeout=780)
    except accounts.ReaderError as exc:
        # 1213 P0（Astra §5 规则 1；读取组件 p0-go-1213：非 2xx 回包顶层 partial=true + data.items）：风险与已读到的名单
        # 同时返回——先把名单写进永久待办，再按 code / hold.scope 原来的分类停车（有 data 也不当成功）
        saved, save_error = _keep_partial(getattr(exc, "partial", None), session, mode)
        if accounts.preempted(list_spec):
            raise _yielded() from exc   # 后台让路被取消：不是号出事，整趟停下（退出 6），下次接着读
        if exc.code == "BUSY":
            # 1213 复核：读取服务正忙 = 占用（退出 6），不当要人处理（5）
            raise accounts.AccountBusyError({"owner": "读取服务", "detail": str(exc)}) from exc
        if exc.code in SOFT_STOP_CODES:
            # 1008（读取组件 d7）：看不见的验证组件 / 页签点不动——只停这一次读收藏，不熔断、不是要人处理，
            # 不能当 ServiceDownError 走退出码 5（那会挡掉当晚其它碰号步骤）
            err = FavoritesSoftStop(str(exc) or SOFT_STOP_TEXT[exc.code])
            err.code = exc.code
            err.saved_count, err.partial_save_error = saved, save_error
            raise err from exc
        msg = accounts.SOLUTIONS.get(exc.code, ("", str(exc), "", ""))
        text = f"{msg[1]}：{msg[2]}" if msg[2] else str(exc)
        err = (xhs.AccountBlockedError if exc.needs_human else xhs.ServiceDownError)(text)
        err.code = exc.code
        err.hold = getattr(exc, "hold", None)
        err.saved_count, err.partial_save_error = saved, save_error
        raise err from exc
    items = data.get("items") or []
    _LAST_TOTAL = len(items)
    _LAST_READ = {key: data[key] for key in READ_FIELDS if key in data}
    _LAST_READ["list_read_at"] = datetime.now().astimezone().isoformat()
    incremental = bool(data.get("incremental")) or data.get("stop_reason") == "known_streak"
    if incremental:
        _LAST_READ["incremental"] = True
    _CURRENT_ACCOUNT = _list_account(data, session)
    if verbose:
        print(f"[sync-favorites] {data.get('nickname')} 收藏 {len(items)} 条", file=sys.stderr)
    partial = bool(data.get("partial"))
    try:
        last = int(sync_state.load().get("last_favorites") or 0)
    except (TypeError, ValueError):
        last = 0
    full = not incremental and not partial and bool(items) and not suspicious_reason(len(items), last, _LAST_READ)
    # 1212：先把发现落盘（永久待办），再做别的——之后哪一步出事 / 进程被杀，读到的都不会丢。
    # Phase 3b（GPT P0-4）：落不了盘就立刻中止这一轮（FavoritesLedgerError），绝不在永久待办不在盘上时接着入库
    if not _remember_list(items, full=full, clear_full_next=(mode == "full" and bool(items)),
                          full_attempt=(mode == "full" and not incremental and not full and bool(items))):
        raise FavoritesLedgerError(f"读到 {len(items)} 条收藏，但收藏名单 / 永久待办（{FAV_LIST_NAME}）没写进去："
                                   "这一轮先停，不接着入库（下次同步会重新发现）")
    # 读全时把「笔记 id → 最新口令」存到本地（零开页），附件补查 / 下载优先用它（批次 D · L6 P8）；
    # 1011 增量读只合并读到的那段（没读到的口令原样留着，各自按自己的时刻算新不新）
    from ... import attachments
    attachments.remember_fav_tokens(items, partial=partial, merge=incremental)
    if incremental:
        snap = load_snapshot()
        items = merge_with_snapshot(items, snap)
        if verbose:
            print(f"[sync-favorites] 增量读：最新 {_LAST_TOTAL} 条（连着碰到 {stop_after_known()} 篇读过的就停），"
                  f"连同名单共 {len(items)} 条", file=sys.stderr)
    return items[:limit] if (limit and limit > 0) else items


def _list_account(data: dict[str, Any], session: Any) -> dict[str, str]:
    """这份收藏名单是哪个号的。"""
    cfg = accounts.config()
    live = _session_account(session)
    nick = data.get("nickname") or live.get("nickname") or cfg.get("nickname") or ""
    # 号的稳定身份按 user_id：读取服务回包 > 读取组件登录事实（同一昵称）> 配置（同一昵称）；
    # 换了号还借旧号的 id，就把新号的收藏记到旧号上
    uid = data.get("user_id") or (live.get("user_id") if live.get("user_id") and (not live.get("nickname") or live.get("nickname") == nick) else "") \
        or (cfg.get("user_id") if nick and nick == cfg.get("nickname") else "") or ""
    return {"nickname": nick, "user_id": uid}


def _keep_partial(data: Any, session: Any, mode: str) -> tuple[int, str]:
    """1213 P0：读收藏撞限制时读取组件交回的已读名单（data.items）——按「只读到一截」落进永久待办，不刷新 full_at、
    不推进可信读取时间（读全量只读到一截照旧记 full_tried_at）；口令只合并。不联网。
    返回 (落盘条数, 没存上的原因)：复核要求两件事都上报——停车照停，没存上的也如实交代（调用方写进结果和同步记录）。"""
    global _CURRENT_ACCOUNT
    items = [x for x in ((data or {}).get("items") or []) if isinstance(x, dict) and x.get("note_id")] \
        if isinstance(data, dict) else []
    if not items:
        return 0, ""
    why = ""
    try:
        _CURRENT_ACCOUNT = _list_account(data, session)
        if not _remember_list(items, full=False, full_attempt=(mode == "full")):
            why = f"撞限制前读到 {len(items)} 条收藏，但没写进永久待办（名单正被别的进程写 / 写不进去）"
    except Exception as exc:  # noqa: BLE001 - 存不上也要照原样停车，不能吞掉限制
        why = f"撞限制前读到 {len(items)} 条收藏，但没写进永久待办：{errtext(exc)}"
    if why:
        print(f"[sync-favorites] {why}", file=sys.stderr)
        return 0, why[:300]
    try:
        from ... import attachments
        attachments.remember_fav_tokens(items, partial=True, merge=True)
    except Exception as exc:  # noqa: BLE001 - 待办已落盘；口令缓存没合上只影响附件补查先用哪个口令
        print(f"[sync-favorites] 口令缓存没合上：{errtext(exc)}", file=sys.stderr)
    print(f"[sync-favorites] 撞限制前读到 {len(items)} 条收藏，已先写进永久待办", file=sys.stderr)
    return len(items), ""


# 新读取服务（10-04 F1）在响应里多带的读法结论；旧读取服务没有这些键
READ_FIELDS = ("partial", "stop_reason", "has_more", "expect", "scroll", "incremental")
STOP_REASON_TEXT = {
    "budget": "滚动时间用完了还在加载",
    "below_expect": "条数停在上次基准以下、页面又没说到底",
    # 1008（读取组件 d7）：stalled 取代 stuck_has_more（卡住只换第 1 级滚法，还不动就停）
    "stalled": "列表停住了、页面又说还有更多，换了一种滚法还是不动，就先停了（不再硬滚）",
    "hidden_widget": "滚动途中页面里出现了看不见的验证组件，先停了（不熔断，下次照常读）",
    "api_refused": "收藏接口回了拒绝，先停了（不再接着打接口）",
    "cancelled": "读的时候请求超时被取消",
    "tab_lost": "滚动途中页签跳走了",
    "not_scrolled": "读取服务没给出滚动结论",
    "risk": "撞到风控",
    "known_streak": "读到上次读过的地方就停了（增量读）",
}


def favorites_route() -> str:
    """读收藏的请求路径：有上次正常读到的条数就当基准带上（`?expect=N`），没有就不带（和以前一模一样）。"""
    try:
        expect = int(sync_state.load().get("last_favorites") or 0)
    except (TypeError, ValueError):
        expect = 0
    return f"/api/v1/favorites?expect={expect}" if expect > 0 else "/api/v1/favorites"


def suspicious_reason(total: int, last: int, read: dict[str, Any]) -> str:
    """这次读回的条数靠不靠得住；靠不住就返回一句给人看的原因（空串 = 可以当全量）。

    - 读取服务明说 partial（只读到一截）→ 可疑，带上判停原因；
    - 0 条永远可疑（哪怕说读到底了）；
    - 读取服务明说读到底了（stop_reason=has_more_false）→ 可信，哪怕比上次少很多（用户真删了收藏）；
    - 其余（旧读取服务没这些字段 / stable）→ 老规矩：比上次少一半以上算可疑。
    - 1011 增量读（incremental / stop_reason=known_streak）：本来就只读最新一段，条数少不算可疑（0 条照样可疑）。"""
    if read.get("incremental") or read.get("stop_reason") == "known_streak":
        return "" if total > 0 else "收藏读回 0 条：多半是收藏页没加载完或被限流，这次不算同步成功；今晚不再重读收藏列表"
    if read.get("partial"):
        why = STOP_REASON_TEXT.get(str(read.get("stop_reason") or ""), str(read.get("stop_reason") or "原因没报"))
        base = f"（上次 {last} 条）" if last else ""
        return (f"收藏只读到一截：读回 {total} 条{base}，{why}。这一截里的新收藏已照常入档；"
                "今晚不再重读收藏列表（同一晚多读容易撞安全验证）")
    if total == 0:
        return "收藏读回 0 条：多半是收藏页没加载完或被限流，这次不算同步成功；今晚不再重读收藏列表"
    if read.get("stop_reason") == "has_more_false":
        return ""
    if last and total < last / 2:
        return (f"收藏只读回 {total} 条（上次 {last} 条），少了一半以上：多半只读到一截，这次不算同步成功；"
                "读到的新收藏已照常入档，今晚不再重读收藏列表")
    return ""


def _render_local(source_key: str, source_id: str, *, fresh: bool) -> str | None:
    """入库收尾（1025 第二波 PR⑤c 改走 ingest.after_commit）：新收的标识图 / 概要待办 + 本地渲染（不调模型、不识图）；
    已在库的只在可见 md 丢了时补渲染（1001 A-2：别每次同步都把全库重写一遍）。返回渲染错误文字或 None。"""
    return ingest_mod.after_commit(source_key, source_id, fresh=fresh, reason="新收藏")


def _ingest(url: str, *, origin: str, actor: str, verbose: bool, budget_left) -> dict[str, Any]:
    return ingest_mod.ingest_url(url, origin=origin, actor=actor, ingest_kind="favorite", note=None, verbose=verbose,
                                 budget_left=budget_left)


def _sync_one(fav: dict[str, Any], *, origin: str, actor: str, verbose: bool, budget_left=None,
              online: bool = True) -> dict[str, Any]:
    """一条收藏 → 归档条目 dict（抓取阶段：新的抓原文 + 本地渲染 + 标待 enrich；已在库的基本不动）。

    budget_left：返回「这一批还剩几秒」的函数（没有预算时 None）。剩的不多就不顺手下附件、抓详情也不再重试。
    online（1212）：要联网抓的才短进短出拿账号锁、拿到锁后重查准入（排队期间别人可能撞了限制）；已在库的 HIT 不碰号、不拿锁。
    """

    url = fav.get("url") or ""
    media_failed = 0
    note_spec: dict[str, Any] = {}
    try:
        if online:
            # Phase 3b（锁缩圈）：lease 本身不拿账号锁；只有读取组件请求（get_feed_detail / related-file / 附件下载）
            # 短进 browser_turn。CDN 图片 / 视频下载（ingest 的 download_plan）、转换都在锁外。
            with _lease("note", scope="general") as note_spec:
                _admission("general")
                with _whole_turn("note"):
                    summary = _ingest(url, origin=origin, actor=actor, verbose=verbose, budget_left=budget_left)
        else:
            summary = _ingest(url, origin=origin, actor=actor, verbose=verbose, budget_left=budget_left)
        media_failed = len(summary.get("failed") or []) or (1 if summary.get("media_incomplete") else 0)
    except accounts.AccountBusyError:
        raise  # 本进程的账号锁被接管了 / 等不到号：整批停（退出 6），不当成这一篇的错
    except Exception as exc:  # noqa: BLE001 - 下面按类型分；一条收藏挂了不该带走整批
        if note_spec and accounts.preempted(note_spec):
            raise _yielded() from exc   # 后台让路被取消：这篇留在永久待办里，整趟先停（退出 6）
        saved = getattr(exc, "saved", None)
        if isinstance(saved, dict) and saved.get("note_id") and saved.get("status") != "trashed":
            # 1213 P0：读取组件交回首屏正文 / 评论、同时报了限制——ingest 已先存下这一版；本地收尾（记收藏账号、渲染、
            # 标待概要），不下附件、不再联网，然后照样停车
            try:
                if _CURRENT_ACCOUNT.get("nickname"):
                    tag_account(saved["note_id"], _CURRENT_ACCOUNT)
                _render_local(xhs.SOURCE, saved["note_id"], fresh=not saved.get("hit") and not saved.get("refreshed_unchanged"))
            except Exception as rexc:  # noqa: BLE001 - 正文已落盘，渲染下次跟上
                print(f"[sync-favorites] 撞限制前存下的这篇没渲染上：{errtext(rexc)}", file=sys.stderr)
        out = _note_failure(exc, url)
        if isinstance(exc, OSError):
            out["_write_error"] = _storage.write_error_kind(exc)   # 1218：写盘失败交给主循环判「整库写不进」
        saved_now = _saved_despite_error(fav) if online else ""
        if saved_now and out.get("status") == "error":
            # 1218：正文其实已经存下了（崩在写 meta / 写索引 / 收尾那一步）：按「新存下」计额度、出永久待办，
            # 错误照实挂在这一行上；下次入库会就地收编 / 补索引，不重新开页、不重复计数（额度按篇去重）
            out.update(status="new", saved_after_error=True, _source_id=fav.get("note_id"),
                       item_id=out.get("item_id") or saved_now)
        return out
    entry = _after_ingest(fav, summary, url, media_failed, budget_left=budget_left)
    kinds = {m.get("write_error") for m in summary.get("failed") or [] if isinstance(m, dict) and m.get("write_error")}
    if kinds:
        entry["_write_error"] = "disk_full" if "disk_full" in kinds else sorted(kinds)[0]
    return entry


def _saved_despite_error(fav: dict[str, Any]) -> str:
    """这篇刚才抓的时候抛了错，但盘上已经有正文已保存的版本（之前不在库）→ 返回 item_id；没有 → 空串。只读、不联网。"""
    nid = str(fav.get("note_id") or "")
    if not nid:
        return ""
    try:
        probe = _storage.probe_object(None, xhs.SOURCE, nid)
    except Exception:  # noqa: BLE001 - 查不清就按没存下
        return ""
    return domain.item_id(xhs.SOURCE, nid) if probe.saved_versions else ""


def _note_failure(exc: Exception, url: str) -> dict[str, Any]:
    """单篇抓取失败 → 这一篇的结果行（号出事的 blocked 让整批停车；其余 error）。"""
    if isinstance(exc, accounts.ReaderError):
        # 拿到锁后重查准入撞上限制：和抓的时候撞上一样，整批停车（这篇留在永久待办里）
        return {"item_id": None, "status": "blocked", "url": url, "error": str(exc.detail or exc),
                "login_account": "xhs", "code": exc.code, "hold": getattr(exc, "hold", None)}
    if isinstance(exc, xhs.NeedsHumanError):
        # 第 4 批：不在这里报警。整批停车后 sync_state.record 按码登记问题（账号类 NEEDS_HUMAN 推一次，
        # 服务类 TRANSIENT 下次再试），推不推由 problems.report 唯一出口判定。
        service = isinstance(exc, xhs.ServiceDownError)
        out = {"item_id": None, "status": "blocked", "url": url, "error": str(exc),
               "login_account": None if service else 'xhs', "code": getattr(exc, "code", "")}
        saved = getattr(exc, "saved", None)
        if isinstance(saved, dict) and saved.get("item_id") and saved.get("status") != "trashed":
            out.update(saved=True, saved_item_id=saved["item_id"],   # 1213：撞限制前这篇正文已存好（出永久待办）
                       saved_new=not saved.get("hit") and not saved.get("refreshed_unchanged"),
                       saved_source_id=saved.get("note_id"))
        if getattr(exc, "save_error", ""):
            # 二次复核：撞限制时读到的这篇没存上——停车照停，没存上也写进结果行和同步记录（这篇留在永久待办里）
            out["save_error"] = exc.save_error
            out["error"] = f"{out['error']}；这次读到的正文没存上：{exc.save_error}"
            synclog.error("sync-favorites", f"撞限制时读到的正文没存上（留在待办里）：{exc.save_error}"[:300],
                          "INGEST_SAVE_FAILED")
        return out
    return {
        "item_id": None,
        "status": "error",
        "url": url,
        "error": errtext(exc),
    }


def _after_ingest(fav: dict[str, Any], summary: dict[str, Any], url: str, media_failed: int, *,
                  budget_left=None) -> dict[str, Any]:
    """入库之后：记收藏账号、本地渲染（锁外）、新收的顺手下附件（只有读取组件请求短进锁）、组装结果行。"""
    if summary.get("note_id") and _CURRENT_ACCOUNT.get("nickname"):
        tag_account(summary["note_id"], _CURRENT_ACCOUNT)
    if summary.get('status') == 'trashed':
        print(f"[sync-favorites] {summary['item_id']} 已删除，跳过", file=sys.stderr)
        return {**summary, 'url': url}
    status = "hit" if summary.get("hit") else "new"
    source_key, source_id = xhs.SOURCE, summary["note_id"]

    if status == "new":
        sync_state.progress(f"《{summary.get('title') or source_id}》已存好（识图和概要之后补）")
    render_error = _render_local(source_key, source_id, fresh=(status == "new"))

    blocked_code = ""
    yielded = False
    if status == "new":  # 0927：新收藏入库就下附件（一个一个、隔几分钟）；老的缺附件交给每晚 4 点
        from ... import attachments as attachments_mod
        if budget_left is not None and budget_left() < GRAB_RESERVE_SECONDS:
            # 1001：时间不多了，下附件（每个 1.5–4 分钟间隔、最长 4 分钟下载、最多 3 次）会拖过预算
            sync_state.progress(f"《{summary.get('title') or source_id}》时间不多了，附件留给 4 点补下")
        else:
            sync_state.progress(f"《{summary.get('title') or source_id}》查附件 / 下附件中")
            # Phase 3b：只有 related-file / attachments/download 这些读取组件请求短进锁（accounts.api 自动进 turn）；
            # 附件间隔、PDF 转换、重渲染在锁外
            with _lease("attachments", scope="general") as att_spec:
                with _whole_turn("attachments"):
                    blocked_code = attachments_mod.grab_after_ingest(source_key, source_id, budget_left=budget_left) or ""
            if accounts.preempted(att_spec):
                # 后台让路被取消：那个「失败」是我们自己取消的，不是号出事；这一篇已存好，整趟先停（退出 6）
                blocked_code, yielded = "", True

    try:
        payload = read_mod.item_payload(source_key, source_id, status=status)
    except Exception as exc:  # noqa: BLE001
        # 1218：正文已经存好，只是读回来做结果行失败——结果照实（新收 / 已在库），错误挂在这一行；
        # 以前整行记成 error：额度不计、永久待办不出、失败记录多一笔，下次又当 hit 永远不计
        return {
            "item_id": summary.get("item_id"),
            "status": status,
            "url": url,
            "title": summary.get("title"),
            "error": f"读归档失败: {errtext(exc)}",
            "_source_id": source_id,
        }
    payload["_source_id"] = source_id
    if status == "new" and media_failed:
        payload["_media_incomplete"] = True
    if blocked_code:
        payload["_blocked_code"] = blocked_code  # 这篇存好了，但下附件时号出事：整批停车
    if yielded:
        payload["_yielded"] = True
    if render_error:
        payload["error"] = render_error
    return payload


def _clock() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


# 1212：账号锁只包住真正调读取组件的那一下（蓝图 §5.5「账号锁缩到浏览器操作生命周期」）。
# 篇间随机休息、开页间隔、CDN 下载外的本地渲染、目录刷新、补识图概要都在锁外；长批次每篇开页前短进短出拿锁、重查准入。
# 整趟同步另有一把「sync-favorites」运行锁（只挡第二个 sync-favorites，不挡补评论 / 附件 / 人工登录）。
_LOCK_WAIT_S = 600.0
_OWNER = "sync-favorites"
RUN_LOCK = "sync-favorites-run"


def _priority() -> str:
    """没人看着（夜跑 / 定时）= background：有人在等号就让；人点的 = foreground。"""
    return "background" if night_captcha.unattended() else "foreground"


def _yielded() -> "accounts.AccountBusyError":
    """后台持锁开页时有人在等号，读取组件已按 operation_id 取消这次请求：整趟停下（退出 6），没抓完的留在永久待办里。"""
    return accounts.AccountBusyError({"owner": "等号的任务（后台同步已让路）"})


@contextlib.contextmanager
def _lease(kind: str, scope: str = "general"):
    """Phase 3b 锁模型（CC P1-16 / GPT P1-2）：accounts.lease 只登记「这一段要用号」、不拿账号锁；真正经读取组件的请求
    （accounts.api 的 PAGE_ROUTES 自动 / adapter 的 accounts.page_turn）才短进 browser_turn：拿锁（后台 polite）→ 按 scope 重查准入
    → 新 operation_id → 后台被让路时先取消并等 released 再放锁。操作身份（优先级 / 触发来源）用真实存在的 accounts.operation。"""
    priority = _priority()
    with accounts.operation(kind, priority=priority):
        with accounts.lease(_OWNER, wait_s=_LOCK_WAIT_S, polite=(priority == "background"), kind=kind,
                            scope=scope) as spec:
            yield spec


def _whole_turn(kind: str):
    """读取组件调用还没按次进 browser_turn 的老 adapter（USES_BROWSER_TURN=False）：整段当一次 turn（锁圈和以前一样大，
    但照样重查准入、能被让路取消）。新 adapter 每次请求自己短进短出，这里什么都不做。"""
    if getattr(xhs, "USES_BROWSER_TURN", False):
        return contextlib.nullcontext()
    return accounts.browser_turn(kind)


def _admission(scope: str) -> None:
    """开页前的准入（契约 §5 check_admission）：有生效的平台限制就抛 ReaderError，一页不开。
    读取组件老 / Python 侧还没有 check_admission 时：只读熔断，绝不走会自动解除的旧路径。"""
    check = getattr(accounts, "check_admission", None)
    if check is not None:
        check(scope)
        return
    hold = accounts.risk_hold()
    if hold:
        raise accounts.hold_error(hold)


def _rest_wait() -> float:
    """每次联网抓取后要歇多久（成功失败都算），像人一样慢慢看。"""
    lo, hi = accounts._gap_range("LWA_FETCH_REST", "60,180")
    return random.uniform(lo, hi)


def _rest(wait: float, verbose: bool = True) -> None:
    if wait > 0:
        if verbose:
            print(f"[sync-favorites] 歇 {wait:.0f} 秒再看下一篇", file=sys.stderr)
        if os.environ.get(procs.TASK_ENV):
            while wait > 1:
                accounts.check_stop()
                _sleep(1)
                wait -= 1
        _sleep(wait)


# 1103 作者：目录边同步边填——每新存几篇就把攒下的改动建进目录（不等整轮收尾）。拿不到目录锁（别人在建）就下次再说，不等。
CATALOG_EVERY = 3


def _catalog_tick(run_new: int) -> str:
    if run_new <= 0 or run_new % CATALOG_EVERY:
        return "skip"
    try:
        from ... import catalog
        return catalog.ensure_fresh(wait_s=0)
    except Exception:  # noqa: BLE001 - 目录没刷上不挡同步，收尾时还会再建一次
        return "failed"


def _catalog_refresh_now() -> str:
    """抓取阶段结束、AI 加工之前刷一次目录（目录没脏 = 不动）。失败不挡同步，收尾还会再建。"""
    try:
        from ... import catalog
        return catalog.ensure_fresh(wait_s=0)
    except Exception:  # noqa: BLE001
        return "failed"


def _library_ids() -> set[str]:
    """正文已保存的 + 回收站里的 note_id（口径在 fav_counts → storage.settled_ids，名单销账 / 进度条 / 同步记录同一份）。"""
    from . import fav_counts
    return fav_counts.library_ids()


class _Live:
    """1011：同步的结构化进度 → sync-status.json 的 `live`（插件状态栏 / 目录页画细进度条，文件监听实时刷新）。

    以前进度句是「第 594/1246 条收藏是新的」：594 是在收藏列表里的位置，看着像进度其实不是。现在分开记：
    今天新抓了几篇 / 每天上限（sync-quota + dailyNewLimit）、这一趟新抓几篇、库里有几篇 / 收藏一共几篇（还差几篇）、
    正在抓哪篇、在歇（几秒后抓下一篇）、按眼下的速度今天的额度大约几点抓完。
    写入节流：只在换阶段时写（读列表 / 开抓一篇 / 存好一篇 / 开始歇 / 收尾），歇着的倒计时由页面按 next_at 自己走，
    已在库的那些不写。写失败不影响同步（sync_state.progress 自己吞错）。"""

    PHASE_TEXT = {"listing": "读收藏列表", "fetching": "抓取中", "resting": "歇着", "finishing": "收尾"}

    def __init__(self, quota: "_Quota", deadline: float | None = None):
        self.quota = quota
        self.deadline = deadline
        self.total = None          # 收藏一共几篇（全量名单口径）
        self.archived = None       # 其中库里已有（含回收站）几篇
        self.remaining = None      # 还差几篇（待抓积压）
        self.run_new = 0
        self.started = None        # 这一趟第一篇开抓的时刻（monotonic），估速度用
        self.title = ""

    def count(self, pool: list[dict[str, Any]]) -> None:
        # 1011：口径只在 fav_counts 一处（同步记录第一排 / setup backfill 用同一个函数），界面统一说「收藏已入库 A/T」
        try:
            from . import fav_counts
            c = fav_counts.counts([f.get("note_id") for f in pool if f.get("note_id")], have=_library_ids())
            self.total, self.archived, self.remaining = c["favorites_total"], c["archived"], c["remaining"]
        except Exception:  # noqa: BLE001 - 数不出来就不显示库里那一行
            self.total = self.archived = self.remaining = None

    def stored(self) -> None:
        self.run_new += 1
        if self.archived is not None:
            self.archived += 1
            self.remaining = max(0, (self.remaining or 0) - 1)

    def today_label(self, n: int) -> str:
        lim = self.quota.limit
        return f"今天第 {n}/{lim} 篇" if lim > 0 else f"今天第 {n} 篇"

    def _per_item(self) -> float:
        if self.run_new and self.started is not None:
            return max(30.0, (_clock() - self.started) / self.run_new)
        lo, hi = accounts._gap_range("LWA_FETCH_REST", "60,180")
        return (lo + hi) / 2 + 60   # 还没抓完一篇：歇的平均 + 抓一篇的大概耗时

    def _eta(self) -> str | None:
        lim = self.quota.limit
        left = self.remaining
        if lim > 0:
            room = max(0, lim - self.quota.count)
            left = room if left is None else min(left, room)
        if not left:
            return None
        secs = left * self._per_item()
        if self.deadline is not None:
            secs = min(secs, max(0.0, self.deadline - _clock()))
        return (datetime.now().astimezone() + timedelta(seconds=secs)).isoformat(timespec="seconds")

    def push(self, phase: str, text: str, *, rest_s: float | None = None) -> None:
        live: dict[str, Any] = {
            "phase": phase, "phase_text": self.PHASE_TEXT.get(phase, phase),
            "today_new": self.quota.count, "daily_limit": self.quota.limit, "this_run_new": self.run_new,
            "archived": self.archived, "favorites_total": self.total, "remaining": self.remaining,
            "title": self.title, "eta_at": self._eta(),
        }
        if phase == "resting" and rest_s:
            live["phase_text"] = f"歇 {rest_s:.0f} 秒"
            live["rest_s"] = round(rest_s)
            live["next_at"] = (datetime.now().astimezone() + timedelta(seconds=rest_s)).isoformat(timespec="seconds")
        sync_state.progress(text, live=live)


def _log_entry(entry: dict[str, Any], fav: dict[str, Any], in_library: bool, known_bad: bool) -> None:
    """10-03 同步记录：这一篇这次怎样（新收 = 正文 ✅；抓不到 / 渲染失败 = 正文 ❌；号出事 = 步骤级报错）。"""
    status = entry.get("status")
    try:
        if status == "new":
            synclog.count_new(1)
            synclog.note("note", entry.get("item_id"), not entry.get("error"), title=entry.get("title"),
                         reason=entry.get("error") or "")
        elif status == "error" and not in_library and not known_bad:
            nid = fav.get("note_id")
            synclog.note("note", entry.get("item_id") or (domain.item_id(xhs.SOURCE, nid) if nid else None), False,
                         title=fav.get("title") or entry.get("title"), reason=entry.get("error") or "没抓到",
                         url=entry.get("url") or fav.get("url"))
        elif status == "blocked":
            synclog.error("sync-favorites", entry.get("error") or "号要处理，已停车", entry.get("code") or "")
        # 1011：每篇当场写进同步记录（以前攒到命令结束：进程被结束那趟记成「没有新内容」）
        synclog.flush_progress()
    except Exception as exc:  # noqa: BLE001 - 记录出错不挡同步
        print(f"[synclog] {errtext(exc)}", file=sys.stderr)


def sync_favorites(
    *,
    limit: int = 50,
    origin: str = "cli",
    actor: str = "human",
    verbose: bool = False,
    extract: bool = False,
    deadline: float | None = None,
    mode: str = "auto",
) -> dict[str, Any]:
    """读收藏 → 逐条 ingest（去重）→ `{"favorites": N, "synced": M, "items": [...]}`。

    这是**抓取阶段**（用号）。`extract` 在这里不用——识图/概要由 `run` 在放掉账号锁之后交给 enrich。
    `deadline` 是 time.monotonic() 的时刻：到了就不再开新的抓取，剩下的记 deferred。
    mode（1011）：auto = 平时增量、每周 / 该全量时全量（read_mode）；full = 读全量；snapshot = 不读列表，只按全量名单补抓。
    """
    global _LAST_TOTAL, _LAST_READ, _CURRENT_ACCOUNT
    _LAST_TOTAL = None
    _LAST_READ = {}
    read_label = ""
    note = ""
    login_key: str | None = None
    if mode == "snapshot":
        # 1212：不读收藏列表，按当前号的成员名单 + 永久待办补抓。名单旧了只说明口令可能过期，**不拒绝处理待办**
        snap = load_snapshot()
        full_at = _parse_ts(snap.get("full_at"))
        at_ts = _parse_ts(snap.get("at"))
        snap_at = max((t for t in (full_at, at_ts) if t is not None), default=None)
        cfg = accounts.config()
        owner = snap.get("account") if isinstance(snap.get("account"), dict) else {}
        if owner.get("nickname") or owner.get("user_id"):  # 1026：名单是哪个号读的，就记哪个号收藏的
            _CURRENT_ACCOUNT = {"nickname": owner.get("nickname") or "", "user_id": owner.get("user_id") or ""}
        else:
            _CURRENT_ACCOUNT = {"nickname": cfg.get("sync_account") or cfg.get("nickname") or "",
                                "user_id": cfg.get("user_id") or ""}
        favs = [{**x, "_src": "snapshot"} for x in snap.get("items") or [] if x.get("note_id")]
        read_label = "snapshot"
        login_key = _login_key_quiet()   # 1218：只用来判「抓不到能不能算永久不可获取」，不换名单、不改读法
        if not favs and not snap.get("pending_preserve"):
            note = "还没有收藏名单和待补的收藏，这次没有可按名单补抓的"
            print(f"[sync-favorites] {note}", file=sys.stderr)
            return {"favorites": 0, "synced": 0, "items": [], "read_mode": "snapshot", "note": note,
                    "pending_preserve_count": 0, "list_read": False}
        if snap_at is None or datetime.now().astimezone() - snap_at >= timedelta(days=SNAPSHOT_FRESH_DAYS):
            note = "收藏名单超过 7 天没更新，口令可能过期；待补的照样逐篇补抓（抓不到的留在待办里）"
            print(f"[sync-favorites] {note}", file=sys.stderr)
        print(f"[sync-favorites] 不读收藏列表，按名单"
              + (f"（{snap_at:%m-%d}）" if snap_at else "") + f"和永久待办补抓", file=sys.stderr)
    else:
        login_key = login_partition_key()   # 1213 复核：先认出现在登录的号，再按它自己的分区定读法
        rmode, why = read_mode(force_full=(mode == "full"), account_key=login_key)
        read_label = rmode
        print(f"[sync-favorites] 这次读收藏：{'全量' if rmode == 'full' else '增量（只读最新一段）'}"
              + (f"（{why}）" if why else ""), file=sys.stderr)
    quota = _Quota()
    # 1015 设置页「定时同步 → 每次同步最多收几篇」：0 = 不限（只受每天上限管）
    from ...ai_config import per_run_limit, sync_options as _sync_opts
    per_run = per_run_limit(_sync_opts().get("perRunLimit"))
    run_new = 0
    live = _Live(quota, deadline)
    if read_label != "snapshot":
        live.push("listing", "读收藏列表")
    try:
        if read_label == "full":
            favs = fetch_favorites(limit=0, verbose=verbose)
        elif read_label == "incremental":
            favs = fetch_favorites(limit=0, verbose=verbose, mode="incremental", account_key=login_key)
    except FavoritesLedgerError as exc:
        # Phase 3b：读到的收藏没写进永久待办 → 这一轮立刻停，不接着入库（今晚别再重读：退出 3，原因登记在 sync.favorites）
        return _ledger_payload(exc, list_read=True)
    except FavoritesSoftStop as exc:
        code = getattr(exc, "code", "") or "HIDDEN_WIDGET"
        text = f"{SOFT_STOP_TEXT.get(code, '')}（读取服务：{exc}）" if str(exc) and str(exc) != SOFT_STOP_TEXT.get(code) \
            else SOFT_STOP_TEXT.get(code, str(exc))
        synclog.error("sync-favorites", f"读收藏这次先停了：{text}", code)
        # 不进 items（不是 blocked → 不走退出码 5）；suspicious 让它退出 3、不顶基准，suspicious_code 让问题记录登记成这个码
        out = {"favorites": 0, "synced": 0, "code": code, "list_read": False, "suspicious": text, "suspicious_code": code,
               "items": [], "discovered_count": getattr(exc, "saved_count", 0)}
        if getattr(exc, "partial_save_error", ""):
            out["partial_save_error"] = exc.partial_save_error
            synclog.error("sync-favorites", exc.partial_save_error, FavoritesLedgerError.code)
        return out
    except xhs.NeedsHumanError as exc:
        service = isinstance(exc, xhs.ServiceDownError)
        code = getattr(exc, "code", "")
        synclog.error("sync-favorites", ("刚同步过（收藏与专辑至少间隔 30 分钟），这次跳过" if code == "RATE_LIMITED"
                                         else f"读收藏没成：{exc}"), code)
        # 问题登记在 sync_state.record（_run 拿到这个 payload 就记）：账号类 NEEDS_HUMAN；服务类（含读收藏
        # FAVORITES_FAILED / 超时）TRANSIENT；RATE_LIMITED 只是「刚同步过」，不登记
        out = {
            "favorites": 0,
            "synced": 0,
            "login_account": None if service else "xhs",
            "code": code,
            "list_read": False,
            # 1213：撞限制前读到、已先写进永久待办的条数（没有 = 0）；列表不算读完
            "discovered_count": getattr(exc, "saved_count", 0),
            "items": [{"item_id": None, "status": "blocked", "url": None, "error": str(exc), "code": code}],
        }
        if getattr(exc, "partial_save_error", ""):
            out["partial_save_error"] = exc.partial_save_error   # 1213 复核：停车 + 没存上，两件事都报
            synclog.error("sync-favorites", exc.partial_save_error, FavoritesLedgerError.code)
        restriction = _list_restriction(code, getattr(exc, "hold", None))
        if restriction:
            # 1212：收藏页签上的滑块（读取组件记 scope=favorites）：只是收藏同步暂缓，单篇导入照常——如实说，不说掉登录
            out["restriction"] = restriction
            out["items"][0]["error"] = restriction["text"]
        snap_now = load_snapshot_safe()
        if snap_now is not None:
            out["pending_preserve_count"] = len(snap_now.get("pending_preserve") or {})
        return out

    # 1001（A-4）/ 10-04 F1：只读到一截 / 0 条 / 比上次少一半以上 —— 不能当「同步完成」，但读到的照常处理。
    total = _LAST_TOTAL if _LAST_TOTAL is not None else len(favs)
    last = int(sync_state.load().get("last_favorites") or 0)
    read = dict(_LAST_READ)
    suspicious = "" if mode == "snapshot" else suspicious_reason(total, last, read)
    # 可疑 = 这次不算同步成功：sync_state.record 记 TRANSIENT.FAVORITES_SUSPICIOUS（一条，原因一句），
    # 基准不被这次顶掉（sync_state._update_baseline）；退出码 3 让夜跑今晚不再重读

    # 1026 作者定：没有「登错号」——登哪个号就同步哪个号的收藏，favorited_by 按真实登录的号记。
    # （0927 的「钉号、登错号整批不入库」撤掉。）sync_account 只记「上次同步的是哪个号」，换号不算出错。
    current = _CURRENT_ACCOUNT.get("nickname") or ""
    previous = accounts.config().get("sync_account") or ""
    # 1218：按名单补抓时 _CURRENT_ACCOUNT 是「名单是谁的」（收藏来源），不是现在登录的号——不拿它改写 sync_account
    if current and current != previous and mode != "snapshot":
        accounts.save({"sync_account": current})
        if previous:
            print(f"[sync-favorites] 这次同步的是「{current}」的收藏（上次是「{previous}」）", file=sys.stderr)
    if current:
        try:
            from ... import problems
            problems.resolve("login", code="NEEDS_HUMAN.WRONG_ACCOUNT")
        except Exception:  # noqa: BLE001
            pass
    # 1202：真进收藏页签读回了非空列表（哪怕只读到一截变成 FAVORITES_SUSPICIOUS），说明收藏页签没被验证拦住；
    # 兑现 _collect_paused「下次真读到收藏自动解决」，避免旧的 sync.favorites||CAPTCHA_REQUIRED 一直挂在顶上。
    # snapshot 模式没进收藏页签，不动它。
    if mode != "snapshot" and total > 0:
        try:
            from ... import problems
            if problems.resolve("sync.favorites", code="NEEDS_HUMAN.CAPTCHA_REQUIRED"):
                problems.write_summary()
        except Exception:  # noqa: BLE001
            pass

    listed = len(favs)
    # 1212：处理池 = 读到 / 名单里的 ∪ 永久待办；先逐 ID 看库里有没有，再按「新抓篇数」算 --limit / 每天上限 / 每次上限
    # （已在库的 HIT 不占名额，头部已入库的不会长期挤掉后面的待办）
    favs = _with_pending(favs)
    book = _PendingBook(login_key=login_key)
    failures = _Failures()
    # 抓失败过的（已删 / 仅作者可见）排到最后，别让它们每晚先占掉时间
    favs = sorted(favs, key=lambda f: failures.known(f.get("note_id")))
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 进度条「库里 650/1246」：增量那晚读到的只是最新一段，总数按「这段 + 全量名单其余的」数
    live.count(favs)
    deferred_quota = deferred_budget = deferred_limit = deferred_busy = skipped_failing = held_known_bad = 0
    attempted = 0
    media_incomplete = 0
    busy_stop = False
    busy_error = ""
    busy_unreleased = False
    consecutive = 0
    known_streak = 0
    fetched_any = False
    fetched_new: list[str] = []
    stop_code = ""
    storage_stop = ""          # 1218：整库写不进 / 每日额度记不上：停掉后续新增（已存的照算）
    deferred_storage = 0
    budget_left = (lambda: deadline - _clock()) if deadline is not None else None
    try:
        for i, fav in enumerate(favs):
            accounts.check_stop()
            in_library = _already_archived(fav)
            note_id = fav.get("note_id")
            if in_library:
                book.mark_done(note_id)   # 当前正文已保存（或在回收站里）：出永久待办
            if deadline is not None and _clock() >= deadline:
                if not in_library:
                    deferred_budget += 1
                continue
            known_bad = False
            if not in_library:
                if failures.skip(note_id):
                    skipped_failing += 1
                    continue
                known_bad = failures.known(note_id)
                if known_bad and known_streak >= MAX_KNOWN_BAD_STREAK:
                    held_known_bad += 1  # 已知坏篇今晚已经连着失败 3 篇了：余下的不再开页
                    continue
                if storage_stop or quota.broken:
                    deferred_storage += 1   # 1218：库写不进 / 额度记不上：不再开新的，留在永久待办里
                    continue
                if limit and limit > 0 and attempted >= limit:
                    deferred_limit += 1   # 1212：--limit N = 这次最多新抓 N 篇（库里已有的不算）
                    continue
                if quota.exhausted() or (per_run and run_new >= per_run):
                    deferred_quota += 1   # 1015：每次同步篇数到了也算「额度到了」，下次接着收
                    continue
                wait = _rest_wait() if fetched_any else 0.0
                if deadline is not None and deadline - _clock() - wait < FETCH_RESERVE_SECONDS:
                    deferred_budget += 1  # 剩下的时间装不下这一篇的最坏耗时：不开了，明天继续
                    continue
                nth = live.today_label(quota.count + 1)
                if wait > 0:
                    live.push("resting", f"歇 {wait:.0f} 秒，接着抓{nth}", rest_s=wait)
                _rest(wait, verbose=True)
                live.title = str(fav.get("title") or "").strip() or "（没标题的一篇）"
                if live.started is None:
                    live.started = _clock()
                live.push("fetching", f"{nth} · 《{live.title}》")
                if not quota.reserve(note_id):
                    # 1218 验收退回：开抓前在额度锁里占一个名额——别的任务刚用掉最后一个 / 账本不可用就不开这一篇
                    if quota.held:
                        continue   # 别的任务正在抓这一篇：留在待办里，不算这次的
                    if quota.broken:
                        deferred_storage += 1
                    else:
                        deferred_quota += 1
                    continue
                attempted += 1
            try:
                entry = _sync_one(fav, origin=origin, actor=actor, verbose=verbose, budget_left=budget_left,
                                  online=not in_library)
            except accounts.AccountBusyError as exc:
                if not in_library:
                    quota.release(note_id)
                # 1212：篇间放了锁，或中途账号锁被接管：立刻停手不再开下一篇，没抓的留在永久待办里，如实回退出码 6
                print(f"[sync-favorites] {exc}；余下的留给下次", file=sys.stderr)
                deferred_busy = sum(1 for f in favs[i:] if not _already_archived(f))
                busy_stop = True
                busy_error = str(exc)
                busy_unreleased = _release_unconfirmed(exc)
                synclog.error("sync-favorites", f"同步中途号被别的任务占用：{exc}", "ACCOUNT_BUSY")
                break
            source_id = entry.pop("_source_id", None)
            write_error = entry.pop("_write_error", "")
            attachment_block = entry.pop("_blocked_code", "")
            yielded = entry.pop("_yielded", False)
            if entry.pop("_media_incomplete", False):
                media_incomplete += 1
            if entry.get("status") in ("new", "hit", "trashed") or entry.get("saved"):
                book.mark_done(note_id)
            elif entry.get("status") == "error" and not in_library:
                book.mark_failed(note_id, entry.get("error") or "")
            _log_entry(entry, fav, in_library, known_bad)
            if not in_library:
                fetched_any = True
                status = entry.get("status")
                if entry.get("saved_new"):
                    # 1213 复核：撞限制前这篇正文已存好（新收）——计入新增数和当天额度，再按 blocked 停车
                    quota.add(note_id)
                    run_new += 1
                    fetched_new.append(entry.get("saved_source_id") or note_id)
                if status == "new":
                    quota.add(note_id)   # 占过名额的转正（按收藏里的 note_id 记，和占位同一个键）
                    run_new += 1
                    live.title = str(entry.get("title") or live.title)
                    live.stored()
                    live.push("fetching", f"{live.today_label(quota.count)}已存好 · 《{live.title}》")
                    failures.clear(note_id)
                    consecutive = 0
                    known_streak = 0
                    if source_id:
                        fetched_new.append(source_id)
                    _catalog_tick(run_new)
                if status != "new" and not entry.get("saved_new"):
                    quota.release(note_id)   # 没新存成（失败 / 撞限制 / 原来就在库）：放回占的名额
                if status == "error":
                    failures.add(note_id, entry.get("error") or "")
                    if known_bad:
                        entry["known_bad"] = True  # 以前就抓不到的：照实列出，但不算这次同步「出错」
                        # 已知坏篇（删了/私密）再失败不算「服务出事」的信号，不报警；但连着 3 篇就收手
                        known_streak += 1
                        if known_streak == MAX_KNOWN_BAD_STREAK:
                            print(f"[sync-favorites] 以前抓失败过的收藏连着 {known_streak} 篇还是抓不到，"
                                  "余下的今晚不再试", file=sys.stderr)
                    else:
                        consecutive += 1
                elif status != "blocked":
                    consecutive = 0
                    known_streak = 0
            item_id = entry.get("item_id")
            if item_id:
                if item_id in seen:
                    continue
                seen.add(item_id)
            items.append(entry)
            if attachment_block:
                items.append({"item_id": None, "status": "blocked", "url": entry.get("url"), "code": attachment_block,
                              "login_account": "xhs", "error": f"下附件时账号要处理（{attachment_block}），已停车"})
            if write_error and not storage_stop:
                ok, why = _storage.archive_writable()
                if not ok:
                    storage_stop = why
                elif write_error == "disk_full":
                    storage_stop = "磁盘满了：这篇有文件写不进"
            if quota.broken and not storage_stop:
                ok, why = _storage.archive_writable()
                storage_stop = why if not ok else quota.broken
            if storage_stop and not stop_code:
                stop_code = (quota.broken_code or "QUOTA_UNAVAILABLE") if quota.broken and _storage.archive_writable()[0] \
                    else "VAULT_NOT_WRITABLE"
                print(f"[sync-favorites] {storage_stop}：已存下的照算，后面的先不新增（留在永久待办里）", file=sys.stderr)
            if entry.get("status") == "blocked" or attachment_block:
                break  # 号/服务出事，后面照抓也只是接着失败
            if yielded:
                # Phase 3b：下附件时后台让路被取消（有人在等号）——这一篇已存好，余下的留在永久待办里，整趟先停（退出 6）
                exc = _yielded()
                print(f"[sync-favorites] {exc}；余下的留给下次", file=sys.stderr)
                deferred_busy = sum(1 for f in favs[i + 1:] if not _already_archived(f))
                busy_stop = True
                busy_error = str(exc)
                synclog.error("sync-favorites", f"同步中途让路给等号的任务：{exc}", "ACCOUNT_BUSY")
                break
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                stop_code = "TOO_MANY_FAILURES"
                recent = [x.get("error") or "" for x in items if x.get("status") == "error"][-MAX_CONSECUTIVE_FAILURES:]
                # 连着几篇抓不到但没撞风控 / 掉登录（那些是 blocked，上面已经停车）：TRANSIENT.TOO_MANY_FAILURES，
                # 只记不推，下次同步再来；连续 3 天都这样才升级推一次（sync_state.record 登记）
                print(f"[sync-favorites] 连续 {consecutive} 篇没抓到，先停下。最近的原因：\n"
                      + "\n".join(e[:160] for e in recent), file=sys.stderr)
                # 1213（Astra §2②）：不再因此安排下次全量深滚（旧 1011 mark_full_next 已删）；没抓的留在永久待办里按篇再试
                break
    except (procs.TaskStopped, KeyboardInterrupt):
        stop_code = "CANCELLED"
    finally:
        pending_count = book.save()
    if quota.broken and not stop_code and deferred_storage:
        # 账本一开始就是坏的 / 读不出：一篇新的都没开，也要照实停、登记原因
        stop_code = quota.broken_code or "QUOTA_UNAVAILABLE"
        storage_stop = storage_stop or quota.broken
    failures.save()
    if fetched_any:
        live.title = ""
        live.push("finishing", "收尾")
    if suspicious:
        synclog.error("sync-favorites", suspicious, "FAVORITES_SUSPICIOUS")
    if stop_code in ("VAULT_NOT_WRITABLE", "QUOTA_UNAVAILABLE", "QUOTA_CORRUPT"):
        synclog.error("sync-favorites", f"{storage_stop}；已存下的照算，后面的先不新增", stop_code)
    elif stop_code and stop_code != "CANCELLED":
        synclog.error("sync-favorites", f"连着 {consecutive} 篇没抓到，先停下（下次同步再来）", stop_code)
    out: dict[str, Any] = {"favorites": listed, "synced": len(items), "items": items, "read_mode": read_label,
                           "pool": len(favs), "list_read": read_label != "snapshot",
                           # 1212 诚实进度（sync_state 分开记）：发现几篇 / 正文新存几篇 / 媒体没下全几篇 / 还剩几篇永久待办
                           "discovered_count": (_LAST_TOTAL or 0) if read_label != "snapshot" else 0,
                           "body_saved_count": len(fetched_new), "media_incomplete_count": media_incomplete,
                           # 1218：开页尝试 ≠ 新增篇数（失败、撞限制的也算开过页）
                           "opened_count": attempted}
    if pending_count is not None:
        out["pending_preserve_count"] = pending_count
    if note:
        out["note"] = note
    if total and mode != "snapshot" and not read.get("incremental"):
        out["favorites_total"] = total   # 只有读全量才拿条数当总数 / 基准（增量、按名单补抓都不是总数）
    elif total and mode != "snapshot":
        out["favorites_read"] = total
    out.update(read)  # partial / stop_reason / has_more / expect / scroll：如实带上，旧读取服务没有就不带
    if suspicious:
        out["suspicious"] = suspicious
        out["code"] = "FAVORITES_SUSPICIOUS"
        out["no_reread"] = True
    if stop_code:
        out["code"] = stop_code
    if storage_stop:
        out["error"] = storage_stop
        out["storage_stop"] = storage_stop
    if stop_code == "CANCELLED":
        out["cancelled"] = True
    if busy_stop:
        out["busy_stop"] = True
        out["code"] = out.get("code") or "ACCOUNT_BUSY"
        out["error"] = busy_error
        if busy_unreleased:
            out["released"] = False
    if deferred_quota or deferred_budget or deferred_limit or deferred_busy or busy_stop or deferred_storage:
        out["deferred"] = deferred_quota + deferred_budget + deferred_limit + deferred_busy + deferred_storage
        out["deferred_reason"] = ("storage" if deferred_storage
                                  else "budget" if deferred_budget
                                  else "busy" if busy_stop
                                  else "limit" if deferred_limit and not deferred_quota
                                  else "run_limit" if per_run and run_new >= per_run and not quota.exhausted() else "daily_limit")
        out["daily_limit"] = quota.limit
        if per_run:
            out["run_limit"] = per_run
    if skipped_failing or held_known_bad:
        out["skipped_failing"] = skipped_failing + held_known_bad
    if held_known_bad:
        out["held_known_bad"] = held_known_bad
    if fetched_new:
        out["fetched_new"] = fetched_new
    return out


_CURRENT_ACCOUNT: dict[str, str] = {}
_LAST_TOTAL: int | None = None
_LAST_READ: dict[str, Any] = {}


def tag_account(note_id: str, account: dict[str, str], *, seen_at: str | None = None) -> bool:
    """在对象 meta.json 的 favorited_by 里记下「这篇被哪个号收藏」（去重；失败不影响同步）。"""
    from ... import storage
    key = domain.account_key(account)
    if not key:
        return False
    path = storage.object_dir(xhs.SOURCE, note_id) / "meta.json"
    item_id = domain.item_id(xhs.SOURCE, note_id)
    added = []

    def add(meta):
        tags = [a for a in (meta.get("favorited_by") or []) if isinstance(a, dict)]
        if any(domain.account_key(a) == key for a in tags):
            return
        tags.append({"nickname": account.get("nickname", ""), "user_id": account.get("user_id", ""),
                     "first_seen": seen_at or datetime.now().astimezone().isoformat(timespec="seconds")})
        meta["favorited_by"] = tags
        added.append(True)

    try:
        # 1024：只改 favorited_by，单篇锁里重读再写
        storage.update_json(path, add, lock_name=storage.obj_lock_name(item_id))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, storage.LockBusy) as exc:
        # 1024 返修（复审 meta 低）：这篇被 render / 重抓占着超过 60 秒等情况——这次漏记收藏账号，照实打一行
        print(f"[收藏账号] {item_id} 这次没记上（{errtext(exc)}），下次同步再记", file=sys.stderr)
        return False
    if not added:
        return False
    from ...catalog import mark_dirty  # 1023：收藏账号决定「来源」（ARCH-AUDIT 第 1 批）
    mark_dirty("收藏账号")
    return True


class _Quota:
    """每天最多新抓几篇（插件 data.json 的 sync.dailyNewLimit，缺省 50，最多 200）。计数存 _archive/sync-quota.json，
    插件白天点的同步、夜跑、扩展队列共用这一个额度。

    1218：
    - 按「这次真新存下正文的那一篇」计：`add(note_id)` 同一天同一篇只记一次；没给 note_id 的旧调用照旧 +1。
    - 「今天」每次判断时现取：跨午夜的那一趟，过了 0 点新存的记到新的一天。
    - 计数写不进（库不可写 / 锁一直被占）→ `add` 返回 False、`broken` 写原因：调用方停掉后续自动新增并如实提示。
    1218 独立验收退回：
    - 账本读出来是坏的：**原样留着、不从 0 重计**，broken + broken_code=QUOTA_CORRUPT，停掉自动新增、要人看一眼
      （以前挪成 .bad 再从 0 记，可能当天再放一整天的额度）。
    - 判断「还有没有额度」一律现读文件，并且开抓前先在额度锁里**占一个名额**（reserve）：存成了 add 转正式计数，
      没存成 release 放回；占位的进程已经没了当场作废（1219：reserved_pid 记着是谁占的——以前崩一次，那篇要等 60 分钟才轮得到，
      期间同步只说「没有新入库」），认不出是谁占的 60 分钟作废。两个任务不会都以为自己拿到了最后一个名额。"""

    FILE_FIELDS = ("date", "new", "ids", "reserved", "reserved_pid")
    RESERVE_TTL_S = 60 * 60

    def __init__(self):
        from ...ai_config import sync_options
        from ... import storage
        self.limit = int(sync_options()["dailyNewLimit"])
        self.path = storage.archive_root() / "sync-quota.json"
        self.broken = ""
        self.broken_code = ""
        self._day = ""
        self._count = 0
        self._ids: list[str] = []
        self._mine: set[str] = set()   # 这个任务自己占的名额：只放回自己的
        self._pids: dict[str, Any] = {}   # 占位 → 占它的进程号（随每次现读更新）
        self.held = ""                  # 上一次 reserve 没占到，是因为这篇正被别的任务占着
        self._load()

    @staticmethod
    def _today() -> str:
        from datetime import date
        return date.today().isoformat()

    @property
    def today(self) -> str:
        return self._today()

    def _read(self) -> dict[str, Any]:
        from ... import storage
        try:
            data = storage.read_json(self.path)
        except FileNotFoundError:
            return {}
        except ValueError:
            self.broken = (f"每日额度记录读不出（{self.path.name} 坏了，原样留着没动）：先停掉自动新增；"
                           "改好它，或删掉它（删掉后今天的计数从 0 重新算：已入库的不会重抓，只是今天可能比上限多收一些）")
            self.broken_code = "QUOTA_CORRUPT"
            return {}
        except OSError as exc:
            self.broken = f"每日额度记录读不出：{errtext(exc)}"
            self.broken_code = "QUOTA_UNAVAILABLE"
            return {}
        if not isinstance(data, dict):
            self.broken = f"每日额度记录不是正常格式（{self.path.name} 原样留着没动）：先停掉自动新增"
            self.broken_code = "QUOTA_CORRUPT"
            return {}
        return data

    def _state(self, data: dict[str, Any], today: str) -> tuple[list[str], int, dict[str, str]]:
        """(今天已记的 ids, 今天已用的数, 还有效的占位 {note_id: 占位时刻})。"""
        if data.get("date") != today:
            return [], 0, {}
        ids = [str(x) for x in data.get("ids") or [] if x]
        count = max(int(data.get("new", 0) or 0), len(ids))
        now = time.time()
        live = {}
        pids = data.get("reserved_pid")
        self._pids = {str(k): v for k, v in pids.items()} if isinstance(pids, dict) else {}
        for nid, at in (data.get("reserved") or {}).items():
            if self._pids.get(str(nid)) and _storage.pid_state(self._pids[str(nid)]) == "dead":
                continue
            try:
                ts = datetime.fromisoformat(str(at)).timestamp()
            except ValueError:
                continue
            if now - ts < self.RESERVE_TTL_S and nid not in ids:
                live[str(nid)] = str(at)
        return ids, count, live

    def _load(self) -> None:
        data = self._read()
        today = self._today()
        self._day = today
        self._ids, self._count, _ = self._state(data, today)

    @property
    def count(self) -> int:
        self._load()   # 现读：别的任务刚记的也算上
        return self._count

    def exhausted(self) -> bool:
        if self.broken:
            return True
        data = self._read()
        if self.broken:
            return True
        _, count, reserved = self._state(data, self._today())
        return self.limit > 0 and count + len(reserved) >= self.limit

    def _write(self, today: str, ids: list[str], count: int, reserved: dict[str, str]) -> None:
        from ... import storage
        storage.write_json(self.path, {"date": today, "new": count, "ids": ids, "reserved": reserved,
                                       "reserved_pid": {k: v for k, v in self._pids.items() if k in reserved}})

    def reserve(self, note_id: str) -> bool:
        """开抓一篇新的之前先占一个名额。占到 = True；额度满了 / 账本不可用 = False（broken 写着原因）。"""
        from ... import storage
        nid = str(note_id or "")
        self.held = ""
        if self.broken:
            return False
        try:
            with storage.file_lock("sync-quota", wait_s=30):
                data = self._read()
                if self.broken:
                    return False
                today = self._today()
                ids, count, reserved = self._state(data, today)
                if nid and nid in ids:
                    return True   # 今天已记过：再抓也不会多记
                if nid and nid in reserved:
                    if nid in self._mine:
                        return True
                    # 1218 复验退回：别的任务正占着这一篇——不重复占、也不许以后替它放回；这篇先跳过
                    self.held = nid
                    return False
                if self.limit > 0 and count + len(reserved) >= self.limit:
                    return False
                if nid:
                    reserved[nid] = datetime.now().astimezone().isoformat(timespec="seconds")
                    self._pids[nid] = os.getpid()
                    self._write(today, ids, count, reserved)
                    self._mine.add(nid)
                return True
        except (OSError, ValueError, storage.LockBusy) as exc:
            self.broken = f"每日额度记录写不进：{errtext(exc)}"
            self.broken_code = self.broken_code or "QUOTA_UNAVAILABLE"
            return False

    def release(self, note_id: str) -> None:
        """这篇没新存成（失败 / 原来就在库 / 撞限制）：放回占的名额。失败不抛（占位 60 分钟后自己作废）。"""
        from ... import storage
        nid = str(note_id or "")
        if not nid or self.broken or nid not in self._mine:
            return   # 不是自己占的（别的任务的 / 本来就没占）不动
        self._mine.discard(nid)
        try:
            with storage.file_lock("sync-quota", wait_s=30):
                data = self._read()
                if self.broken:
                    return
                today = self._today()
                ids, count, reserved = self._state(data, today)
                if reserved.pop(nid, None) is not None:
                    self._write(today, ids, count, reserved)
        except (OSError, ValueError, storage.LockBusy):
            pass

    def add(self, note_id: str | None = None) -> bool:
        """记一篇新存下的正文（占过名额的转正）。返回 False = 没记上（self.broken 写着原因），调用方停后续自动新增。"""
        from ... import storage
        nid = str(note_id or "")
        try:
            # CONVENTIONS §6.4：几个入口共用这一个计数，读改写在锁里（以文件里的数为准）
            with storage.file_lock("sync-quota", wait_s=30):
                data = self._read()
                if self.broken:
                    return False
                today = self._today()
                ids, count, reserved = self._state(data, today)
                reserved.pop(nid, None)
                self._mine.discard(nid)
                if nid and nid in ids:
                    self._day, self._ids, self._count = today, ids, count
                    self._write(today, ids, count, reserved)
                    return True   # 同一天同一篇已记过：不重复计
                count += 1
                if nid:
                    ids.append(nid)
                self._write(today, ids, count, reserved)
                self._day, self._ids, self._count = today, ids, count
                return True
        except (OSError, ValueError, storage.LockBusy) as exc:
            self.broken = f"每日额度记录写不进：{errtext(exc)}"
            self.broken_code = self.broken_code or "QUOTA_UNAVAILABLE"
            return False


class _Failures:
    """抓失败过的收藏：`_archive/sync-failures.json` = {note_id: {count, last, error}}。"""

    def __init__(self):
        from ... import storage
        self.path = storage.archive_root() / "sync-failures.json"
        try:
            data = storage.read_json(self.path)
        except (OSError, ValueError):
            data = {}
        self.data: dict[str, dict[str, Any]] = data if isinstance(data, dict) else {}
        self.dirty = False

    def known(self, note_id) -> bool:
        return bool(note_id) and note_id in self.data

    def skip(self, note_id) -> bool:
        rec = self.data.get(note_id or "")
        if not rec or int(rec.get("count") or 0) < FAILED_NOTE_SKIP_AFTER:
            return False
        try:
            last = datetime.fromisoformat(str(rec.get("last")))
        except ValueError:
            return False
        return datetime.now().astimezone() - last < timedelta(days=FAILED_NOTE_RETRY_DAYS)

    def add(self, note_id, error: str) -> None:
        if not note_id:
            return
        rec = self.data.get(note_id) or {}
        self.data[note_id] = {"count": int(rec.get("count") or 0) + 1, "error": error[:200],
                              "last": datetime.now().astimezone().isoformat(timespec="seconds")}
        self.dirty = True

    def clear(self, note_id) -> None:
        if note_id and self.data.pop(note_id, None) is not None:
            self.dirty = True

    def save(self) -> None:
        from ... import storage
        if not self.dirty:
            return
        try:
            storage.write_json(self.path, self.data)
        except OSError:
            pass


def _already_archived(fav: dict[str, Any]) -> bool:
    """正文已保存（或在回收站里、已屏蔽同步）= 不用联网、可以出永久待办。规则只有一份：storage.lookup → domain.settled
    （1212 修复轮 A1：以前「索引有行就算」，当前 RAW 正文缺了也先 mark_done，预算到了直接在 finally 销账）。
    名单来自读取组件，没有 note_id 的条目当「不在库」交给后面报错。"""
    from ... import index as index_mod
    from ... import storage
    nid = fav.get("note_id")
    if not nid:
        return False
    conn = index_mod.connect()
    try:
        return domain.settled(storage.lookup(conn, xhs.SOURCE, str(nid)))
    finally:
        conn.close()


def _exit_code(payload: dict[str, Any]) -> int:
    if payload.get("busy_stop") or payload.get("code") == "ACCOUNT_BUSY":
        print(f"sync-favorites: {payload.get('error') or '账号被其他任务占用，已停下，余下下次继续'}", file=sys.stderr)
        return EXIT_ACCOUNT_BUSY
    items = payload.get("items") or []
    blocked = [x for x in items if x.get("status") == "blocked"]
    if blocked and all(x.get("code") == "RATE_LIMITED" for x in blocked):
        print(f"sync-favorites: {payload['paused']}" if payload.get("paused")
              else "sync-favorites: 刚同步过（收藏与专辑至少间隔 30 分钟），这次跳过，稍后再试", file=sys.stderr)
        return EXIT_PARTIAL
    if blocked and all(x.get("code") == "XHS_RATE_LIMITED" for x in blocked):
        # 1015：限频冷却中——照旧退出 5（夜跑据此今晚不再开页、交给 captcha-recover 等冷却到点），但不是要人处理
        print("sync-favorites: 小红书限频冷却中（不是封号，不用处理），这次没开页；冷却到点自动再试", file=sys.stderr)
        return EXIT_NEEDS_HUMAN
    if blocked:
        print("sync-favorites: 要人处理（登录态/风控/服务挂了），已停车并报警", file=sys.stderr)
        return EXIT_NEEDS_HUMAN
    if payload.get("restriction"):
        # 1212：收藏页签限制还在（scope=favorites）：没读列表，按名单 / 永久待办补抓照常——退出 3（今晚不再碰收藏页签），
        # 不是 5（单篇、补评论、附件这些不受收藏限制管）
        print(f"sync-favorites: {payload['restriction'].get('text')}", file=sys.stderr)
        return EXIT_PARTIAL
    if payload.get("suspicious") or payload.get("partial"):
        # 10-04 F1：只读到一截 / 条数可疑 = 退出 3（不是 1）：夜跑「exit 1 等 25 分钟再读一次」不会触发，
        # 也不另登记「sync-favorites 步骤出错」——原因已经在 sync.favorites 那一条里（同一件事只报一条）
        print(f"sync-favorites: {payload.get('suspicious') or '列表未读全'}", file=sys.stderr)
        return EXIT_PARTIAL
    if payload.get("code") in ("VAULT_NOT_WRITABLE", "QUOTA_UNAVAILABLE", "QUOTA_CORRUPT"):
        print(f"sync-favorites: {payload.get('storage_stop') or '收藏库写不进'}；已存下的照算，后面的留到下次",
              file=sys.stderr)
        return EXIT_ERROR
    if payload.get("code") == "TOO_MANY_FAILURES":
        print("sync-favorites: 连续几篇都没抓到，已停批并报警", file=sys.stderr)
        return EXIT_ERROR
    # 已知坏篇（以前就抓不到：已删 / 仅作者可见）再失败不算出错，不然每晚都报一次「同步出错」
    if any(item.get("status") == "error" and not item.get("known_bad") for item in items):
        print("sync-favorites: 有收藏没归档成功，详见 JSON 里的 error 字段", file=sys.stderr)
        return EXIT_ERROR
    if payload.get("deferred_reason") == "budget":
        print(f"sync-favorites: 今天先到这，剩 {payload.get('deferred')} 篇明天继续", file=sys.stderr)
    return EXIT_OK


def _list_restriction(code: str, hold: Any) -> dict[str, Any] | None:
    """读收藏列表被拦的那条限制是不是只管收藏页签（契约 §2.1：收藏 / 专辑页签上的滑块 = scope=favorites）。
    必须有真实收藏页签证据（scope=favorites 或 tab/want_tab=fav/collect）；范围不明（裸 CAPTCHA_REQUIRED 无 hold）
    按全局处理（宁可停，不硬猜分域）。"""
    h = hold if isinstance(hold, dict) else {}
    scope = str(h.get("scope") or "")
    cause = str(h.get("code") or code or "")
    tabs = (str(h.get("tab") or ""), str(h.get("want_tab") or ""))
    if scope == "favorites" or (not scope and cause == "CAPTCHA_REQUIRED" and code in ("CAPTCHA_REQUIRED", "RISK_HOLD")
                                and any(t in ("fav", "collect") for t in tabs)):
        out = {"scope": "favorites", "code": cause or "CAPTCHA_REQUIRED", "text": sync_state.FAVORITES_RESTRICTED_TEXT}
        if h.get("since"):
            out["since"] = h["since"]
        return out
    return None


def _collect_paused(why: str) -> tuple[int, dict[str, Any]]:
    """今天读收藏列表的次数够了（或账本读不出来）：这次不读列表。状态照「这次没读」记（不冲掉之前的状态、不改上次成功）。"""
    print(f"[sync-favorites] {why}", file=sys.stderr)
    payload = {"favorites": 0, "synced": 0, "code": "RATE_LIMITED", "paused": why, "message": why, "notice_kind": "warn",
               "list_read": False,
               "items": [{"item_id": None, "status": "blocked", "url": None, "error": why, "code": "RATE_LIMITED"}]}
    synclog.error("sync-favorites", why, "RATE_LIMITED")
    if not sync_state.running_elsewhere():
        sync_state.record("finished", payload=payload)
    return _exit_code(payload), payload


def _blocked_payload(exc: "accounts.ReaderError") -> dict[str, Any]:
    hcode = accounts.RATE_LIMIT_CODE if exc.code == accounts.RATE_LIMIT_CODE else "RISK_HOLD"
    if hcode == accounts.RATE_LIMIT_CODE:
        text = exc.detail or accounts.SOLUTIONS[hcode][1]  # 1015：限频冷却中，一页不开，不要人处理
    else:
        text = f"{accounts.SOLUTIONS['RISK_HOLD'][1]}（{exc.detail}）：{accounts.SOLUTIONS['RISK_HOLD'][2]}"
    return {"favorites": 0, "synced": 0, "login_account": "xhs", "code": hcode, "list_read": False,
            "items": [{"item_id": None, "status": "blocked", "url": None, "error": text, "code": hcode,
                       "hold": getattr(exc, "hold", None)}]}


def _ledger_payload(exc: Exception, *, list_read: bool = False) -> dict[str, Any]:
    """收藏名单 / 永久待办读不出或写不进：这一轮不入库。按「可疑、今晚别重读」那一类收（退出 3，登记在 sync.favorites）。"""
    text = errtext(exc)
    print(f"[sync-favorites] {text}", file=sys.stderr)
    synclog.error("sync-favorites", text, FavoritesLedgerError.code)
    return {"favorites": 0, "synced": 0, "items": [], "code": FavoritesLedgerError.code, "suspicious": text,
            "suspicious_code": FavoritesLedgerError.code, "no_reread": True, "list_read": list_read,
            "discovered_count": 0, "ledger_error": True}


def _outdated_payload(exc: "accounts.ReaderError") -> dict[str, Any]:
    """无人值守时读取组件不是契约 v2：一页不开，整趟停（退出 5，夜跑据此今晚不再跑碰号步骤）。"""
    text = f"{exc}（{exc.detail}）" if exc.detail else str(exc)
    return {"favorites": 0, "synced": 0, "code": exc.code, "list_read": False,
            "items": [{"item_id": None, "status": "blocked", "url": None, "error": text, "code": exc.code}]}


def _run(args) -> tuple[int, dict[str, Any]]:
    global _LOCK_WAIT_S
    from ... import enrich as enrich_mod
    from ... import storage

    budget = float(getattr(args, "budget_min", 0) or 0)
    manual_cap = budget <= 0 and str(os.environ.get(synclog.ENV_TRIGGER) or "") == "manual"
    if manual_cap:
        budget = MANUAL_BUDGET_MIN
    deadline = _clock() + budget * 60 if budget > 0 else None
    wait_s = float(getattr(args, "wait_lock_min", 10) or 0) * 60
    _LOCK_WAIT_S = wait_s
    if not os.environ.get(synclog.ENV_RUN):
        synclog.begin(own=True)
    try:
        with storage.file_lock(RUN_LOCK, wait_s=wait_s, owner=_OWNER):
            code, payload = _fetch_locked(args, deadline, wait_s)
    except (accounts.AccountBusyError, storage.LockBusy) as exc:
        return _busy(exc)

    # ④ --extract：对本次新收的补识图 + 概要（不碰号，受剩余预算约束；没给预算时最多 30 分钟，剩下的夜里补）
    new = payload.get("fetched_new") or []
    if getattr(args, "extract", False) and new and not payload.get("cancelled"):
        # 1218：AI 加工之前先把目录刷一次（只在目录真脏了时重建），新存的正文和封面卡片马上能在目录里点开看；
        # 识图 / 概要跑完收尾时再刷一次，补上概要。以前要等这些全跑完才看得到新卡
        _catalog_refresh_now()
        left = (deadline - _clock()) if deadline is not None and not manual_cap else ENRICH_DEFAULT_BUDGET_MIN * 60
        print(f"抓取完成，给本次新收的 {len(new)} 篇补识图和概要", file=sys.stderr)
        try:
            result = enrich_mod.enrich_items([(xhs.SOURCE, sid) for sid in new], llm=True,
                                             deadline=time.monotonic() + max(0.0, left))
        except Exception as exc:  # noqa: BLE001 - 补概要出错不该把整次同步记成失败
            result = {"error": errtext(exc)}
        payload["enrich"] = result
        payload["derived"] = _derived_facts(len(new), result)
    return code, payload


def _derived_facts(total: int, result: dict[str, Any]) -> dict[str, Any]:
    """1212 修复轮 B10：正文抓取结算之后的派生处理（新收的识图 + 概要）单独一份事实，不改正文的结果和退出码。
    {step, total, done, failed, pending, complete, error?}；pending = 没做完留给夜里 / 下次的（预算到了延期 + 接口连着出事没轮到）。
    手动同步的最终消息和首装（setup/pipeline 读结果 JSON 的 derived）都用这一份。"""
    done = len(result.get("done") or [])
    failed = len(result.get("failed") or [])
    if result.get("error"):
        done = failed = 0
    out: dict[str, Any] = {"step": "enrich", "total": total, "done": done, "failed": failed,
                           "pending": max(0, total - done - failed)}
    if result.get("error"):
        out["error"] = str(result["error"])[:300]
    out["complete"] = not out["failed"] and not out["pending"] and not out.get("error")
    return out


def _derived_text(d: dict[str, Any] | None) -> str:
    """派生处理没做完 / 失败时补在手动同步结束消息后面的一句；全做完 = ''。"""
    if not d or d.get("complete"):
        return ""
    if d.get("error"):
        return f"；新收的 {d['total']} 篇识图和概要这次没做成（{d['error'][:80]}），夜里 / 下次同步再补"
    parts = []
    if d.get("failed"):
        parts.append(f"{d['failed']} 篇没做成")
    if d.get("pending"):
        parts.append(f"{d['pending']} 篇还没做（留给夜里 / 下次同步）")
    return f"；新收的识图和概要：{'、'.join(parts)}"



def _release_unconfirmed(exc) -> bool:
    """占号的是「上一次任务释放未确认」的围栏（accounts.check_release_fence / recover_turns 抛的），不是别的任务在用号。"""
    return isinstance(exc, accounts.AccountBusyError) and exc.holder.get("owner") == "unconfirmed_release"


def _busy(exc):
    text = str(exc) if isinstance(exc, accounts.AccountBusyError) else "上一趟收藏同步还没结束"
    synclog.error("sync-favorites", text, "ACCOUNT_BUSY")
    out = {"favorites": 0, "synced": 0, "items": [], "code": "ACCOUNT_BUSY", "error": text, "list_read": False}
    if _release_unconfirmed(exc):
        # 1212 集成：围栏无论是开跑前就在、还是开跑后才出现（别的进程叫停没确认释放 / recover_turns 收遗留操作），
        # 都在这里如实说释放未确认（end_reason=release_unconfirmed），不说「正在执行其他账号任务」。CLI 不再另做预检
        out["released"] = False
    return EXIT_ACCOUNT_BUSY, out


def _fetch_locked(args, deadline, wait_s):
    """准入、早退和终态都属于这次运行。只在释放运行锁后补概要。"""
    from_snapshot = bool(getattr(args, "from_snapshot", False))

    # ⓪ Phase 3b（GPT P1-6）：没人看着时，读取组件必须是契约 v2（开浏览器前记账、按 id 安全取消）——旧版就一页不开
    try:
        accounts.require_v2_reader()
    except accounts.ReaderError as exc:
        payload = _outdated_payload(exc)
        synclog.error("sync-favorites", payload["items"][0]["error"], exc.code)
        if not sync_state.running_elsewhere():
            sync_state.record("finished", payload=payload)
        return _exit_code(payload), payload

    # ⓪b 收藏名单 / 永久待办读不出（权限 / 损坏）：一篇都不入库（不然写回时会把待办抹掉），原文件不动
    try:
        _load_raw()
    except FavoritesLedgerError as exc:
        payload = _ledger_payload(exc)
        if not sync_state.running_elsewhere():
            sync_state.record("finished", payload=payload)
        return _exit_code(payload), payload

    # ① 全局限制（读取组件的 scope=global / 掉登录 / 风控跳页 / 限频冷却）：一页都不开（B-3）。
    # 1212：只读事实，绝不自动解除再重发（契约 §6）
    try:
        _admission("general")
    except accounts.ReaderError as exc:
        payload = _blocked_payload(exc)
        text = payload["items"][0]["error"]
        synclog.error("sync-favorites", text, payload["code"])
        if not sync_state.running_elsewhere():
            sync_state.record("finished", payload=payload)  # 顺带登记 NEEDS_HUMAN.RISK_HOLD（login）
        else:
            from ... import problems
            problems.report_blocked("sync.favorites", payload["code"], text)
        return _exit_code(payload), payload

    # ①b 1212：收藏页签限制（scope=favorites，读收藏 / 专辑时弹的滑块）：不读列表；按名单 + 永久待办逐篇补抓照常
    # （单篇正文不受收藏限制管，契约 §2.1）。以前这里是从用号日志里反推的 collect_pause / 静默等待，已删。
    restriction = None
    if not from_snapshot:
        try:
            _admission("favorites")
        except accounts.ReaderError as exc:
            restriction = _list_restriction(exc.code, getattr(exc, "hold", None))
            if restriction is None:   # 不是只管收藏页签的：当全局处理（宁可停）
                payload = _blocked_payload(exc)
                synclog.error("sync-favorites", payload["items"][0]["error"], payload["code"])
                if not sync_state.running_elsewhere():
                    sync_state.record("finished", payload=payload)
                return _exit_code(payload), payload
            print(f"[sync-favorites] {restriction['text']}：这次不读收藏列表，只按名单和永久待办补抓", file=sys.stderr)
    if not from_snapshot and restriction is None:
        cap = read_cap_reason()
        if cap:
            return _collect_paused(cap)

    with accounts.account_session(_OWNER, wait_s=wait_s, polite=(_priority() == "background")):
        pass
    sync_state.record("running", message="正在同步收藏")
    synclog.fetch_started()
    try:
        payload = sync_favorites(
            limit=getattr(args, "limit", 50),
            origin=getattr(args, "origin", "cli"),
            actor=getattr(args, "actor", "human"),
            verbose=getattr(args, "verbose", False),
            deadline=deadline,
            mode=("snapshot" if from_snapshot or restriction is not None
                  else "full" if getattr(args, "full", False) else "auto"),
        )
    except accounts.AccountBusyError as exc:
        code, busy = _busy(exc)
        sync_state.record("finished", payload=busy)
        return code, busy
    except (procs.TaskStopped, KeyboardInterrupt):
        payload = {"items": [], "list_read": False, "cancelled": True}
    except FavoritesLedgerError as exc:
        payload = _ledger_payload(exc)
    except Exception:
        sync_state.record("failed", message="同步未完成，请打开账号 / 同步查看详情并重试")
        raise
    try:
        accounts.check_stop()
    except procs.TaskStopped:
        payload["cancelled"] = True
    if payload.get("cancelled"):
        payload.update(code="CANCELLED", message="已取消，已入库的不受影响")
        sync_state.record("failed", code="CANCELLED", message=payload["message"], payload=payload)
        return EXIT_ERROR, payload
    if restriction is not None:
        payload.update(restriction=restriction, list_read=False)
        synclog.error("sync-favorites", restriction["text"], restriction["code"])
    if (not from_snapshot and not restriction and payload.get("list_read") is False
            and not payload.get("code") and not payload.get("busy_stop") and not payload.get("items")):
        payload.update(suspicious="未读到收藏列表", code="FAVORITES_SUSPICIOUS")
    if payload.get("busy_stop"):
        sync_state.record("failed", payload=payload, code="ACCOUNT_BUSY",
                          message=payload.get("error") or "同步中途账号被其他任务接管，余下待下次继续")
    else:
        sync_state.record("finished", payload=payload)
    return _exit_code(payload), payload


def run(args) -> int:
    with contextlib.redirect_stdout(sys.stderr):  # stdout 只留最后那一个 JSON
        try:
            code, payload = _run(args)
        finally:
            # 1023：同步完成、失败、中途抛错都让目录跟上（以前只有夜跑 / 手动刷新才重建 → 「今日新增」筛不到）
            from ...catalog import ensure_fresh
            ensure_fresh(wait_s=60)
    items = payload.get('items') or []
    new = len(payload.get('fetched_new') or [])
    blocked = [item for item in items if item.get('status') == 'blocked']
    reason = sync_state.end_reason(payload, code)
    if payload.get("cancelled"):
        message = payload["message"]
    elif blocked and all(item.get('code') == 'RATE_LIMITED' for item in blocked):
        message = payload.get('paused') or '刚同步过（收藏与专辑至少间隔 30 分钟），这次跳过'
    elif code == EXIT_PARTIAL and payload.get('restriction'):
        message = payload['restriction'].get('text') + (f'；按名单补抓新收 {new} 篇' if new else '')
    elif payload.get("ledger_error"):
        message = payload["suspicious"]
    elif code == EXIT_PARTIAL and not payload.get("list_read"):
        message = "未读到收藏列表：" + str(payload.get("suspicious") or payload.get("code") or "原因见同步记录")
    elif code == EXIT_PARTIAL:
        message = f'这次只读到一部分收藏：读到的已入库（新收 {new} 篇），原因见同步记录'
    elif code == EXIT_NEEDS_HUMAN:
        message = (blocked[0].get('error') if blocked else payload.get('error')) or '账号需要处理，见问题列表'
    elif code == EXIT_ACCOUNT_BUSY and payload.get("released") is False:
        message = accounts.RELEASE_MESSAGE
    elif code == EXIT_ACCOUNT_BUSY:
        message = '正在执行其他账号任务，完成后再点，或在底部状态栏停止'
    elif code == EXIT_ERROR:
        failed = sum(item.get('status') == 'error' for item in items)
        message = f'{failed} 篇没归档成功，其余已入库（原因见同步记录）'
    else:
        if not payload.get("list_read"):
            message = f"未读收藏列表，按名单补抓新收 {new} 篇"
        else:
            message = f"同步完成：新收 {new} 篇" if new else "已读收藏列表，本次没有新入库"
        if payload.get('deferred'):
            message += f'，还剩 {payload["deferred"]} 篇明天继续'
    # 1212 修复轮 B10：正文成功照旧说成功；派生处理（识图 / 概要）没做完 / 失败的另外如实补一句（事实在 payload["derived"]）
    message += _derived_text(payload.get("derived"))
    payload.update(end_reason=reason, exit=code, snapshot_only=payload.get("read_mode") == "snapshot",
                   trigger=synclog.default_trigger(), action="sync-favorites")
    print(message, file=sys.stderr)
    result = read_mod.outcome(payload, ok=code == EXIT_OK, message=message)
    synclog.command_result(result)
    read_mod.dump_json(result)
    return code
