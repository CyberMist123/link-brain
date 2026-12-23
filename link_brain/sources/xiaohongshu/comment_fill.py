"""评论补齐（1009 Owner）：设置里「评论楼层」选 N = 前 N 楼的评论、每楼全部楼中楼都要抓全。

作者的规则（10-09 晚）：
- 楼数 = 至少抓到这么多。调小不删已抓的（续读一律并集合并，删掉的评论也留着）；调大 = 旧笔记自动排进后台续读，补到新楼数。
- 同步读不完的自动续读直到补齐，不靠用户手点；缺口 > 0 的每晚都续；连着几次补不上才进问题面板，照实说原因。
- 碰号照旧：读取服务的熔断 / 开页间隔 / 账号锁一样不少。撞验证就停，这一趟结束（不再停下干等）。

缺口按**存下来的评论**现算（不靠读取组件当时报的 comment_load）：前 N 楼里「原站显示的回复数 > 存下的回复数」就是缺口。
10-08 以前入库的笔记没有 comment_load，以前的续读只认 comment_load 里的缺口，这批（10-09 实查 195 篇、5863 条）永远排不上——这就是漏的根因。

两种续读：
- expand：只展开前 N 楼里有缺口的那几楼（读取组件 expand_floors），其它楼不点；
- floors：存下的楼不到 N、原帖可能还有 → 按 N 楼重读一次（逐楼展开），再和旧的并集合并。

每篇的续读进度记在对象级 `derived/comments-fill.json`（可变状态；RAW 版本照旧不可变）。
1212 S6（astra-design §3.4）：补评论只有**有界执行**——夜跑那一步、用户显式「现在补」（`--detach --budget-min M`）都在预算内
做完就退出，不再有常驻 / 跨天 worker、不猜夜跑日志让路、不自己再拉起 worker；待办跨天，进程不跨天。
单实例，状态写 `_archive/comments-fill-status.json`（插件状态栏读它）。
"""

from __future__ import annotations
from ...errtext import errtext

import contextlib
import json
import os
import random
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta

from pathlib import Path
from typing import Any, Callable

from ... import domain, storage
from . import adapter as xhs

FLOOR_MIN = 10
LEGACY_TARGET_FLOORS = 10  # 1213：没记过「按几楼读」的旧笔记（升级前默认 10）按 10 楼算后台缺口
FLOOR_ALL = 100_000         # 「全部」= 不设楼数上限（1017：以前 2000，8636 条评论的帖只读到 2007 楼就当读完了）
# 1212（蓝图 §5.6）：后台续读一次只给读取组件 60 秒评论预算（保守、可调），请求超时比它多 90 秒；
# 用户手动点的「抓全部评论 / 再试一次」照旧给 MANUAL_FILL_BUDGET_S。
FILL_BUDGET_S = int(os.environ.get("LWA_FILL_BUDGET_S") or 60)
MANUAL_FILL_BUDGET_S = 480
FILL_GAP_MIN = 45           # 同一篇两次开页至少隔这么久（0926 实测：同一篇 20 分钟开 5 次会被软限流，评论返回空）；1015 起设置里可调慢（见 fill_gap_min）
# 1016：连续补评论跑满 WORK_MIN 分钟强制歇 REST_MIN 分钟（10-10 连跑 2.5 小时撞过滑块）。
# 1212 S6：补评论一趟最长 RUN_BUDGET_MAX_MIN 分钟，用不上它了；crawl（交替抓取）还按它排班
WORK_MIN = int(os.environ.get("LWA_WORK_MIN") or 60)
REST_MIN = int(os.environ.get("LWA_REST_MIN") or 30)
# 1206：篇间默认休息与 comments-fill.cmd 对齐为 180–420 秒（3–7 分钟），防止插件 --detach 漏传环境变量退回 60–180 秒
DEFAULT_FETCH_REST = "180,420"
NO_PROGRESS_LIMIT = 3       # 连着这么多次续读都没多拿到 → 不再自动续，进问题面板（照实说原因）
# 1126：只展开某几楼（expand）时，连着这么多次开了页、缺口一条没少（不管停因是不是「预算到 / 被取消」）也算补不上。
# 11-25 那篇 1916 条评论的热帖：要补的 3 楼早排到很深，每次滚 7 分钟、翻 700 多楼、预算到点 cancelled——停因在 NOT_A_REAL_TRY 里，
# no_progress 永远不涨，一小时一趟开了一整天。只有读取组件自己没点（楼中楼闸 / 限频 / 风控）的不算。
FRUITLESS_LIMIT = 3
NOT_OUR_TRY = {"sub_paused", "throttled", "risk"}
# 1126：同一篇 24 小时内后台最多开这么多次（以前只有「隔 45 分钟」，一天能开二十几次）。手动「再试一次」不受管。
# 1212：后台同一篇每天最多开 1 次（保守初值，LWA_FILL_OPENS_PER_DAY 可调；以前 3 次）
DAILY_OPENS_PER_NOTE = int(os.environ.get("LWA_FILL_OPENS_PER_DAY") or 1)
# 1202：前 N 楼缺口超过这么多条的超大热帖（多半是测试抓全文用的）不进后台自动队列，只在手动「抓全部评论」/ --only 时补（0 = 不限）。
AUTO_SKIP_MISSING = int(os.environ.get("LWA_FILL_MAX_MISSING") or 300)
SETTLED_REASONS = ("count_mismatch",)   # 读取组件说「展开到底了，原站显示的数比能看到的多（删除 / 折叠）」：读多少次都一样，不算缺口
STATE_NAME = "comments-fill.json"
STATUS_NAME = "comments-fill-status.json"
LOCK_NAME = "comments-fill"
STEP = "comments.fill"
CODE_INCOMPLETE = "PERMANENT.COMMENTS_INCOMPLETE"
HEARTBEAT_S = 60
STALE_MIN = 15              # 状态心跳这么久没动 = 补跑已经停了（pid 可能被复用）。1028 审查 B2：fill_one 全程有心跳线程
                            # 每 HEARTBEAT_S 秒刷一次（含撞验证歇 5 分钟、重试、等锁），所以能收回 15；插件状态栏用同一个数
# 1212 S6：一趟补评论的时间预算。没给 --budget-min（旧的 --until-done、直接命令行）按 RUN_BUDGET_MIN；给了也不超过
# RUN_BUDGET_MAX_MIN（夜跑 40 分钟工作预算、45 分钟外限）。预算到了就退出，剩下的留给下一次明确的执行。
RUN_BUDGET_MIN = 40
RUN_BUDGET_MAX_MIN = 45
ENV_DETACHED = "LWA_FILL_DETACHED"   # spawn_worker 拉起的那一个后台进程（没人看着）：只影响撞验证怎么提示，不影响礼让和预算
CATALOG_EVERY = 25          # 每补齐这么多篇重建一次目录（卡片上的评论数跟上）
SURVEY_EVERY_S = 600        # 1028（审查 #8）：全库 survey 最多这么久重算一次；补过一篇才立刻重算


def fill_reserve_s() -> float:
    """夜跑那一步（有预算）剩多少秒以内就不再开新的一篇：一篇最长 FILL_BUDGET_S + 90 秒请求超时 + 开页间隔。
    （1212：「撞验证歇 5 分钟自动解除再重发」已删，不用再给它留时间。）"""
    return FILL_BUDGET_S + 150


# 1206 软风控兜底（1212 起只看本进程这一趟，不再从用号日志反推）：小红书有时不弹滑块，而是每篇都回「当前笔记暂时无法浏览」
# 或空壳。连着 SOFT_FAIL_STREAK 次失败、涉及 ≥ SOFT_FAIL_ITEMS 篇不同笔记（服务断连不算）→ 这一趟停下（1212 S6：不再原地歇 6 小时）。
SOFT_FAIL_STREAK = 5
SOFT_FAIL_ITEMS = 3
# 1218（作者批 R3，评审改过的版本）：连着多篇不同笔记读不成 → 批量补评论这一类任务歇 6 小时，跨进程记住（写在状态文件
# comments-fill-status.json 的 soft_fail_until）。只管批量补评论（夜跑那一步 / 设置页「现在补」）：点名单篇（--only、
# 笔记页「抓全部评论」）、收藏同步、导入都不受它管；不改读取组件的账号限制，也不把原因不明的失败说成风控。
# 6 小时是工程上的保守取舍，不是平台给的安全间隔。到点不自动起任务，等下一次正常调度或她再点。
SOFT_FAIL_PAUSE = timedelta(hours=6)


def soft_fail_until(now: datetime | None = None) -> datetime | None:
    """批量补评论还在「连续读取失败后的暂停」里吗：在 → 暂停到的时刻；没有 / 已到点 → None。只读状态文件。"""
    try:
        st = storage.read_json(status_path())
    except (OSError, ValueError):
        return None
    until = _parse(st.get("soft_fail_until")) if isinstance(st, dict) else None
    return until if until and until > (now or _now()) else None


def soft_fail_text(until: datetime) -> str:
    day = "今天" if until.date() == _now().date() else "明天" if until.date() == (_now() + timedelta(days=1)).date() \
        else f"{until:%m-%d}"
    return f"连续多篇读取失败，为保护账号，{day} {until:%H:%M} 后可继续。已保存的内容不受影响"

# 缺口原因 → 人话（可见页 / 状态 / 问题面板）
REASON_CN = {
    "old_reader": "以前只存了每楼前几条回复",
    "not_expanded": "这楼当时没展开",
    "gone": "这楼在原帖里已经找不到了（删了或被折叠）",
}


# --------------------------------------------------------------------------
# 楼数设置
# --------------------------------------------------------------------------


def floor_target(value: Any = None) -> int:
    """不给 value = 设置里的自动楼数（ai_config.comment_floors：只认 10 / 20 / 50，默认 20）；
    给了 = 她显式点名的楼数（手动 --only / 抓评论）：10–50，"all" = FLOOR_ALL（手动全量不受自动上限）。"""
    from ... import ai_config
    if value is None:
        try:
            return int(ai_config.sync_options()["commentFloors"])
        except Exception:  # noqa: BLE001 - 设置坏了也照常补（按默认楼数）
            return ai_config.COMMENT_FLOORS_DEFAULT
    if value == "all":
        return FLOOR_ALL
    try:
        return max(FLOOR_MIN, min(int(value), ai_config.COMMENT_FLOORS_MAX))
    except (TypeError, ValueError):
        return ai_config.COMMENT_FLOORS_DEFAULT


def note_floors(state: dict[str, Any] | None, setting: int | None = None) -> int:
    """这一篇后台按几楼算缺口（1213 她定：改设置只影响之后的读取）= 这篇上次实际按几楼读的（recorded_floors）。
    复核：不再取 min(它, 现在的设置)——设置怎么改（调低再调高）都不改变旧任务的资格，不重新放出 / 收回旧缺口；
    这篇真被读到（新入库 / 补评论）时按 max(它, 现在的设置) 读并记下。已存的评论一条不删。setting 只为老调用方保留。"""
    del setting
    return recorded_floors(state)


def recorded_floors(state: dict[str, Any] | None) -> int:
    """这篇上次实际按几楼读的（state.target_floors；没记过的旧笔记按 LEGACY_TARGET_FLOORS）。可见页的完整度按它算。"""
    return _int((state or {}).get("target_floors")) or LEGACY_TARGET_FLOORS


def remember_read_floors(source_key: str, source_id: str, floors: int, *, only_if_missing: bool = False) -> None:
    """这篇刚按 floors 楼被自动读过（新入库 / 后台补评论）：记下，之后后台按它算缺口。"""
    state = load_state(source_key, source_id)
    if only_if_missing and state.get("target_floors"):
        return
    state["target_floors"] = int(floors)
    save_state(source_key, source_id, state)


def fill_gap_min() -> int:
    """补评论节奏（1015 设置页「定时同步 → 补评论节奏」）：同一篇两次开页至少隔几分钟，只能比 FILL_GAP_MIN 慢。读不到设置按 FILL_GAP_MIN。"""
    try:
        from ...ai_config import sync_options
        return max(FILL_GAP_MIN, int(sync_options().get("commentFillGap") or FILL_GAP_MIN))
    except Exception:  # noqa: BLE001 - 设置坏了按默认节奏
        return FILL_GAP_MIN


def floors_label(floors: int) -> str:
    return "全部楼层" if floors >= FLOOR_ALL else f"前 {floors} 楼"


# --------------------------------------------------------------------------
# 缺口模型（纯函数）
# --------------------------------------------------------------------------


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def reason_text(reason: str) -> str:
    from . import adapter as xhs
    return REASON_CN.get(reason) or xhs.REPLY_GAP_CN.get(reason) or "没读全"


def may_have_more_floors(source: dict[str, Any]) -> bool:
    """原帖还可能有没存下来的一级评论（楼）吗：读取组件 / MCP 明说读到底了、或评论总数对得上，就没有。"""
    cap = source.get("capture") or {}
    cl = cap.get("comment_load") or {}
    comments = source.get("comments") or []
    cc = ((source.get("note") or {}).get("engagement") or {}).get("comment_count")
    if not comments and isinstance(cc, int) and cc > 0 and not cap.get("comments_complete") is True \
            and str(cl.get("stop_reason") or "") != "end":
        # 1218：一楼都没存下、原帖却显示有评论——多半是首屏评论区没等到就交了（页面状态里 hasMore 缺省成 false），
        # 不能当「读完了」；补一次楼数，真到底了那次会记 floors_done，不会反复开
        return True
    if cl.get("has_more") is False or cap.get("comments_complete") is True:
        return False
    declared = len(comments) + sum(_int(c.get("sub_comment_count")) for c in comments)
    if isinstance(cc, int) and cc <= declared:
        return False
    return True


def scope(source: dict[str, Any], floors: int, state: dict[str, Any] | None = None) -> dict[str, Any]:
    """前 floors 楼的缺口：gaps（要续读的楼）、settled（读多少次都一样的：原站多显示 / 楼已删）、missing（gaps 合计）、
    more_floors（存下的楼不到 floors、原帖可能还有）。"""
    state = state or {}
    comments = source.get("comments") or []
    cl = (source.get("capture") or {}).get("comment_load") or {}
    reasons = {str(g.get("comment_id")): str(g.get("reason") or "") for g in cl.get("gaps") or [] if g.get("comment_id")}
    gone = set(str(x) for x in state.get("gone_floors") or [])
    gaps, settled = [], []
    for idx, c in enumerate(comments[:floors], start=1):
        shown, have = _int(c.get("sub_comment_count")), len(c.get("sub_comments") or [])
        if shown <= have:
            continue
        cid = str(c.get("comment_id") or "")
        reason = "gone" if cid in gone else (reasons.get(cid) or ("old_reader" if not cl else "not_expanded"))
        g = {"comment_id": cid, "floor": idx, "shown": shown, "loaded": have, "missing": shown - have, "reason": reason}
        (settled if reason in SETTLED_REASONS or reason == "gone" or not cid else gaps).append(g)
    more = (len(comments) < floors and may_have_more_floors(source)
            and _int(state.get("floors_done")) < floors)
    return {"floors": floors, "stored": len(comments), "gaps": gaps, "settled": settled,
            "missing": sum(g["missing"] for g in gaps), "more_floors": bool(more)}


# 1017：续展一趟只管这么宽的一段楼（读取组件从这段的前一楼接着翻，几秒就到；不然从第 1 楼往下找，8 分钟只到 ~500 楼）
EXPAND_WINDOW = 150


def plan_fill(sc: dict[str, Any]) -> tuple[str | None, list[str]]:
    """这一篇这次怎么续：('floors', []) 按楼数重读 / ('expand', [comment_id…]) 只展开缺口楼 /
    ('media', []) 评论没缺口、只有媒体没下成（sc["media_gaps"]，由 media_gaps 算好放进来）/ (None, []) 不用续。
    expand 一趟只取从最前一个缺口楼起 EXPAND_WINDOW 楼内的缺口（expand_window 给出从哪楼接着翻）。
    有评论缺口时走评论续读（它也会顺带重下没下成的媒体）；只有媒体缺口时先不开页直接重下（fill_one）。"""
    if sc["more_floors"]:
        return "floors", []
    if sc["gaps"]:
        first = min(g["floor"] for g in sc["gaps"])
        window = [g for g in sc["gaps"] if g["floor"] < first + EXPAND_WINDOW]
        return "expand", [g["comment_id"] for g in sorted(window, key=lambda g: -g["missing"])]
    if sc.get("media_gaps"):
        return "media", []
    return None, []


def expand_window_resume(source: dict[str, Any], targets: list[str]) -> str | None:
    """续展深处的楼（1017）：从目标里最靠前那楼的前一楼接着翻一级评论（"前一楼 id:楼序"），目标楼在前 FLOORS_RESUME_MIN 楼内就不跳。"""
    want = set(str(t) for t in targets)
    comments = source.get("comments") or []
    idx = next((i for i, c in enumerate(comments) if str(c.get("comment_id") or "") in want), None)
    if idx is None or idx < FLOORS_RESUME_MIN:
        return None
    prev = str(comments[idx - 1].get("comment_id") or "")
    return f"{prev}:{idx}" if prev else None


# --------------------------------------------------------------------------
# 1017 断点续展 + 楼中楼额度
# --------------------------------------------------------------------------
# 网页版每次打开，楼中楼都只带第 1 条；以前每次续读都从头点，一小时 30 次额度（约 300 条）永远够不着之后的回复
# （「缺 53 → 53」「缺 213 → 213」原地打转）。现在把每楼存下的最后一条回复当游标交给读取组件，它点之前把页面里
# 这楼的游标改过去，站点就从那里接着往后拉（读取组件 reader-10 起认 expand_resume，老组件忽略即从头展开）。

SUB_LIMIT_MAX = 150  # 1029 作者：120 测过没撞墙，试 120–150；和读取组件 sub_budget.go 的 subLimitMax 一起改
SUB_PER_HOUR = 6  # 读取组件楼中楼闸：每小时最多点几次「展开回复」（XHS_SUB_PER_HOUR，同 reader 1212 起的默认 6）


def _reply_time(s: dict[str, Any]) -> datetime | None:
    return _parse(s.get("created_at"))


def resume_points(source: dict[str, Any], targets: list[str]) -> list[str]:
    """要续的楼各自从哪接着展开："comment_id:最后一条回复 id:已存条数"。游标取发得最晚的那条
    （站点按时间正序给回复；首屏那条置顶回复可能排在最前、时间却晚，不能拿列表最后一个硬算）。存不到 2 条的不续（从头点就行）。"""
    want = set(str(t) for t in targets)
    out = []
    for c in source.get("comments") or []:
        cid = str(c.get("comment_id") or "")
        subs = [s for s in c.get("sub_comments") or [] if s.get("comment_id")]
        if cid not in want or len(subs) < 2:
            continue
        stamped = [(t, i, s) for i, s in enumerate(subs) if (t := _reply_time(s))]
        last = max(stamped, key=lambda x: (x[0], x[1]))[2] if stamped else subs[-1]
        out.append(f"{cid}:{last['comment_id']}:{len(subs)}")
    return out


FLOORS_RESUME_MIN = 30  # 存下不到这么多楼就从头滚（一趟就能滚完，没必要续）


def floors_resume_point(source: dict[str, Any], state: dict[str, Any] | None = None) -> str | None:
    """一级评论接着翻的断点 "最后一楼游标:已存楼数"（1017）：热门帖一趟 8 分钟只滚得到 ~500 楼，每次从第 1 楼滚起永远到不了底。
    原帖已经读到底、存的楼太少、上次续翻没多拿到（resume_floors_stale）就不续。"""
    cap = source.get("capture") or {}
    # 1017：游标以续读状态里记的「读到最深的那个」为准——每次开页的 capture 游标会被只读前几十楼的续展冲掉
    cursor = str((state or {}).get("floors_cursor") or cap.get("comments_cursor") or "")
    n = len(source.get("comments") or [])
    if not cursor or n < FLOORS_RESUME_MIN or (cap.get("comment_load") or {}).get("has_more") is False:
        return None
    if (state or {}).get("resume_floors_stale"):
        return None
    return f"{cursor}:{n}"


GONE_MIGRATION = "gone-floors-1017"


def forget_unproven_gone() -> int:
    """1017 一次性：以前「没滚到就记成删了」的 gone_floors 全部作废（没法分辨哪些是真删的；真删的下次滚到底会重新认出来）。"""
    marker = storage.link_brain_home() / f"migrated-{GONE_MIGRATION}"
    if marker.exists():
        return 0
    n = 0
    for source_key, source_id in _objects():
        state = load_state(source_key, source_id)
        if state.get("gone_floors"):
            state.pop("gone_floors", None)
            save_state(source_key, source_id, state)
            n += 1
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(n), encoding="utf-8")
    return n


def deepest_cursor(comments: list[dict[str, Any]], *cursors: Any) -> str:
    """几个一级评论游标里，在存档楼序里最靠后的那个（游标 = 那一页最后一楼的 id；认不出的排最前）。"""
    pos = {str(c.get("comment_id") or ""): i for i, c in enumerate(comments)}
    cands = [str(c) for c in cursors if c]
    return max(cands, key=lambda c: pos.get(c, -1)) if cands else ""


REPLIES_PER_CLICK = 5  # 站点每点一次「展开回复」大约给几条（num=10，实测多半 5 条）


def fill_plan(source: dict[str, Any], state: dict[str, Any] | None = None, floors: int | None = None) -> dict[str, Any]:
    """1018 作者：一级评论拉完之后，把要展开的楼列成计划——哪些楼、各缺多少、预计点几次、要多久。读全了的楼不在里面（不碰）。"""
    floors = floors or FLOOR_ALL
    sc = scope(source, floors, state or {})
    comments = (source.get("comments") or [])[:floors]
    gaps = sorted(sc["gaps"], key=lambda g: g["floor"])
    clicks = sum(-(-g["missing"] // REPLIES_PER_CLICK) for g in gaps)
    per_hour = _per_hour()
    return {"floors": len(comments), "floors_more": sc["more_floors"],
            "complete": len(comments) - len(gaps) - len(sc["settled"]), "settled": len(sc["settled"]),
            "need_expand": len(gaps), "missing": sc["missing"], "clicks": clicks,
            "hours": round(clicks / per_hour, 1), "per_hour": per_hour,
            "next": [{"floor": g["floor"], "missing": g["missing"], "shown": g["shown"]} for g in gaps[:10]]}


def _per_hour() -> int:
    """楼中楼每小时额度（和 sub_quota 同一套来源）。"""
    try:
        per_hour = max(1, int(os.environ.get("XHS_SUB_PER_HOUR") or SUB_PER_HOUR))
    except ValueError:
        per_hour = SUB_PER_HOUR
    try:
        from . import accounts
        v = int(json.loads((accounts.profile_dir() / "sub-per-hour.json").read_text(encoding="utf-8")).get("per_hour") or 0)
        if v > 0:
            per_hour = min(v, SUB_LIMIT_MAX)
    except Exception:  # noqa: BLE001
        pass
    return per_hour


def sub_cooldown(now: datetime | None = None) -> datetime | None:
    """读取器的楼中楼冷却；正文读取和账号登录不受影响。"""
    from . import accounts
    try:
        data = json.loads((accounts.profile_dir() / "sub-comments-hold.json").read_text(encoding="utf-8"))
        until = _parse(data.get("until"))
    except (OSError, ValueError, TypeError):
        return None
    return until if until and until > (now or _now()) else None


SUB_PAUSE_PER_STRIKE = timedelta(hours=24)   # 读取组件 sub_budget.subPauseAfterStrike：每次限频楼中楼暂停 24 小时 × 次数
RATE_STRIKE_WINDOW = timedelta(hours=24)     # 读取组件 rateLimitStrikeWindow：两次限频隔这么久以内算连续
SUB_PAUSE_AFTER_RISK = timedelta(hours=12)   # 1101 读取组件 subPauseAfterRisk：撞过验证 / 风控（掉登录除外）之后楼中楼歇这么久


def _profile_json(name: str) -> dict[str, Any]:
    try:
        from . import accounts
        data = json.loads((accounts.profile_dir() / name).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 文件没有 / 坏了 = 没有这条
        return {}


def sub_gate_closed(now: datetime | None = None) -> tuple[str, datetime | None]:
    """读取组件的楼中楼闸现在是不是因为「熔断 / 冷却自查」「撞风控后歇 12 小时」或「限频后暂停」关着（Go sub_budget.subGateWhy，
    1028 审查 A6：以前 Python 只看每小时点击数，限频后 24–72 小时里把只展开楼中楼的篇一篇篇白开）。
    返回 (原因, 大概几点会开)；('', None) = 不因这两条关。只读 profile 目录里的文件，不碰号。"""
    now = now or _now()
    from . import accounts
    holds = [h for h in accounts.hold_file_entries() if accounts.restriction_scope(h) in ("global", "comments")]
    for hold in holds:
        if not hold.get("code"):
            continue
        if accounts.is_rate_limited(hold):
            until = accounts.rate_limit_until(hold)
            return ("读取服务在限频冷却 / 到点自探中，楼中楼不点", until if until and until > now else None)
        if hold.get("until"):
            until = accounts.rate_limit_until(hold)
            if until and until <= now:
                continue
        return (f"读取服务在限制中（{hold.get('code')}），楼中楼不点", None)
    last = _profile_json("last-risk.json")   # 1101：熔断解除（人点了处理）也不清这一笔
    at = _parse(last.get("at"))
    if at and last.get("code") and last.get("code") != "NOT_LOGGED_IN" and now < at + SUB_PAUSE_AFTER_RISK:
        until = at + SUB_PAUSE_AFTER_RISK
        return (f"{at:%m-%d %H:%M} 撞过验证 / 风控，楼中楼歇到 {until:%m-%d %H:%M}", until)
    strikes = _profile_json("rate-limit-strikes.json")
    n = _int(strikes.get("strikes"))
    last = _parse(strikes.get("last"))
    if n > 0 and last and now - last <= RATE_STRIKE_WINDOW:
        until = last + n * SUB_PAUSE_PER_STRIKE
        if now < until:
            return (f"24 小时内被限频 {n} 次，楼中楼暂停到 {until:%m-%d %H:%M}", until)
    return "", None


def sub_quota(now: datetime | None = None) -> tuple[int, datetime | None]:
    """楼中楼这一小时还能点几次 + 最早哪一刻空出一次（读读取组件落盘的 sub-expand.json，只读；读不到按满额）。
    读取器的楼中楼冷却（sub-comments-hold.json）里直接 0；1028（A6）：闸因熔断 / 限频后暂停关着时也直接 0（和读取组件 subGateWhy 同一口径）。"""
    until = sub_cooldown(now)
    if until:
        return 0, until
    per_hour = _per_hour()
    why, until = sub_gate_closed(now)
    if why:
        return 0, until
    try:
        from . import accounts
        data = json.loads((accounts.profile_dir() / "sub-expand.json").read_text(encoding="utf-8"))
        clicks = sorted(t for t in (_parse(x) for x in data.get("clicks") or []) if t)
    except Exception:  # noqa: BLE001 - 文件没有 / 坏了：按满额（真闸在读取组件里）
        return per_hour, None
    now = now or _now()
    recent = [t for t in clicks if now - t < timedelta(hours=1)]
    left = max(0, per_hour - len(recent))
    return left, (recent[0] + timedelta(hours=1) if recent and not left else None)


# --------------------------------------------------------------------------
# 每篇的续读状态（derived/comments-fill.json）
# --------------------------------------------------------------------------


def state_path(source_key: str, source_id: str) -> Path:
    return storage.derived_dir(source_key, source_id) / STATE_NAME


def load_state(source_key: str, source_id: str) -> dict[str, Any]:
    try:
        data = storage.read_json(state_path(source_key, source_id))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(source_key: str, source_id: str, state: dict[str, Any]) -> None:
    try:
        with storage.write_back(source_key, source_id):
            storage.write_json(state_path(source_key, source_id), state)
    except storage.ObjectGone:
        return


def _parse(ts: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.astimezone()


def _now() -> datetime:
    return datetime.now().astimezone()


def last_open(source: dict[str, Any], state: dict[str, Any]) -> datetime | None:
    """上次开这一篇的时刻：续读记录和这一版抓取时刻取较晚的（老 comment_load 里的 fill_last_at 也算）。"""
    cap = source.get("capture") or {}
    stamps = [_parse(state.get("last_at")), _parse(cap.get("captured_at")),
              _parse((cap.get("comment_load") or {}).get("fill_last_at"))]
    sid = source.get("source_id")
    if sid:
        # 1011：用户在验证窗口里刚开过这篇——同一篇照旧隔 45 分钟再开（别让补抓紧跟着验证窗口）
        from . import restricted
        stamps.append(_parse(restricted.load(sid).get("verified_at")))
    stamps = [s for s in stamps if s]
    return max(stamps) if stamps else None


# 1016（作者：已放弃的不要放弃）：补不上的不再永久停，按 3 / 7 / 14 天慢慢再试一次（之后每 14 天一次）。
STUCK_RETRY_DAYS = (3, 7, 14)

# 1016：这些停因说明这次根本没真去点（楼中楼闸关着 / 预算 / 限频 / 风控停下），不算「续读没多拿到」。
# 1017：not_expanded = 这楼这次没点（楼中楼闸关在它滚出来之前，没来得及标 sub_paused），也不算
NOT_A_REAL_TRY = {"sub_paused", "not_reached", "budget", "throttled", "risk", "cancelled", "not_expanded"}


def stuck_retry_due(state: dict[str, Any], now: datetime | None = None) -> bool:
    """补不上的那篇到没到下一次慢速重试的时候。"""
    at = _parse(state.get("stuck_at"))
    if at is None:
        return False  # 不知道哪天停的：按刚停算（不至于每轮都开）
    rounds = _int(state.get("stuck_rounds"))
    days = STUCK_RETRY_DAYS[min(rounds, len(STUCK_RETRY_DAYS) - 1)]
    return (now or _now()) - at >= timedelta(days=days)


def is_skipped(state: dict[str, Any]) -> bool:
    """1029 作者：这篇不补了（撞过风控的那篇）——后台补评论永远跳过，手动「现在抓全部评论」照跑。`comments <id> --unskip` 撤回。"""
    return bool(state.get("skip"))


def set_skip(item_id: str, on: bool, reason: str = "") -> dict[str, Any]:
    """只改本地续读状态（不碰号）。"""
    source_key, source_id = item_id.split("-", 1)
    source_key = {"xhs": "xiaohongshu"}.get(source_key, source_key)
    state = load_state(source_key, source_id)
    if on:
        state.update(skip=True, skip_at=_now().isoformat(timespec="seconds"), skip_reason=reason or "你说不补了")
    else:
        for k in ("skip", "skip_at", "skip_reason"):
            state.pop(k, None)
    save_state(source_key, source_id, state)
    return {"item_id": item_id, "skip": bool(on), "reason": state.get("skip_reason", "")}


def is_stuck(state: dict[str, Any], floors: int) -> bool:
    """连着几次补不上、已进问题面板：同一个楼数下先不自动续，到了慢速重试的日子（stuck_retry_due）再试一次。"""
    return (bool(state.get("stuck")) and _int(state.get("stuck_floors") or floors) >= floors
            and not stuck_retry_due(state))


# --------------------------------------------------------------------------
# 全库扫描
# --------------------------------------------------------------------------


def _objects() -> list[tuple[str, str]]:
    from ... import index as index_mod
    conn = index_mod.connect()
    try:
        rows = index_mod.live_objects(conn, "o.source, o.source_id")   # D：排除删除中 / 已删
    finally:
        conn.close()
    return [(r["source"], r["source_id"]) for r in rows]


def current_source(source_key: str, source_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    meta = storage.read_json(storage.object_dir(source_key, source_id) / "meta.json")
    source = storage.read_json(storage.raw_dir(source_key, source_id, meta["current_version"]) / "source.json")
    return meta, source


# 1018 作者：指定帖子（--only）的开页节奏「20 分钟最多 2 次」——上一趟结束隔 ONLY_GAP_MIN 分钟再开，且 20 分钟内已开过 2 次就等
ONLY_GAP_MIN = 10
ONLY_WINDOW_MIN, ONLY_MAX_OPENS = 20, 2


def page_opens_within(state: dict[str, Any], minutes: int, now: datetime | None = None) -> list[datetime]:
    """这一篇最近 minutes 分钟内**真开过页**的时刻（纯媒体自愈不开页直接重下的那几次不算）。"""
    now = now or _now()
    ats = [_parse(h.get("at")) for h in state.get("history") or [] if h.get("mode") != "media" or h.get("opened")]
    return sorted(t for t in ats if t and now - t < timedelta(minutes=minutes))


def opens_within(state: dict[str, Any], minutes: int, now: datetime | None = None) -> list[datetime]:
    """这一篇最近 minutes 分钟内开过页的时刻（按续读历史，从早到晚）。"""
    now = now or _now()
    ats = [t for t in (_parse(h.get("at")) for h in state.get("history") or []) if t]
    return sorted(t for t in ats if now - t < timedelta(minutes=minutes))


NEW_FAVORITE_DAYS = 7   # 1218：入库 7 天内的算「新收藏」，它们的一级楼缺口排最前


def _fill_priority(now: datetime):
    cutoff = (now - timedelta(days=NEW_FAVORITE_DAYS)).isoformat(timespec="seconds")

    def key(e: dict[str, Any]):
        new = bool(e.get("archived_at")) and str(e["archived_at"]) >= cutoff
        if e.get("mode") == "floors":
            tier = 0 if new else 1
            # 一级楼：新的先（入库时间倒序），同时刻按 item_id 稳定
            return (tier, 0, _neg_iso(e.get("archived_at")), e["attempts"], e["item_id"])
        return (2, e["missing"] if e["missing"] else 1_000_000, "", e["attempts"], e["item_id"])

    return key


def _neg_iso(at: Any) -> str:
    """ISO 时间倒序排的键：逐字符取反（同长度的 ISO 串可比）。"""
    s = str(at or "")
    return "".join(chr(0x10FFFF - ord(ch)) for ch in s) if s else "\U0010ffff"


def survey(floors: int | None = None, now: datetime | None = None, gap_min: int | None = None,
           window: tuple[int, int] | None = None, max_missing: int | None = None, per_note: bool = True,
           manual: bool = False) -> dict[str, Any]:
    """全库还有哪些篇要续：ready（现在就能续，缺得少的在前）/ cooling（同一篇 45 分钟内刚开过）/ stuck（进了问题面板）/
    restricted（1011：网页版要验证才能看，等用户点「打开验证」，不再自动开页）/ giant（1202：缺口超过 max_missing 的热帖，后台跳过）。
    gap_min / window（1018，--only 用）：同一篇隔几分钟再开、(分钟, 最多几次) 窗口内开页次数上限；max_missing=0 不跳过热帖。
    per_note（1213）：后台按每篇自己的楼数算缺口（note_floors：改设置不把旧收藏排进队列）；--only 传 False，按点名的楼数。
    manual（1213 复核）：她点名发起的（--only）——「这篇不补了」和网页版受限不挡她，按她给的楼数算、排进 ready
    （fill_one manual 自己处理受限：搜新口令再开一次）；后台队列照旧跳过这两类。"""
    per_note = per_note and not manual
    from . import restricted as restricted_mod
    floors = floors or floor_target()
    now = now or _now()
    gap = gap_min or fill_gap_min()
    cap_missing = AUTO_SKIP_MISSING if max_missing is None else max(0, int(max_missing))
    from ...ai_config import sync_options
    opts = sync_options()
    ready, cooling, stuck, restricted, giant, media = [], [], [], [], [], []
    missing = 0
    for source_key, source_id in _objects():
        if source_key != "xiaohongshu":
            continue
        try:
            meta, source = current_source(source_key, source_id)
        except (OSError, ValueError, KeyError):
            continue
        state = load_state(source_key, source_id)
        if is_skipped(state) and not manual:
            continue
        target = note_floors(state, floors) if per_note else floors
        sc = scope(source, target, state)
        mode, targets = plan_fill(sc)
        if mode is None:
            # 1212（审计 P1-3）：评论齐了、只有媒体没下成 / 文件不见了的，也排进来（fill_one 先不开页直接重下）
            sc["media_gaps"] = media_gaps(source_key, source_id, meta, opts)
            mode, targets = plan_fill(sc)
        if mode is None:
            continue
        entry = {"source": source_key, "source_id": source_id, "item_id": domain.item_id(source_key, source_id),
                 "title": (source.get("note") or {}).get("title") or meta.get("title") or "",
                 "mode": mode, "targets": targets, "missing": sc["missing"], "more_floors": sc["more_floors"],
                 "attempts": _int(state.get("attempts")), "archived_at": str(meta.get("first_archived_at") or "")}
        if mode == "media":
            entry["media"] = len(sc["media_gaps"])
        if is_stuck(state, target):
            stuck.append(entry)
            continue
        if mode == "media":
            # 1212：纯媒体缺口单独一桶——不算「还有评论要补」（pending / missing 不含它），到点了顺手自愈一次，
            # 冷却中就不列（后台补跑绝不为它干等：原站删了的图永远下不成，不能让补跑不收敛）。
            # 网页版要不要验证不挡它（先直接重下 CDN、不开页；要开页拿新地址时 fill_one 再看）
            last = last_open(source, state)
            if not (last and now - last < timedelta(minutes=gap)):
                media.append(entry)
            continue
        if restricted_mod.is_restricted(source_id) and not manual:
            restricted.append(entry)
            continue
        if cap_missing > 0 and sc["missing"] > cap_missing:
            giant.append(entry)
            continue
        missing += sc["missing"]
        last = last_open(source, state)
        recent = opens_within(state, window[0], now) if window else []
        # 1213：她点名的单篇（--only，传了 window）只受她定的「20 分钟最多 2 次」节奏管，不受后台的每天开页上限挡
        today = opens_within(state, 24 * 60, now) if DAILY_OPENS_PER_NOTE > 0 and not window else []
        cap_at = today[-DAILY_OPENS_PER_NOTE] + timedelta(hours=24) if len(today) >= DAILY_OPENS_PER_NOTE > 0 else None
        if last and now - last < timedelta(minutes=gap):
            at = last + timedelta(minutes=gap)
            entry["eligible_at"] = max(at, cap_at or at).isoformat(timespec="seconds")   # 两条都管着：照晚的说
            cooling.append(entry)
        elif cap_at:
            entry["eligible_at"] = cap_at.isoformat(timespec="seconds")
            cooling.append(entry)
        elif window and len(recent) >= window[1]:
            entry["eligible_at"] = (recent[-window[1]] + timedelta(minutes=window[0])).isoformat(timespec="seconds")
            cooling.append(entry)
        else:
            ready.append(entry)
    # 1218 作者定的顺序：新收藏的前 N 楼（一级评论）→ 积压的一级评论 → 楼中楼。以前只按「缺得少的先」，
    # 一级楼没读够的（missing 记 0）反而排在最后，新收藏的楼数缺口要等旧帖的回复全补完才轮得到。
    # 同一档里：一级楼新的在前；楼中楼照 1202 缺得少的在前（小缺口几分钟一篇先清完）
    ready.sort(key=_fill_priority(now))
    cooling.sort(key=lambda e: e["eligible_at"])
    media.sort(key=lambda e: (e["attempts"], e["item_id"]))
    return {"floors": floors, "ready": ready, "cooling": cooling, "stuck": stuck, "restricted": restricted,
            "giant": giant, "media": media, "missing": missing, "pending": len(ready) + len(cooling)}


# --------------------------------------------------------------------------
# 续读一篇
# --------------------------------------------------------------------------


def _note_url(source_id: str, source: dict[str, Any], token: str | None = None) -> str:
    if token is None:
        from . import restricted
        # 1011：用标题搜到 / 验证窗口里拿到的新口令优先（网页版限制过的笔记，旧口令多半就是打不开的那个）
        token = restricted.best_token(source_id, (source.get("note") or {}).get("xsec_token") or "")
    return f"https://www.xiaohongshu.com/explore/{source_id}?xsec_token={token}"


def fill_one(item_id: str, *, floors: int | None = None, verbose: bool = False, budget_s: int | None = None,
             manual: bool = False, progress=None) -> dict[str, Any]:
    """续读一篇：按 plan_fill 选 expand / floors，抓完和旧的并集合并（新 RAW 版本只在真多拿到东西时才写），
    记续读状态，补齐了消问题、连着补不上进问题面板，最后重渲染可见页。碰号：调用方要拿着账号锁。

    manual=True（用户点的「再试一次 / 现在抓全部评论」）：不看 45 分钟间隔、不看「已放弃」，照跑一次。"""
    from ... import render as render_mod, ingest as ingest_mod, index as index_mod, problems
    read_floors = floors or floor_target()
    if budget_s is None:
        budget_s = MANUAL_FILL_BUDGET_S if manual else FILL_BUDGET_S
    conn = index_mod.connect()
    try:
        row = index_mod.get_object(conn, item_id)
    finally:
        conn.close()
    if not row:
        raise FileNotFoundError(f"没有归档过: {item_id}")
    source_key, source_id = row["source"], row["source_id"]
    meta, source = current_source(source_key, source_id)
    state = load_state(source_key, source_id)
    before_view = view_for_render(source, state)
    # 1213：后台先按这篇自己的楼数判有没有缺口（改设置不让没缺口的旧收藏开页）；真要开页了就按现在的设置读，读完记下
    floors = read_floors if manual else note_floors(state, read_floors)
    sc = scope(source, floors, state)
    mode, targets = plan_fill(sc)
    capped = False
    if not manual and mode in ("floors", "expand") and read_floors != floors:
        # 二次复核：排队资格按这篇记下的楼数；真要开页时，实际请求的楼数服从现在的设置（50 → 10 后就按 10 读），已存的照并集保留
        capped = read_floors < floors
        floors = read_floors
        sc = scope(source, floors, state)
        mode, targets = plan_fill(sc)
    if mode is None and capped:
        # 调低后，现在的楼数内没有要补的：不开页、不标补齐、不改它记下的楼数和完整度
        return {"item_id": item_id, "note_id": source_id, "floors": floors, "mode": None, "filled": False,
                "missing_before": sc["missing"], "missing_after": sc["missing"], "version": meta["current_version"],
                "reason": f"按现在的楼数设置（{floors_label(floors)}）没有要补的", "refreshed_unchanged": True,
                "opened": False}
    if mode is None:
        # 1212（审计 P1-3）：评论没缺口时看纯媒体缺口（没下成 / 文件不见了的图、视频、评论图、语音）
        from ...ai_config import sync_options
        sc["media_gaps"] = media_gaps(source_key, source_id, meta, sync_options())
        mode, targets = plan_fill(sc)
    title = (source.get("note") or {}).get("title") or meta.get("title") or ""
    base = {"item_id": item_id, "note_id": source_id, "title": title, "floors": floors, "mode": mode,
            "missing_before": sc["missing"], "version": meta["current_version"]}
    if mode is None:
        if state.get("stuck"):
            _settle(source_key, source_id, state, item_id, problems)
        return {**base, "filled": False, "missing_after": 0, "reason": "没有缺口", "refreshed_unchanged": True}
    if not manual and is_skipped(state):
        return {**base, "filled": False, "missing_after": sc["missing"], "reason": "这篇你说不补了"}
    if not manual and is_stuck(state, floors):
        return {**base, "filled": False, "missing_after": sc["missing"], "reason": "连着几次补不上，已记进问题面板"}

    before_missing, before_floors = sc["missing"], sc["stored"]
    from . import restricted
    from . import adapter as xhs
    media_mode = mode == "media"
    media_before = len(sc.get("media_gaps") or [])
    healed: dict[str, Any] = {}
    if media_mode:
        # 1212（审计 P1-3 / CC P1-22）：只有媒体缺口——先不开浏览器，拿本地 source.json 里的 CDN 地址直接重下，下成了就出新 RAW 版本；
        # 还有没下成的（多半 CDN 签名过期）才开一次详情页（首屏、不点展开，照样过准入），换用新地址再下
        log = (lambda m: print(f"[comments] {m}", file=sys.stderr)) if verbose else (lambda m: None)
        healed = heal_media_direct(source_key, source_id, log=log, progress=progress)
        # 这一篇刚开过页（隔不到 fill_gap_min 分钟）：手里的地址就是刚拿的，再开一次也拿不到更新的——不开（手动点的也一样）
        opened_at = last_open(source, state)
        urls_fresh = opened_at is not None and _now() - opened_at < timedelta(minutes=fill_gap_min())
        # 1213（Astra §4 P1「核对媒体补抓不反复开同篇」）：后台为拿新媒体地址开页也算这一篇的开页，24 小时内最多
        # DAILY_OPENS_PER_NOTE 次（以前只隔 45 分钟，一天能为同一篇的图反复开好几次）；她手动点的照开
        opened_today = DAILY_OPENS_PER_NOTE > 0 and len(page_opens_within(state, 24 * 60)) >= DAILY_OPENS_PER_NOTE
        if not healed.get("left") or urls_fresh or (not manual and (restricted.is_restricted(source_id) or opened_today)):
            return _media_finish(source_key, source_id, item_id, state, base, sc, media_before, floors=floors,
                                 title=title, opened=False, published=bool(healed.get("published")))
    if not manual and restricted.is_restricted(source_id):
        # 1011：网页版要验证才能看的，等用户点「打开验证」，后台不再自动开页
        return {**base, "filled": False, "missing_after": sc["missing"], "restricted": True, "reason": restricted.TEXT}

    # 1017 断点续展：上次带游标续了却一条没多拿到（游标那条被删了之类），这次从头展开一次
    resume = resume_points(source, targets) if mode == "expand" and not state.get("resume_stale") else []
    top_resume = floors_resume_point(source, state) if mode == "floors" else (
        expand_window_resume(source, targets) if mode == "expand" else None)
    gone_before = set(state.get("gone_floors") or [])

    def attempt(url: str) -> dict[str, Any]:
        if media_mode:   # 只为拿新的媒体地址：首屏，不滚评论区、不点展开
            return ingest_mod.ingest_url(url, refresh=True, fill=True, verbose=verbose, progress=progress)
        return ingest_mod.ingest_url(url, refresh=True, comment_floors=floors, verbose=verbose,
                                     expand_floors=targets if mode == "expand" else None, fill=True,
                                     fill_budget_s=budget_s, expand_resume=resume or None, floors_resume=top_resume,
                                     progress=progress)

    old_token = (source.get("note") or {}).get("xsec_token") or ""
    try:
        summary = attempt(_note_url(source_id, source))
    except xhs.NeedsHumanError as exc:
        if isinstance(getattr(exc, "saved", None), dict):
            _opened_before_stop(source_key, source_id, state, mode, exc.saved)
        raise
    except xhs.NoteRestrictedError as exc:
        # 1011：只是这一篇（网页版要验证）：今天没搜过就用标题搜一次新口令、歇一会儿再开一次；还不行就记一条、跳过这篇。
        # 不算「没进展」（这不是评论读不全），也不报 COMMENTS_INCOMPLETE
        opened, summary = restricted.retry_with_fresh_token(
            source_id, title=title, old_token=restricted.best_token(source_id, old_token),
            attempt=lambda tok: attempt(_note_url(source_id, source, tok)), restricted_exc=(xhs.NoteRestrictedError,),
            item_id=item_id, via="comments.fill", detail=str(exc)[:200],
            manual=manual)   # 1212 契约 §6：后台补评论不自动搜口令再开，只有用户点名的单篇（manual）才搜
        if not opened:
            try:
                if before_view != view_for_render(source, state):
                    render_mod.render_object(source_key, source_id)
            except Exception as rexc:  # noqa: BLE001 - 笔记页那一行下次渲染会跟上
                print(f"[comments] 重渲染没成：{type(rexc).__name__}: {rexc}", file=sys.stderr)
            return {**base, "filled": False, "missing_after": sc["missing"], "restricted": True, "reason": restricted.TEXT}
    else:
        restricted.clear(source_id, item_id=item_id, why="评论续读打开了这篇")
    # 1210：读取服务这次答上来了 = 之前「补评论停了：读取服务没连上」那类步骤级问题（report_blocked 记在
    # comments.fill||DISCONNECTED，item_id=None）已经好了。以前只有 _settle 按「这一篇」销账，步骤级那条没人销，
    # 11-29 17:01 那条断网一直挂在面板上，哪怕之后每晚都在正常补（同 ingest 抓到一篇就 resolve("ingest", None)）
    problems.resolve(STEP, None)
    if summary.get("status") == "trashed":
        # 1025 第二波 PR⑤a：续读的时候用户把这篇删了——没发布新版本，别再读状态 / 重渲染一篇已进回收站的
        return {**base, "filled": False, "trashed": True, "missing_after": sc["missing"]}
    if media_mode:
        return _media_finish(source_key, source_id, item_id, state, base, sc, media_before, floors=floors, title=title,
                             opened=True, published=bool(healed.get("published")) or not summary.get("refreshed_unchanged"))
    meta2, source2 = current_source(source_key, source_id)
    now = _now().isoformat(timespec="seconds")
    # 1212：判停 / 点击数以这一次读取组件说的为准。没多拿到评论时不写新版本，归档里的 comment_load 还是上一版的——
    # 以前拿它判「这次是不是真试过」，上一版停在 sub_paused，之后每次白开都被当成「没真去点」，永远不进退避。
    cl2 = summary.get("comment_load") if isinstance(summary.get("comment_load"), dict) else \
        ((source2.get("capture") or {}).get("comment_load") or {})
    deep = deepest_cursor(source2.get("comments") or [], state.get("floors_cursor"),
                          (source.get("capture") or {}).get("comments_cursor"),
                          (source2.get("capture") or {}).get("comments_cursor"))
    if deep:
        state["floors_cursor"] = deep
    if mode == "expand":
        not_found = set(str(x) for x in (summary.get("floors_not_found") or []))
        # 1017：只有一级评论真滚到底（stop=end / has_more=false）还找不到，才算这楼删了；预算到点没滚到不算
        # （以前没滚到就记成删了：一篇热门帖 448 楼被当成删掉，1937 条缺口被悄悄划掉）
        hit_end = str(cl2.get("stop_reason") or "") == "end" or cl2.get("has_more") is False
        if not_found and hit_end:
            state["gone_floors"] = sorted(set(str(x) for x in state.get("gone_floors") or []) | not_found)
    sc2 = scope(source2, floors, state)
    progressed = (sc2["missing"] < before_missing or sc2["stored"] > before_floors
                  or (mode == "expand" and bool(set(state.get("gone_floors") or []) - gone_before)))
    if mode == "floors" and (str(cl2.get("stop_reason") or "") == "end" or cl2.get("has_more") is False):
        # 1017：一级评论真翻到底了——记下来，这个楼数下不再翻（之后的续展只读一页、会把 has_more 写回 true）
        # 1026：翻到底 = 原帖就这么多楼，哪个楼数下都不用再翻（记 FLOOR_ALL，之后的浅续读也不会把「到底了」冲掉）
        state["floors_done"] = FLOOR_ALL if cl2.get("has_more") is False or reached_end(source2.get("capture")) else floors
        state.setdefault("end_at", now)
        state.pop("resume_floors_stale", None)
    elif mode == "floors" and top_resume and sc2["stored"] <= before_floors:
        state["resume_floors_stale"] = True  # 1017：续翻没多拿到（游标那楼被删之类）：下次从第 1 楼滚一次再定
    elif mode == "floors" and sc2["stored"] <= before_floors and not str(cl2.get("stop_reason") or ""):
        # 老读取组件（不报停因）按楼数重读过一次、楼没变多：原帖就这么多楼，这个楼数下不再重读。
        # 1218：报了停因却没多拿到（预算用完 / 被取消 / 限频 / 滚不动 / 撞验证）不算到底——以前这里一律记 floors_done，
        # 第 11–20 楼就此永远不再补、页面也不提示。现在只有读取组件明说到底（上面那支）才算；没进展的照旧计 no_progress，
        # 连着几次进问题面板、按 3 / 7 / 14 天退避再试
        state["floors_done"] = floors
    elif mode == "floors":
        state.pop("resume_floors_stale", None)
        progressed = progressed or sc2["missing"] < before_missing
    if mode == "floors":
        sc2 = scope(source2, floors, state)   # 1218：floors_done 刚改过，「还有没有要续的」按改后的算（以前要等下一轮才认作做完）
    state["attempts"] = _int(state.get("attempts")) + 1
    state["last_at"] = now
    state["last_mode"] = mode
    state["last_missing"] = sc2["missing"]
    if not manual:
        state["target_floors"] = floors   # 1213：这篇刚按这个楼数自动读过，之后后台按它算缺口
    gap_reasons = {str(g.get("reason") or "") for g in sc2["gaps"]}
    # 1212：读取组件这次真点了展开（clicks>0）却一条没多拿到，哪怕最后停在 sub_paused 也算真试过、白开了一次。
    # 12-08～12-10 那篇缺 23 条的：连着 7 次「点 4–5 次展开 → 额度用完 sub_paused → 缺 23 → 23」，sub_paused 不算数，
    # no_progress / fruitless 永远是 0，每天开 3 次、一次 6–7 分钟，33 次了还在开。
    clicked = _int(cl2.get("clicks")) > 0
    # 1212（蓝图 §5.6「每次实际开页计入上限」）：走到这里 = 读取组件真开了这篇的页。不管停因是楼中楼闸 / 预算 / 限频，
    # 都算一次实际开页；连着 NO_PROGRESS_LIMIT 次没实质增益就暂停这篇（3/7/14 天后再试），不再有豁免导致的空跑。
    real_try = True
    if resume and progressed:
        state.pop("resume_stale", None)
    elif resume and real_try:
        state["resume_stale"] = True
    elif not resume:
        state.pop("resume_stale", None)
    if progressed:
        state["no_progress"] = 0
    elif real_try:
        state["no_progress"] = _int(state.get("no_progress")) + 1
    else:
        state["no_progress"] = _int(state.get("no_progress"))  # 这次没真去点（闸关着 / 预算）：不加也不清
    if mode == "expand":
        # 1126：缺口一条没少就算白开（多滚出来的一级楼不算进展）
        if sc2["missing"] < before_missing or bool(set(state.get("gone_floors") or []) - gone_before):
            state["fruitless"] = 0
        else:   # 1212：实际开了页、缺口没少，就是白开（停因不豁免）
            state["fruitless"] = _int(state.get("fruitless")) + 1
    else:
        state.pop("fruitless", None)
    if state.get("stuck") and progressed:
        for k in ("stuck", "stuck_floors", "stuck_at", "stuck_reason", "stuck_rounds"):
            state.pop(k, None)
    state.pop("last_error", None)
    hist = list(state.get("history") or [])[-7:]
    hist.append({"at": now, "mode": mode, "before": before_missing, "after": sc2["missing"], "resumed": len(resume),
                 "floors_resumed_from": int(top_resume.rsplit(":", 1)[1]) if top_resume else 0,
                 "floors_before": before_floors, "floors_after": sc2["stored"],
                 "stop": str(cl2.get("stop_reason") or ""), "clicks": _int(cl2.get("clicks"))})
    state["history"] = hist
    mode2, _ = plan_fill(sc2)
    if mode2 is None:
        _settle(source_key, source_id, state, item_id, problems)
    elif state["no_progress"] >= NO_PROGRESS_LIMIT or _int(state.get("fruitless")) >= FRUITLESS_LIMIT:
        main = max(sc2["gaps"], key=lambda g: g["missing"])["reason"] if sc2["gaps"] else str(cl2.get("stop_reason") or "")
        why = reason_text(main)
        rounds = _int(state.get("stuck_rounds")) + (1 if state.get("stuck") else 0)
        state.update(stuck=True, stuck_floors=floors, stuck_at=now, stuck_reason=why, stuck_rounds=rounds)
        save_state(source_key, source_id, state)
        days = STUCK_RETRY_DAYS[min(rounds, len(STUCK_RETRY_DAYS) - 1)]
        tries = max(state["no_progress"], _int(state.get("fruitless")))
        if sc2["more_floors"] and not sc2["gaps"]:
            what = f"评论只存下 {sc2['stored']} 楼（{floors_label(floors)}还没读够）"
            why = reason_text(str(cl2.get("stop_reason") or "")) if cl2.get("stop_reason") else "没读全"
        else:
            what = f"{floors_label(floors)}的楼中楼还缺 {sc2['missing']} 条"
        problems.report(STEP, CODE_INCOMPLETE,
                        f"{what}：{why}；连着 {tries} 次续读都没多拿到，{days} 天后自动再试（不放弃）",
                        item_id=item_id, title=title, action="retry_later", missing=sc2["missing"])
    else:
        save_state(source_key, source_id, state)
    try:
        if not summary.get("refreshed_unchanged") or before_view != view_for_render(source2, state):
            render_mod.render_object(source_key, source_id)
    except Exception as exc:  # noqa: BLE001 - 渲染出意外不影响已经落盘的评论
        print(f"[comments] 重渲染没成（评论已存好）：{type(exc).__name__}: {exc}", file=sys.stderr)
    return {**base, "filled": not summary.get("refreshed_unchanged"), "missing_after": sc2["missing"],
            "more_floors": sc2["more_floors"], "done": mode2 is None, "stuck": bool(state.get("stuck")),
            "version": meta2["current_version"], "comments": summary.get("comments"),
            "sub_comments": summary.get("sub_comments"), "refreshed_unchanged": summary.get("refreshed_unchanged")}


def heal_media_direct(source_key: str, source_id: str, *, log=lambda _m: None, progress=None) -> dict[str, Any]:
    """纯媒体缺口自愈的第一步（不开浏览器、不碰号）：拿当前版本 source.json 里现成的 CDN 地址把没下成 / 文件不见了的媒体重下，
    完好的引用旧文件；有下成的就发布新 RAW 版本（source.json 原样、读取组件原始返回原样拷过来），一个都没下成就不出版本。
    返回 {published, version, gained, left}（left = 这一步之后还缺几个）。"""
    from ... import index as index_mod, ingest as ingest_mod
    from ...ai_config import sync_options
    opts = sync_options()
    obj = storage.object_dir(source_key, source_id)
    meta = storage.read_json(obj / "meta.json")
    base_version = int(meta["current_version"])
    old_dir = storage.raw_dir(source_key, source_id, base_version)
    try:
        old_source = storage.read_json(old_dir / "source.json")
        old_manifest = storage.read_json(old_dir / "manifest.json")
    except (OSError, ValueError):
        return {"published": False, "gained": 0, "left": 0}
    retry = failed_media_keys(old_manifest, obj, opts)
    if not retry:
        return {"published": False, "gained": 0, "left": 0}
    with storage.stage_version(source_key, source_id) as stg:
        for name in ("mcp_raw.json", "web_raw.json"):
            if (old_dir / name).is_file():   # 这次没开页：读取组件 / 网页探测的原始返回沿用上一版（字节原样）
                (stg.path / name).write_bytes((old_dir / name).read_bytes())
        storage.write_json(stg.path / "source.json", old_source)
        manifest0 = _reuse_media(old_source, stg.path, f"raw/{stg.path.name}", old_manifest, obj, progress=progress)
        gained = retry & ok_media_keys(manifest0)
        if not gained:
            log(f"媒体自愈：{len(retry)} 个没下成的图 / 视频 / 语音拿原地址重下还是没成，不写新 RAW 版本")
            return {"published": False, "gained": 0, "left": len(retry)}
        parsed = {"source": source_key, "source_id": source_id, "note_id": source_id,
                  "canonical_url": meta.get("canonical_url") or xhs.CANONICAL_FMT.format(note_id=source_id),
                  "input_url": meta.get("input_url") or meta.get("canonical_url") or "", "input_kind": "url",
                  "xsec_token": (old_source.get("note") or {}).get("xsec_token")}
        conn = index_mod.connect()
        try:
            # 评论、正文都没变：source 指纹和上一版一样，不能按指纹判「没变」丢掉（同 ingest_fill 的补媒体）；
            # Phase 3C（GPT P1-4）：必须在单篇锁内核对 current_version == base_version，防止下图期间别的入口已发新版本而被旧内容覆盖
            version, _manifest, _meta = ingest_mod._commit_version(
                conn, parsed, stg, manifest0, source=old_source, sha=index_mod.normalized_source_sha256(old_source),
                captured_at=ingest_mod.now_iso(), expect_existing=True, check_sha=False,
                expected_version=base_version,
                meta_kw=dict(origin="cli", actor="human", ingest_kind="shared", note=None), log=log)
        except ingest_mod._Discarded as d:
            return {"published": False, "gained": 0, "left": len(retry), "discarded": d.reason}
        finally:
            conn.close()
    log(f"媒体自愈：不开页重下成了 {len(gained)} 个，写了 {storage.version_name(version)}")
    return {"published": True, "version": version, "gained": len(gained), "left": len(retry - gained)}


def _media_finish(source_key: str, source_id: str, item_id: str, state: dict[str, Any], base: dict[str, Any],
                  sc: dict[str, Any], before: int, *, floors: int, title: str, opened: bool, published: bool) -> dict[str, Any]:
    """纯媒体缺口这一趟的记账（和评论续读同一套收敛规则）：缺的少了 = 有进展；连着 NO_PROGRESS_LIMIT 次一个都没多下成 →
    暂停这篇（STUCK_RETRY_DAYS 后再试一次，不放弃），进问题面板。每趟都记一次 last_at / history，45 分钟间隔和每天开页上限照样管着，
    不会空转。"""
    from ... import problems, render as render_mod
    from ...ai_config import sync_options
    left = media_gaps(source_key, source_id, None, sync_options())
    now = _now().isoformat(timespec="seconds")
    progressed = len(left) < before
    state["attempts"] = _int(state.get("attempts")) + 1
    state["last_at"] = now
    state["last_mode"] = "media"
    state["last_missing"] = 0
    state["no_progress"] = 0 if progressed else _int(state.get("no_progress")) + 1
    state.pop("last_error", None)
    if state.get("stuck") and progressed:
        for k in ("stuck", "stuck_floors", "stuck_at", "stuck_reason", "stuck_rounds"):
            state.pop(k, None)
    hist = list(state.get("history") or [])[-7:]
    hist.append({"at": now, "mode": "media", "before": before, "after": len(left), "opened": opened})
    state["history"] = hist
    if not left:
        _settle(source_key, source_id, state, item_id, problems)
    elif state["no_progress"] >= NO_PROGRESS_LIMIT:
        why = "图片 / 语音 / 视频重下和重开页拿新地址都没成（多半原站已删或链接失效）"
        rounds = _int(state.get("stuck_rounds")) + (1 if state.get("stuck") else 0)
        state.update(stuck=True, stuck_floors=floors, stuck_at=now, stuck_reason=why, stuck_rounds=rounds)
        save_state(source_key, source_id, state)
        days = STUCK_RETRY_DAYS[min(rounds, len(STUCK_RETRY_DAYS) - 1)]
        problems.report(STEP, CODE_INCOMPLETE,
                        f"还有 {len(left)} 个{why}；连着 {state['no_progress']} 次没多下成，{days} 天后自动再试（不放弃）",
                        item_id=item_id, title=title, action="retry_later")
    else:
        save_state(source_key, source_id, state)
    if published:
        try:
            render_mod.render_object(source_key, source_id)
        except Exception as exc:  # noqa: BLE001 - 渲染出意外不影响已经落盘的媒体
            print(f"[comments] 重渲染没成（媒体已存好）：{errtext(exc)}", file=sys.stderr)
    try:
        version = storage.read_json(storage.object_dir(source_key, source_id) / "meta.json")["current_version"]
    except (OSError, ValueError, KeyError):
        version = base.get("version")
    return {**base, "filled": published, "missing_after": sc["missing"], "media_before": before,
            "media_after": len(left), "more_floors": False, "done": not left, "stuck": bool(state.get("stuck")),
            "version": version, "opened": opened, "refreshed_unchanged": not published}


def _opened_before_stop(source_key: str, source_id: str, state: dict[str, Any], mode: str | None,
                        saved: dict[str, Any]) -> None:
    """1213 P0：这次开了页、取得的已按并集存下，但读取组件同时报了账号 / 范围不明的限制——只记「开过页」（同一篇照样隔一段再开、
    计入每天开页上限），不算一次没进展、不标补齐 / 翻到底；重渲染可见页。不联网。"""
    now = _now().isoformat(timespec="seconds")
    state["last_at"] = now
    hist = list(state.get("history") or [])[-7:]
    hist.append({"at": now, "mode": mode, "stop": "risk", "saved": not saved.get("refreshed_unchanged"), "opened": True})
    state["history"] = hist
    save_state(source_key, source_id, state)
    if not saved.get("refreshed_unchanged"):
        try:
            from ... import render as render_mod
            render_mod.render_object(source_key, source_id)
        except Exception as exc:  # noqa: BLE001 - 评论已落盘，渲染下次跟上
            print(f"[comments] 重渲染没成（评论已存好）：{errtext(exc)}", file=sys.stderr)


def _settle(source_key: str, source_id: str, state: dict[str, Any], item_id: str, problems) -> None:
    """补齐了：清掉「补不上」标记，问题面板那条标已解决。"""
    state["no_progress"] = 0
    state.pop("fruitless", None)
    state["done_at"] = _now().isoformat(timespec="seconds")
    for k in ("stuck", "stuck_floors", "stuck_at", "stuck_reason", "stuck_rounds"):
        state.pop(k, None)
    save_state(source_key, source_id, state)
    problems.resolve(STEP, item_id)


def note_failure(item_id: str, error: str) -> None:
    """这一篇这次没读成（不是号的事，比如这篇打不开）：算一次没进展，记一句原因。"""
    from ... import index as index_mod, problems
    conn = index_mod.connect()
    try:
        row = index_mod.get_object(conn, item_id)
    finally:
        conn.close()
    if not row:
        return
    from . import restricted
    if restricted.MARKER in str(error):
        # 1016：报错里是 [NOTE_RESTRICTED]（只是这篇网页版要验证）却以普通 AdapterError 到这儿：照「网页版要验证」记，
        # 不算没进展、不报 COMMENTS_INCOMPLETE（和 fill_one 里 NoteRestrictedError 那条路一致）
        restricted.mark(row["source_id"], item_id=item_id, via="comments.fill", detail=str(error)[:200])
        return
    state = load_state(row["source"], row["source_id"])
    now = _now().isoformat(timespec="seconds")
    state["attempts"] = _int(state.get("attempts")) + 1
    state["last_at"] = now
    state["no_progress"] = _int(state.get("no_progress")) + 1
    state["last_error"] = str(error)[:200]
    hist = list(state.get("history") or [])[-7:]
    hist.append({"at": now, "mode": "error", "error": str(error)[:200]})
    state["history"] = hist
    if state["no_progress"] >= NO_PROGRESS_LIMIT:
        floors = note_floors(state)
        was_stuck = bool(state.get("stuck"))
        rounds = _int(state.get("stuck_rounds")) + (1 if was_stuck else 0)
        state.update(stuck=True, stuck_floors=floors, stuck_at=now,
                     stuck_reason=f"这篇读不出来：{error}"[:200], stuck_rounds=rounds)
        if not was_stuck:
            problems.report(STEP, CODE_INCOMPLETE, f"评论续读连着 {state['no_progress']} 次没成：{error}"[:300],
                            item_id=item_id, action="gave_up")
    save_state(row["source"], row["source_id"], state)


def view_for_render(source: dict[str, Any], state: dict[str, Any] | None, floors: int | None = None) -> dict[str, Any]:
    """可见页顶上那一行要的东西：楼数、缺口、原因、是不是在后台补 / 已放弃。
    1213：不给 floors 时按这篇上次实际按几楼读的（recorded_floors）——改设置不改写已有笔记的完整度。"""
    state = state or {}
    floors = floors or recorded_floors(state)
    sc = scope(source, floors, state)
    stuck = is_stuck(state, floors)
    main = max(sc["gaps"], key=lambda g: g["missing"])["reason"] if sc["gaps"] else ""
    restricted_view = None
    if source.get("source_id"):
        from . import restricted
        restricted_view = restricted.view(source["source_id"])   # 1011：网页版要验证才能看（笔记页给「打开验证」）
    # 1026：用户手动「抓全部评论」过的这篇，评论区顶上照实写抓到哪了（已抓楼数 / 翻没翻到最后一页 / 还缺什么、为什么），能接着补抓
    full = fetch_report(source, state) if state.get("full_at") else None
    return {**sc, "stuck": stuck, "attempts": _int(state.get("attempts")), "why": reason_text(main) if main else "",
            "declared": _declared_total(source),
            "gap_reasons": {g["comment_id"]: g["reason"] for g in sc["gaps"] + sc["settled"]},
            "restricted": restricted_view, "full": full}


# --------------------------------------------------------------------------
# 1026 手动「抓全部评论」：抓到哪了、能不能接着补（作者：「抓全部评论这里有 bug……有一些它会不齐」）
# --------------------------------------------------------------------------
# 根因（真库只读实查 10-26）：①一篇翻到底的（306 楼、has_more=false）之后被按设置楼数（10 楼）的续展冲掉——
# comments_complete 退回 false、游标退回第 20 楼，页面又说没读全（全库 22 篇）；②抓完只说「评论已更新：N 条」，
# 楼中楼因为每小时额度（sub_paused）停下的 19 楼缺 25 条没人告诉用户；③再点一次是从第 1 楼整篇重抓，
# 而不是接着补缺的那几楼 / 从停下的那一页往后翻。


def reached_end(capture: dict[str, Any] | None) -> bool:
    """这一版的一级评论翻到最后一页了吗（读取组件 / MCP 明说没有下一页）。"""
    cap = capture or {}
    cl = cap.get("comment_load") or {}
    return cap.get("comments_complete") is True or cl.get("has_more") is False or str(cl.get("stop_reason") or "") == "end"


def _declared_total(source: dict[str, Any]) -> int | None:
    v = ((source.get("note") or {}).get("engagement") or {}).get("comment_count")
    try:
        return int(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def fetch_report(source: dict[str, Any], state: dict[str, Any] | None = None) -> dict[str, Any]:
    """全部楼层口径（不看设置里的楼数）的抓取结果：已抓楼数 / 回复数、原帖显示的总数（含回复，站点只给这个）、
    翻没翻到最后一页（没到：停在哪、为什么、下次从第几楼接着翻）、哪几楼的楼中楼还缺、为什么、上次失败的原因，
    以及还能不能接着补（resumable）。text 是给用户看的一句话。"""
    from . import adapter as xhs
    state = state or {}
    comments = source.get("comments") or []
    cap = source.get("capture") or {}
    cl = cap.get("comment_load") or {}
    sc = scope(source, FLOOR_ALL, state)
    floors = len(comments)
    replies = sum(len(c.get("sub_comments") or []) for c in comments)
    declared = _declared_total(source)
    end = reached_end(cap) or _int(state.get("floors_done")) >= FLOOR_ALL
    stop = str(cl.get("stop_reason") or "")
    mode, _ = plan_fill(sc)
    main = max(sc["gaps"], key=lambda g: g["missing"])["reason"] if sc["gaps"] else ""
    settled_missing = sum(g["missing"] for g in sc["settled"])
    error = str(state.get("last_error") or "")
    if end:
        paging, paging_why = "end", ""
    else:
        paging = "more"
        paging_why = ("按楼数上限只读了前几楼" if stop == "floor_limit" else xhs.REPLY_GAP_CN.get(stop) or
                      ("还没整篇抓过" if not stop else "这次停在这"))
    bits = [f"已抓 {floors} 楼、{replies} 条回复" + (f"（原帖显示共 {declared} 条评论，含回复）" if declared is not None else "")]
    if end:
        bits.append("已翻到最后一页")
    else:
        bits.append(f"还没翻到最后一页（{paging_why}），接着补抓会从第 {floors + 1} 楼往后翻")
    if sc["missing"]:
        bits.append(f"{len(sc['gaps'])} 楼的楼中楼还缺 {sc['missing']} 条（{reason_text(main)}）")
    if settled_missing:
        bits.append(f"另有 {settled_missing} 条原站显示但看不到（删了或被折叠，抓多少次都一样）")
    if error:
        bits.append(f"上次没成：{error}")
    complete = end and not sc["gaps"]
    # 1217 作者「抓完很啰嗦」：抓齐了只说一句（楼数 / 回复数）；没齐的照旧写全（停在哪、缺什么、为什么）
    text = ((f"已全部抓齐（{floors} 楼、{replies} 条回复）" + (f"，另有 {settled_missing} 条原站显示但看不到" if settled_missing else ""))
            if complete else "，".join(bits))
    return {"floors": floors, "replies": replies, "declared_total": declared, "stored_total": floors + replies,
            "reached_end": end, "paging": paging, "paging_why": paging_why, "next_floor": None if end else floors + 1,
            "missing": sc["missing"], "gap_floors": len(sc["gaps"]), "why": reason_text(main) if main else "",
            "settled_missing": settled_missing, "error": error, "complete": complete,
            "resumable": mode is not None, "resume_mode": mode, "text": text}


def manual_plan(source: dict[str, Any], state: dict[str, Any] | None) -> str:
    """用户点「抓全部评论」这一下做什么：'resume'（整篇抓过、还有没齐的 → 接着补：没翻到底就从停下那页往后翻，翻到底了就只展开缺的楼）
    / 'full'（没整篇抓过，或者全齐了想刷新 → 整篇读一遍，和存下的并集合并）。"""
    state = state or {}
    if not (state.get("full_at") or reached_end(source.get("capture")) or _int(state.get("floors_done")) >= FLOOR_ALL):
        return "full"
    mode, _ = plan_fill(scope(source, FLOOR_ALL, state))
    return "resume" if mode else "full"


def record_full(source_key: str, source_id: str, *, error: str = "") -> dict[str, Any]:
    """手动抓完（或没成）记一笔：full_at / 这次的结果；翻到底了就记 floors_done=FLOOR_ALL（之后的浅续读不会再把它记回没读全）。"""
    _, source = current_source(source_key, source_id)
    state = load_state(source_key, source_id)
    now = _now().isoformat(timespec="seconds")
    state["full_at"] = now
    if error:
        state["last_error"] = str(error)[:200]
    if reached_end(source.get("capture")):
        state["floors_done"] = FLOOR_ALL
        state.setdefault("end_at", now)
    rep = fetch_report(source, state)
    state["full"] = {k: rep[k] for k in ("floors", "replies", "declared_total", "reached_end", "missing", "gap_floors")}
    save_state(source_key, source_id, state)
    return rep


END_MIGRATION = "reached-end-1026"


def remember_reached_end(objects: list[tuple[str, str]] | None = None) -> int:
    """1026 一次性（本地，不开页）：以前某一版翻到底、后来被浅的续读把「到底了」冲掉的篇，在续读状态里补记 floors_done=FLOOR_ALL。
    只认「那一版的楼现在一楼不少都在」的（并集合并保证这一点，再核一遍）。"""
    marker = storage.link_brain_home() / f"migrated-{END_MIGRATION}"
    if objects is None and marker.exists():
        return 0
    n = 0
    for source_key, source_id in (objects if objects is not None else _objects()):
        if source_key != "xiaohongshu":
            continue
        try:
            meta, source = current_source(source_key, source_id)
        except (OSError, ValueError, KeyError):
            continue
        if reached_end(source.get("capture")):
            continue
        state = load_state(source_key, source_id)
        if _int(state.get("floors_done")) >= FLOOR_ALL:
            continue
        have = {xhs.floor_key(c) for c in source.get("comments") or []}
        for v in range(int(meta.get("current_version") or 1) - 1, 0, -1):
            try:
                old = storage.read_json(storage.raw_dir(source_key, source_id, v) / "source.json")
            except (OSError, ValueError):
                continue
            if reached_end(old.get("capture")) and {xhs.floor_key(c) for c in old.get("comments") or []} <= have:
                state["floors_done"] = FLOOR_ALL
                state.setdefault("end_at", (old.get("capture") or {}).get("captured_at") or _now().isoformat(timespec="seconds"))
                save_state(source_key, source_id, state)
                n += 1
                break
    if objects is None:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(n), encoding="utf-8")
    return n


# --------------------------------------------------------------------------
# 后台补跑：状态文件
# --------------------------------------------------------------------------


def status_path() -> Path:
    return storage.archive_root() / STATUS_NAME


def read_status() -> dict[str, Any]:
    """状态文件 + 进程还在不在（只在 Python 判：running/waiting/paused 但 pid 没了 → stopped）。"""
    try:
        st = storage.read_json(status_path())
    except (OSError, ValueError):
        return {}
    if not isinstance(st, dict):
        return {}
    if st.get("state") in ("running", "waiting", "paused") and st.get("pid"):
        updated = _parse(st.get("updated_at"))
        stale = updated is not None and _now() - updated > timedelta(minutes=STALE_MIN)
        # 1212 集成 C1：判活同一处（sync_state._alive：PID + 创建时间，旧状态没记创建时间只认 PID）；心跳过期另算
        from ... import sync_state
        if not sync_state._alive(st.get("pid"), st.get("pid_created")):
            st = {**st, "state": "stopped", "message": "后台补评论中途停了（进程不在了），剩下的下次夜跑 / 点「现在补」接着补"}
        elif stale:
            st["message"] = "后台补评论进度长时间没有更新"
    return st


class Status:
    """后台补跑的状态文件：每次变化、等待时每分钟写一次（插件状态栏按 updated_at 判新旧）。"""

    def __init__(self, floors: int, *, background: bool):
        from ... import procs
        self.data: dict[str, Any] = {"state": "running", "pid": os.getpid(), "pid_created": procs.created_of(os.getpid()),
                                     "background": background,
                                     "task_id": os.environ.get(procs.TASK_ENV) or None,
                                     "started_at": _now().isoformat(timespec="seconds"), "floors": floors,
                                     "total": 0, "done": 0, "left": 0, "missing": 0, "stuck": 0,
                                     "current": None, "wait_code": "", "message": "正在补评论…"}
        self.done_ids: set[str] = set()
        self.seen_ids: set[str] = set()

    _mutex = threading.Lock()

    def update(self, **fields: Any) -> None:
        with self._mutex:   # 心跳线程和主线程都会写
            self.data.update(fields)
            self.data["updated_at"] = _now().isoformat(timespec="seconds")
            self.data["stale_min"] = STALE_MIN   # 插件按这个数判「停了」，别两边各写一个
            try:
                storage.write_json(status_path(), self.data)
            except OSError as exc:
                print(f"[comments] 状态没写上：{exc}", file=sys.stderr)

    @contextlib.contextmanager
    def heartbeat(self, every: float = HEARTBEAT_S):
        """1028（B2）：一篇续读期间（等锁、开页、撞验证歇 5 分钟、服务重试）每 every 秒刷一次 updated_at——
        以前这段最长 32 分钟没心跳，插件把状态栏那行藏掉、read_status 还会把真在跑的判成停了。"""
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(every):
                self.update()

        t = threading.Thread(target=beat, name="comments-fill-heartbeat", daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=5)

    def counts(self, sv: dict[str, Any]) -> None:
        ids = {e["item_id"] for e in sv["ready"] + sv["cooling"]}
        self.seen_ids |= ids
        self.done_ids -= ids
        self.data.update(total=len(self.seen_ids), done=len(self.done_ids), left=len(ids), missing=sv["missing"],
                         stuck=len(sv["stuck"]), restricted=len(sv.get("restricted") or []), floors=sv["floors"])

    def text(self, head: str = "") -> str:
        d = self.data
        bits = [head or "补评论"]
        if d.get("total"):
            bits.append(f"已补齐 {d['done']}/{d['total']} 篇")
        if d.get("missing"):
            bits.append(f"还缺 {d['missing']} 条回复")
        return " · ".join(bits)


# --------------------------------------------------------------------------
# 1212 S6：补评论只有有界执行（astra-design §3.4）
# 删掉的：读两份夜跑日志 / 计划任务名 / nightly.STEPS 猜让路，号要人处理时原地等最多 12 小时，冷却 / 额度用完 nap 再循环，
# 连干 60 分钟歇 30 分钟，--then-background 转后台、--detach 拉起 --until-done 常驻 worker。
# 现在：一趟只做当下符合条件的，配额耗尽 / 全在冷却 / 号受限 / 预算到 → 写明原因结束；礼让前台一律靠账号锁的 polite
# （开页中有人要号就取消这次操作、等读取组件放好浏览器再放锁），不再和 until_done 绑在一起。
# --------------------------------------------------------------------------


def account_wait_reason() -> tuple[str, str]:
    """号现在能不能用（只问读取服务内存里的状态，不开页）：('', '') 能用；否则 (码, 一句原因)。
    1212：以前「session 说没登录 / 不知道就 15 分钟深查一次 /login/status（开页、拿锁）」已删（契约 §6）——登录事实只来自
    读取组件的真实页面证据；刚启动不知道登没登录不算没登录（放行，真开页时读取组件自己判）。实现在 accounts.account_state。"""
    from . import accounts
    return accounts.account_state("general")


def run_budget_min(requested: Any = 0) -> float:
    """这一趟最多跑几分钟：没给（0 / 读不出）→ RUN_BUDGET_MIN；给了也不超过 RUN_BUDGET_MAX_MIN。"""
    try:
        b = float(requested or 0)
    except (TypeError, ValueError):
        b = 0.0
    if not b > 0:
        b = float(RUN_BUDGET_MIN)
    return min(b, float(RUN_BUDGET_MAX_MIN))


def note_line(msg: str) -> None:
    """一行如实记录：stderr（夜跑 / 插件日志收得到）+ ~/.link-brain/comments-fill.log（带日期）。"""
    print(f"[comments] {msg}", file=sys.stderr)
    try:
        log = storage.link_brain_home() / "comments-fill.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} [comments] {msg}\n")
    except OSError:
        pass


LEGACY_DETACH_CODE = "LEGACY_DETACH_REFUSED"
LEGACY_DETACH_TEXT = ("没有拉起后台补评论：这是旧版插件的自动补评论（打开 Obsidian / 同步完 / 调楼数时附带，不限时长），已停用。"
                      "要补评论：设置页「评论补齐」点「现在补」（有时间上限），或等夜跑；重启 Obsidian 换上新插件后不会再出现这条")


def refuse_legacy_detach(argv_hint: str = "comments --fill-pending --detach") -> dict[str, Any]:
    """`--detach` 没带 --budget-min = 旧插件（d300051 及以前）的隐式拉起：不起进程、不碰号，记一行（J1 新旧代码并存）。"""
    note_line(f"拒绝旧调用「{argv_hint}」（没有 --budget-min）：不拉起后台补评论")
    return {"started": False, "refused": True, "legacy": True}


def worker_argv(python: str, *, only: list[str] | None = None, floors: str | None = None, limit: int = 0,
                budget_min: float = 0) -> list[str]:
    """后台补跑的命令行（纯函数）。1028（已知 bug #4）：--only / --floors / --limit / --budget-min 透传。
    1212 S6：不再带 --until-done；--budget-min 一定有（run_budget_min 收口）。"""
    argv = [python, "-m", "link_brain", "comments", "--fill-pending"]
    for x in only or []:
        if str(x).strip():
            argv += ["--only", str(x).strip()]
    if floors:
        argv += ["--floors", str(floors)]
    if limit and int(limit) > 0:
        argv += ["--limit", str(int(limit))]
    argv += ["--budget-min", f"{run_budget_min(budget_min):g}"]
    return argv


def spawn_worker(*, only: list[str] | None = None, floors: str | None = None, limit: int = 0,
                 budget_min: float = 0) -> dict[str, Any]:
    """用户显式「现在补」：拉起一个**有界**的后台补跑（脱离调用方，可以离开当前页面；预算到了自己退出），单实例。"""
    budget = run_budget_min(budget_min)
    st = read_status()
    if st.get("state") in ("running", "waiting", "paused"):
        return {"ok": True, "started": False, "already": True, "pid": st.get("pid"), "message": "后台补评论已经在跑"}
    until = None if only else soft_fail_until()
    if until:
        # 1218：批量补评论在连续读取失败后的暂停里：不起进程、不碰号，照实说几点后可继续（插件那颗按钮这时本来就是灰的）
        return {"ok": True, "started": False, "paused": True, "paused_until": until.isoformat(timespec="seconds"),
                "message": soft_fail_text(until)}
    from ... import deps, procs
    argv = worker_argv(deps.python_exe(), only=only, floors=floors, limit=limit, budget_min=budget)   # P0 1024：和插件同一个解释器
    env = dict(os.environ)
    env[storage.ENV_VAULT] = str(storage.vault_root())
    env["PYTHONIOENCODING"] = "utf-8"
    env[ENV_DETACHED] = "1"
    # 1212 S7（S2 定向停止）：后台这一趟有自己的任务编号（不沿用拉起它的那条短命令的编号——那条命令一返回就收尾删掉控制文件），
    # 插件存下它，「停止」时 `login --stop-task <它>` 只停这一趟自己的用号操作；状态文件里也写着（重载插件后照样能停）
    task = uuid.uuid4().hex
    env[procs.TASK_ENV] = task
    env.pop(procs.SCOPE_ENV, None)
    log = storage.link_brain_home() / "comments-fill.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    pid = procs.spawn_detached(argv, cwd=str(storage.repo_root()), env=env, log_path=log)
    return {"ok": True, "started": True, "pid": pid, "task_id": task, "budget_min": budget,
            "message": f"后台开始补评论（最多 {budget:g} 分钟，到点自己停，剩下的下次接着补）"}


# --------------------------------------------------------------------------
# 补跑一趟（夜跑一步 / 用户「现在补」/ 修复「再试一次」都走这里，都有预算）
# --------------------------------------------------------------------------


def _account_stop(code, message):
    from . import accounts
    from ... import problems
    if code in ("RATE_LIMITED", accounts.RATE_LIMIT_CODE, *accounts.COMMENTS_CODES):
        return 0, "waiting"
    if code == "BUSY":
        return 6, "busy"
    if code in accounts.NEEDS_HUMAN_CODES or code in ("NOT_CONFIGURED", "READER_OUTDATED"):
        return 5, "blocked"
    problems.report_blocked(STEP, code, message, service=True)
    return 1, "service"


def run(args, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    """`comments --fill-pending [--budget-min M] [--limit N] [--only ID --floors F]`。

    预算内能续的各续一次（每篇这一趟最多开一次），然后退出：号要人处理退出 5、号被占退出 6、真实失败 1，正常完成或延期 0。
    原始媒体缺口（图 / 视频 / 语音没下成）排在评论续读前面单独补，不再等评论队列清空。
    旧参数（J1：旧插件 / 旧夜跑脚本仍可能这样调）：--until-done = 有界的一趟（默认预算）；--then-background = 忽略（不再转后台）。
    单实例：已经有一个在跑就直接退出 0。"""
    from . import accounts
    from . import adapter as xhs
    from ...read import dump_json, outcome
    from . import night_captcha
    from ... import problems, synclog
    legacy = [flag for flag, on in (("--until-done", getattr(args, "until_done", False)),
                                    ("--then-background", getattr(args, "then_background", False))) if on]
    detached = bool(os.environ.get(ENV_DETACHED))
    if detached or "--until-done" in legacy:
        night_captcha.set_unattended("comments-fill")  # 1011：没人看着的那一趟——撞验证先不当场推（连着两晚才叫人）
    asked = float(getattr(args, "budget_min", 0) or 0)
    budget = run_budget_min(asked)
    if legacy:
        note_line(f"旧参数 {' '.join(legacy)} 已停用：只跑有界的一趟（最多 {budget:g} 分钟），不转后台、不跨天")
    elif asked > budget:
        note_line(f"--budget-min {asked:g} 超过上限，这一趟按 {budget:g} 分钟")
    limit = int(getattr(args, "limit", 0) or 0)
    verbose = bool(getattr(args, "verbose", False))
    deadline = clock() + budget * 60
    try:
        lock = storage.file_lock(LOCK_NAME, wait_s=0, owner="comments-fill", stale_s=10 * 60)
        lock.__enter__()
    except storage.LockBusy:
        msg = "后台补评论已经在跑，这次不重复开"
        args.command_result = outcome({"candidates": None, "done": [], "failed": [], "already_running": True,
                                       "end_reason": "busy", "deferred": 0}, ok=True, message=msg)
        dump_json(args.command_result)
        return 0
    try:
        # 1011：以前因「页面上没有这篇」放弃了的续读解开一次（本地，零开页），让新办法认它、给它搜一次新口令
        from . import restricted
        restricted.release_legacy_fill_stuck()
        restricted.reclassify_fill_failures()
        forget_unproven_gone()
        remember_reached_end()
    except Exception as exc:  # noqa: BLE001 - 迁移没成不挡补评论
        print(f"[comments] 旧的「已放弃」没解开：{type(exc).__name__}: {exc}", file=sys.stderr)
    # 1017 作者：「对特定帖子能跑完楼层」——--only 只补这几篇、按 --floors 的楼数（不改全局设置），stuck 的也照补
    only = [x if domain.parse_item_id(x) else domain.item_id(xhs.SOURCE, x) for x in
            (s.strip() for s in ",".join(getattr(args, "only", None) or []).split(",")) if x]
    only_floors = None
    if only:
        fl = str(getattr(args, "floors", "") or "")
        only_floors = FLOOR_ALL if fl == "all" else floor_target(fl or 50)

    def target_floors() -> int:
        return only_floors or floor_target()

    floors = target_floors()
    existing_pause = soft_fail_until()   # 读在本趟第一次写状态文件之前
    paused_until = None if only else existing_pause   # 点名单篇不受批量暂停管
    status = Status(floors, background=detached)
    if existing_pause:
        # 等待的这一趟、点名补单篇的这一趟都把它原样带着（1218 验收退回：以前补完一篇就把批量暂停冲掉了）
        status.data["soft_fail_until"] = existing_pause.isoformat(timespec="seconds")
    done: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    deferred = 0
    exit_code = 0
    reason = ""
    released = True
    stop_msg = ""      # 不正常地停（号要人处理 / 被占 / 受限 / 软风控）：final_state = stopped
    defer_msg = ""     # 正常收尾但还有剩（预算到 / 全在冷却 / 到了 --limit）：final_state = deferred
    since_catalog = 0
    attempts_this_run: dict[str, int] = {}
    reader_checked = False            # 1212：读取组件契约版本这一趟只核一次（require_v2_reader）
    fail_streak: list[str] = []       # 1212：本进程连着失败的那几次（笔记 id）；成功一篇就清零（软风控兜底，见 SOFT_FAIL_*）

    def left_s() -> float:
        return deadline - clock()

    def nap(seconds: float, **fields: Any) -> None:
        """篇间歇一会儿（每分钟刷一次状态文件的 updated_at）；不会歇过预算。"""
        status.update(**fields)
        left = max(0.0, min(float(seconds), left_s()))
        while left > 0:
            accounts.check_stop()   # 1212 S7：插件按任务编号叫停时，篇间歇着也立刻收手（不等歇完）
            step = min(float(HEARTBEAT_S), left)
            sleep(step)
            left -= step
            status.update()

    sv_cache: dict[str, Any] = {"sv": None, "at": 0.0, "floors": None, "dirty": True}

    def current_survey(floors: int) -> dict[str, Any]:
        """1028（#8）：状态没变就复用，最多 SURVEY_EVERY_S 重算一次；补过一篇（dirty）或楼数设置变了立刻重算。"""
        stale = clock() - float(sv_cache["at"]) > SURVEY_EVERY_S
        if sv_cache["sv"] is None or sv_cache["dirty"] or sv_cache["floors"] != floors or stale:
            sv_cache["sv"] = (survey(floors, gap_min=ONLY_GAP_MIN, window=(ONLY_WINDOW_MIN, ONLY_MAX_OPENS), max_missing=0,
                                     manual=True) if only else survey(floors))
            sv_cache.update(at=clock(), floors=floors, dirty=False)
        return sv_cache["sv"]

    try:
        while True:
            # 1213 复核：楼数在这一趟开头定下（上面 floors = target_floors()）；跑的中途改设置不重算全库 survey、不换楼数，下一趟才用
            sv = current_survey(floors)
            if only:
                pick = lambda xs: [e for e in xs if e["item_id"] in only]  # noqa: E731
                sv = {**sv, "ready": pick(sv["ready"]) + pick(sv["stuck"]), "cooling": pick(sv["cooling"]),
                      "stuck": [], "restricted": pick(sv["restricted"]), "media": pick(sv.get("media") or [])}
                sv["missing"] = sum(e["missing"] for e in sv["ready"] + sv["cooling"])
                sv["pending"] = len(sv["ready"]) + len(sv["cooling"])
            status.counts(sv)
            # 1212 S6（§3.4）：原始媒体缺口（图 / 视频 / 语音没下成）是保全，独立排在评论续读前面——以前要等评论队列清空才轮到，
            # 391 篇楼中楼积压能把缺图压好几天。每篇这一趟最多一次（媒体修复自己有冷却和「连着没进展就暂停」）
            fresh = lambda xs: [e for e in xs if attempts_this_run.get(e["item_id"], 0) == 0]  # noqa: E731
            ready = fresh(sv.get("media") or []) + fresh(sv["ready"])
            if paused_until:
                # 1218：上一趟连着多篇读不成，批量补评论还在 6 小时暂停里——一页不开，按「等待」结束（不是失败、不要人处理）
                reason = "waiting"
                deferred = len(ready) + len(sv["cooling"])
                defer_msg = soft_fail_text(paused_until)
                break
            if limit and len(done) + len(failed) >= limit:
                deferred = len(ready)
                reason = "limit"
                defer_msg = f"这一趟只补 {limit} 篇"
                break
            if not ready:
                if sv["cooling"]:
                    reason = "waiting"
                    deferred = len(sv["cooling"])
                    first = _parse(sv["cooling"][0].get("eligible_at"))
                    defer_msg = (f"其余 {len(sv['cooling'])} 篇刚开过，同一篇要隔一段时间再开" +
                                 (f"（最早 {first:%m-%d %H:%M}）" if first else "") + "，下次接着补")
                break
            if left_s() < fill_reserve_s():
                deferred = len(ready)
                reason = "budget"
                defer_msg = f"这一趟的 {budget:g} 分钟到了，剩下的下次接着补"
                break
            entry = ready[0]
            left_q, _free_at = sub_quota()
            if left_q <= 0:
                # 1017：楼中楼这一小时的额度用完了——只展开楼中楼的篇（expand）开了也是白开；要多读楼的 / 纯媒体缺口照常
                floors_first = [e for e in ready if e["mode"] in ("floors", "media")]
                if floors_first:
                    entry = floors_first[0]
                else:
                    reason = "quota"
                    gate_why = sub_gate_closed()[0] or "楼中楼这一小时的额度用完了"
                    stop_msg = "楼中楼暂时受限，冷却后下次接着补，无需重新登录" if sub_cooldown() else f"{gate_why}，下次接着补"
                    deferred = len(ready)
                    break
            # 1212：撞验证不再「冷却后自查」——限制在就停下这一趟，读取组件见到同域证据或人亲手确认才解除
            code, why = account_wait_reason()
            if code:
                stop_msg = why if code != "NOT_INSTALLED" else "没装读取组件，补不了评论（装好后下次接着补）"
                exit_code, reason = _account_stop(code, stop_msg)
                deferred = len(ready)
                break
            if len(fail_streak) >= SOFT_FAIL_STREAK and len(set(fail_streak)) >= SOFT_FAIL_ITEMS:
                # 1206 起：连着多篇不同笔记都打开失败 → 这一趟停。1213（Astra §3 R3）：原因不明就只说事实，不给账号定性；
                # 单篇按自己的退避，明确账号限制由读取组件管。1218（作者批）：批量补评论另记一个 6 小时的暂停（跨进程），
                # 免得刚停下又被别的入口拉起来接着撞；点名单篇（--only）不记、也不受它管
                until = _now() + SOFT_FAIL_PAUSE
                if not only:
                    status.data["soft_fail_until"] = until.isoformat(timespec="seconds")
                stop_msg = (f"多篇读取失败，本次暂停（连着 {len(fail_streak)} 次、{len(set(fail_streak))} 篇不同笔记没读成，"
                            "原因不明）" + ("" if only else f"；{soft_fail_text(until)}"))
                deferred = len(ready)
                break
            item_id = entry["item_id"]
            status.update(state="running", current={"item_id": item_id, "title": entry["title"][:60]}, wait_code="",
                          message=status.text("正在补评论") + f" · {entry['title'][:24]}")
            attempts_this_run[item_id] = attempts_this_run.get(item_id, 0) + 1
            lock_wait = max(0.0, min(float(getattr(args, "wait_lock_min", 2) or 2) * 60, left_s()))
            sv_cache["dirty"] = True   # 开过页（不管成没成）：下一轮重算缺口
            try:
                if not reader_checked:
                    # 1212（审计 P1-6）：自动任务要求读取组件契约 v2（开浏览器前记账、按 id 取消）；旧组件明确停下提示升级，不静默降级
                    accounts.require_v2_reader()
                    reader_checked = True
                # 1212 Step 3 账号锁缩圈：lease 只登记「要用号」，真开页那一下才短拿账号锁、重查准入。
                # 1212 S6：补评论一律后台优先级（polite）——持锁开页期间有人要号（前台登录 / 验证 / 单篇导入）→ 先请读取组件
                # 取消这次操作、等它放好浏览器再放锁（accounts.browser_turn）。不再由 until_done 决定礼不礼让
                with status.heartbeat(), accounts.lease("comments-fill", wait_s=lock_wait, polite=True, kind="comments"):
                    out = fill_one(item_id, floors=floors, verbose=verbose, manual=bool(only))
            except accounts.ReaderError as exc:
                # 开页前重查准入发现限制（RISK_HOLD / 限频）/ 读取组件太旧：一页没开，这一趟停下，别当这篇失败
                if exc.code == "DEV_COPY_BLOCKED":
                    raise
                attempts_this_run[item_id] -= 1
                stop_msg = f"补评论停了：{exc}（{exc.detail}）" if exc.detail else f"补评论停了：{exc}"
                exit_code, reason = _account_stop(exc.code, stop_msg)
                deferred = len(ready)
                break
            except accounts.AccountBusyError as exc:
                attempts_this_run[item_id] -= 1
                holder = str((exc.holder or {}).get("owner") or "")
                stop_msg = f"号正被「{holder or '别的任务'}」占着，这一趟先停"
                if holder == "unconfirmed_release":
                    released = False
                    stop_msg = accounts.RELEASE_MESSAGE
                exit_code = 6
                deferred = len(ready)
                break
            except xhs.NeedsHumanError as exc:
                if getattr(exc, "code", "") in accounts.COMMENTS_CODES:
                    # 1213 复核：楼中楼范围的拒绝 = 楼中楼冷却，这一趟停、不算这篇失败、不当号出事（读取组件管冷却）
                    stop_msg = "楼中楼暂时受限，冷却后下次接着补，无需重新登录"
                    exit_code, reason = _account_stop(exc.code, stop_msg)
                    deferred = len(ready)
                    break
                service = isinstance(exc, xhs.ServiceDownError)
                problems.report_blocked(STEP, getattr(exc, "code", "") or "", f"补评论停了：{exc}", service=service)
                stop_msg = f"补评论停了：{exc}"
                if getattr(exc, "save_error", ""):
                    # 二次复核：这次读到的评论没存上——和停车一起写进结果 / 同步记录（结束时 synclog.error 带上 message）
                    stop_msg += f"；这次读到的评论没存上：{exc.save_error}"
                exit_code = 1 if service else 5
                reason = "service" if service else "blocked"
                deferred = len(ready)
                break
            except (xhs.AdapterError, FileNotFoundError, OSError, ValueError, KeyError) as exc:
                note_failure(item_id, errtext(exc))
                from . import restricted as restricted_mod
                if isinstance(exc, xhs.AdapterError) and restricted_mod.MARKER in str(exc):
                    # 1213（Astra §3 单篇受限）：报错带 [NOTE_RESTRICTED] = 只是这一篇（note_failure 已按篇记进「网页版要验证」）——
                    # 和 fill_one 里 NoteRestrictedError 那条路一样算受限，不算读取失败、不进「多篇读取失败」连败
                    done.append({"item_id": item_id, "filled": False, "missing_after": entry.get("missing"),
                                 "done": False, "stuck": False, "restricted": True, "mode": entry.get("mode")})
                    lo, hi = accounts._gap_range("LWA_FETCH_REST", DEFAULT_FETCH_REST)
                    nap(max(8.0, random.uniform(lo, hi)) if hi > 0 else 0, state="running", current=None,
                        message=status.text("补评论") + " · 这篇网页版要验证，歇一会儿再看下一篇")
                    continue
                problems.report(STEP, "TRANSIENT.STEP_CRASHED", errtext(exc)[:200], item_id=item_id, title=entry["title"])
                synclog.note("comments", item_id, False, title=entry["title"], reason=errtext(exc)[:200],
                             code="TRANSIENT.STEP_CRASHED", retry=["comments", item_id, "--fill"])
                failed.append({"item_id": item_id, "error": str(exc)[:200]})
                if isinstance(exc, xhs.AdapterError) and str(getattr(exc, "code", "") or "") != "DISCONNECTED":
                    fail_streak.append(item_id)
                    if len(fail_streak) >= SOFT_FAIL_STREAK and len(set(fail_streak)) >= SOFT_FAIL_ITEMS:
                        # 1218 验收退回：第 5 次一满足就记暂停、当场停（以前等下一轮开头才判，恰好 5 篇时没有下一轮就漏了）
                        until = _now() + SOFT_FAIL_PAUSE
                        if not only:
                            status.data["soft_fail_until"] = until.isoformat(timespec="seconds")
                        stop_msg = (f"多篇读取失败，本次暂停（连着 {len(fail_streak)} 次、{len(set(fail_streak))} 篇不同笔记没读成，"
                                    "原因不明）" + ("" if only else f"；{soft_fail_text(until)}"))
                        deferred = max(0, len(ready) - 1)
                        break
                if isinstance(exc, xhs.AdapterError):
                    # 1206：碰过号报错同样要歇够 LWA_FETCH_REST（防连珠炮）；下一轮开头看 fail_streak 是否连错满 5 次 / 3 篇
                    lo, hi = accounts._gap_range("LWA_FETCH_REST", DEFAULT_FETCH_REST)
                    nap(max(8.0, random.uniform(lo, hi)) if hi > 0 else 0, state="running", current=None,
                        message=status.text("补评论") + " · 单篇读取失败，歇一会儿再看下一篇")
                continue
            fail_streak.clear()
            problems.resolve(STEP, item_id, "TRANSIENT.STEP_CRASHED")
            done.append({"item_id": item_id, "filled": out.get("filled"), "missing_after": out.get("missing_after"),
                         "done": out.get("done"), "stuck": out.get("stuck"), "restricted": bool(out.get("restricted")),
                         "mode": out.get("mode")})
            print(f"[comments] {datetime.now():%H:%M:%S} {item_id}《{entry['title'][:30]}》{out.get('mode')}："
                  f"缺 {out.get('missing_before')} → {out.get('missing_after')}"
                  + ("，补齐了" if out.get("done") else "，连着补不上，进问题面板" if out.get("stuck") else
                     "，网页版要验证才能看：记进问题面板，等你点「打开验证」" if out.get("restricted") else "，下次接着补"),
                  file=sys.stderr)
            if out.get("done"):
                status.done_ids.add(item_id)
                status.data["done"] = len(status.done_ids)
                since_catalog += 1
            if since_catalog >= CATALOG_EVERY:
                since_catalog = 0
                _rebuild_catalog()
            if out.get("opened") is False:
                continue   # 纯媒体缺口不开页就重下成了 / 没成：没碰号，不用歇
            # 和同步收藏一样，每篇之后随机歇 180–420 秒（LWA_FETCH_REST）——像人一样看完一篇再点下一篇；歇的时候不攥着号
            lo, hi = accounts._gap_range("LWA_FETCH_REST", DEFAULT_FETCH_REST)
            nap(max(8.0, random.uniform(lo, hi)) if hi > 0 else 0, state="running", current=None,
                message=status.text("补评论") + " · 歇一会儿再开下一篇")
    except accounts.ReaderError as exc:  # DEV_COPY_BLOCKED：这份代码不许用号
        stop_msg = str(exc)
        exit_code = 5
    finally:
        try:
            sv = survey(only_floors, max_missing=0, manual=True) if only else survey(floors)
            status.counts(sv)
            if since_catalog or any(d.get("filled") for d in done):
                _rebuild_catalog()
            left = sv["pending"]
            if not only and not exit_code and not failed and left:
                deferred = max(deferred, left)
                reason = reason or "waiting"
            final_state = "done" if not left else ("stopped" if stop_msg else "deferred")
            msg = (f"评论都补齐了（{floors_label(sv['floors'])}）" if not left else
                   status.text("补评论") + f" · {stop_msg or defer_msg or '剩下的下次接着补'}")
            if failed or exit_code:
                final_state = "stopped"
                if failed:
                    msg = f"补评论尝试 {len(done) + len(failed)} 篇，失败 {len(failed)} 篇，见问题面板" + (f"；{stop_msg}" if stop_msg else "")
                elif stop_msg:
                    msg = stop_msg
            if sv["stuck"]:
                msg += f" · {len(sv['stuck'])} 篇连着补不上（见问题面板）"
            if sv.get("restricted"):
                msg += f" · {len(sv['restricted'])} 篇在网页版要验证才能看（见问题面板，点「打开验证」）"
            status.update(state=final_state, current=None, message=msg, finished_at=_now().isoformat(timespec="seconds"))
        finally:
            lock.__exit__(None, None, None)
    message = status.data.get("message") or ""
    if failed and exit_code != 5:
        exit_code = 1
    from ... import procs
    end = procs.result_reason(exit_code, {"released": released, "deferred": deferred})   # 1212 集成：同一张退出码 / 释放 / 延期表
    if exit_code and not failed:
        synclog.error(STEP, message, end)
    args.command_result = outcome({"candidates": status.data.get("total"), "done": done, "failed": failed,
                                   "deferred": deferred, "deferred_reason": reason or (end if deferred else ""),
                                   "left": status.data.get("left"), "missing": status.data.get("missing"),
                                   "budget_min": budget, "legacy_args": legacy, "released": released,
                                   "end_reason": end, "exit": exit_code}, ok=exit_code == 0, message=message,
                                  code={1: "TRANSIENT.STEP_CRASHED", 5: "NEEDS_HUMAN", 6: "ACCOUNT_BUSY"}.get(exit_code, ""))
    from ... import sync_state
    sync_state.apply_release(args.command_result)
    dump_json(args.command_result)
    return args.command_result["exit"]


def _rebuild_catalog() -> None:
    try:
        from ... import catalog
        catalog.build()
    except Exception as exc:  # noqa: BLE001 - 目录下次重建会跟上
        print(f"[comments] 目录没重建上：{type(exc).__name__}: {exc}", file=sys.stderr)


def status_payload() -> dict[str, Any]:
    """`comments --fill-status`：插件设置页 / 状态栏用。本地读，不碰号。"""
    from ...read import outcome
    sv = survey()
    st = read_status()
    running = st.get("state") in ("running", "waiting", "paused")
    until = None if running else soft_fail_until()
    msg = (st.get("message") if running else
           soft_fail_text(until) if until else
           (f"评论都补齐了（{floors_label(sv['floors'])}）" if not sv["pending"] else
            f"{sv['pending']} 篇的评论还没补齐（共缺 {sv['missing']} 条回复）"))
    return outcome({"floors": sv["floors"], "pending": sv["pending"], "ready": len(sv["ready"]),
                    "cooling": len(sv["cooling"]), "stuck": len(sv["stuck"]),
                    "restricted": len(sv.get("restricted") or []), "media": len(sv.get("media") or []),
                    "missing": sv["missing"],
                    # 1218：批量补评论暂停到几点（没有 = 空串）；插件据此把「现在补」置灰、写明几点后可继续
                    "paused_until": until.isoformat(timespec="seconds") if until else "",
                    "running": running, "status": st}, ok=True, message=msg or "")


# ---- 评论续读落盘（1025 第二波 PR⑤b 从 ingest.py 搬来，内容不变）--------------------------------------

def merge_refresh(doc: dict[str, Any], old: dict[str, Any], captured_at: str, log) -> dict[str, Any]:
    """普通重抓（refresh，不是续读；1028 审查 A1）：正文 / 图片 / 附件按这次抓到的，**评论和上一版并集**、comment_load
    按合并后重算。以前这条路直接拿这次的评论当新版本：楼数设置 10 楼 < 存的 60 楼、或软限流回了空评论，当前版本就只剩
    几楼 / 0 楼——「调小不删已抓的」只在续读路径成立。"""
    merged = _merge_fill(doc, old, set(), captured_at, lambda m: log(m.replace("续读合并", "重抓合并", 1)))
    capture = {**(doc.get("capture") or {}), "comment_load": (merged.get("capture") or {}).get("comment_load")}
    if "comments_complete" in (merged.get("capture") or {}):
        capture["comments_complete"] = merged["capture"]["comments_complete"]
    if "comments_cursor" in (merged.get("capture") or {}):
        capture["comments_cursor"] = merged["capture"]["comments_cursor"]
    return {**doc, "comments": merged.get("comments") or [], "capture": capture}


def _merge_fill(source: dict[str, Any], old: dict[str, Any], expanded: set[str], captured_at: str, log,
                *, keep_order: bool = False, old_end: bool = False,
                refresh_media: set[tuple] | None = None) -> dict[str, Any]:
    """续读（1009）：正文 / 图片 / 附件沿用上一版（这次只为评论开页），评论和上一版并集合并，comment_load 重算缺口。
    keep_order（1017 一级评论续翻）：这次只有首屏 + 接着翻的楼，保持老顺序、新楼接在后面。
    refresh_media（1212）：上一版没下成的媒体（failed_media_keys）——其中正文图 / 封面 / 视频换用这次页面上的新地址再下。"""
    keep_order = keep_order or bool(expanded)
    merged = xhs.merge_comments(old.get("comments") or [], source.get("comments") or [], expanded,
                                keep_old_order=keep_order)
    new_cl = source["capture"].get("comment_load")
    if new_cl is not None:
        new_cl = {**new_cl, "fill_last_at": captured_at}
    cl = xhs.merge_comment_load((old.get("capture") or {}).get("comment_load"), new_cl,
                                expanded or {str(c.get("comment_id") or "") for c in source.get("comments") or []}, merged)
    before = sum(len(c.get("sub_comments") or []) for c in old.get("comments") or [])
    after = sum(len(c.get("sub_comments") or []) for c in merged)
    log(f"续读合并：一级 {len(old.get('comments') or [])} → {len(merged)} 楼，楼中楼 {before} → {after} 条")
    old_cap = old.get("capture") or {}
    capture = {**old_cap, **source["capture"], "comment_load": cl}
    if old_cap.get("comments_complete") is True or (new_cl or {}).get("has_more") is False:
        capture["comments_complete"] = True if (new_cl or {}).get("has_more") is not True else capture.get("comments_complete")
    # 1026（作者：抓全部评论后「有一些它会不齐」）：上一版已经一页一页翻到底了，这次只是按楼数上限读前几楼 / 只展开几楼的续读——
    # 这次的 has_more=true 只说明「楼数上限外还有」，不说明存档缺楼。以前直接拿这次的盖掉：翻到底的 306 楼被记回「没读全、还有下一页」，
    # 游标退回第 20 楼（真库 22 篇这样）。现在翻到底的结论和最深的游标留着，这次读的样子另记在 last_read。
    if (old_end or reached_end(old_cap)) and not reached_end(source["capture"]):
        last = {k: (new_cl or {}).get(k) for k in ("floor_limit", "floors_loaded", "has_more", "stop_reason")}
        cl = {**(cl or {}), "has_more": False, "stop_reason": "end", "last_read": last,
              "floors_loaded": max(_int((cl or {}).get("floors_loaded")), len(merged))}
        cl["partial"] = False
        capture["comment_load"] = cl
        capture["comments_complete"] = True
    capture["comments_cursor"] = deepest_cursor(merged, old_cap.get("comments_cursor"),
                                                source["capture"].get("comments_cursor")) or capture.get("comments_cursor")
    note = {**(old.get("note") or {})}
    if (source.get("note") or {}).get("xsec_token"):
        note["xsec_token"] = source["note"]["xsec_token"]
    note = _refresh_failed_urls(note, source.get("note") or {}, set(refresh_media or ()), log)
    return {**old, "comments": merged, "note": note, "capture": capture}


def _log_comment_load(source: dict[str, Any], log) -> None:
    """评论读到哪一步、缺多少，进同步记录（1008 Owner：缺口要让人看到，不能悄悄少一截）。
    1009：缺口按设置里的楼数现算（comment_fill.scope），读不完的后台自动接着读。"""
    floors = floor_target()
    sc = scope(source, floors)
    cl = (source.get("capture") or {}).get("comment_load") or {}
    item_id = domain.item_id(xhs.SOURCE, source["source_id"])
    title = (source.get("note") or {}).get("title")
    try:
        from ... import synclog
        if sc["missing"] > 0:
            main = max(sc["gaps"], key=lambda g: g["missing"])["reason"]
            why = reason_text(main)
            synclog.note("comments", item_id, False, title=title,
                         reason=f"{floors_label(floors)}的楼中楼还缺 {sc['missing']} 条（{why}），后台自动接着读",
                         code="COMMENTS_PARTIAL", retry=["comments", item_id, "--fill"])
            log(f"评论：楼中楼还缺 {sc['missing']} 条（{why}）")
        elif int(cl.get("fill_attempts") or 0) > 0:
            synclog.note("comments", item_id, True, title=title)
    except Exception as exc:  # noqa: BLE001
        print(f"[synclog] {errtext(exc)}", file=sys.stderr)


def _main_gap_reason(cl: dict[str, Any]) -> str:
    gaps = cl.get("gaps") or []
    if not gaps:
        return str(cl.get("stop_reason") or "")
    return max(gaps, key=lambda g: int(g.get("missing") or 0)).get("reason") or str(cl.get("stop_reason") or "")


def _fillable(cl: dict[str, Any]) -> bool:
    """（1008 旧口径，只看读取组件报的缺口；1009 起排程看 comment_fill.survey）这份 comment_load 里有没有能续的缺口。"""
    if int(cl.get("replies_missing") or 0) <= 0:
        return False
    return any(g.get("reason") in xhs.RESUMABLE_GAPS and g.get("comment_id") for g in cl.get("gaps") or [])


def fill_targets(cl: dict[str, Any]) -> list[str]:
    """要续读的楼（comment_id），缺得多的在前。"""
    gaps = [g for g in cl.get("gaps") or [] if g.get("reason") in xhs.RESUMABLE_GAPS and g.get("comment_id")]
    gaps.sort(key=lambda g: -int(g.get("missing") or 0))
    return [str(g["comment_id"]) for g in gaps]


RETRY_MEDIA_ROLES = ("comment_image", "comment_audio", "note_image", "video_cover", "video")
# 这些角色只在设置开着时才下（media_plan 看 downloadImages / downloadVideo）：关着时不算缺口，免得自愈空转
_SETTING_FOR_ROLE = {"note_image": "downloadImages", "video_cover": "downloadImages", "video": "downloadVideo"}


def _media_key(m: dict[str, Any]) -> tuple:
    role = m.get("role")
    if role == "comment_audio":
        return (role, str(m.get("comment_id") or ""))
    return (role, str(m.get("comment_id") or ""), int(m.get("index") or 0))


def _media_gap(m: dict[str, Any], object_dir: Path | None, opts: dict[str, Any] | None) -> bool:
    if m.get("role") not in RETRY_MEDIA_ROLES:
        return False
    setting = _SETTING_FOR_ROLE.get(str(m.get("role")))
    if opts is not None and setting and not opts.get(setting, True):
        return False
    if m.get("download_status") == "failed":
        return True
    if object_dir is not None and m.get("download_status") == "ok":
        from ... import ingest as ingest_mod
        return not ingest_mod.media_present(m, object_dir)   # 记成下好了、文件却不在 / 是 0 字节
    return False


def failed_media_keys(manifest: dict[str, Any] | None, object_dir: Path | None = None,
                      opts: dict[str, Any] | None = None) -> set[tuple]:
    """1212：上一版 manifest 里没下成（download_status=failed）的正文图 / 封面 / 视频 / 评论图 / 语音——续读时就算评论没变也要重下。
    给了 object_dir 时，记成 ok 但文件不在盘上 / 是 0 字节的也算（审计 P1-3/P1-4）。"""
    return {_media_key(m) for m in (manifest or {}).get("media") or [] if _media_gap(m, object_dir, opts)}


def ok_media_keys(manifest: dict[str, Any] | None) -> set[tuple]:
    return {_media_key(m) for m in (manifest or {}).get("media") or [] if m.get("download_status") == "ok"}


def media_gaps(source_key: str, source_id: str, meta: dict[str, Any] | None = None,
               opts: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """已入库这篇当前版本的纯媒体缺口（只读本地）：没下成、或记成下好了文件却不见了的正文图 / 视频 / 评论图 / 语音。
    设置里关了的（不下视频 / 不下图）不算。读不到 manifest 的不算（那是「没有清单」，不归这里补）。"""
    obj = storage.object_dir(source_key, source_id)
    try:
        meta = meta or storage.read_json(obj / "meta.json")
        manifest = storage.read_json(storage.raw_dir(source_key, source_id, int(meta["current_version"])) / "manifest.json")
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [m for m in manifest.get("media") or [] if _media_gap(m, obj, opts)]


def _with_audio_ids(plan: list[dict[str, Any]], source: dict[str, Any]) -> list[dict[str, Any]]:
    """语音下载任务带上 audio_id（复用前和旧条目核对是不是同一条语音；manifest 条目也记下它）。"""
    ids: dict[str, str] = {}
    for c in source.get("comments") or []:
        for group in [c, *(c.get("sub_comments") or [])]:
            audio = group.get("audio") if isinstance(group.get("audio"), dict) else None
            if audio and audio.get("audio_id"):
                ids[str(group.get("comment_id") or "")] = str(audio["audio_id"])
    out = []
    for t in plan:
        if t.get("role") == "comment_audio" and ids.get(str(t.get("comment_id") or "")):
            t = {**t, "audio_id": ids[str(t["comment_id"])]}
        out.append(t)
    return out


def _reuse_media(source: dict[str, Any], raw_dir: Path, rel_prefix: str, old_manifest: dict[str, Any] | None,
                 object_dir: Path, *, progress=None) -> dict[str, Any]:
    """续读 / 媒体自愈写新版本时：上一版已经下好的图 / 视频 / 语音直接引用旧版本的文件（RAW 不可变，引用安全；识图按资产路径复用，
    不会把整篇图重识一遍），只下这次新冒出来的、上次没下成的、文件不见了的。
    1212（审计 P1-4）：逐张按位置 + 资产标识复用（adapter.media_ident；语音再核 audio_id）——同一楼第 1 张图从 A 换成 B 时重下 B，
    不再按 (comment_id, 序号) 把 A 当成 B 存进新版本；同一楼里一张没下成也不连带整组重下。
    设置里关了下载视频 / 图片：上一版已有的照样带进新版本（不因设置丢旧资产），新的不下。"""
    from ... import ingest as ingest_mod
    from ...ai_config import sync_options
    opts = sync_options()
    plan = _with_audio_ids(xhs.media_plan(source, opts), source)
    full = _with_audio_ids(xhs.media_plan(source, {**opts, "downloadImages": True, "downloadVideo": True}), source)
    return ingest_mod.download_plan(plan, raw_dir, rel_prefix, progress=progress, reuse_from=old_manifest or {"media": []},
                                    object_dir=object_dir, ident=xhs.media_ident, reuse_also=full)


def _refresh_failed_urls(note: dict[str, Any], fresh_note: dict[str, Any], keys: set[tuple], log) -> dict[str, Any]:
    """1212（审计 P1-22）：续读 / 自愈开页拿回的新正文里，上一版没下成的正文图 / 封面 / 视频换用这次的地址（CDN 签名会过期，
    一直拿旧地址重试永远 no_gain）。只换没下成的那几项；同一位置的图换了资产（标识不同）不换——正文沿用上一版。"""
    if not keys:
        return note
    note = dict(note)
    fresh_imgs = {int(i.get("index") or 0): i for i in fresh_note.get("images") or [] if isinstance(i, dict)}
    images = [dict(i) for i in note.get("images") or [] if isinstance(i, dict)]
    changed = 0
    for img in images:
        idx = int(img.get("index") or 0)
        if not ({("note_image", "", idx), ("video_cover", "", idx)} & keys):
            continue
        got = fresh_imgs.get(idx)
        if not got or not got.get("url") or got.get("url") == img.get("url"):
            continue
        a, b = xhs.media_ident(img.get("url")), xhs.media_ident(got.get("url"))
        if a and b and a != b:
            continue
        img.update({k: got[k] for k in ("url", "original_url", "preview_url") if got.get(k)})
        changed += 1
    if images:
        note["images"] = images
    fresh_video = fresh_note.get("video") if isinstance(fresh_note.get("video"), dict) else None
    if ("video", "", 1) in keys and fresh_video and fresh_video.get("video_url"):
        note["video"] = {**(note.get("video") or {}), "video_url": fresh_video["video_url"],
                         "backup_urls": fresh_video.get("backup_urls") or []}
        changed += 1
    if changed:
        log(f"续读合并：{changed} 个没下成的正文图 / 视频换用这次页面上的新地址")
    return note


def ingest_fill(parsed: dict[str, Any], conn, existing: dict[str, Any], *, log, progress=None, comment_floors=None,
                budget_left=None, expand_floors: list[str] | None = None, fill_budget_s: int | None = None,
                expand_resume: list[str] | None = None, floors_resume: str | None = None, origin: str, actor: str,
                ingest_kind: str, note: str | None, created_at: str, risk_box: list | None = None) -> dict[str, Any]:
    """评论续读（ingest_url fill=True，要求已归档）：这次开页只为评论——不做附件网页探测、不碰登录号补看；
    正文 / 图片沿用上一版，评论和上一版并集合并（调小楼数不删已抓的）；**没多拿到任何评论就不写新版本**；
    写新版本时上一版下好的图 / 视频 / 语音直接引用旧文件（不重下、不重识图）。
    1025 第二波 PR⑤b 从 ingest.ingest_url / _finish_fill 搬来（内容不变），经来源接口的 fill 调进来。"""
    from ... import index as index_mod, ingest as ingest_mod, problems
    sid = parsed["note_id"]
    object_dir = storage.object_dir(xhs.SOURCE, sid)
    old_meta = storage.read_json(object_dir / "meta.json")
    old_dir = storage.raw_dir(xhs.SOURCE, sid, old_meta["current_version"])
    old_source = storage.read_json(old_dir / "source.json")
    old_manifest = storage.read_json(old_dir / "manifest.json") if (old_dir / "manifest.json").exists() else None
    old_web = storage.read_json(old_dir / "web_raw.json") if (old_dir / "web_raw.json").exists() else None
    if not parsed.get("xsec_token"):
        parsed = {**parsed, "xsec_token": (old_source.get("note") or {}).get("xsec_token")}

    log(f"MCP {xhs.MCP_TOOL} @ {xhs.MCP_ENDPOINT}")
    if progress:
        kw = xhs._detail_kwargs(comment_floors, expand_floors, fill_budget_s)
        cap = int(kw.get("timeout") or 600) // 60
        progress("read", f"打开这篇，把评论一楼一楼展开读下来（热门笔记要几分钟到十几分钟，最多 {cap} 分钟）")
    raw = xhs._fetch_with_retry(parsed, log=log, comment_floors=comment_floors, budget_left=budget_left,
                                expand_floors=expand_floors, fill_budget_s=fill_budget_s, progress=progress,
                                expand_resume=expand_resume, floors_resume=floors_resume)
    problems.resolve("ingest", None)  # 抓到了 = 读取服务好着：之前「服务没起来 / 超时」那几条步骤级问题算解决
    risk = xhs.detail_risk(raw)
    if risk and risk_box is not None:
        # 1213 P0：这次取得的评论照下面同一套并集合并存下，ingest_url 存完再抛（续读停在这里，不算这篇的失败）
        log(f"续读：读取组件同时报了限制（{risk.get('code')}）：这次取得的先合并存下，再停")
        risk_box.append(xhs.risk_error(risk))

    expanded = set(expand_floors or [])
    keep_order = bool(floors_resume)
    captured_at = ingest_mod.now_iso()
    if progress:
        progress("merge", "评论读回来了：和存下的合并")
    fresh = xhs.normalize(raw, parsed, captured_at=captured_at, web_probe=None)
    # 1026：续读状态里记着「这篇翻到底过」（老版本被浅的续读盖掉了的那 22 篇由 remember_reached_end 补记）也算
    old_end = _int(load_state(xhs.SOURCE, sid).get("floors_done")) >= FLOOR_ALL
    # 1212：上一版没下成 / 文件不见了的媒体（含视频）；正文图 / 视频这次换用新页面上的地址（_merge_fill refresh_media）
    from ...ai_config import sync_options
    retry_keys = failed_media_keys(old_manifest, object_dir, sync_options())
    source = _merge_fill(fresh, old_source, expanded, captured_at, log, keep_order=keep_order, old_end=old_end,
                         refresh_media=retry_keys)
    not_found = list(((raw.get("data") or {}).get("comment_load") or {}).get("floors_not_found") or [])         if isinstance(raw, dict) else []
    meta_path = object_dir / "meta.json"
    subs = sum(len(c.get("sub_comments") or []) for c in source["comments"])
    base = {"hit": False, "item_id": old_meta["item_id"], "note_id": sid, "kind": old_meta.get("kind"),
            "failed": [], "comments": len(source["comments"]), "sub_comments": subs,
            "comments_complete": source["capture"].get("comments_complete"),
            "attachments_status": old_meta.get("attachments_status"), "floors_not_found": not_found,
            # 1212：这一次读取组件的判停 / 点了几次（没多拿到时不写新版本，fill_one 从归档里只能读到上一版的）
            "comment_load": (fresh.get("capture") or {}).get("comment_load"),
            "exit_code": ingest_mod.EXIT_OK}
    # 1212：签名按普通字段比（文字 / 图片标识集合 / 语音标识 / 转写），同 ID 新冒出来的图、语音、转写也算多拿到；
    # 评论没变但上一版有没下成的媒体（图 / 语音），这次也照常下、下成了才出新版本
    same = xhs.comments_signature(source["comments"]) == xhs.comments_signature(old_source.get("comments") or [])
    if same and not retry_keys:
        log("续读：这次没多拿到评论，不写新 RAW 版本，只更新 last_checked_at")
        meta = ingest_mod._touch_checked(meta_path, old_meta["item_id"], captured_at)
        return {**base, "refreshed_unchanged": True, "version": meta["current_version"],
                "raw_dir": storage.raw_dir(xhs.SOURCE, sid, meta["current_version"]), "manifest": None}
    if same:
        log(f"续读：评论没多，但上一版有 {len(retry_keys)} 个图 / 语音没下成，这次重下")
    _log_comment_load(source, log)
    with storage.stage_version(xhs.SOURCE, sid) as stg:
        log(f"续读暂存 → {stg.path.name}")
        storage.write_json(stg.path / "mcp_raw.json", raw)
        # 这次没探测附件：沿用上一版的网页探测结果（附件补查按它判断），并注明出处
        storage.write_json(stg.path / "web_raw.json", old_web if old_web is not None else
                           {"ok": None, "error": "评论续读不探测附件（沿用上一版）"})
        storage.write_json(stg.path / "source.json", source)
        manifest0 = _reuse_media(source, stg.path, f"raw/{stg.path.name}", old_manifest, object_dir, progress=progress)
        if same and not (retry_keys & ok_media_keys(manifest0)):
            # 评论没变、上次没下成的这次也一个都没下成：不出一个和上一版一样的新版本（暂存随 with 丢弃）
            log("续读：没下成的图 / 语音这次还是没下成，不写新 RAW 版本，留作待补")
            meta = ingest_mod._touch_checked(meta_path, old_meta["item_id"], captured_at)
            return {**base, "refreshed_unchanged": True, "media_retry": "no_gain", "media_pending": len(retry_keys),
                    "version": meta["current_version"],
                    "raw_dir": storage.raw_dir(xhs.SOURCE, sid, meta["current_version"]), "manifest": None}
        try:
            # 和完整重抓同一套保留规则（merge_meta）：抓取产生不了的字段在锁里按当前 meta 原样带上
            version, manifest, meta = ingest_mod._commit_version(
                conn, parsed, stg, manifest0, source=source, sha=index_mod.normalized_source_sha256(source),
                # 评论没变、只是补下成了上次没下成的媒体：source 指纹和上一版一样，不能再按指纹判「没变」丢掉；
                # 同时在单篇锁内核对基线版本未变，防止续读下图期间另一入口已写入更新版本
                captured_at=captured_at, expect_existing=True, check_sha=not same,
                expected_version=int(old_meta["current_version"]),
                meta_kw=dict(origin=origin, actor=actor, ingest_kind=ingest_kind, note=note), log=log)
        except ingest_mod._Discarded as d:
            return {**base, **ingest_mod._discarded_summary(conn, parsed, d.reason, source, log)}
    raw_dir = storage.raw_dir(xhs.SOURCE, sid, version)
    failed = [m for m in manifest["media"] if m["download_status"] == "failed"]
    return {**base, "refreshed_unchanged": False, "version": version, "raw_dir": raw_dir, "manifest": manifest,
            "failed": failed, "exit_code": ingest_mod.EXIT_MISSING_CONTENT if failed else ingest_mod.EXIT_OK}
