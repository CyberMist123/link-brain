"""唯一夜跑编排。计划任务、薄包装及 CLI 共用同一预算和结果。"""
from __future__ import annotations
from .errtext import errtext

import os
import tempfile
import re
import sys

import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import procs, storage, synclog
from .sources.xiaohongshu import accounts

# ---------------------------------------------------------------- 参数（默认值照原来的夜跑脚本）

BUDGET_MIN = 405          # 计划任务执行时限 7 小时（420 分钟），留 15 分钟给收尾
TASK_LIMIT_HOURS = 7      # 计划任务的 ExecutionTimeLimit（sync_schedule.install 用）
STUCK_MIN = 180           # 收藏同步 running 但这么多分钟没进展 → 登记「像是卡住了」（要人处理）
SYNC_RETRY_WAIT_MIN = 25  # 读列表失败后按待办补抓前的间隔
SECRET_TIMEOUT_SEC = 60   # 取 key 的命令最多等多久（密码库卡住也不能拖死整晚）
LOG_ROTATE_BYTES = 10 * 1024 * 1024
START_MARK = "=== 夜跑开始 ==="
END_MARK = "=== 夜跑结束 ==="

# 超时杀树时放过的映像名前缀：读取服务（procs 默认）+ 上游 xiaohongshu-mcp 的服务 / 登录程序。
# 本机还有别的要放过的程序：环境变量 LINK_BRAIN_KILL_EXCLUDE（逗号分隔的映像名前缀）追加。
KILL_EXCLUDE = (*procs.READER_IMAGE_PREFIXES, "xiaohongshu-mcp", "xiaohongshu-login")

EXIT_OK, EXIT_ERROR, EXIT_MISSING, EXIT_NEEDS_HUMAN, EXIT_BUSY = 0, 1, 2, 5, 6
# 子命令退出 3 = 没做完，但原因已登记在它自己那一步（sync.favorites / embed）：夜跑不重试、不另登记 nightly.<步骤>
STEP_EXIT_REGISTERED = 3
REGISTERED_STEP = {"sync-favorites": "sync.favorites", "embed": "embed", "enrich-pending": "ai.summary"}
REPAIR_MAX_MIN = 30

SYNC_STEP = "sync-favorites"
REFINE_STEP = "vision --refine"
VISION_KEY_STEPS = ("enrich --pending", "vision --upgrade")  # 也注入免费识图 key（第一层识图的备用）
AUDIT_STEP = "attachments --audit"
TAIL_STEP = "attachments --recheck --logged-in-tail"
KEYS_STEP = "gemini-keys"  # 取免费 key 单独记一步：精细识图没 key 照样成功，别把「取 key 失败」顺手标成已解决
EMBED_STEP = "embed"
CATCH_UP_STEP = "index catch-up"
ENV_STEP_LIMIT = storage.ENV_STEP_LIMIT   # 1210：这一步实际给了几分钟（总时间不够时比 timeout_min 短），子进程据此自己收手
RECOVER_STEP = "captcha-recover"
SNAPSHOT_SYNC_STEP = "sync-favorites --from-snapshot"
# 1217：Chrome 扩展推来的待抓队列（mac_queue）。排在收藏同步前、碰号；队列空就整步跳过（不起子进程）。
# 篇间自己歇 60–180 秒、一趟最多 10 篇；号不能用 / 被占用时它自己让出（退出 0），撞验证退出 5 照常停今晚的碰号步骤
MAC_STEP = "mac-queue run"
# 1011：撞验证后冷却自查——冷却最多等这么久（等的时候不开页）；自查恢复后至少还要剩这么多分钟才值得接着跑碰号步骤
RECOVER_MAX_WAIT_MIN = 90
RECOVER_MIN_LEFT_MIN = 60
# 1218：碰号步骤给前台（她点的导入 / 手动抓评论）让了号（退出 6、已确认释放）：最多等这么久看号空出来，
# 空出来、没有验证 / 限制、剩的时间还够，就接着跑今晚剩下的碰号步骤（收藏同步停在半路的，按名单补抓剩下的）
YIELD_WAIT_MAX_MIN = 20
YIELD_POLL_S = 30


@dataclass
class Step:
    name: str                    # 日志 / 问题记录里的名字（slug 后 = nightly.<名>，和原脚本一致，问题记录接得上）
    args: list[str]              # `python -m link_brain` 后面的参数
    timeout_min: float           # 这一步的时限
    account: bool = False        # 碰号：碰号步骤退出 5 之后跳过
    reserve_min: float = 15      # 给后面收尾步骤留的分钟数（总预算不够时本步自动缩短）
    quiet_stdout: bool = False   # 标准输出不进日志（大 JSON）
    argv: list[str] | None = None  # 测试 / 特殊用途：整条命令行（给了就不拼 python -m link_brain）

    def command(self, python: str) -> list[str]:
        return list(self.argv) if self.argv else [python, "-m", "link_brain", *self.args]


ALBUM_STEP = "albums sync"
GUEST_STEP = "attachments --recheck --guest-only"


def default_steps() -> list[Step]:
    videos = Step("videos --transcribe", ["videos", "--all", "--transcribe", "--budget-min", "20"], 25)
    enrich = Step("enrich --pending", ["enrich", "--pending", "--budget-min", "60"], 70)
    return [
        Step(MAC_STEP, ["mac-queue", "run", "--limit", "10", "--budget-min", "40"], 45, True),
        Step(SYNC_STEP, ["sync-favorites", "--limit", "0", "--budget-min", "150", "--wait-lock-min", "0"], 170, True),
        Step("catalog", ["catalog"], 10),
        replace(videos, args=[*videos.args, "--only-new"]),
        replace(enrich, args=[*enrich.args, "--only-new"]),
        # 1218 作者定的顺序（正文 → 新收藏的前 N 楼 → 积压一级评论 → 楼中楼；不碰号的 AI 另算）：补评论挪到游客附件补查之前，
        # 游客补查上限 150 → 90 分钟——以前它排在补评论前面，积压重的晚上一跑就是两个多小时，补评论连同后面的步骤被整步挤掉。
        # 各步的篇间间隔一律不动，也不加总时长
        Step("comments --fill-pending", ["comments", "--fill-pending", "--budget-min", "40"], 45, True),
        Step(GUEST_STEP, ["attachments", "--recheck", "--guest-only", "--budget-min", "90"], 95),
        Step("attachments --all", ["attachments", "--all", "--budget-min", "30"], 35, True),
        Step(TAIL_STEP, ["attachments", "--recheck", "--logged-in-tail", "--limit", "5", "--budget-min", "20"], 25, True),
        videos, enrich,
        Step("vision --upgrade", ["vision", "--upgrade", "--limit", "30"], 45),
        Step(REFINE_STEP, ["vision", "--refine", "--limit", "0"], 35),
        Step("embed", ["embed"], 25),
        Step(CATCH_UP_STEP, ["index", "catch-up", "--budget-min", "24"], 30),
        Step("catalog（收尾）", ["catalog"], 10, reserve_min=5),
        Step(AUDIT_STEP, ["attachments", "--audit"], 5, reserve_min=0, quiet_stdout=True),
    ]


def choose_tab(now):
    """准入和旧账本给出上次尝试，可信读取另看实际结果。只在夜跑入口选一次。"""
    from . import sync_state
    from .sources.xiaohongshu import favorites

    def decision(mode, code, message, **extra):
        return dict(mode=mode, exit=code, message=message, **extra)

    try:
        accounts.check_release_fence()
        # 1215：读取服务按需启动，没开着不等于账号不明——先拉起再问（只起本机服务，不开页）；拉不起才停
        facts = accounts.current_facts(launch=True)
        scopes = {accounts.restriction_scope(r) for r in facts.get("restrictions", [])}
        auth = (facts.get("auth") or {}).get("state")
        if "global" in scopes or auth == "logged_out":
            return decision("stop", 5, "已掉登录" if auth == "logged_out" else "账号全局限制，未读收藏列表",
                            restrictions=facts.get("restrictions", []))
        if facts.get("offline") or auth not in ("logged_in", "unknown"):
            raise ValueError("无法取得读取组件状态")
        last = accounts.tab_attempts(now - timedelta(hours=72))
        snapshot = favorites.load_snapshot()
        trusted = favorites._parse_ts(sync_state.load().get("last_list_read_at") or snapshot.get("full_at"))
        if trusted:
            last["favorites"] = max(last.get("favorites", trusted), trusted)
        if "favorites" in scopes:
            # 1213：scopes 标明这是开跑前就在的收藏限制（_classify 据此和「本趟新撞」分开）
            return decision("snapshot", 3, "收藏页签受限，未读收藏列表，只按名单补抓", scopes=sorted(s for s in scopes if s))
        if last and now - max(last.values()) < timedelta(hours=20):
            return decision("snapshot", 0, "距上次开页不足 20 小时，未读收藏列表",
                            next_allowed_at=(max(last.values()) + timedelta(hours=20)).isoformat())
        cutoff = now - timedelta(hours=72)
        if trusted and trusted > cutoff and last.get("boards", cutoff) <= cutoff:
            return decision("albums", 0, "本晚专辑轮值，未读收藏列表，下次夜跑再判断")
        return decision("favorites", 0, "本晚读收藏列表")
    except accounts.AccountBusyError:
        return decision("stop", 6, "账号释放未确认，暂停用号", released=False)
    except Exception as exc:
        return decision("stop", 1, f"收藏准入无法确认，未读收藏列表：{errtext(exc)}")


STEPS: list[Step] = default_steps()


def step_slug(name: str) -> str:
    """'attachments --all' → 'attachments-all'，'catalog（收尾）' → 'catalog-final'（和原脚本 Get-StepSlug 一致）。"""
    s = re.sub(r"[^A-Za-z0-9]+", "-", name.replace("（收尾）", "-final"))
    return s.strip("-").lower()


def default_log_path() -> Path:
    return storage.link_brain_home() / "nightly.log"


def kill_exclude() -> tuple[str, ...]:
    extra = [x.strip() for x in os.environ.get("LINK_BRAIN_KILL_EXCLUDE", "").split(",") if x.strip()]
    return (*KILL_EXCLUDE, *extra)


@dataclass
class StepResult:
    name: str
    code: int | None = None
    timed_out: bool = False
    skipped: bool = False
    error: str | None = None
    traceback: bool = False
    usage_error: bool = False
    minutes: float = 0.0
    used_s: float = 0.0
    stdout: list[str] = field(default_factory=list)
    payload: dict = field(default_factory=dict)
    released: bool = True
    cancelled: bool = False
    only_new: bool = False


_USAGE_RE = re.compile(r": error: (unrecognized arguments|argument )")


class Nightly:
    def __init__(self, *, steps: list[Step] | None = None, budget_min: float = BUDGET_MIN,
                 log_path: Path | str | None = None, python: str | None = None,
                 stuck_min: float = STUCK_MIN, sync_retry_wait_min: float = SYNC_RETRY_WAIT_MIN,
                 secret_timeout_sec: float = SECRET_TIMEOUT_SEC, workdir: Path | str | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.steps = list(STEPS if steps is None else steps)
        self.budget_min = float(budget_min)
        self.log_path = Path(log_path) if log_path else default_log_path()
        self.python = python or sys.executable
        self.stuck_min = float(stuck_min)
        self.sync_retry_wait_min = float(sync_retry_wait_min)
        self.secret_timeout_sec = float(secret_timeout_sec)
        self.workdir = Path(workdir) if workdir else storage.link_brain_home()
        self.clock = clock
        self.sleep = sleep
        self.deadline = clock() + self.budget_min * 60
        self.account_stop = False
        self.account_stop_why = ""
        self.account_stop_step = ""        # 1011：哪一步退出 5 让今晚停了碰号
        self.skipped_account: list[Step] = []  # 1011：因为号要人处理而跳过的碰号步骤（自查恢复后按顺序补跑）
        self.yielded_step = ""     # 1218：哪个碰号步骤给前台让了号（退出 6）
        self.yield_tried = False
        self.recover_tried = False
        self.fav_stop = False                  # 1213：既存收藏限制（开跑前就在）：只拦收藏 / 专辑，别的照跑；本趟新撞走 account_stop
        self.results = []
        self.discovery = {}
        self.problems: list[str] = []
        # 和 problems 对齐的出处：(问题记录的 step, 码 或 None=那一步任何没解决的)；自愈轮之后据此把修好的从汇总里去掉
        self._problem_refs: list[tuple[str, str | None] | None] = []
        self.vault = storage.vault_root()
        self.run_id: str | None = None   # 10-03 同步记录：这一晚那行的编号（每一步子进程带着它，结果并进同一行）

    # ------------------------------------------------------------ 日志
    def _write(self, text: str) -> None:
        # 每行单独开关文件（别长期占着句柄）；写不进去重试两次，再不行就算了（日志不能拖死夜跑）
        for _ in range(3):
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8", newline="") as fh:
                    fh.write(text + "\r\n")
                return
            except OSError:
                time.sleep(0.2)

    def log(self, message: str) -> None:
        self._write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}")

    def _line(self, text: str) -> None:
        self._write(f"{datetime.now():%H:%M:%S}  {text}")

    # ------------------------------------------------------------ 问题记录（进程内调 problems，失败只记日志）
    def register(self, step_name: str, code: str, reason: str) -> None:
        self.problems.append(reason)
        self._problem_refs.append(("nightly." + step_slug(step_name), code))
        if self.run_id:
            try:
                synclog.error("nightly." + step_slug(step_name), reason, code)
                synclog.flush()
            except Exception as exc:  # noqa: BLE001
                self.log(f"[同步记录] 没写进去（{errtext(exc)}）")
        try:
            from . import problems
            row = problems.report("nightly." + step_slug(step_name), code, reason)
            if not row.get("written", True):
                self.log(f"[问题记录] 没写进去：{reason}")
        except Exception as exc:  # noqa: BLE001
            self.log(f"[问题记录] 没写进去（{errtext(exc)}）：{reason}")

    def resolve(self, step_name: str) -> None:
        try:
            from . import problems
            problems.resolve("nightly." + step_slug(step_name))
        except Exception as exc:  # noqa: BLE001
            self.log(f"[问题记录] 标已解决失败（{errtext(exc)}）：{step_name}")

    # ------------------------------------------------------------ 子进程
    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["LWA_PRIORITY"] = "background"
        env.setdefault("LWA_FETCH_REST", "180,420")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"   # 子进程逐行吐，日志才是实时的
        env[storage.ENV_VAULT] = str(self.vault)  # 每一步都用同一个收藏库，不各自再猜
        from . import night_captcha
        env[night_captcha.ENV_UNATTENDED] = "nightly"  # 1011：夜里没人看着——撞验证先冷却自查，不当场推
        if self.run_id:
            env[synclog.ENV_RUN] = self.run_id
            env[synclog.ENV_TRIGGER] = "nightly"
        if extra:
            env.update(extra)
        return env

    def _note_tail_skipped(self, why: str) -> None:
        """收尾段被跳过也要让面板看得到（RELEASE-BAR §3.2）：进程内记一笔补查状态（纯本地，不联网）。"""
        try:
            from . import attachments
            attachments.write_recheck_status("tail", {"checked": 0, "skipped": f"号要处理（{why}）"[:120],
                                                      "stopped_reason": "skipped"})
        except Exception as exc:  # noqa: BLE001
            self.log(f"[附件补查] 跳过没记进状态文件（{errtext(exc)}）")

    def minutes_left(self) -> float:
        return (self.deadline - self.clock()) / 60

    def run_step(self, step: Step, *, env_extra: dict[str, str] | None = None) -> StepResult:
        accounts.check_stop()
        r = StepResult(step.name, only_new="--only-new" in step.args)
        self.results.append(r)
        if step.account and self.account_stop:
            r.skipped = True
            r.error = self.account_stop_why
            self.log(f"[{step.name}] 跳过（碰号）：{self.account_stop_why}")
            if step not in self.skipped_account:
                self.skipped_account.append(step)
            if step.name == TAIL_STEP:
                self._note_tail_skipped(self.account_stop_why)
            return r
        left = self.minutes_left() - step.reserve_min
        if left < 2:
            r.skipped = True
            self.log(f"[{step.name}] 跳过：今晚总时间用完了")
            r.error = "预算已用完，留待下次"
            return r
        limit = min(step.timeout_min, left)
        self.log(f"=== {step.name} 开始（限时 {limit:.1f} 分钟）===")
        started = self.clock()
        try:
            argv = step.command(self.python)
            if "--budget-min" in argv and limit < step.timeout_min:
                i = argv.index("--budget-min") + 1
                argv[i] = str(min(float(argv[i]), max(.1, limit - min(5, limit / 4))))
            result = procs.run_child(
                argv, timeout=limit * 60, control=accounts, cwd=self.workdir,
                env=self._env(env_extra), exclude=kill_exclude(),
                on_line=lambda tag, line: self._line(line) if tag == "err" or not step.quiet_stdout else None)
        except OSError as exc:
            r.error = errtext(exc)
            self.register(step.name, "TRANSIENT.STEP_CRASHED", f"{step.name} 起不来：{r.error}")
            return r
        finally:
            r.used_s = self.clock() - started
            r.minutes = round(r.used_s / 60, 1)
        r.stdout, r.payload, r.code = result.stdout, result.payload, result.code
        r.timed_out, r.cancelled, r.released = result.timed_out, result.cancelled, result.released
        r.traceback = any("Traceback (most recent call last)" in line for line in result.stderr)
        r.usage_error = any(_USAGE_RE.search(line) for line in result.stderr)
        if not r.released:
            self.account_stop = True
            self.account_stop_why = "停止请求已发出，账号释放未确认"
            self.log(self.account_stop_why)
        if r.cancelled:
            raise procs.TaskStopped()
        if step.name == SYNC_STEP and r.code == 0 and not r.payload.get("list_read"):
            r.code = 3
            r.error = "未确认读到收藏列表"
        if step.name == ALBUM_STEP and r.code == 0 and (r.payload.get("listed") is None or
                r.payload.get("stopped") not in ("", None, "budget")):
            r.code = 3
            r.error = "未确认读到专辑列表"
        if r.code == 0 and (r.payload.get("ok") is False or result.reason == "failed"):
            r.code = EXIT_ERROR
        self._classify(step, r, limit)
        return r

    def _classify(self, step: Step, r: StepResult, limit: float) -> None:
        name = step.name
        if r.timed_out:
            self.register(name, "TRANSIENT.STEP_TIMEOUT", f"{name} 超时（{limit:.1f} 分钟被停）")
            self.log(f"=== {name} 结束：超时被停（用了 {r.minutes} 分钟）===")
        else:
            self.log(f"=== {name} 结束 exit={r.code}（{r.minutes} 分钟）===")
            # 退出 0 仍须核对业务结果和释放事实。
            # Traceback 只在退出码也不正常时才算崩溃（逐篇 print_exc 之后照样 exit 0 的不误报）
            abnormal = r.code not in (0, 2, STEP_EXIT_REGISTERED, 5, 6)
            if r.code == STEP_EXIT_REGISTERED:
                # 10-04：原因已登记在那一步自己的问题里（收藏只读到一截 / 向量没建完）：夜跑这边只记汇总一行，
                # 不另登记「步骤出错」（以前同一件事报两条、原因还重复一遍）
                owner = REGISTERED_STEP.get(step_slug(name), "")
                self.problems.append(f"{name} 没做完（原因见问题列表「{owner or name}」那条）")
                self._problem_refs.append((owner, None) if owner else None)
            elif abnormal and r.payload.get("ok") is False:
                self.problems.append(r.payload.get("message") or f"{name} 未完成")
                self._problem_refs.append(None)
            elif r.traceback and abnormal:
                self.register(name, "TRANSIENT.STEP_CRASHED", f"{name} 崩溃（exit={r.code}，日志里有 Traceback）")
            elif r.usage_error:
                self.register(name, "PERMANENT.STEP_ARGS", f"{name} 参数不认（exit={r.code}，程序版本对不上？）")
            elif abnormal:
                self.register(name, "TRANSIENT.STEP_CRASHED", f"{name} 出错（exit={r.code}）")
            elif step.account and r.code == 6:
                self.register(name, "TRANSIENT.ACCOUNT_BUSY", r.payload.get("message") or self.account_stop_why or f"{name} 没拿到号")
            elif r.released and synclog.can_heal(r.code, r.payload, only_new=r.only_new):
                self.resolve(name)
        if not r.released:
            return
        if step.account and r.code == 6:
            self.account_stop = True
            self.account_stop_why = "账号占用，本晚让出用号步骤"
            self.yielded_step = self.yielded_step or name
        if step.account and r.code == 5:
            scope = self.restriction_scope()
            if scope == "favorites" and "favorites" in (self.discovery.get("scopes") or ()):
                # 既存收藏限制（开跑前就在，choose_tab 已改按名单补抓）：只拦收藏 / 专辑，单篇正文、附件、评论照跑
                self.fav_stop = True
                self.log(f"[护号] {name} 退出 5：收藏页签上的验证开跑前就在（只拦收藏 / 专辑）；单篇、附件、评论照跑")
                return
            # 1213 Astra §5 R5：本趟新撞（含收藏 / 专辑页签上的验证）= 这趟止损——剩余用号步骤（名单补抓、登录附件、
            # 补评论、碰号自愈）都不做，已取得的名单 / 正文已先落盘；纯本地步骤照跑。限频仍由 _captcha_recover 等到点续跑。
            # 不把收藏限制扩大成全局限制：下一次正常调度仍按读取组件的真实范围判断
            self.account_stop = True
            self.account_stop_step = self.account_stop_step or name
            self.account_stop_why = r.payload.get("message") or (
                f"{name} 本趟撞到收藏页签验证，今晚不再用号" if scope == "favorites" else f"{name} 暂停，今晚不再开页")
            self.log(f"[护号] {self.account_stop_why}")

    def restriction_scope(self) -> str:
        """碰号步骤退出 5 时，拦它的是哪个范围的限制：global / favorites / ''（看不出来）。只问 /login/session，不开页；
        查不出来按 global（安全闸门失败即关）。测试可替换。"""
        try:
            facts = accounts.current_facts(launch=False)
        except Exception:  # noqa: BLE001
            return "global"
        scopes = {accounts.restriction_scope(h) for h in facts.get("restrictions") or []}
        if "global" in scopes or str((facts.get("auth") or {}).get("state") or "") == "logged_out":
            return "global"
        if "favorites" in scopes:
            return "favorites"
        return "global"

    # ------------------------------------------------------------ 1011 撞限制后：限频等到点；验证码只记今晚（1212 不再自查）
    def _captcha_recover(self) -> None:
        """碰号步骤退出 5 之后（离线步骤都跑过了）：captcha-recover 一次。1212 起它不开页、不自查、不解除：
        限频冷却等到点回 0 → 解除停车，接着跑今晚停下的碰号步骤（收藏同步那一步停的，改成按名单补抓、不再读收藏列表）；
        验证码类只记今晚（连着两晚才推，night_captcha 判）→ 今晚照旧停。一晚只做一次。永不抛。"""
        if not self.account_stop_step or self.recover_tried or any(not r.released for r in self.results):
            return
        self.recover_tried = True
        left = self.minutes_left()
        wait_cap = min(RECOVER_MAX_WAIT_MIN, left - RECOVER_MIN_LEFT_MIN)
        if wait_cap < 0:
            self.log("[验证自查] 今晚剩的时间不够冷却后再跑碰号步骤了，不等")
            return
        step = Step(RECOVER_STEP, [RECOVER_STEP, "--wait", "--max-wait-min", f"{wait_cap:.0f}"], wait_cap + 8, reserve_min=10)
        r = self.run_step(step)
        if r.code != 0:
            self.log(f"[验证自查] 今晚不恢复（exit={r.code}）：碰号步骤照旧跳过")
            return
        stopped_at = self.account_stop_step
        self.account_stop, self.account_stop_why, self.account_stop_step = False, "", ""
        self.log("[验证自查] 限频冷却到点：接着跑今晚停下的碰号步骤（不再读收藏列表）")
        todo = list(self.skipped_account)
        self.skipped_account = []
        if stopped_at == SYNC_STEP:
            from .sources.xiaohongshu import favorites
            if favorites.pending_preserve():
                self._snapshot()
        for st in todo:
            if st.name not in (SYNC_STEP, ALBUM_STEP):
                self.run_step(st)

    def account_free_now(self) -> tuple[bool, str]:
        """号现在能接着用吗（只读：本机账号锁 + 未确认释放围栏 + 读取组件的登录 / 限制事实，不开页）。测试可替换。"""
        try:
            if accounts.lock_holder() is not None:
                return False, "号还被前台占着"
            accounts.check_release_fence()
            facts = accounts.current_facts(launch=False)
        except Exception as exc:  # noqa: BLE001 - 查不清就当不能用（宁可不跑）
            return False, f"查不清号的状态：{errtext(exc)}"
        if str((facts.get("auth") or {}).get("state") or "") != "logged_in":
            return False, "号没确认登录"
        if facts.get("restrictions"):
            return False, "号有限制"
        return True, ""

    def _yield_recover(self) -> None:
        """1218：碰号步骤给前台让了号（退出 6）之后，一晚只试一次：等号空出来（最多 YIELD_WAIT_MAX_MIN 分钟、每 30 秒看一眼，
        只读不开页），没有验证 / 限制、剩的时间还够（同撞验证后的续跑门槛），就解除停车接着跑；收藏同步停在半路的按名单补抓。
        号一直被占 / 查不清 / 有限制 → 照旧今晚让出（不碰号）。永不抛。"""
        if not self.yielded_step or self.yield_tried or self.account_stop_step:
            return
        self.yield_tried = True
        waited = 0.0
        while True:
            ok, why = self.account_free_now()
            if ok:
                break
            if waited >= YIELD_WAIT_MAX_MIN * 60 or self.minutes_left() < RECOVER_MIN_LEFT_MIN:
                self.log(f"[让路] {why}，今晚剩下的碰号步骤照旧让出")
                return
            accounts.check_stop()
            self.sleep(YIELD_POLL_S)
            waited += YIELD_POLL_S
        if self.minutes_left() < RECOVER_MIN_LEFT_MIN:
            self.log("[让路] 号空出来了，但今晚剩的时间不够，碰号步骤照旧让出")
            return
        stopped_at = self.yielded_step
        self.account_stop, self.account_stop_why = False, ""
        self.log(f"[让路] 前台用完号了（等了 {waited / 60:.0f} 分钟），接着跑今晚剩下的碰号步骤")
        todo = list(self.skipped_account)
        self.skipped_account = []
        if stopped_at == SYNC_STEP:
            from .sources.xiaohongshu import favorites
            if favorites.pending_preserve():
                self._snapshot()
        for st in todo:
            if st.name not in (SYNC_STEP, ALBUM_STEP):
                self.run_step(st)

    def _mac_has_work(self) -> bool:
        from . import mac_queue
        return mac_queue.has_work()

    # ------------------------------------------------------------ 开头的两项检查
    def running_sync(self) -> dict[str, Any] | None:
        """运行身份由 sync_state 核验，夜跑只计算空闲时间。"""
        from . import sync_state
        st = sync_state._read_raw()
        if st.get("state") != "running" or not st.get("pid"):
            return None
        try:
            pid = int(st["pid"])
        except (TypeError, ValueError):
            return None
        try:
            updated = datetime.fromisoformat(str(st.get("updated_at"))).timestamp()
        except ValueError:
            updated = None
        try:
            if not sync_state._alive(pid, st.get("pid_created"), updated=updated):
                return None
        except Exception as exc:  # noqa: BLE001
            return {"pid": pid, "idle_min": None, "unverified": errtext(exc)}
        return {"pid": pid, "idle_min": (time.time() - updated) / 60 if updated is not None else None}

    # ------------------------------------------------------------ 免费 key（只注入识图那两步）
    def refine_keys(self) -> tuple[str, list[str]]:
        """(变量名, key 列表)：和 providers.pool_keys("gemini") 同一个来源同一个顺序（providers.pool_load）。
        取 key 的命令失败 / key 文件读不了 → 记一条 KEYS_STEP 问题、这晚没 key 照跑；命令成功 → 那条标已解决。key 不进日志。"""
        from . import providers
        got = providers.pool_load("gemini", timeout=self.secret_timeout_sec, kill_exclude=kill_exclude())
        if got["error"]:
            self.log(f"[识图补跑] {got['error']}；这晚没 key 照跑")
            if got["source"] == "cmd":
                self.register(KEYS_STEP, "TRANSIENT.SECRET_TIMEOUT", f"取免费 key 失败（{got['error']}）")
        elif got["source"] == "cmd":
            self.resolve(KEYS_STEP)
        return got["env"], list(got["keys"])

    # ------------------------------------------------------------ 特殊步骤
    def _snapshot(self):
        return self.run_step(Step(SNAPSHOT_SYNC_STEP, ["sync-favorites", "--from-snapshot", "--limit", "0",
                                                       "--budget-min", "120", "--wait-lock-min", "0"], 125, True))

    def _discover(self, step):
        from .sources.xiaohongshu import favorites
        if self.account_stop:
            return self.run_step(step)
        mode = self.discovery.get("mode", "favorites")
        if mode == "albums":
            self.run_step(Step(ALBUM_STEP, ["albums", "sync", "--max", "6", "--budget-min", "25"], 30, True))
        if mode in ("albums", "snapshot"):
            return self._snapshot()
        result = self.run_step(step)
        if result.code == 3:
            self.log("收藏未完整读取，今晚不再重读列表")
        if self.account_stop or result.timed_out or result.usage_error or result.payload.get("no_reread"):
            return result
        # 1213：本趟新撞验证已在 _classify 停了用号（account_stop），不再当趟按名单补抓；这里只剩普通失败
        if result.code == 1 and not result.payload.get("list_read"):
            if not favorites.pending_preserve():
                return result
            if result.code == 1:
                if self.minutes_left() < self.sync_retry_wait_min + 60:
                    return result
                for _ in range(int(self.sync_retry_wait_min * 60)):
                    accounts.check_stop()
                    self.sleep(1)
            if choose_tab(datetime.now().astimezone())["mode"] != "stop":
                self._snapshot()
        return result

    def _vision_keys(self) -> tuple[str, list[str]]:
        """免费识图 key 一晚只取一次（取 key 的命令可能要解密码库）。"""
        if getattr(self, "_keys_cache", None) is None:
            self._keys_cache = self.refine_keys()
        return self._keys_cache

    def _vision_step(self, step: Step) -> StepResult:
        if self.minutes_left() - step.reserve_min < 2:
            return self.run_step(step)
        # 1016：概要 / 第一层识图也能在主接口 403 / 欠费 / 审核拦下时换用免费 key（vision.vision_backups）
        name, keys = self._vision_keys()
        return self.run_step(step, env_extra={name: ",".join(keys)} if keys else None)

    def _refine(self, step: Step) -> StepResult:
        if self.minutes_left() - step.reserve_min < 2:
            return self.run_step(step)
        script = os.getenv("LWA_SECRET_SCRIPT")
        names = os.getenv("LWA_GEMINI_SECRET_NAMES")
        if script and names and Path(script).is_file():
            from . import providers
            name, keys = providers.pool_env_name("gemini"), []
            with tempfile.TemporaryDirectory() as directory:
                for entry in filter(None, map(str.strip, names.split(","))):
                    path = Path(directory) / "key"
                    seconds = min(self.secret_timeout_sec, (self.minutes_left() - step.reserve_min) * 60)
                    got = procs.run_child(["pwsh", "-NoProfile", "-NonInteractive", "-File", script, "get",
                                           entry, "-ToFile", str(path)], timeout=seconds, control=accounts)
                    if got.code != 0 or not path.is_file():
                        self.register(KEYS_STEP, "TRANSIENT.SECRET_TIMEOUT", "取免费 key 失败")
                        break
                    keys.append(path.read_text("utf-8-sig").strip())
                    path.unlink()
                else:
                    self.resolve(KEYS_STEP)
        else:
            name, keys = self._vision_keys()
        self.log(f"[识图补跑] 免费 key 可用 {len(keys)} 个")
        r = self.run_step(step, env_extra={name: ",".join(keys)} if keys else None)
        summary = _last_json(r.stdout)
        if isinstance(summary, dict):
            models = "，".join(f"{k}×{v}" for k, v in (summary.get("models") or {}).items())
            self.log(f"[识图补跑] 本晚补好 {summary.get('refined')} 张，放弃 {summary.get('failed')} 张，"
                     f"还剩 {summary.get('pending_left')} 张待补，花费 ¥{summary.get('cost_yuan')}"
                     + (f"（另 {summary['unpriced']} 次的模型不在价格表里，未计价）" if summary.get("unpriced") else "")
                     + f"（{models}）")
        return r

    def _audit(self, step: Step) -> tuple[StepResult, bool]:
        r = self.run_step(step)
        missing = False
        data = _json_from_first_brace(r.stdout)
        if data is None or type(data.get("missing")) is not int:
            if r.code == 0:
                r.code, r.error = 1, "缺少附件审计结果"
            if any(x.strip() for x in r.stdout):
                self.log("[附件检查] 结果不是 JSON：" + "\n".join(r.stdout).strip()[:160])
            return r, False
        r.payload = data
        if (data.get("missing") or 0) > 0:
            unconfirmed = data.get("unconfirmed") or 0
            self.log(f"[附件检查] 未下载 {data['missing'] - unconfirmed} 个文件，另有 {unconfirmed} 条附件线索待确认；"
                     "在目录点击待补标识处理")
            missing = True
        else:
            self.log("[附件检查] 已知附件全部已保存")
        recheck = data.get("recheck") if isinstance(data.get("recheck"), dict) else {}
        if recheck.get("text"):
            # 1008（B3-P6）：真实数字（还剩几篇 / 每晚查几篇 / 预计哪天 / 上次查了什么），不再写死「每晚补查 20 篇」
            self.log(f"[附件检查] {recheck['text']}")
        elif (data.get("unprobed") or 0) > 0:
            self.log(f"[附件检查] 还有 {data['unprobed']} 篇没查清原网页有没有附件")
        else:
            self.log("[附件检查] 每篇原网页都查过附件了")
        return r, missing

    # ------------------------------------------------------------ 主流程
    def run(self) -> dict[str, Any]:
        from . import problems
        from .sources.xiaohongshu import favorites
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._rotate()
        self.log(START_MARK)
        since = datetime.now().astimezone().isoformat(timespec="seconds")
        previous = next((row for row in synclog.load(limit=0) if row.get("trigger") == "nightly"), None)
        self.run_id = synclog.begin("nightly", own=True, run_id=os.environ.get(synclog.ENV_RUN) or None)
        if previous and previous.get("interrupted"):
            self.register("run", "TRANSIENT.INTERRUPTED", f"上一晚夜跑被中断，开始于 {previous['started_at']}")
        elif previous and previous.get("finished_at"):
            problems.resolve("nightly.run", None, "TRANSIENT.INTERRUPTED")

        running = self.running_sync()
        try:
            with storage.file_lock(favorites.RUN_LOCK, wait_s=0, owner="nightly-check"):
                pass
        except storage.LockBusy:
            running = running or {"pid": None}
        if running:
            uncertain = running.get("unverified")
            self.account_stop = True
            self.account_stop_why = "无法核实同步进程" if uncertain else "已有收藏同步在运行"
            self.discovery = dict(mode="stop", exit=1 if uncertain else 6, message=self.account_stop_why)
            if uncertain:
                self.register("sync-check", "TRANSIENT.STEP_CRASHED", self.account_stop_why)
            if (running.get("idle_min") or 0) > self.stuck_min:
                self.register("run", "NEEDS_HUMAN.SYNC_STUCK", f"收藏同步（pid {running['pid']}）长时间没有进展")
        else:
            self.resolve("sync-check")
            problems.resolve("nightly.run", None, "NEEDS_HUMAN.SYNC_STUCK")

        cancelled = False
        delayed_guest = None
        repaired = False
        used = {}
        for step in self.steps:
            try:
                accounts.check_stop()
                if step.name in used and "--only-new" not in step.args:
                    minutes = used[step.name] / 60
                    args = list(step.args)
                    idx = args.index("--budget-min") + 1
                    remaining = float(args[idx]) - minutes
                    if remaining <= 0:
                        self.results.append(StepResult(step.name, skipped=True, error="本步预算已用完"))
                        continue
                    args[idx] = str(remaining)
                    step = replace(step, args=args, timeout_min=step.timeout_min - minutes)
                if step.name == MAC_STEP and not step.argv and not self._mac_has_work():
                    # 不记进步骤结果：空队列不算「跳过」（否则每晚的结束原因都成了 deferred）
                    self.log(f"[{step.name}] 待抓队列是空的，不用跑")
                    continue
                if step.name == SYNC_STEP:
                    if not self.discovery and self.minutes_left() > step.reserve_min and not step.argv:
                        self.discovery = choose_tab(datetime.now().astimezone())
                        if self.discovery["mode"] == "stop":
                            self.account_stop = True
                            self.account_stop_why = self.discovery["message"]
                            if self.discovery["exit"] == 1:
                                self.register("admission", "TRANSIENT.STEP_CRASHED", self.account_stop_why)
                        else:
                            self.resolve("admission")
                    self.log(self.discovery.get("message", "同步收藏"))
                    self._discover(step)
                    self._yield_recover()
                    continue
                if step.name == GUEST_STEP and self.account_stop:
                    delayed_guest = step
                    continue
                if step.name == EMBED_STEP:
                    self._captcha_recover()
                    if delayed_guest:
                        self.run_step(delayed_guest)
                if step.name == REFINE_STEP:
                    self._refine(step)
                elif step.name in VISION_KEY_STEPS:
                    result = self._vision_step(step)
                elif step.name == AUDIT_STEP:
                    audit, missing = self._audit(step)
                    if missing and not audit.code:
                        audit.code = EXIT_MISSING
                else:
                    result = self.run_step(step)
                    if step.account:
                        self._yield_recover()
                if "--only-new" in step.args:
                    used[step.name] = result.used_s
                if step.name == "catalog" and not repaired and any(st.name == GUEST_STEP for st in self.steps):
                    self._repair_round(since)
                    repaired = True
            except (procs.TaskStopped, KeyboardInterrupt):
                cancelled = True
                break
            except Exception as exc:
                self.register(step.name, "TRANSIENT.STEP_CRASHED", f"{step.name} 出错：{errtext(exc)}")
        if not repaired and not cancelled:
            try:
                self._repair_round(since)
            except (procs.TaskStopped, KeyboardInterrupt):
                cancelled = True
        codes = {r.code for r in self.results if not r.skipped and r.code != 1}
        if any(r.code == 1 and (r.payload or r.error) for r in self.results):
            codes.add(1)
        codes.add(self.discovery.get("exit", 0))
        if any(r.usage_error or r.error and not r.skipped and r.code is None for r in self.results) or any(
                ref and ref[1] not in (None, "TRANSIENT.ACCOUNT_BUSY", "NEEDS_HUMAN.SYNC_STUCK") for ref in self._problem_refs):
            codes.add(1)
        if any(not r.released or r.timed_out for r in self.results):
            codes.add(1)
        if self.account_stop and self.account_stop_step:
            codes.add(5)
        ran = any(not r.skipped and r.name != "problems repair" for r in self.results)
        if not ran and not codes.intersection({2, 3, 5, 6}):
            codes.add(1)
        exit_code = next((code for code in (5, 1, 6, 3, 2) if code in codes), 0)
        if cancelled:
            exit_code = 1
        result = self._result(exit_code, {
            0: "夜跑按计划结束", 1: "夜跑有步骤未完成", 2: "还有内容缺失", 3: "本晚只完成了一部分",
            5: "有步骤受限，见同步记录", 6: "账号或同步任务被占用",
        }[exit_code], ran=ran)
        if cancelled:
            result.update(message="夜跑已取消", end_reason="cancelled")
        if not result["released"]:
            result.update(message="停止请求已发出，账号释放未确认", end_reason="release_unconfirmed")
        if self.run_id:
            synclog.end(self.run_id, exit_code=exit_code, result=result)
        self.log(f"[夜跑] {result['message']} exit={exit_code}")
        self.log(END_MARK)
        return result

    def _repair_round(self, since: str) -> None:
        """10-04 当场自愈：收尾前对本次新登记、还没解决的非风控问题各跑一遍修复动作；修好的从汇总里去掉。
        永不抛异常。"""
        try:
            from . import repair
            now = datetime.now().astimezone()
            cutoff = now.replace(hour=repair.ROUND_CUTOFF[0], minute=repair.ROUND_CUTOFF[1], second=0, microsecond=0)
            budget = min(REPAIR_MAX_MIN, max(0.0, self.minutes_left() - 15)) * 60
            if now.hour < repair.ROUND_WINDOW_END_HOUR:
                budget = min(budget, (cutoff - now).total_seconds())
            if budget < 60:
                self.results.append(StepResult("problems repair", skipped=True, error="已过窗口或预算不足"))
                self.log("[自愈] 今晚剩的时间不够跑自愈轮了；没好的问题都在问题列表里，可以点「现在修」")
                return
            self.log(f"[自愈] 开始：本次新登记的非风控问题当场再修一遍（最多 {budget / 60:.0f} 分钟，不过 06:50）")
            def execute(argv, timeout):
                return procs.repair_child(argv, timeout, control=accounts, env=self._env())

            out = repair.run(since=since, auto=True, allow_account=not self.account_stop,
                             budget_seconds=budget, execute=execute)
            repair_code = 0 if out["ok"] or out.get("end_reason") == "deferred" else 1
            self.results.append(StepResult("problems repair", code=repair_code, payload=out,
                                           released=out.get("released", True), cancelled=out.get("cancelled", False)))
            if out.get("released") is False:
                self.account_stop = True
                self.account_stop_why = accounts.RELEASE_MESSAGE
            if out.get("cancelled"):
                raise procs.TaskStopped()
            self.log("[自愈] " + str(out.get("message") or ""))
            for x in out.get("results") or []:
                if x.get("status") != "resolved":
                    self.log(f"[自愈] {x.get('step')} {x.get('item_id') or ''}：{x.get('message')}")
            kept: list[str] = []
            refs: list[tuple[str, str | None] | None] = []
            for text, ref in zip(self.problems, self._problem_refs + [None] * len(self.problems)):
                if ref is None or _still_open(*ref):
                    kept.append(text)
                    refs.append(ref)
            if len(kept) < len(self.problems):
                self.log(f"[自愈] 汇总里 {len(self.problems) - len(kept)} 条已当场修好")
            self.problems, self._problem_refs = kept, refs
        except Exception as exc:  # noqa: BLE001 - 自愈轮出错不能拖垮夜跑收尾
            self.register("problems repair", "TRANSIENT.STEP_CRASHED", f"自愈没跑完：{errtext(exc)}")

    def _result(self, exit_code: int, message: str, *, ran: bool) -> dict[str, Any]:
        keys = ("code", "message", "list_read", "read_mode", "discovered_count", "body_saved_count",
                "media_incomplete_count", "pending_preserve_count", "deferred", "deferred_reason", "restriction",
                "screen_pending", "checkpoints", "checkpoint", "missing", "unconfirmed", "listed", "stopped", "pending_left", "fixed", "left", "end_reason")
        steps = [{"name": r.name, "only_new": r.only_new, "exit": r.code, "timed_out": r.timed_out, "skipped": r.skipped,
                  "released": r.released, "cancelled": r.cancelled, "minutes": r.minutes, "used_s": r.used_s, "error": r.error,
                  **{k: r.payload[k] for k in keys if k in r.payload}} for r in self.results]
        reason = procs.result_reason(exit_code, {})   # 退出码 → 结束原因只有 procs 一张表
        if self.discovery:
            message += "；" + self.discovery["message"]
        for r in self.results:
            if r.name == SYNC_STEP and not r.skipped:
                message += "；" + (r.payload.get("message") or r.error or
                                    ("已读收藏列表" if r.payload.get("list_read") else "未确认读到收藏列表"))

        # 后一轮包含前一轮余项，同一类待办按最后一次实跑结算。
        latest = {r.name: r for r in self.results if not r.skipped}
        deferred = sum(r.payload["deferred"] for r in latest.values() if isinstance(r.payload.get("deferred"), int))
        if deferred:
            message += f"；延期 {deferred} 项，下次继续"
        skipped = sum(r.skipped for r in self.results)
        if exit_code == 0:
            reasons = {name: procs.result_reason(r.code, r.payload) for name, r in latest.items() if r.code == 0}
            if deferred or skipped or "deferred" in reasons.values():
                reason = "deferred"
            reason = next((why for why in reasons.values() if why not in ("completed", "deferred")), reason)
            if reason == "busy":
                busy = [name for name, why in reasons.items() if why == reason]
                message += "；以下步骤被占用，未完成：" + "、".join(busy)
        if skipped:
            message += f"；跳过 {skipped} 步"
        return {"ok": ran and exit_code == 0, "code": "", "message": message, "exit": exit_code,
                "end_reason": reason, "deferred": deferred, "skipped_steps": skipped, "action": "nightly", "run_id": self.run_id, "steps": steps,
                "released": self.discovery.get("released", True) and all(r.released for r in self.results),
                "discovery": self.discovery, "ran": ran, "problems": list(self.problems), "log": str(self.log_path)}

    def _rotate(self) -> None:
        try:
            if self.log_path.stat().st_size > LOG_ROTATE_BYTES:
                os.replace(self.log_path, self.log_path.with_name(self.log_path.name + ".1"))
        except OSError:
            pass

    def plan(self) -> dict[str, Any]:
        shared = {s.name: float(s.args[s.args.index("--budget-min") + 1]) for s in self.steps if "--only-new" in s.args}
        return {"ok": True, "code": "", "message": "只打印步骤计划，没跑", "vault": str(self.vault),
                "log": str(self.log_path), "budget_min": self.budget_min, "workdir": str(self.workdir),
                "steps": [{"name": s.name, "step": "nightly." + step_slug(s.name), "argv": s.command(self.python),
                           "timeout_min": s.timeout_min, "account": s.account, "reserve_min": s.reserve_min,
                           "only_new": "--only-new" in s.args, "shared_budget_min": shared.get(s.name)}
                          for s in self.steps]}


def _still_open(step: str, code: str | None) -> bool:
    """问题记录里 step（+ 码）还有没解决的（SKIPPED 不算）。读不动就当还在（宁可多报）。"""
    try:
        from . import problems
        for r in problems.load():
            if r.get("step") != step or str(r.get("code") or "").startswith("SKIPPED."):
                continue
            if code is None or r.get("code") == problems.normalize(code):
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


def _last_json(lines: list[str]) -> Any:
    import json
    for line in reversed(lines):
        if line.lstrip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def _json_from_first_brace(lines: list[str]) -> dict | None:
    """从第一行以 { 开头的地方取到结尾（万一前面混了别的输出；dump_json 可能是多行缩进）。"""
    import json
    first = next((i for i, x in enumerate(lines) if x.lstrip().startswith("{")), -1)
    text = "\n".join(lines[first:] if first >= 0 else lines).strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def add_parser(sub) -> None:
    p = sub.add_parser("nightly", help="每晚夜跑：发现与保全 → 目录 → 转写和概要 → 附件和评论 → 索引与审计（计划任务调它）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="只打印步骤计划，不跑")
    p.add_argument("--vault", help="收藏库位置（不给就按 LINK_BRAIN_VAULT → ~/.link-brain/config.json → 程序目录/vault）")
    p.add_argument("--budget-min", dest="budget_min", type=float, default=BUDGET_MIN,
                   help=f"今晚总共最多跑几分钟（默认 {BUDGET_MIN}）")
    p.add_argument("--log", help="日志文件（默认 ~/.link-brain/nightly.log）")
    p.add_argument("--retry-wait-min", dest="retry_wait_min", type=float, default=SYNC_RETRY_WAIT_MIN,
                   help=f"读列表失败后等几分钟按名单补抓，不重读列表（默认 {SYNC_RETRY_WAIT_MIN}）")


def run(args) -> int:
    from .read import dump_json

    if sys.stdout is None or sys.stderr is None:  # pythonw（计划任务）没有控制台
        devnull = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - 进程结束才关
        sys.stdout = sys.stdout or devnull
        sys.stderr = sys.stderr or devnull
    if getattr(args, "vault", None):
        os.environ[storage.ENV_VAULT] = str(Path(args.vault).expanduser().resolve())
    job = Nightly(budget_min=args.budget_min, log_path=getattr(args, "log", None),
                  sync_retry_wait_min=args.retry_wait_min)
    if getattr(args, "dry_run", False):
        plan = job.plan()
        for step in plan["steps"]:
            label = "碰号" if step["account"] else "本地或独立处理"
            if step["shared_budget_min"]:
                phase = "新内容优先" if step["only_new"] else "只用余额"
                label = f"{phase}，两轮共用 {step['shared_budget_min']:g} 分钟"
            print(f"{step['name']}：限时 {step['timeout_min']:g} 分钟（{label}）", file=sys.stderr)
        dump_json(plan)
        return EXIT_OK
    # 1218：插件停用 / 卸载了 = 这趟什么都不跑、不用号（不退回默认设置接着跑）；正常关掉 Obsidian 不算停用
    from .ai_config import background_allowed
    allowed, why = background_allowed()
    if not allowed:
        job.workdir.mkdir(parents=True, exist_ok=True)
        job.log(f"{START_MARK}\n[夜跑] {why}\n{END_MARK}")
        print(f"没跑：{why}", file=sys.stderr)
        dump_json(job._result(EXIT_OK, why, ran=False) | {"end_reason": "plugin_off"})
        return EXIT_OK
    try:
        with storage.file_lock("nightly", wait_s=0, owner="nightly"):
            result = job.run()
    except storage.LockBusy as exc:
        job.log(f"[夜跑] 另一趟夜跑正在跑，这次不起：{exc}")
        print(f"没跑：另一趟夜跑正在跑（{exc}）", file=sys.stderr)
        dump_json(job._result(EXIT_BUSY, "另一趟夜跑正在跑", ran=False) | {"ok": False})
        return EXIT_BUSY
    if result["exit"] != EXIT_OK:
        print(result["message"] + f"（详情：{result['log']}）", file=sys.stderr)
    args.command_result = result
    dump_json(result)
    return int(result["exit"])
