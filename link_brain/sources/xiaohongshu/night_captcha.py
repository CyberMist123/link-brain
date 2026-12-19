"""夜里撞验证：先不叫人，连着两晚都还在才叫（1011，作者定「夜里正常跑就行」；1212 删掉了自动自查）。

事实（作者本机 10-06 / 10-08 / 10-10 / 10-11 夜跑）：读收藏一开页就弹滑块。以前一撞就全晚停车、凌晨 4 点推给用户，等于纯噪音。

现在，**只在没人看着的时候**（夜跑脚本 / 包内 nightly / 后台补评论设了 `LINK_BRAIN_UNATTENDED`；1019 起白天撞的也一样）：
1. 撞到验证码（`CAPTCHA_REQUIRED`，或限制起因是验证码的 `RISK_HOLD`）不当场推送：问题记录登记成
   `TRANSIENT.NIGHT_CAPTCHA`（只在列表里，「夜里弹了验证（不是掉登录）」）；限制由读取组件照写、照拦。
2. `captcha-recover`（夜跑在碰号步骤退出 5 后调）**不再开页自查、不再自动解除**（1212 契约 §6：`/risk/probe` 已废除，
   12-11 收藏页签连撞三次就是「自查只看主页 → 判干净 → 又切收藏页签」）。它只做两件事：
   - 限频冷却（`XHS_RATE_LIMITED`）：等到点（`--wait`），回 0 让夜跑接着跑（下一个请求就是读取组件的自探，沿用 1015）。
   - 验证码类限制（global 或收藏页签）：记下今晚没恢复；**连着两晚**都这样才推一次 `NEEDS_HUMAN.CAPTCHA_REQUIRED`
     （跨晚去重：同一晚只推一次）。退出 5，今晚就停。解除只认读取组件的同域证据（验证窗口）或人亲手确认。
掉登录、安全跳转（ACCOUNT_RISK）这些一律照旧：当场停、当场推、要人处理。

状态：`~/.link-brain/night-captcha.json`（`LINK_BRAIN_HOME` 可改）= {"nights": {"YYYY-MM-DD": {...}}}，只留最近 14 晚。
"夜跑日" = 当地时间往前推 3 小时的日期（03:00 换日：04:00 的夜跑和它白天续上的后台补评论算同一晚）。
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from ... import storage
from ...errtext import errtext

ENV_UNATTENDED = "LINK_BRAIN_UNATTENDED"
ENV_COOLDOWN = "LWA_CAPTCHA_COOLDOWN_MIN"
COOLDOWN_MIN_DEFAULT = 45.0
COOLDOWN_MIN_FLOOR = 30.0          # 和读取服务的下限一致：再小也按 30 分钟
STATE_NAME = "night-captcha.json"
NIGHTS_KEPT = 14
DAY_SHIFT_HOURS = 3
ESCALATE_NIGHTS = 2
STEP = "login"
CODE_DEFERRED = "TRANSIENT.NIGHT_CAPTCHA"
CODE_HUMAN = "NEEDS_HUMAN.CAPTCHA_REQUIRED"
CAPTCHA = "CAPTCHA_REQUIRED"
SAY = "小红书弹了验证（不是掉登录）"

# 结论 → (退出码, 一句话)。0 = 限频冷却到点（夜跑接着跑碰号步骤）；5 = 今晚就停；1 = 出错（EXIT_BUSY 留着给老调用方认）
EXIT_OK, EXIT_ERROR, EXIT_STOP, EXIT_BUSY = 0, 1, 5, 6


def _now() -> datetime:
    return datetime.now().astimezone()


def unattended() -> bool:
    """这一趟有没有人看着：夜跑脚本 / 包内 nightly / 后台补评论会设 LINK_BRAIN_UNATTENDED。"""
    return bool(str(os.environ.get(ENV_UNATTENDED) or "").strip())


def set_unattended(tag: str) -> None:
    """进程内标记「没人看着」（子进程跟着继承）。"""
    os.environ[ENV_UNATTENDED] = tag or "1"


def cooldown_min(value: float | None = None) -> float:
    if value is None:
        try:
            value = float(os.environ.get(ENV_COOLDOWN) or COOLDOWN_MIN_DEFAULT)
        except ValueError:
            value = COOLDOWN_MIN_DEFAULT
    return max(COOLDOWN_MIN_FLOOR, float(value))


def night_key(now: datetime | None = None) -> str:
    return ((now or _now()) - timedelta(hours=DAY_SHIFT_HOURS)).date().isoformat()


# ---------------------------------------------------------------- 状态文件

def state_path():
    return storage.link_brain_home() / STATE_NAME


def load_state() -> dict[str, Any]:
    try:
        data = storage.read_json(state_path())
    except (OSError, ValueError):
        return {"nights": {}}
    if not isinstance(data, dict) or not isinstance(data.get("nights"), dict):
        return {"nights": {}}
    return data


def _update_night(key: str, **fields: Any) -> dict[str, Any]:
    """改一晚的记录（锁里读改写，只留最近 NIGHTS_KEPT 晚）。写不进去不抛（fail-open：最多少一次去重）。"""
    try:
        with storage.file_lock("night-captcha", wait_s=10, owner="night-captcha"):
            data = load_state()
            night = dict(data["nights"].get(key) or {})
            for k, v in fields.items():
                if k == "incidents_add":
                    night["incidents"] = int(night.get("incidents") or 0) + int(v)
                else:
                    night[k] = v
            data["nights"][key] = night
            keep = sorted(data["nights"])[-NIGHTS_KEPT:]
            data["nights"] = {k: data["nights"][k] for k in keep}
            storage.write_json(state_path(), data)
            return night
    except Exception as exc:  # noqa: BLE001
        print(f"[验证自查] 状态没写上（{errtext(exc)}）", file=sys.stderr)
        return dict(fields)


def night(key: str | None = None) -> dict[str, Any]:
    return dict(load_state()["nights"].get(key or night_key()) or {})


# ---------------------------------------------------------------- 撞上时：要不要先不叫用户

def _hold_code() -> str:
    """本机限制文件里的起因码（任何范围；有验证码类的就报它）。"""
    try:
        from . import accounts
        codes = [str(h.get("code") or "") for h in accounts.restrictions_from_files()]
    except Exception:  # noqa: BLE001
        return ""
    return CAPTCHA if CAPTCHA in codes else (codes[0] if codes else "")


def defer(code: str | None) -> bool:
    """这次撞的事要不要先不叫用户：验证码（或熔断起因是验证码的 RISK_HOLD）。
    1019 作者：非用户本人不可的才叫用户——白天撞的验证也一样先冷却自查（以前只在没人看着时；10-19 21:15 白天推了，22:00 自查无验证）。"""
    sub = str(code or "").rsplit(".", 1)[-1]
    if sub == CAPTCHA:
        return True
    return sub == "RISK_HOLD" and _hold_code() == CAPTCHA


def report_deferred(reason: str) -> dict[str, Any] | None:
    """撞上验证、先不叫用户：登记一条 TRANSIENT（只在问题列表里），这一晚记一次出事。永不抛。"""
    from ... import problems
    key = night_key()
    now = _now().isoformat(timespec="seconds")
    n = _update_night(key, incidents_add=1, last_at=now)
    if not n.get("first_at"):
        n = _update_night(key, first_at=now)
    tail = "今晚用号的步骤先停（不叫你）；连着两晚都还在才叫你。想现在处理就在设置里点「打开验证」"
    text = f"{SAY}：{reason}"[:200] + f"。{tail}"
    try:
        return problems.report(STEP, "TRANSIENT.NIGHT_CAPTCHA", text)
    except Exception as exc:  # noqa: BLE001
        print(f"[验证自查] 问题记录没写上（{errtext(exc)}）", file=sys.stderr)
        return None


# ---------------------------------------------------------------- 冷却后自查

def _since(hold: dict[str, Any] | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str((hold or {}).get("since"))).astimezone()
    except (TypeError, ValueError):
        return None


def _out(result: str, exit_code: int, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": exit_code == EXIT_OK, "code": "" if exit_code == EXIT_OK else result, "message": message,
            "result": result, "exit": exit_code, **extra}


def _mark_unrecovered(key: str, why: str, *, now: datetime) -> dict[str, Any]:
    """今晚没恢复：记下；昨晚也没恢复 → 推一次 NEEDS_HUMAN（用户要知道了）。返回 {escalated}。"""
    from ... import problems
    _update_night(key, result="unrecovered", why=why[:160])
    prev_key = (datetime.fromisoformat(key) - timedelta(days=1)).date().isoformat()
    prev = load_state()["nights"].get(prev_key) or {}
    tonight = load_state()["nights"].get(key) or {}
    if tonight.get("escalated"):
        return {"escalated": False}  # 今晚已经叫过用户了：不再登记
    if prev.get("result") != "unrecovered":
        problems.report(STEP, "TRANSIENT.NIGHT_CAPTCHA",
                        f"{SAY}：{why}。今晚先停（不叫你）；明晚冷却后再看一眼，连着两晚都这样才叫你")
        return {"escalated": False}
    _update_night(key, escalated=now.isoformat(timespec="seconds"))
    problems.resolve(STEP, None, CODE_DEFERRED)
    problems.report(STEP, "NEEDS_HUMAN.CAPTCHA_REQUIRED",
                    f"{SAY}：连着 {ESCALATE_NIGHTS} 晚验证都还在（{why}）。点「打开验证」，窗口打开后点一下"
                    "「收藏」页签；出现滑块就拖完再关窗，没出现就直接关窗")
    return {"escalated": True}


def recover(*, cooldown: float | None = None, wait: bool = False, max_wait_min: float | None = None,
            sleep: Callable[[float], None] = time.sleep, now_fn: Callable[[], datetime] = _now,
            lock_wait_s: float = 300) -> dict[str, Any]:
    """夜跑碰号步骤退出 5 之后调（见模块说明）。返回 §1 形状 + result / exit。永不抛（读不到限制 → result=error）。
    1212：不开页、不调 /risk/probe、不解除任何限制；cooldown / lock_wait_s 只为老调用方保留，不再起作用。
    wait=True 只对限频冷却有用：冷却没到就在这里等（每分钟醒一次；最多 max_wait_min 分钟），等的时候不开任何页。"""
    from . import accounts
    del cooldown, lock_wait_s
    now0 = now_fn()
    key = night_key(now0)
    try:
        restrictions = accounts.active_restrictions(now=now0)
    except Exception as exc:  # noqa: BLE001
        return _out("error", EXIT_ERROR, f"读不到账号限制：{exc}")
    hold = accounts._pick(restrictions, "general", now0) or accounts._pick(restrictions, "favorites", now0)
    if not hold:
        return _out("no_hold", EXIT_STOP, "现在没有拦用号的限制（今晚停下的碰号步骤不自动补跑）")
    code = str(hold.get("code") or "")
    if accounts.is_rate_limited(hold):
        return _rate_limit_wait(hold, wait=wait, max_wait_min=max_wait_min, sleep=sleep, now_fn=now_fn)
    if code != CAPTCHA:
        return _out("not_captcha", EXIT_STOP, f"限制的起因是 {code}，不是验证码：照旧等人处理", hold_code=code)
    scope = accounts.restriction_scope(hold)
    where = "收藏页签上的验证" if scope == "favorites" else "验证"
    when = _since(hold)
    why = f"{when:%H:%M} 弹的{where}还在" if when else f"{where}还在"
    out = _mark_unrecovered(key, why, now=now_fn())
    _update_night(key, scope=scope)
    return _out("still_held", EXIT_STOP,
                f"{why}：夜里不再自动探查，今晚用号的步骤先停" + ("，已提醒（连着两晚了）" if out.get("escalated") else "（不叫你）"),
                hold_code=code, scope=scope, **out)


def _rate_limit_wait(hold: dict[str, Any], *, wait: bool, max_wait_min: float | None,
                     sleep: Callable[[float], None], now_fn: Callable[[], datetime]) -> dict[str, Any]:
    """1015：限频冷却（XHS_RATE_LIMITED）不用 /risk/probe——读取组件到点自己放行请求当自探、成功自动清。
    这里只等：冷却没到 → cooling（retry_after_s / ready_at）；wait=True 且能等到 → 等到点后回 cleared（退出 0，
    夜跑接着跑停下的碰号步骤，第一个请求就是自探）。不登记、不推送。"""
    from . import accounts
    until = accounts.rate_limit_until(hold)
    left = (until - now_fn()).total_seconds() if until else 0.0
    if left > 0:
        cap = None if max_wait_min is None else max_wait_min * 60
        if not wait or (cap is not None and left > cap):
            return _out("cooling", EXIT_STOP, accounts.rate_limit_text(hold), retry_after_s=int(left) + 1,
                        ready_at=until.isoformat(timespec="seconds"), hold_code=accounts.RATE_LIMIT_CODE)
        print(f"[限频冷却] 小红书说访问太频繁，等到 {until:%H:%M} 再接着跑（这期间不开任何页）", file=sys.stderr)
        while left > 0:
            sleep(min(60.0, left))
            left = (until - now_fn()).total_seconds()
    return _out("cleared", EXIT_OK, "限频冷却到点：接着跑（下一个用号请求就是自探，成功读取组件自动恢复）",
                hold_code=accounts.RATE_LIMIT_CODE)


# ---------------------------------------------------------------- CLI

def add_parser(sub) -> None:
    p = sub.add_parser("captcha-recover",
                       help="夜跑碰号步骤撞限制后调：限频冷却到点退出 0；验证码类只记今晚、连着两晚才提醒，退出 5（1212 起不再开页自查）")
    p.add_argument("--cooldown-min", dest="cooldown_min", type=float, default=None,
                   help="（1212 起不再起作用，保留给老夜跑脚本）")
    p.add_argument("--wait", action="store_true", help="限频冷却没到就在这里等（不开任何页）")
    p.add_argument("--max-wait-min", dest="max_wait_min", type=float, default=None,
                   help="--wait 最多等几分钟（超过就不等、退出 5）")


def run(args) -> int:
    import contextlib
    from ...read import dump_json
    with contextlib.redirect_stdout(sys.stderr):
        out = recover(cooldown=getattr(args, "cooldown_min", None), wait=bool(getattr(args, "wait", False)),
                      max_wait_min=getattr(args, "max_wait_min", None))
    print(f"captcha-recover: {out['message']}", file=sys.stderr)
    dump_json(out)
    return int(out["exit"])
