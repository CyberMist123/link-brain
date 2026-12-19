"""小红书账号：一个号、一个读取服务、一个持久浏览器目录。

读取服务（link-brain-reader，xiaohongshu-mcp 的扩展版）独占一个 Chromium profile，
评论 / 私密收藏 / 附件都经它的 HTTP 接口、在同一进程里串行跑——同一个号不会再有
第二个网页会话去顶掉它（2026-09-25 实测：一个号三项全通）。

扫码的铁律：出码之后只轮询 `/login/session`（纯内存状态，不开浏览器）。
旧流程轮询 `/login/status`，而它每查一次都会把正在扫的二维码页导航走。

所有失败都落成 `ReaderError(code)`，`SOLUTIONS` 给出人话原因 + 下一步 + 界面按钮，
调用方据此停车，而不是反复重试（重试会撞风控验证码，0925 真撞过）。

1001 护号（审计 A-3/A-5/B-3/B-6）：
- 风控熔断：读取服务撞到验证 / 登录异常页会写 `<profile>/risk-hold.json`，之后拒绝一切开页请求
  （HTTP 423 · code=RISK_HOLD）。批量入口开工前先看 `risk_hold()`，有就直接停，不开页。

1212 减法重构（docs/XHS-ACCOUNT-CONTRACT.md 是唯一契约）：
- 四维事实各有唯一生产者：登录 auth、平台限制 restrictions（按 global / favorites / comments 范围）都只由读取组件写；
  这里只读（session_facts / blocking_restriction / check_admission / status_report），绝不自动解除、绝不自动重发。
- 用号账本由读取组件记（开浏览器前 attempt、结束 outcome）；这里给每次请求带操作身份（X-LWA-* 头），
  账号锁缩到「真开页那一下」（lease / browser_turn），后台让路先 cancel_operation 等读取组件安全收尾。
- 跨进程账号锁 `~/.link-brain/account.lock`：同步收藏 / 附件 / catch / 登录检查同一时刻只有一个在用号。
- 跨进程开页间隔 `pace()`：任何碰号的请求开页前，距上一次开页至少随机 20–40 秒（`last-open.txt`）。
"""
from __future__ import annotations

import contextlib
import contextvars
import html
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import uuid
import re
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from ... import procs, storage
from ...sync_state import check_stop, scope_stopped, task_path, task_state, unconfirmed
from ...errtext import errtext

DEFAULT_ENDPOINT = 'http://127.0.0.1:18061/mcp'
READER_NAMES = ('link-brain-reader.exe', 'link-brain-reader')

# 要人处理的码（读取服务的风险码 + 本地要装组件）：撞见就停车，绝不重试
# 1213 复核：RISK_HOLD_WRITE_FAILED（读取组件没能把限制写进磁盘）= 当前操作失败、禁止自动续跑，要人核对——不当服务故障重试
NEEDS_HUMAN_CODES = ('NOT_LOGGED_IN', 'CAPTCHA_REQUIRED', 'ACCOUNT_RISK', 'RISK_HOLD', 'NOT_INSTALLED', 'RISK_HOLD_WRITE_FAILED')
RISK_CODES = ('CAPTCHA_REQUIRED', 'ACCOUNT_RISK', 'RISK_HOLD')
# 1015：小红书回 /website-login/error?error_code=300013（访问频繁）= 限频，不是封号 / 验证。读取组件（reader-8）把它记成
# 限频冷却：熔断对象 code=XHS_RATE_LIMITED，带 until（冷却到几点）/ strikes（24 小时内第几次）/ probing（已到点，放行自探）。
# 冷却中：照样一页不开，但不要人处理、不推送（TRANSIENT）；到点：当没有熔断（下一个用号请求就是自探，成功读取组件自己清）。
# 连着 3 档冷却（2/4/6 小时）还限频，读取组件会把它升级成 ACCOUNT_RISK，那时才要人。
# 码名不叫 RATE_LIMITED：那个已经是「收藏 10 分钟最多读一次」（刚同步过）。
RATE_LIMIT_CODE = 'XHS_RATE_LIMITED'

# code -> (状态, 一句话原因, 下一步, 界面按钮 action)
SOLUTIONS = {
    'NOT_LOGGED_IN': ('expired', '登录已失效', '点击「扫码登录」，用收藏所在的小红书账号扫码。', 'login'),
    # 1008（B1 A3）：上次多半是读收藏时被拦的——只有在窗口里点一下「收藏」页签，还在生效的验证才会露出来
    'CAPTCHA_REQUIRED': ('captcha', '小红书弹了验证（不是掉登录）',
                         '点击「打开验证」，窗口打开后点一下「收藏」页签（上次是读收藏时被拦的）；出现滑块就拖完再关窗，'
                         '没出现就直接关窗。不要反复重试。', 'verify'),
    # 1212：ACCOUNT_RISK 不是掉登录（扫码解不了）——状态不标 expired、按钮是「打开验证」
    'ACCOUNT_RISK': ('captcha', '小红书把读取号跳到了登录/安全页（风控）',
                     '所有用号的同步都已暂停。先在手机 App 确认账号状态；需要验证时打开验证窗口手动处理。'
                     '登录不会自动解除账号风险，不要反复扫码。', 'verify'),
    'RISK_HOLD': ('captcha', '风控暂停中：读取服务已停止用号开页',
                  '上次撞到了安全验证或登录异常，之后所有会用号开页的操作都暂停了。点击「打开验证」按提示处理，'
                  '不要反复扫码；在确认恢复前，夜里的同步、附件补下都会跳过。', 'verify'),
    'ACCOUNT_BUSY': ('busy', '正在同步收藏', '号正被另一个任务使用（同步收藏 / 附件 / 导入），它做完再试。', 'wait'),
    'RATE_LIMITED': ('busy', '刚刚同步过', '为避免触发风控，收藏每 10 分钟最多读一次，请稍后再试。', 'wait'),
    RATE_LIMIT_CODE: ('busy', '小红书说访问太频繁（限频，不是封号）',
                      '已自动冷却，到点自己再试一次，成功就自动恢复，不用处理；连着几次冷却还这样才会叫你。', 'wait'),
    'LOGIN_IN_PROGRESS': ('busy', '正在等待扫码', '先完成或关闭正在进行的扫码，再重试。', 'wait'),
    'VERIFY_WINDOW_OPEN': ('busy', '验证窗口还开着', '完成验证后关掉那个小红书窗口，再重试。', 'wait'),
    'DISCONNECTED': ('disconnected', '读取服务没有运行', '点击「重试」会自动启动；仍失败请查看详情里的日志路径。', 'retry'),
    'NOT_INSTALLED': ('unconfigured', '未安装读取组件', '按 README「小红书读取组件」放置 link-brain-reader，然后刷新状态。', 'none'),
    'NO_DOWNLOAD_BUTTON': ('error', '附件页没有下载按钮', '文件可能已被作者删除或关闭下载，可在网页手动下载后用「挂载本地文件」。', 'none'),
    'DOWNLOAD_TIMEOUT': ('error', '附件下载超时', '稍后重试；多次失败请在网页手动下载后挂载。', 'retry'),
    'TIMEOUT': ('unknown', '读取服务响应超时', '机器负载高时会发生：稍后点击「重试」。', 'retry'),
    'RISK_HOLD_WRITE_FAILED': ('error', '账号限制没能写进磁盘（读取组件重启后可能丢失）',
                               '自动用号任务已停、不会自动续跑。检查读取组件数据目录的写入 / 重命名 / 删除权限，核对限制后再恢复。', 'none'),
    'BUSY': ('unknown', '读取服务正忙', '正在抓别的笔记，做完自然恢复；不是掉登录，不用扫码。', 'retry'),
    # 1011：只是这一篇（网页版要验证才给看），不是号出事——不停整批、不写熔断（link_brain/restricted.py）
    # 1212 Phase 3b：后台 / 无人值守任务要求读取组件 contract_version>=2（开浏览器前记账、按 id 安全取消）
    'READER_OUTDATED': ('error', '读取组件还是旧版（缺预记账与安全取消）',
                        '更新读取组件（reader install）或重启 link-brain-reader；在那之前夜跑 / 后台用号任务都会停下，人点的单篇照常。',
                        'none'),
    'NOTE_RESTRICTED': ('error', '这篇在小红书网页版要验证才能看',
                        '在这篇的笔记页（或问题面板）点「打开验证」，在弹出的窗口里过一下验证、看到笔记后关窗；过了会自动补抓评论 / 附件。',
                        'verify_note'),
}


class ReaderError(RuntimeError):
    def __init__(self, code: str, message: str = '', detail: str = '', *, hold: dict | None = None,
                 partial: dict | None = None):
        # partial（1213 P0）：读取组件「风险 + 已取得的可保存部分」同时返回时，那份部分结果（回包 data，例如收藏名单 items）
        self.code, self.detail, self.hold, self.partial = code, detail, hold, partial
        super().__init__(message or SOLUTIONS.get(code, ('', code))[1])

    @property
    def needs_human(self) -> bool:
        return self.code in NEEDS_HUMAN_CODES


class AccountBusyError(RuntimeError):
    """账号锁被别的任务占着（CLI 退出码 6）。`holder` = 锁文件内容（pid / owner / started / heartbeat）。"""

    exit_code = 6

    def __init__(self, holder: dict | None = None):
        self.holder = holder or {}
        owner = self.holder.get('owner') or '别的任务'
        if owner == 'unconfirmed_release':
            super().__init__(RELEASE_MESSAGE)
            return
        super().__init__(f'号正被「{owner}」使用（正在同步收藏或下附件），稍后再试')


def home() -> Path:
    return Path(os.environ.get('LINK_BRAIN_HOME', str(Path.home() / '.link-brain')))


def _atomic_write_text(path: Path, text: str) -> None:
    """先写临时文件再 os.replace：进程半路被杀也不会留下半截文件（CONVENTIONS §6.5：就是 storage.atomic_write_text）。"""
    storage.atomic_write_text(path, text)


def config() -> dict:
    p = home() / 'accounts.json'
    if not p.exists():
        return {}
    data = json.loads(p.read_text('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('账号配置格式不正确：' + str(p))
    return data


def ever_logged_in() -> bool:
    """这台电脑上扫码登录成功过没有（登录成功时 save 记下 nickname / user_id）。1104 作者：从没登录过就不去拉起读取组件、
    不以游客身份开小红书查「登没登录」——答案已经知道。账号配置读不动时按「登录过」算（照旧去查，不误判老用户）。"""
    try:
        c = config()
    except Exception:  # noqa: BLE001
        return True
    return bool(c.get('user_id') or c.get('nickname') or c.get('sync_account'))


def save(values: dict) -> None:
    data = config()
    data.update(values)
    home().mkdir(parents=True, exist_ok=True)
    _atomic_write_text(home() / 'accounts.json', json.dumps(data, ensure_ascii=False, indent=2))


def endpoint() -> str:
    return os.environ.get('LINK_BRAIN_XHS_ENDPOINT') or config().get('endpoint') or DEFAULT_ENDPOINT


def base_url() -> str:
    return endpoint().removesuffix('/mcp')


ENV_TOOL_DIR = 'LINK_BRAIN_XHS_TOOL_DIR'
LEGACY_TOOL_DIRNAME = '.xiaohongshu-mcp'


def bin_dir() -> Path:
    """`reader install` 把读取组件放这里（`~/.link-brain/bin`）；找组件时第一个看这里。"""
    return home() / 'bin'


def tool_dir() -> Path:
    """自己编译 / 旧版 xiaohongshu-mcp 习惯放组件的目录（第 5 批可配置）：
    环境变量 LINK_BRAIN_XHS_TOOL_DIR → `~/.link-brain/config.json` 的 `xhs_tool_dir` → 默认 `~/.xiaohongshu-mcp`（老用户不受影响）。"""
    explicit = os.environ.get(ENV_TOOL_DIR) or storage.user_config().get('xhs_tool_dir')
    if isinstance(explicit, str) and explicit.strip():
        return Path(os.path.expandvars(explicit.strip())).expanduser()
    return Path.home() / LEGACY_TOOL_DIRNAME


def tool_roots() -> tuple[Path, ...]:
    """找组件 exe 的目录，按顺序：下载装好的 → 程序目录 tools/（源码仓库才有；装成 wheel 没有这个目录就不列，1102）→ 组件目录。"""
    repo_tools = storage.repo_root() / 'tools'
    roots = [bin_dir()]
    if repo_tools.is_dir():
        roots.append(repo_tools)
    roots.append(tool_dir())
    return tuple(roots)


def executable(env: str, names: tuple[str, ...]) -> str | None:
    explicit = os.environ.get(env)
    if explicit:
        return explicit if Path(explicit).is_file() else shutil.which(explicit)
    for name in names:
        for root in tool_roots():
            if (root / name).is_file():
                return str(root / name)
        found = shutil.which(name)
        if found:
            return found
    return None


def reader_exe() -> str | None:
    return executable('LINK_BRAIN_XHS_EXE', READER_NAMES)


def profile_dir() -> Path:
    """读取服务独占的浏览器目录；登录态住在这里（不导出 cookie）。"""
    explicit = os.environ.get('XHS_PROFILE_DIR') or config().get('profile')
    if explicit:
        return Path(explicit)
    legacy = tool_dir() / 'data' / 'xhs' / 'momo-profile'
    return legacy if legacy.is_dir() else home() / 'xhs-profile'


def reader_env() -> dict:
    # 不钉域名：登录落在 xiaohongshu.com 还是 rednote.com 因号而异（0926 实测），
    # 读取服务在登录成功时探明并记在 profile 的 site-host 里。要强制时才设 XHS_HOST。
    # 1212：读取组件是用号账本的唯一记录者——和 Python 的 actionlog 写同一份 account-actions.jsonl（同一把 .lock）
    env = {**os.environ, 'XHS_PROFILE_DIR': str(profile_dir())}
    try:
        from ... import actionlog
        env.setdefault('XHS_ACTION_LOG', str(actionlog.path()))
    except Exception:  # noqa: BLE001 - 拿不到路径就让读取组件落在 profile 目录里
        pass
    return env


# 会让读取服务用号开页的接口：请求回来（成功失败都算）时把开页时刻戳挪到「这页看完」（见 pace_done）
PAGE_ROUTES = ('/api/v1/favorites', '/api/v1/attachments/download', '/api/v1/notes/related-file',
               '/api/v1/login/status', '/api/v1/notes/search-token', '/api/v1/boards', '/api/v1/boards/notes')
WINDOW_ROUTES = ('/api/v1/login/window', '/api/v1/verify/window')
_V2_VERIFIED_BASE: str | None = None


GUARD_FILE = 'account-guard.json'


def _account_guard() -> None:
    """本机碰号闸（1008 事故后加）：home()/account-guard.json 列了 allowed_roots 时，只有从这些程序目录里跑的代码
    能联系读取服务；开发副本、worktree、一次性脚本一律拒绝（不开页、不拉起服务）。没有这个文件就不设闸（开源用户默认）。
    文件坏了按「拒绝」处理（宁可不碰号）。conftest 把 LINK_BRAIN_HOME 隔离到临时目录，测试不受影响。"""
    p = home() / GUARD_FILE
    if not p.exists():
        return
    try:
        roots = json.loads(p.read_text('utf-8')).get('allowed_roots') or []
    except Exception:  # noqa: BLE001
        roots = []
    here = storage.repo_root()  # PR③：搬进小红书包后 __file__ 深了一层，程序目录统一问 storage
    for r in roots:
        try:
            here.relative_to(Path(r).resolve())
            return
        except (ValueError, OSError):
            continue
    raise ReaderError('DEV_COPY_BLOCKED', f'这份代码不在允许用号的程序目录里（{p} 的 allowed_roots），开发副本 / 测试脚本不许联系读取服务')


# ---------------------------------------------------------------------------
# 1212 契约（docs/XHS-ACCOUNT-CONTRACT.md §3/§4/§5）：操作上下文、账号锁缩圈、取消让锁。
# 「撞验证歇 5 分钟自动 /risk/clear 再重发」（1028）已删除：真实平台限制只认读取组件的同域证据或人工处理，
# Python 不再自动解除、不再自动重发。
# ---------------------------------------------------------------------------

PRIORITIES = ('background', 'foreground', 'manual')
OP_FIELDS = ('operation_id', 'trigger', 'priority', 'account')
OP_HEADERS = {'operation_id': 'X-LWA-Operation-Id', 'trigger': 'X-LWA-Trigger', 'priority': 'X-LWA-Priority',
              'account': 'X-LWA-Account'}
_OP: contextvars.ContextVar = contextvars.ContextVar('lwa_xhs_operation', default=None)
_LEASE: contextvars.ContextVar = contextvars.ContextVar('lwa_xhs_lease', default=None)
_TURN: contextvars.ContextVar = contextvars.ContextVar('lwa_xhs_turn', default=None)
CANCEL_WAIT_MS = 15000
PREEMPT_POLL_S = float(os.environ.get('LWA_PREEMPT_POLL_S') or 3)


def default_priority() -> str:
    """不在操作上下文里时的优先级：LWA_PRIORITY > 插件「立即同步」（LINK_BRAIN_SYNC_TRIGGER=manual）> background。"""
    p = str(os.environ.get('LWA_PRIORITY') or '').strip().lower()
    if p in PRIORITIES:
        return p
    if str(os.environ.get('LINK_BRAIN_SYNC_TRIGGER') or '').strip().lower() == 'manual':
        return 'foreground'
    return 'background'


def _trigger() -> str:
    try:
        from ... import actionlog
        return actionlog.trigger()
    except Exception:  # noqa: BLE001
        return ''


def _change(task, fn):
    path = task_path(task)
    return storage.update_json(path, fn, lock_name=path.stem, wait_s=5, missing_ok=True)


@contextlib.contextmanager
def active_turn(op):
    """仅发布实际开页 ID。登记与停止共用锁，先停则不派发，先登记则按 ID 取消。"""
    task = os.environ.get(procs.TASK_ENV)
    if not task:
        # 第二修复轮复核 N5：直接用号的根命令（如单独跑 comments --fill-pending）没有继承任务身份时，
        # 当场给本进程登记一个根任务——释放围栏写失败时才有任务文件接手；CLI 收尾（cli.main finally）照常 finish_task。
        import uuid
        task = os.environ[procs.TASK_ENV] = uuid.uuid4().hex
        own_root = True
    else:
        own_root = False
    scope = os.environ.get(procs.SCOPE_ENV, "")
    oid = op["operation_id"]

    def enter(state):
        if scope_stopped(state, scope):
            raise procs.TaskStopped()
        state.setdefault("active", {})[oid] = dict(scope=scope, pid=os.getpid(), created=procs.created_of(os.getpid()))

    def leave(state):
        state["last_scope"] = scope
        if not state["active"].get(oid, {}).get("unconfirmed"):
            state["active"].pop(oid, None)

    try:
        _change(task, enter)
        try:
            yield
        finally:
            _change(task, leave)
            if own_root:   # 自己登记的根任务自己收：释放未确认的操作会让任务文件留下（finish_task 只删干净的）
                finish_task(task)
    finally:
        if own_root:   # 登记 / 收尾写盘出错也不让临时身份留在进程环境里
            os.environ.pop(procs.TASK_ENV, None)


def recover_turns():
    """监督进程也被打断时，下一位用号者先把遗留操作交给原有释放围栏。"""
    from ... import sync_state

    for path in storage.locks_dir().glob("task-*.json"):
        try:
            state = storage.read_json(path)
        except FileNotFoundError:
            continue
        for oid, op in state.get("active", {}).items():
            if not op.get("unconfirmed") and sync_state._alive(op["pid"], op["created"]):
                continue
            if not _write_fence(oid, "interrupted"):
                raise AccountBusyError({"owner": "unconfirmed_release"})
            def forget(data):
                data.get("active", {}).pop(oid, None)
            _change(path.stem[5:], forget)


def stop_task(task, *, scope="", wait_ms=15000):

    def stop(state):
        if not scope_stopped(state, scope):
            state.setdefault("stop", []).append(scope)

    state = _change(task, stop)
    ids = [oid for oid, op in state.get("active", {}).items()
           if op["scope"].startswith(scope) and not op.get("unconfirmed")]
    released = not unconfirmed(state, scope)
    for oid in ids:
        result = cancel_operation(oid, wait_ms=wait_ms)
        if result.get("released") is not True or result.get("offline"):
            released = False
            _mark_release_unconfirmed(oid, "stop_task", result, task=task, owner=state["active"][oid])
    if (released and release_pending()) or (not ids and wait_ms == 0):
        # 1212 S7：插件「上次叫停没确认释放」后再问一次（--wait-ms 0）时，这个任务的控制文件可能已随进程收尾删掉；
        # 账号上仍挂着未确认释放的围栏就不能说已释放——只认读取组件只读确认空闲（check_release_fence）才撤
        try:
            check_release_fence()
            released = True
        except AccountBusyError:
            released = False
    return dict(task_id=task, operation_ids=ids, saving=state.get("last_scope", "").startswith(scope), released=released, ok=released,
                code="" if released else "ACCOUNT_BUSY",
                message="已请求停止，等待任务收尾" if released else "停止请求已发出，账号释放未确认")


def finish_child(task, scope, result):
    state = task_state(task)
    if not (result.cancelled or result.timed_out) and any(
            not op.get("unconfirmed") and op["scope"].startswith(scope) for op in state.get("active", {}).values()):
        # 客户端异常退出，仍有登记的操作。进程死亡不能当作浏览器已释放。
        result.released = stop_task(task, scope=scope)["released"]
        result.code = result.code or 1
    # 用号步骤及其父任务保留释放事实，后续独立的离线步骤按自己的结果结算。
    if unconfirmed(state, scope):
        result.released = False


def finish_task(task):
    path = task_path(task)
    if path.exists():
        with storage.file_lock(path.stem, wait_s=5):
            if not task_state(task).get("active"):
                path.unlink(missing_ok=True)


def new_operation(kind: str = '', trigger: str = '', priority: str = '', account: str = '') -> dict:
    """一次用号操作的身份：{operation_id, kind, trigger, priority, account}。读取组件拿它在开浏览器前记账、按 id 取消。"""
    if not account:
        try:
            account = str(config().get('user_id') or '')
        except Exception:  # noqa: BLE001
            account = ''
    return {'operation_id': uuid.uuid4().hex, 'kind': kind or 'other', 'trigger': trigger or _trigger(),
            'priority': priority if priority in PRIORITIES else default_priority(), 'account': account}


@contextlib.contextmanager
def operation(kind: str = '', *, trigger: str = '', priority: str = '', account: str = ''):
    """这一段代码经读取服务的请求都带同一个操作身份（HTTP 头 / MCP 参数）。"""
    op = new_operation(kind, trigger, priority, account)
    token = _OP.set(op)
    try:
        yield op
    finally:
        _OP.reset(token)


def current_operation() -> dict | None:
    return _OP.get()


def current_operation_args() -> dict:
    """给 MCP 参数用（adapter 往 get_feed_detail 里塞）：当前操作的 operation_id / trigger / priority / account。
    不在操作上下文里也给一个一次性的（读取组件照样记账、照样能按 id 取消）。"""
    op = _OP.get() or new_operation('note')
    return {k: str(op[k]) for k in OP_FIELDS if op.get(k)}


def _header_value(v: str) -> str:
    # HTTP 头只能是 ASCII：中文触发来源（「manual: 立即同步」）百分号转义，读取组件按 url.QueryUnescape 还原
    return quote(str(v), safe=" !#$&'()*+,-./:;=?@[]^_`{|}~")


def _op_headers(route: str) -> dict:
    if route.split('?', 1)[0] == '/api/v1/login/session':
        return {}  # 只读轮询不是用号操作
    op = _OP.get()
    if op is None:
        try:
            from ... import actionlog
            kind = actionlog.action_for_route(route) or 'other'
        except Exception:  # noqa: BLE001
            kind = 'other'
        op = new_operation(kind)
    return {OP_HEADERS[k]: _header_value(op[k]) for k in OP_FIELDS if op.get(k)}


def cancel_operation(operation_id: str, *, wait_ms: int = CANCEL_WAIT_MS) -> dict:
    """只按操作编号取消。离线或不支持取消均不能证明安全释放。"""
    if not operation_id:
        return {'released': False, 'error': 'MISSING_OPERATION_ID'}
    body = {'operation_id': operation_id, 'wait_ms': int(max(0, wait_ms))}
    try:
        out = _api('POST', '/api/v1/operations/cancel', timeout=max(10.0, wait_ms / 1000 + 10), body=body)
    except ReaderError as exc:
        if exc.code == 'DISCONNECTED' and isinstance(exc.__cause__, httpx.ConnectError):
            return {'cancelled': [], 'released': False, 'offline': True}
        if exc.code == 'DISCONNECTED':
            # 连上过、半路断了：读取组件也许正在关浏览器、也许崩了——都不能当「已安全放下」
            return {'cancelled': [], 'released': False, 'error': 'DISCONNECTED', 'connection_lost': True}
        if str(exc.code).startswith('HTTP_404'):
            return {'cancelled': [], 'released': None, 'unsupported': True}
        return {'cancelled': [], 'released': False, 'error': exc.code}
    except Exception as exc:  # noqa: BLE001
        return {'cancelled': [], 'released': False, 'error': errtext(exc)}
    if not isinstance(out, dict):
        return {'cancelled': [], 'released': None}
    if out.get('released') not in (True, False, None):
        out = {**out, 'released': None}
    return out


RELEASE_MESSAGE = '上一次任务的账号释放未确认，等读取组件确认空闲后再试'


def release_pending():
    return _release_fence_path().exists()


def _release_fence_path() -> Path:
    return home() / 'release-unconfirmed.json'


def _mark_release_unconfirmed(operation_id, reason, result=None, *, task=None, owner=None):
    saved = _write_fence(operation_id, reason, result)
    task = task or os.environ.get(procs.TASK_ENV)
    if task:
        def remember(state):
            op = state.get("active", {}).get(operation_id) or owner
            if op:
                state["unconfirmed_scope"] = op["scope"]
                if not saved:
                    # 围栏未接手前保留原登记，即使业务进程还活着也必须先恢复。
                    state.setdefault("active", {})[operation_id] = dict(op, unconfirmed=True)
        _change(task, remember)
    return saved


def _write_fence(operation_id, reason, result=None):
    """取消 / 超时后未等到读取组件确认 released=true：落盘释放围栏，阻断后续开页或扫码，只能靠真实释放确认解除，绝不按时间自动放行。"""
    now = time.time()
    err = str((result or {}).get('error') or ('UNSUPPORTED' if (result or {}).get('unsupported') else 'UNCONFIRMED'))
    payload = {'operation_id': str(operation_id or ''), 'reason': str(reason or ''), 'error': err, 'at': now}
    try:
        home().mkdir(parents=True, exist_ok=True)
        _atomic_write_text(_release_fence_path(), json.dumps(payload, ensure_ascii=False))
        return True
    except OSError:
        return False


def clear_release_fence() -> None:
    try:
        _release_fence_path().unlink(missing_ok=True)
    except OSError:
        pass


def check_release_fence() -> None:
    """Phase 3c/3d（GPT P1-1）：存在未确认释放围栏时，绝不按经过时间自动放行——只有向读取组件只读确认它已彻底空闲
    （v2 且 lock 与 active_operation 均为空）才撤围栏；离线无法确认。"""
    recover_turns()
    p = _release_fence_path()
    if not p.exists():
        return
    try:
        s = _api('GET', '/api/v1/login/session', timeout=3)
    except ReaderError:
        raise AccountBusyError({'owner': 'unconfirmed_release',
                                'detail': '上一次取消未确认浏览器已安全关闭，读取服务暂未应答'}) from None
    except Exception:  # noqa: BLE001
        raise AccountBusyError({'owner': 'unconfirmed_release',
                                'detail': '上一次取消未确认浏览器已安全关闭'}) from None
    ver = _contract_version(s) if isinstance(s, dict) else None
    if isinstance(s, dict) and ver is not None and ver >= READER_CONTRACT_MIN \
            and not s.get('lock') and not s.get('active_operation'):
        clear_release_fence()
        return
    raise AccountBusyError({'owner': 'unconfirmed_release',
                            'detail': '上一次任务取消后读取组件尚未确认释放浏览器，请稍后再试'})


# 取消回执没说 released=true 时，接着问的间隔（测试可调小）
RELEASE_POLL_S = 1.0


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def confirm_release(operation_id: str | None, first: dict | None) -> dict:
    """取消回执还没说 released=true：在 CANCEL_WAIT_MS 内接着问（每次带剩余等待），拿到 true 才算 Cookie 已落盘、浏览器已关；
    老组件不认取消（unsupported）就不再问。返回合并后的回执（released 只有拿到 True 才是 True）。永不抛。"""
    out = dict(first or {})
    if out.get('released') is True or out.get('unsupported'):
        return out
    deadline = time.monotonic() + max(0, CANCEL_WAIT_MS) / 1000
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        _sleep(min(RELEASE_POLL_S, left))
        left = max(0.0, deadline - time.monotonic())
        try:
            nxt = cancel_operation(operation_id, wait_ms=int(left * 1000))
        except Exception as exc:  # noqa: BLE001 - cancel_operation 本身永不抛；被替换成别的时兜底
            nxt = {'released': False, 'error': errtext(exc)}
        out = {**out, **(nxt if isinstance(nxt, dict) else {})}
        if out.get('released') is True or out.get('unsupported'):
            break
    if out.get('released') is not True:
        out['released'] = None if out.get('unsupported') else False
    return out


class _PreemptWatcher:
    """后台持锁开页期间每 PREEMPT_POLL_S 秒看一眼：有人在等号（lock_wanted）或调用方说该停了 → 先请读取组件取消这次操作，
    并等它回 released（Cookie 已落盘、浏览器已关、profile 锁已放），这之后 browser_turn 才放账号锁。"""

    def __init__(self, op: dict, should_stop=None, every: float | None = None, wait_ms: int | None = None):
        self.op, self.should_stop = op, should_stop
        self.wait_ms = CANCEL_WAIT_MS if wait_ms is None else wait_ms
        self.every = PREEMPT_POLL_S if every is None else every
        self.result: dict | None = None
        self.reason = ''
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name='lwa-preempt', daemon=True)
        self._t.start()

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            why = ''
            try:
                if lock_wanted():
                    why = 'lock_wanted'
                elif self.should_stop is not None and self.should_stop():
                    why = 'stop_requested'
            except Exception:  # noqa: BLE001 - 看不清就当没人要
                why = ''
            if why:
                self.reason = why
                print(f'[lock] 后台让路（{why}）：先请读取组件取消这次操作、落盘 Cookie、放浏览器', file=sys.stderr)
                self.result = cancel_operation(self.op.get('operation_id'), wait_ms=self.wait_ms)
                return

    def finish(self) -> None:
        """主线程这次请求回来了：别再看了；正在发的取消请求要等它拿到 released 再返回（放账号锁在这之后）。"""
        self._stop.set()
        self._t.join(timeout=self.wait_ms / 1000 + 20)


@contextlib.contextmanager
def lease(owner: str, wait_s: float = 0, *, polite: bool = False, on_wait=None, kind: str = '',
          scope: str = 'general', should_stop=None):
    """账号锁缩圈（1212 Step 3）：登记「这一段要用号」，但先不拿锁。真正经读取服务开页的那一下（browser_turn，
    `_api` 碰 PAGE_ROUTES 时自动进）才短进短出拿账号锁、重查准入；篇间休息 / CDN 下载 / 转换 / OCR / 渲染 / 索引都在锁外。
    polite=True（后台）：持锁开页期间有人要号 / should_stop() → 先取消读取组件这次操作、等它放好浏览器，再放账号锁。"""
    spec = {'owner': owner, 'wait_s': wait_s, 'polite': polite, 'on_wait': on_wait, 'kind': kind or owner,
            'scope': scope, 'should_stop': should_stop, 'turns': 0, 'preempted': 0, 'last_preempt': None}
    token = _LEASE.set(spec)
    try:
        yield spec
    finally:
        _LEASE.reset(token)


@contextlib.contextmanager
def browser_turn(kind: str = ''):
    """一次真开页：拿账号锁（同进程可重入）→ 重查准入 → 带新的 operation_id 请求读取组件 → 后台的话边等边看有没有人要号。
    不在 lease 里时只换个操作身份（调用方自己管锁，老路径）。"""
    spec = _LEASE.get()
    parent = _OP.get() or {}
    priority = parent.get('priority') or ('background' if spec and spec.get('polite') else '')
    op = new_operation(kind or parent.get('kind') or (spec or {}).get('kind') or 'other',
                       trigger=parent.get('trigger') or '', priority=priority, account=parent.get('account') or '')
    op_token, turn_token = _OP.set(op), _TURN.set(op)
    try:
        if spec is None:
            with active_turn(op):
                yield op
            return
        check_stop()
        with account_session(spec['owner'], spec['wait_s'], polite=spec['polite'], on_wait=spec['on_wait']), active_turn(op):
            spec['turns'] += 1
            if spec.get('scope'):
                check_admission(spec['scope'])
            watcher = _PreemptWatcher(op, spec.get('should_stop')) if spec.get('polite') else None
            failure: BaseException | None = None
            try:
                yield op
            except BaseException as exc:
                failure = exc
                raise
            finally:
                # 账号锁在 _finish_turn 之后才放：被让路 / 超时 / 中断时先等读取组件确认 released
                _finish_turn(spec, op, watcher, failure)
    finally:
        _TURN.reset(turn_token)
        _OP.reset(op_token)


def _needs_cancel(exc: BaseException) -> bool:
    """这次请求是不是「客户端先走了、读取组件那头可能还开着浏览器」：中断（KeyboardInterrupt / SystemExit 等非 Exception）、
    客户端超时、HTTP 或 MCP 传输连接被重置 / 断开（httpx.RequestError / sources.ServiceDown）。
    读取组件已经明确回了业务结果的（423 / 4xx / 风控 / CANCELLED）不用再取消。"""
    if not isinstance(exc, Exception):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.RequestError)):
        return True
    if isinstance(exc, ReaderError):
        return exc.code in ('TIMEOUT', 'DISCONNECTED')
    from ... import sources
    if isinstance(exc, sources.ServiceDown):
        return True
    return getattr(exc, 'code', None) in ('TIMEOUT', 'DISCONNECTED')


def _finish_turn(spec: dict, op: dict, watcher, failure: BaseException | None) -> None:
    """browser_turn 放账号锁前的收尾（Phase 3b/3c，GPT P0-1 / P1-1 / CC P1-16）：
    - 后台被让路（watcher 已发过取消）或请求超时 / 传输中断（这里主动发取消）→ 拿不到 released=true 就在 CANCEL_WAIT_MS 内接着等；
    - 还是没确认：如实记 released_unconfirmed 并落盘 release-unconfirmed.json 围栏，继续阻断后续碰号直到读取组件确认空闲。永不抛。"""
    try:
        result, reason = None, ''
        if watcher is not None:
            watcher.finish()
            if watcher.result is not None:
                result, reason = dict(watcher.result), watcher.reason
                spec['preempted'] += 1
        if failure is not None and _needs_cancel(failure) and (result is None or result.get('released') is not True):
            reason = reason or ('interrupted' if not isinstance(failure, Exception) else
                                str(getattr(failure, 'code', '') or errtext(failure)))
            print(f'[lock] 这次请求没正常回来（{reason}）：先请读取组件取消、落盘 Cookie、关浏览器，再放账号锁', file=sys.stderr)
            result = cancel_operation(op.get('operation_id'), wait_ms=CANCEL_WAIT_MS)
        if result is None:
            return
        result = confirm_release(op.get('operation_id'), result)
        record = {'reason': reason, **result}
        if result.get('released') is not True:
            record['released_unconfirmed'] = True
            spec['released_unconfirmed'] = True
            saved = _mark_release_unconfirmed(op.get('operation_id'), reason, result)
            why = '读取组件不认取消（旧版）' if result.get('unsupported') else \
                f"等了 {CANCEL_WAIT_MS / 1000:.0f} 秒没等到 released（{result.get('error') or '未确认'}）"
            guard = '已设未确认释放围栏' if saved else '释放围栏写入失败'
            print(f'[lock] 警告：{why}——账号释放未确认；{guard}',
                  file=sys.stderr)
        spec['last_cancel'] = record
        if watcher is not None and watcher.result is not None:
            spec['last_preempt'] = record
    except Exception as exc:  # noqa: BLE001 - 收尾出错不能盖掉原来的异常
        spec['released_unconfirmed'] = True
        _mark_release_unconfirmed(op.get('operation_id'), 'finish_turn_error', {'error': errtext(exc)})
        print(f'[lock] 放锁前确认读取组件收尾出错：{errtext(exc)}', file=sys.stderr)


@contextlib.contextmanager
def page_turn(kind: str = ''):
    """给不走 accounts.api 的读取组件调用（adapter 的 MCP get_feed_detail / related-file 等）用：在 lease 里、还没进 turn
    → 短进一次 browser_turn（拿账号锁、重查准入、新 operation_id、后台可被让路取消）；不在 lease 里或已在 turn 里 → 什么都不做。"""
    if _TURN.get() is None and (_LEASE.get() is not None or os.environ.get(procs.TASK_ENV)):
        with browser_turn(kind) as op:
            yield op
    else:
        yield _OP.get()


def preempted(spec: dict | None = None) -> bool:
    """这个 lease 里有没有被让路取消过（后台循环据此「先停这一篇、下一轮再说」）。"""
    spec = spec or _LEASE.get() or {}
    return bool(spec.get('preempted'))


def api(method: str, route: str, *, timeout: float = 45, body: dict | None = None) -> dict:
    """调读取服务。撞到限制原样抛（不歇、不自动解除、不重发）。在 lease 里碰 PAGE_ROUTES 时自动短进短出拿账号锁。
    用号账本由读取组件在开浏览器前写（Go 是唯一记录者），这里不再重复记。"""
    clean = route.split('?', 1)[0]
    if clean in PAGE_ROUTES + WINDOW_ROUTES:
        check_stop()
        if clean in WINDOW_ROUTES and (_OP.get() or {}).get("kind") in ("login_window", "verify_window", "verify_note_window"):
            return _api(method, route, timeout=timeout, body=body)
        if _TURN.get() is None and _LEASE.get() is None:
            with (contextlib.nullcontext(_OP.get()) if _OP.get() else operation('other')) as op:
                with active_turn(op):
                    return _api(method, route, timeout=timeout, body=body)
    if clean in PAGE_ROUTES and _LEASE.get() is not None and _TURN.get() is None:
        try:
            from ... import actionlog
            kind = actionlog.action_for_route(route) or ''
        except Exception:  # noqa: BLE001
            kind = ''
        with browser_turn(kind):
            return _api(method, route, timeout=timeout, body=body)
    return _api(method, route, timeout=timeout, body=body)


def _api(method: str, route: str, *, timeout: float = 45, body: dict | None = None) -> dict:
    global _V2_VERIFIED_BASE
    _account_guard()
    clean_route = route.split('?', 1)[0]
    opens_page = clean_route in PAGE_ROUTES
    if opens_page or clean_route in WINDOW_ROUTES:
        check_release_fence()
    if opens_page:
        ensure_live_v2_reader()
    try:
        response = httpx.request(method, base_url() + route, json=body, timeout=timeout, headers=_op_headers(route))
    except httpx.TimeoutException as exc:
        raise ReaderError('TIMEOUT', detail=str(exc)) from exc
    except httpx.RequestError as exc:
        _V2_VERIFIED_BASE = None
        # 1001（A-5）：连接被重置（10054 → ReadError / RemoteProtocolError）和连不上一样，都是「服务断了」。
        # 以前只接 ConnectError，下载附件途中断线就一路崩到整晚补下 / 补查停掉。
        raise ReaderError('DISCONNECTED', detail=errtext(exc)) from exc
    finally:
        if opens_page:
            pace_done()
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if response.status_code >= 400 or payload.get('success') is False:
        raise payload_error(payload, response.status_code, route)
    return payload.get('data', payload)


def payload_error(payload: dict, status: int, route: str) -> ReaderError:
    """读取组件的拒绝回包 → ReaderError（_api 和「成功回包里带 risk」共用一套码映射）。
    1213 P0：回包里的 data（风险发生前已取得的可保存部分，例如收藏名单）原样挂在 exc.partial 上，调用方先存再停。"""
    code = payload.get('code') or ('RISK_HOLD' if status == 423 else f'HTTP_{status}')
    detail = payload.get('details')
    hold = payload.get('hold') if isinstance(payload.get('hold'), dict) else None
    if code == 'RISK_HOLD' and hold and not detail:
        detail = hold
    if code == 'RISK_HOLD' and is_rate_limited(hold):
        code = RATE_LIMIT_CODE  # 限频冷却中：不是要人处理的熔断
    elif code == 'RISK_HOLD' and str((hold or {}).get('code') or '') == 'NOT_LOGGED_IN':
        # Phase 3b（CC P1-17）：423 拦下来的原因是掉登录——按掉登录记（扫码能解），别落成一张「风控暂停中」的假卡，
        # 登录成功只清 NOT_LOGGED_IN，按 RISK_HOLD 记的那张会一直挂着
        code = 'NOT_LOGGED_IN'
    exc = ReaderError(code, payload.get('error') or payload.get('message') or '',
                      json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail or ''),
                      hold=hold, partial=payload.get('data') if isinstance(payload.get('data'), dict) else None)
    if not hold or restriction_scope(hold) == 'global':
        # 收藏 / 评论范围的限制不是号出事：不点亮账号「!」（任务层自己如实记）
        _note_account(exc.code, (f'{hold_text(hold)}：' if hold else '') + f'{route}: {exc}')
    return exc


def _note_account(code: str, detail: str = '') -> None:
    """掉登录 / 要验证：不管哪个环节撞见，都点亮目录页的「!」（0927）。写不进去不影响主流程。
    1212：只登记出事（来自读取组件的真实拦截），Python 不再自己写「已恢复」。"""
    try:
        from ... import sync_state
        if code in sync_state.ACCOUNT_CODES:
            sync_state.account_problem(code, detail)
    except Exception:  # noqa: BLE001
        pass
# 1028（审查 A5）：拉起读取服务跨进程限流——组件起不来（exe 坏 / 端口被半死的旧进程占着 / 下载浏览器失败）时，
# 以前后台补评论每 60 秒 ensure_reader 一次就 spawn 一次，12 小时能拉起 400 多次。现在 SPAWN_GAP_S 内只拉一次，
# 其余时候只问 /login/session；时间戳落盘（home()/reader-spawn.txt），别的进程也认。
SPAWN_GAP_S = float(os.environ.get('LWA_READER_SPAWN_GAP_S') or 600)


def _spawn_stamp() -> Path:
    return home() / 'reader-spawn.txt'


def last_spawn_age() -> float | None:
    """上次拉起读取服务是几秒前；没拉过 / 读不出 → None。"""
    try:
        ts = float(_spawn_stamp().read_text('utf-8').strip())
    except (OSError, ValueError):
        return None
    age = time.time() - ts
    return age if age >= 0 else None


def _kill_profile_browsers() -> int:
    """结束命令行里带本账号浏览器目录的 chrome（读取服务已死时留下的僵尸，占着目录锁）。返回杀了几个；非 Windows / 出错 = 0。
    只在「读取服务确认不在」的路径上调（ensure_reader 拉起前、restart_reader）。"""
    if os.name != 'nt':
        return 0
    profile = str(profile_dir()).replace("'", "''")
    script = (f"$ps = Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*{profile}*' }}; "
              "$n = 0; foreach ($p in $ps) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; $n++ }; Write-Output $n")
    try:
        out = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], capture_output=True, text=True,
                             timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        n = int((out.stdout or '0').strip().splitlines()[-1] or 0)
    except Exception:  # noqa: BLE001 - 清不掉就照旧拉起，让它自己报
        return 0
    if n:
        print(f'[reader] 读取服务不在，清掉了 {n} 个还占着账号浏览器目录的 chrome，再拉起', file=sys.stderr)
        time.sleep(1)
    return n


def ensure_reader(*, wait: float = 40):
    """服务没起就在本机拉起（脱离父进程，插件/同步退出后仍在）；远程地址不代管。
    1028：SPAWN_GAP_S 秒内刚拉起过就不再拉，直接报 DISCONNECTED（说明几分钟前拉过、还没应答）。
    Phase 3c（GPT P1-3）：无论是现成在跑还是冷启动新拉起的读取服务，拿到 session 后立刻做契约版本核验，杜绝冷启动绕过 v2 门禁。"""
    try:
        s = api('GET', '/api/v1/login/session', timeout=5)
        require_v2_reader(s)
        return s
    except ReaderError as exc:
        if exc.code != 'DISCONNECTED':
            raise
    target = urlsplit(endpoint())
    if target.hostname not in ('localhost', '127.0.0.1'):
        raise ReaderError('DISCONNECTED', '远程读取服务未连接，请由服务管理员启动。')
    exe = reader_exe()
    if not exe:
        raise ReaderError('NOT_INSTALLED')
    home().mkdir(parents=True, exist_ok=True)
    log = home() / 'reader.log'
    age = last_spawn_age()
    if age is not None and age < SPAWN_GAP_S:
        # 1105（GPT 审查 B1）：几分钟前刚拉起、还在准备（第一次要下载内置浏览器）——明确要长等的调用（登录）就在这里等它应答，
        # 不再立刻报「没应答」让人再点一次；后台的短等调用照旧立刻报
        if wait > 40:
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                time.sleep(1)
                try:
                    s = api('GET', '/api/v1/login/session', timeout=3)
                    require_v2_reader(s)
                    return s
                except ReaderError as exc:
                    if exc.code != 'DISCONNECTED':
                        raise
        raise ReaderError('DISCONNECTED', f'读取服务 {age / 60:.0f} 分钟前刚拉起过、还没应答；'
                          f'{(SPAWN_GAP_S - age) / 60:.0f} 分钟后再试拉起', '日志：' + str(log))
    # 1105（虚拟机实测）：读取服务确认不在了（连不上、也不在刚拉起的间隔里）——它上一次关浏览器卡住、taskkill 没杀掉的 chrome
    # 还占着账号目录的锁，新拉起的服务「browser launch hung >1m30s」后自己退出，同步失败。拉起前先把这些没主的浏览器清掉。
    # 只杀命令行里带本账号目录的 chrome；服务活着（上面 api 应答）时根本走不到这里，不会重演 0929 把活服务的浏览器杀掉的事故。
    _kill_profile_browsers()
    try:
        _atomic_write_text(_spawn_stamp(), str(time.time()))
    except OSError:
        pass
    # 只监听本机：这个服务握着小红书登录，不能对局域网开放。
    # CONVENTIONS §6.3（根治 0929）：经短命中转拉起，读取服务不是任何 Python 的子孙——
    # 插件 / 夜跑超时杀 Python 进程树时够不着它和它的浏览器。参数、环境变量、工作目录与以前完全一样。
    from ... import procs
    procs.spawn_detached([exe, '-port', f'127.0.0.1:{target.port or 18061}'], cwd=home(), env=reader_env(),
                         log_path=log)
    deadline = time.monotonic() + wait  # 首次启动可能要下载内置浏览器
    while time.monotonic() < deadline:
        time.sleep(1)
        try:
            s = api('GET', '/api/v1/login/session', timeout=3)
            require_v2_reader(s)
            return s
        except ReaderError as exc:
            if exc.code != 'DISCONNECTED':
                raise
    raise ReaderError('DISCONNECTED', '读取服务启动未完成', '日志：' + str(log))


def restart_reader() -> None:
    """服务卡死（常见于高负载下浏览器启动没回来、一直占着账号目录）时：结束服务和占着该目录的浏览器，再拉起。

    0929：只杀真卡死的。服务只是正忙（正在抓一篇长评论）时，登录检查会排队超时；以前据此把服务连同
    正在用账号目录的浏览器一起杀掉 → 正在跑的同步/补查全断（10054），新浏览器读到的是没落好盘的账号目录，
    误判「游客」弹登录窗。现在先问一下服务本身还应不应答（毫秒级接口），应答就说明是忙不是死，不杀。

    1001（A-3）：但「应答」不等于「没卡死」——关浏览器卡住时锁永远不放，session 照样秒回。
    所以应答时再看它报的锁占了多久：超过 XHS_LOCK_MAX_S + 60 秒才算卡死，照旧重启；
    没有锁 / 锁还在预算内 = 忙，不杀。session 不应答才按旧逻辑直接重启。
    """
    if os.name != 'nt' or urlsplit(endpoint()).hostname not in ('localhost', '127.0.0.1'):
        return
    try:
        session = api('GET', '/api/v1/login/session', timeout=5)
    except ReaderError:
        session = None  # 不应答：真死了
    if session is not None:
        lock = session.get('lock') if isinstance(session.get('lock'), dict) else None
        held = (lock or {}).get('held_s')
        if not (isinstance(held, (int, float)) and held > lock_max_seconds() + 60):
            raise ReaderError('BUSY', '读取服务正在处理别的任务（没有卡死），等它做完再试')
        print(f'[reader] 读取服务的锁被「{lock.get("owner")}」占了 {held:.0f} 秒，判定卡死，重启', file=sys.stderr)
    profile =str(profile_dir()).replace("'", "''")
    names = ','.join(f"'{n}'" for n in READER_NAMES)
    script = (f"Get-CimInstance Win32_Process | Where-Object {{ @({names}) -contains $_.Name -or "
              f"($_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*{profile}*') }} | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(['powershell.exe', '-NoProfile', '-Command', script], capture_output=True, timeout=30,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    time.sleep(1)
    ensure_reader()


def lock_max_seconds() -> float:
    """读取服务单次占锁的上限（与服务端 XHS_LOCK_MAX_S 同一个变量，默认 900 秒）。"""
    try:
        return float(os.environ.get('XHS_LOCK_MAX_S') or 900)
    except ValueError:
        return 900.0


# ---------------------------------------------------------------------------
# 平台限制（1001 熔断 → 1212 契约 §2）：读取组件是唯一写入者（<profile>/risk-hold.json v2 + /login/session 的 restrictions）；
# 这里只读，按作用范围（global / favorites / comments）精确判。解除只认读取组件的同域证据或人工「我确认没事」。
# ---------------------------------------------------------------------------

SCOPES = ('global', 'favorites', 'comments')
# 调用方说「我要干什么」→ 哪些范围的限制拦它（契约 §2.1）
ADMISSION_SCOPES = {'general': ('global',), 'favorites': ('global', 'favorites'), 'comments': ('global', 'comments')}
COMMENTS_CODES = ('SUB_COMMENTS_COOLDOWN', 'SUB_PAUSE_AFTER_RISK', 'SUB_COMMENTS_PAUSED')  # 1213 读取组件 P0：楼中楼拒绝 423
AUTH_STATES = ('logged_in', 'logged_out', 'unknown')


def is_rate_limited(hold: dict | None) -> bool:
    """限制是不是限频冷却（1015）。"""
    return isinstance(hold, dict) and str(hold.get('code') or '') == RATE_LIMIT_CODE


def rate_limit_until(hold: dict | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str((hold or {}).get('until'))).astimezone()
    except (TypeError, ValueError):
        return None


def rate_limit_probing(hold: dict | None, now: datetime | None = None) -> bool:
    """限频冷却已到点（读取组件放行请求当自探）：服务说 probing，或 until 已过 / 读不出。"""
    if not is_rate_limited(hold):
        return False
    if hold.get('probing'):
        return True
    until = rate_limit_until(hold)
    return until is None or (now or datetime.now().astimezone()) >= until


def rate_limit_text(hold: dict | None) -> str:
    """「小红书说访问太频繁，已冷却到 14:05（第 1 次），到点自己再试」。"""
    until = rate_limit_until(hold)
    n = int((hold or {}).get('strikes') or 0)
    when = f'，已冷却到 {until:%H:%M}' if until else '，已自动冷却'
    nth = f'（今天第 {n} 次）' if n > 1 else ''
    return f'小红书说访问太频繁（限频，不是封号）{when}{nth}，到点自己再试，不用处理'


def restriction_scope(hold: dict | None) -> str:
    """限制的作用范围；老读取组件 / 旧文件没写 scope 的一律按 global（契约：risk_hold 当 global）。"""
    scope = str((hold or {}).get('scope') or '')
    if scope in SCOPES:
        return scope
    return 'comments' if str((hold or {}).get('code') or '') in COMMENTS_CODES else 'global'


def _restriction_active(hold, now: datetime | None = None) -> bool:
    """还在生效：限频冷却到点（放行自探）不算；带 until 且已过的不算（楼中楼 24 小时冷却等）。"""
    if not isinstance(hold, dict) or not hold.get('code'):
        return False
    if is_rate_limited(hold):
        return not rate_limit_probing(hold, now)
    until = rate_limit_until(hold) if hold.get('until') else None
    return until is None or (now or datetime.now().astimezone()) < until


def _scoped(hold: dict) -> dict:
    return {**hold, 'scope': restriction_scope(hold)}


def _read_json(path: Path):
    try:
        return json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return None


def hold_file_entries() -> list[dict]:
    """<profile>/risk-hold.json 里的全部限制（v2 `{"version":2,"holds":[…]}`；旧的单对象格式当一条 global）。不过滤生效。
    文件存在却读不出或 JSON 损坏：失败即关，按一条全局 ACCOUNT_RISK 处理（与读取组件 loadHoldStore 一致）。"""
    return hold_file_read()[0]


def hold_file_read() -> tuple[list[dict], bool]:
    """(全部限制, 文件读得清)。读不出 / 损坏 = 失败即关的那条 + False（问题面板据此说「当前未确认」，不说已解除）。"""
    path = profile_dir() / 'risk-hold.json'
    try:
        raw = path.read_text('utf-8')
    except FileNotFoundError:
        return [], True
    except OSError as exc:
        return [_scoped({'scope': 'global', 'code': 'ACCOUNT_RISK', 'detail': f'限制文件读不出来（{errtext(exc)}）'})], False
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return [_scoped({'scope': 'global', 'code': 'ACCOUNT_RISK', 'detail': f'限制文件损坏（{errtext(exc)}）'})], False
    if isinstance(data, dict) and isinstance(data.get('holds'), list):
        return [_scoped(h) for h in data['holds'] if isinstance(h, dict) and h.get('code')], True
    if isinstance(data, dict) and data.get('code'):
        return [_scoped(data)], True
    return [], True


def restrictions_from_files() -> list[dict]:
    """不问读取服务、只读本机文件得到的生效限制（问题面板 / watch / 服务不在时用）。"""
    return [h for h in hold_file_entries() if _restriction_active(h)]


def auth_file() -> dict | None:
    """读取组件落盘的最后一次登录事实（<profile>/auth-state.json）；没有 / 读不出 → None。"""
    data = _read_json(profile_dir() / 'auth-state.json')
    return data if isinstance(data, dict) and data.get('state') else None


def _pick(restrictions: list[dict], scope: str = 'general', now: datetime | None = None) -> dict | None:
    """按调用方要做的事挑拦它的那条：global 优先，其次本范围的。"""
    scopes = ADMISSION_SCOPES.get(scope, ADMISSION_SCOPES['general'])
    for want in scopes:
        for r in restrictions:
            if restriction_scope(r) == want and _restriction_active(r, now):
                return _scoped(r)
    return None


def session_facts(session: dict | None, *, now: datetime | None = None) -> dict:
    """/login/session → {auth, restrictions（只留生效的）, active_operation, build_info, contract_version}。
    新读取组件（contract_version 2）直接取；老的由 logged_in / risk_hold / sub_comments_until 派生（risk_hold 当 global）。"""
    s = session if isinstance(session, dict) else {}
    if isinstance(s.get('auth'), dict) or isinstance(s.get('restrictions'), list):
        auth = dict(s.get('auth') or {})
        raw = [r for r in (s.get('restrictions') or []) if isinstance(r, dict)]
    else:
        li = s.get('logged_in')
        auth = {'state': 'logged_in' if li is True else 'logged_out' if li is False else 'unknown',
                'observed_at': str(s.get('checked_at') or ''), 'evidence': 'legacy_session'}
        if 'risk_hold' in s:
            raw = [{**s['risk_hold'], 'scope': restriction_scope(s['risk_hold'])}] \
                if isinstance(s['risk_hold'], dict) and s['risk_hold'] else []
        else:
            raw = hold_file_entries()   # 更老的读取组件 session 里没有 risk_hold：退回读文件
        if s.get('sub_comments_until') and not any(restriction_scope(r) == 'comments' for r in raw):
            raw.append({'scope': 'comments', 'code': 'SUB_COMMENTS_COOLDOWN', 'until': s['sub_comments_until'],
                        'release': 'time'})
    if auth.get('state') not in AUTH_STATES:
        auth['state'] = 'unknown'
    return {'auth': auth, 'restrictions': [_scoped(r) for r in raw if _restriction_active(r, now)],
            'active_operation': s.get('active_operation') if isinstance(s.get('active_operation'), dict) else None,
            'build_info': s.get('build_info') if isinstance(s.get('build_info'), dict) else None,
            'contract_version': s.get('contract_version')}


def offline_facts(reason: str = '', *, now: datetime | None = None) -> dict:
    """读取服务不在 / 连不上：登录如实是 unknown（附上次落盘的事实、标 stale），限制读本机文件。"""
    last = auth_file()
    auth = {'state': 'unknown', 'stale': True, 'offline': reason or 'DISCONNECTED'}
    if last:
        auth['last_known'] = {k: last.get(k) for k in ('state', 'observed_at', 'evidence') if k in last}
    return {'auth': auth, 'restrictions': [h for h in hold_file_entries() if _restriction_active(h, now)],
            'active_operation': None, 'build_info': None, 'contract_version': None, 'offline': reason or 'DISCONNECTED'}


def current_facts(*, launch: bool = True, now: datetime | None = None) -> dict:
    """现在的四维事实（只问 /login/session，不拿锁、不开浏览器）。launch=True 时读取服务没起会拉起它；
    服务不在 / 拉不起 → offline_facts（限制读文件，fail-closed）。DEV_COPY_BLOCKED 照抛。"""
    try:
        session = ensure_reader() if launch else _api('GET', '/api/v1/login/session', timeout=5)
    except ReaderError as exc:
        if exc.code == 'DEV_COPY_BLOCKED':
            raise
        return offline_facts(exc.code, now=now)
    facts = session_facts(session, now=now)
    facts['session'] = session
    return facts


def _hold_file() -> dict | None:
    """本机文件里拦一切自动碰号的那条（global）；没有 → None。"""
    return _pick(restrictions_from_files(), 'general')


def hold_from_session(session: dict | None, scope: str = 'general') -> dict | None:
    """这份 session 里拦 scope 的那条限制（限频冷却到点 = 没有）。"""
    return _pick(session_facts(session)['restrictions'], scope)


def blocking_restriction(scope: str = 'general', session: dict | None = None) -> dict | None:
    """scope ∈ general|favorites|comments：生效中拦它的那条，或 None。session 不给就现问（服务不在读文件）。"""
    if scope == 'general' and session is None and risk_hold is not _DEFAULT_RISK_HOLD:
        h = risk_hold()
        return _scoped(h) if isinstance(h, dict) and h and _restriction_active(h) else None
    facts = session_facts(session) if session is not None else current_facts()
    return _pick(facts['restrictions'], scope)


def active_restrictions(session: dict | None = None, *, now: datetime | None = None) -> list[dict]:
    """生效中的全部限制（任何范围）。"""
    if session is None and risk_hold is not _DEFAULT_RISK_HOLD:
        h = risk_hold()
        return [_scoped(h)] if isinstance(h, dict) and h and _restriction_active(h, now) else []
    facts = session_facts(session, now=now) if session is not None else current_facts(now=now)
    return list(facts['restrictions'])


def risk_hold() -> dict | None:
    """拦一切自动碰号的那条（global）。只问 /login/session（不拿锁、不开浏览器）；服务不在就读文件。"""
    return _pick(current_facts()['restrictions'], 'general')


_DEFAULT_RISK_HOLD = risk_hold


# ---- 1008（读取组件 d7）限制对象 {scope, code, since, until, detail, tab, want_tab, incident_page, evidence, release}：
# evidence 是本机证据目录的绝对路径（~/.link-brain/risk-evidence/<YYYYMMDD-HHMMSS>，里面 shot.png / hit.html / meta.json，
# 有私密收藏）——进问题记录 / 复制报错 / stdout / 通知之前一律剥掉，只留目录名 evidence_id，面板「查看截图」自己拼本机路径打开。
HOLD_PUBLIC_KEYS = ('scope', 'code', 'since', 'until', 'detail', 'tab', 'want_tab', 'incident_page', 'strikes',
                    'release', 'probing')
TAB_WHERE = {'fav': '读收藏时', 'collect': '读收藏时', 'note': '打开笔记时', 'notes': '打开主页时', 'like': '读点赞时',
             'sub_comments': '展开楼中楼时'}


def evidence_id(hold: dict | None) -> str:
    """证据目录的名字（不是路径）；没有证据 = ''。"""
    raw = str((hold or {}).get('evidence') or '').strip().rstrip('/\\')
    if not raw:
        return ''
    name = raw.replace('\\', '/').rsplit('/', 1)[-1]
    return name if name and name not in ('.', '..') else ''


def public_hold(hold: dict | None) -> dict | None:
    """给 stdout / 问题记录用的限制对象：只留公开字段 + evidence_id。"""
    if not isinstance(hold, dict):
        return hold
    out = {k: hold[k] for k in HOLD_PUBLIC_KEYS if k in hold}
    eid = evidence_id(hold)
    if eid:
        out['evidence_id'] = eid
    return out


def public_restrictions(restrictions) -> list[dict]:
    return [public_hold(r) for r in (restrictions or []) if isinstance(r, dict)]


def hold_text(hold: dict | None) -> str:
    """一句如实的话：「10-08 05:19 在读收藏时判到验证」。读不出时间就只说在哪。"""
    if not isinstance(hold, dict) or not hold:
        return ''
    try:
        when = datetime.fromisoformat(str(hold.get('since'))).astimezone().strftime('%m-%d %H:%M')
    except (TypeError, ValueError):
        when = ''
    default_where = {'favorites': '读收藏时', 'comments': '展开楼中楼时'}.get(restriction_scope(hold), '用号开页时')
    where = TAB_WHERE.get(str(hold.get('want_tab') or hold.get('tab') or ''), default_where)
    what = {'CAPTCHA_REQUIRED': '判到验证', 'ACCOUNT_RISK': '被跳到登录 / 安全页', 'NOT_LOGGED_IN': '发现掉登录',
            RATE_LIMIT_CODE: '被小红书限频', 'SUB_COMMENTS_COOLDOWN': '被限（楼中楼冷却中）',
            'SUB_PAUSE_AFTER_RISK': '暂停（风控后楼中楼歇着）'}.get(str(hold.get('code') or ''), '撞到风控')
    return ' '.join(x for x in (when, f'在{where}{what}') if x)


def restriction_text(hold: dict | None) -> str:
    """限制对用户的一句话（范围说清楚：收藏 / 楼中楼限制不是掉登录）。"""
    if not isinstance(hold, dict) or not hold:
        return ''
    scope = restriction_scope(hold)
    if is_rate_limited(hold):
        return rate_limit_text(hold)
    if scope == 'favorites':
        return f'收藏页签上有验证（{hold_text(hold)}）：同步收藏 / 专辑先停，单篇笔记、评论、附件照常；不是掉登录'
    if scope == 'comments':
        until = rate_limit_until(hold)
        tail = f'暂停到 {until:%m-%d %H:%M}' if until else '暂停中'
        return f'楼中楼（展开更多回复）{tail}，正文和首屏评论照常收录，到点自动接着补；不是掉登录'
    return hold_text(hold) or str(hold.get('code') or '')


def hold_error(hold: dict) -> ReaderError:
    if is_rate_limited(hold):
        return ReaderError(RATE_LIMIT_CODE, detail=rate_limit_text(hold), hold=hold)
    since = hold.get('since') or ''
    scope = restriction_scope(hold)
    detail = ' · '.join(str(x) for x in (hold.get('code'), scope if scope != 'global' else '', since, hold.get('detail'))
                        if x)
    return ReaderError('RISK_HOLD', detail=detail, hold=hold)


def check_admission(scope: str = 'general', session: dict | None = None) -> None:
    """批量 / 后台入口开工前、每次真开页前调：有拦这件事的限制就抛 ReaderError('RISK_HOLD', hold=…)（限频冷却抛
    XHS_RATE_LIMITED），一页不开。不等、不自动解除、不重发（1212：「歇 5 分钟自动 /risk/clear」已删）。
    scope：general（单篇 / 附件 / 一切碰号）、favorites（收藏 / 专辑）、comments（楼中楼）。"""
    if session is None and check_risk_hold is not _DEFAULT_CHECK_RISK_HOLD:
        check_risk_hold()
        return
    hold = blocking_restriction(scope, session)
    if hold:
        raise hold_error(hold)


def check_risk_hold() -> None:
    """= check_admission('general')（老名字，调用方不用改）。"""
    hold = blocking_restriction('general')
    if hold:
        raise hold_error(hold)


_DEFAULT_CHECK_RISK_HOLD = check_risk_hold

READER_CONTRACT_MIN = 2


def _contract_version(session: dict) -> int | None:
    """session 里的契约版本（顶层 contract_version，或 build_info.contract_version）；没有 / 读不出 = None。"""
    for raw in (session.get('contract_version'),
                (session.get('build_info') or {}).get('contract_version') if isinstance(session.get('build_info'), dict)
                else None):
        try:
            if raw is not None and str(raw).strip() != '':
                return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _verify_v2_dict(session: dict) -> None:
    global _V2_VERIFIED_BASE
    version = _contract_version(session)
    if version is not None and version >= READER_CONTRACT_MIN:
        _V2_VERIFIED_BASE = base_url()
        return
    build = session.get('build_info') if isinstance(session.get('build_info'), dict) else {}
    detail = ' · '.join(x for x in (f'contract_version={version}' if version is not None else 'contract_version 缺失',
                                    str(build.get('revision') or '')) if x)
    raise ReaderError('READER_OUTDATED', '读取组件还是旧版（缺预记账与安全取消），请更新/重启 link-brain-reader', detail)


def require_v2_reader(session: dict | None = None, *, allow_offline: bool = True) -> None:
    """无人值守（夜跑 / 后台）用号任务契约版本强门禁（Phase 3b/3c，GPT P1-6 / P1-3）：
    - 在跑的读取组件不是契约 v2（开浏览器前记账、按 operation_id 安全取消）→ 抛 ReaderError('READER_OUTDATED')，一页不开；
    - 问 /login/session 遇到超时 / 连接被重置 / 5xx → 原样抛 ReaderError（查询失败绝不算核验完成！）；
    - 仅在开工预检（allow_offline=True）且服务明确未启动（ConnectError）时先返回（不标已核验），之后 ensure_reader 拉起
      以及首次真开页前（ensure_live_v2_reader，allow_offline=False）必须拿到真实 v2 session 才放行。"""
    from . import night_captcha
    if not night_captcha.unattended():
        return
    if session is not None:
        if not isinstance(session, dict):
            raise ReaderError('READER_OUTDATED', '读取组件还是旧版（缺预记账与安全取消），请更新/重启 link-brain-reader',
                              'session 非字典')
        _verify_v2_dict(session)
        return
    try:
        s = _api('GET', '/api/v1/login/session', timeout=5)
    except ReaderError as exc:
        if allow_offline and exc.code == 'DISCONNECTED' and isinstance(exc.__cause__, httpx.ConnectError):
            return
        raise
    if not isinstance(s, dict):
        raise ReaderError('DISCONNECTED', '读取服务状态响应格式无效')
    _verify_v2_dict(s)


def ensure_live_v2_reader() -> None:
    """实际向读取组件发起开页请求 / MCP 调用前的最终 v2 门禁：无人值守模式下必须已确认当前 endpoint 是 v2，查询失败一律拦截。"""
    from . import night_captcha
    if not night_captcha.unattended():
        return
    if _V2_VERIFIED_BASE == base_url():
        return
    require_v2_reader(allow_offline=False)


def account_state(scope: str = 'general', session: dict | None = None) -> tuple[str, str]:
    """号现在能不能拿来做 scope 这件事（只问 /login/session，不开页、不深查）：('', '') 能用；否则 (码, 一句原因)。
    登录不明（读取组件刚启动、还没实测）不算「没登录」：放行，真开页时读取组件自己判，撞到会如实落成限制 / 掉登录。"""
    if session is None and not ever_logged_in():
        return 'NOT_CONFIGURED', '这台电脑还没完成小红书账号设置，请先扫码登录'
    if session is None:
        try:
            session = ensure_reader()
        except ReaderError as exc:
            if exc.code == 'DEV_COPY_BLOCKED':
                raise
            hold = _pick(restrictions_from_files(), scope)
            if hold:
                return _hold_reason(hold)
            return exc.code or 'DISCONNECTED', f'读取服务没连上（{exc.code}），稍后自动再试'
    facts = session_facts(session)
    hold = _pick(facts['restrictions'], scope)
    if hold:
        return _hold_reason(hold)
    if facts['auth'].get('state') == 'logged_out':
        return 'NOT_LOGGED_IN', '小红书掉登录了：在设置 / 问题入口扫码登录，登好自动接着补'
    # 1028：只认「正在扫码」（state=waiting）和验证窗口开着；登录完留下的 success / failed 不算忙
    if isinstance(session, dict) and (session.get('verifying') or str(session.get('state') or '') == 'waiting'):
        return 'BUSY', '正在扫码 / 验证，等它完了再接着补'
    return '', ''


def _hold_reason(hold: dict) -> tuple[str, str]:
    if is_rate_limited(hold):
        return RATE_LIMIT_CODE, rate_limit_text(hold)  # 1015：限频冷却，到点自己接着补
    code = str(hold.get('code') or 'RISK_HOLD')
    scope = restriction_scope(hold)
    if scope in ('favorites', 'comments'):
        return code, restriction_text(hold)
    # 1028（审查 B1）：按限制的起因说话——只有 CAPTCHA_REQUIRED 是「弹了验证」；ACCOUNT_RISK 是被跳到登录 / 安全页、
    # NOT_LOGGED_IN 是掉登录，文案用 SOLUTIONS 的原话
    solution = SOLUTIONS.get(code)
    if code == 'CAPTCHA_REQUIRED':
        what = '小红书弹了验证（不是掉登录）：点问题入口「打开验证」'
    elif code == 'NOT_LOGGED_IN':
        what = '小红书掉登录了：在设置 / 问题入口扫码登录'
    elif solution:
        what = f'{solution[1]}：{solution[2]}'
    else:
        what = f'风控暂停中（{code}）：到问题入口处理'
    return code, f"{what}，处理好自动接着补（{hold_text(hold) or '暂停中'}）"


def admission_info() -> dict | None:
    """读取组件落盘的准入计数（<profile>/admission.json：每类操作最近一次时刻、当天次数）的公开视图——
    夜跑脚本据此错开收藏页签（距上次 favorites / boards 多久）。不含本机路径。
    Phase 3b：文件不存在 = None（首次安装 / 旧读取组件）；存在却读不出 / JSON 坏了 / 结构不对 = {'status': 'corrupt', 'actions': {}}
    （调用方据此失败即关，别当「没读过」）；正常 = {'status': 'ok', 'actions': {...}}。"""
    path = profile_dir() / 'admission.json'
    try:
        raw = path.read_text('utf-8')
    except FileNotFoundError:
        return None
    except OSError:
        return {'status': 'corrupt', 'actions': {}, 'error': '读不出来'}   # 不带异常原文：里面有本机路径
    try:
        data = json.loads(raw)
    except ValueError:
        return {'status': 'corrupt', 'actions': {}, 'error': 'JSON 损坏'}
    if not isinstance(data, dict) or not isinstance(data.get('actions'), dict):
        return {'status': 'corrupt', 'actions': {}, 'error': '结构不对'}
    acts = {}
    for name, e in data['actions'].items():
        if name in ('favorites', 'boards') and not isinstance(e, dict):
            return {'status': 'corrupt', 'actions': {}, 'error': '页签准入结构不对'}
        if isinstance(e, dict):
            acts[str(name)] = {k: e.get(k) for k in ('last_at', 'day', 'day_count') if k in e}
    return {'status': 'ok', 'actions': acts}


def tab_attempt_rows(rows, action):
    """用号账本里算「真开过一次 action 页签」的行——新旧账本混着时的唯一规则（1212 修复轮 B12；次数和最近时间都用它）：
    新格式 phase=attempt（读取组件开浏览器前记）全算；phase=outcome 是结果行，不另算。
    老格式（没有 phase 的结果行，限频挡回来的 RATE_LIMITED 不算）也各算一次：老行没有 operation_id，和新 attempt 之间
    没有可证明的同次关联。1212 第二修复轮 N4：删掉「30 分钟内配成一对」——它会把回滚后旧组件的另一次真实开页吞掉
    （少算 = 多开页、风控方向的错）。旧 Python 配新读取组件时两边各记一行会多算一次：宁可多算不少算。"""
    return [r for r in rows if r.get('action') == action
            and (r.get('phase') == 'attempt' or (not r.get('phase') and str(r.get('code') or '') != 'RATE_LIMITED'))]


def tab_attempts(since):
    """各页签最近一次实际开页尝试的时间。升级后 admission 尚未生成时，旧账本仍约束下一次开页（规则见 tab_attempt_rows）。"""
    from ... import actionlog
    adm = admission_info()
    if adm is not None and adm.get('status') != 'ok':
        raise ValueError('准入计数损坏')
    rows, complete = actionlog.read_checked(since=since)
    if not complete:
        raise ValueError('用号账本不完整')
    last = {}
    for name in ('favorites', 'boards'):
        entry = (adm or {}).get('actions', {}).get(name)
        if entry is not None:
            last[name] = datetime.fromisoformat(entry['last_at']).astimezone()
        for row in tab_attempt_rows(rows, name):
            at = actionlog._ts(row)
            if at is not None:
                last[name] = max(last.get(name, at), at)
    return last


def runtime_info() -> dict:
    """这次在跑的是哪个 Python、哪份 link_brain（排查「改了代码没生效 / 跑的是旧副本」用）。"""
    try:
        from importlib import metadata
        version = metadata.version('link-brain')
    except Exception:  # noqa: BLE001
        version = ''
    try:
        from ... import __file__ as pkg_file
    except Exception:  # noqa: BLE001
        pkg_file = ''
    return {'python_executable': sys.executable, 'link_brain_file': str(pkg_file or ''), 'version': version}


# ---------------------------------------------------------------------------
# 跨进程账号锁（1001，B-6）：~/.link-brain/account.lock = {pid, owner, started, heartbeat}
# ---------------------------------------------------------------------------

LOCK_STALE_SECONDS = 10 * 60
LOCK_HEARTBEAT_SECONDS = 60


def lock_path() -> Path:
    return home() / 'account.lock'


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _pid_state(pid) -> str:
    """'alive' / 'dead' / 'unknown'（实现在 storage.pid_state；这里留个钩子，测试按模块属性替换）。"""
    return storage.pid_state(pid)


def _account_lock() -> 'storage.FileLock':
    """账号锁 = storage.FileLock 的一个实例（CONVENTIONS §6.4）。参数每次现取，测试 monkeypatch 得到。"""
    return storage.FileLock(lock_path(), name='账号', stale_s=LOCK_STALE_SECONDS,
                            heartbeat_s=LOCK_HEARTBEAT_SECONDS, pid_state_fn=lambda pid: _pid_state(pid), poll_s=5.0)


def lock_holder() -> dict | None:
    """别的活进程正占着账号锁 → 锁内容；没人占 / 陈旧锁 → None。"""
    return _account_lock().holder()


def lock_lost() -> bool:
    """本进程拿着的账号锁被别人当陈旧锁接管了（心跳发现的）。"""
    return _account_lock().lost


@contextlib.contextmanager
def account_session(owner: str, wait_s: float = 0, *, polite: bool = False, on_wait=None):
    """拿账号锁（同一进程可重入）。wait_s 内拿不到 → AccountBusyError（CLI 退出码 6）。
    polite=True（1009 后台补评论）：有别的任务在等号就先让它（storage.FileLock.hold）。
    on_wait(holder, 剩余秒)（1010）：第一次要等时额外回调一次（插件「抓全部评论」在笔记页说「在等号」用）。"""
    def told(holder, left):
        print(f'[lock] 号正被「{holder.get("owner") or "别的任务"}」使用，最多等 {left / 60:.0f} 分钟',
              file=sys.stderr)
        if on_wait is not None:
            try:
                on_wait(holder, left)
            except Exception:  # noqa: BLE001 - 只是报进度，别让它挡住拿锁
                pass

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_account_lock().hold(owner, wait_s, on_wait=told, polite=polite))
        except storage.LockBusy as exc:
            raise AccountBusyError(exc.holder or None) from None
        check_release_fence()
        yield


def lock_wanted() -> bool:
    """有别的任务正在等账号锁（留了「我在等」标记）——后台补跑看到就先让。"""
    try:
        return bool(_account_lock().wanted_by_others())
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 跨进程开页间隔（1001，B-2）
# ---------------------------------------------------------------------------


def _gap_range(env: str, default: str) -> tuple[float, float]:
    try:
        lo, hi = (float(x) for x in (os.environ.get(env) or default).split(','))
    except ValueError:
        lo, hi = (float(x) for x in default.split(','))
    return (min(lo, hi), max(lo, hi))


def _pace_stamp() -> Path:
    return home() / 'last-open.txt'


def pace_done() -> None:
    """碰号的请求回来了（成功失败都算）：时刻戳挪到「这一页看完」。

    只在开页前打戳的话，一次长操作（读收藏滚 5 分钟、评论多的笔记）之后下一页会零间隔紧跟着开；
    从上一页结束起算，才像人看完一页再去点下一页。"""
    try:
        _atomic_write_text(_pace_stamp(), str(time.time()))
    except OSError:
        pass


def pace(what: str = '开页') -> float:
    """碰号的请求开页前调：保证距上一次开页（任何进程，从上一页看完算起）至少随机 20–40 秒。返回实际等了几秒。

    本进程拿着的账号锁被别人当陈旧锁接管了（笔记本睡过 10 分钟等）→ 抛 AccountBusyError，调用方停批，
    别在没锁的情况下接着用号。"""
    if lock_lost():
        raise AccountBusyError(lock_holder())
    lo, hi = _gap_range('LWA_OPEN_GAP', '20,40')
    stamp = _pace_stamp()
    try:
        last = float(stamp.read_text('utf-8').strip())
    except (OSError, ValueError):
        last = 0.0
    wait = min(random.uniform(lo, hi) - (time.time() - last), hi)
    if wait > 0:
        print(f'[pace] 像人一样歇 {wait:.0f} 秒再{what}', file=sys.stderr)
        time.sleep(wait)
    try:
        _atomic_write_text(stamp, str(time.time()))
    except OSError:
        pass
    return max(wait, 0.0)


def row(key: str, label: str, state: str, message: str, next_step: str = '', detail: str = '',
        optional=False, action: str = '', account: str = '') -> dict:
    return dict(id=key, label=label, state=state, message=message, next_step=next_step, detail=detail,
                optional=optional, action=action, account=account)


def error_row(exc: Exception, key='xhs', label='小红书账号') -> dict:
    if isinstance(exc, ReaderError) and exc.code == 'RISK_HOLD':
        return hold_row(exc.hold or {'code': 'RISK_HOLD', 'detail': exc.detail}, key=key, label=label)
    if isinstance(exc, ReaderError) and exc.code in SOLUTIONS:
        state, message, step, action = SOLUTIONS[exc.code]
        out = row(key, label, state, message, step, exc.detail or '', action=action)
        out['code'] = exc.code
        return out
    if isinstance(exc, AccountBusyError):
        state, message, step, action = SOLUTIONS['ACCOUNT_BUSY']
        out = row(key, label, state, message, step, str(exc), action=action)
        out['code'] = 'ACCOUNT_BUSY'
        return out
    return row(key, label, 'unknown', '暂时无法验证', '稍后点击「重试」；持续出现请展开详情。',
               str(exc), action='retry')


def hold_row(hold: dict, key='xhs', label='小红书账号') -> dict:
    """限制中的一行：按撞到的是什么决定按钮——掉登录 → 扫码；验证码 / 被跳安全页（ACCOUNT_RISK）→ 打开验证。
    1015：限频冷却 → 「等一会儿」，不给扫码 / 验证按钮（用户点开也无事发生）。
    1212：ACCOUNT_RISK 不是掉登录（扫码解不了），不给「扫码」、不标 expired。"""
    if is_rate_limited(hold):
        state, message, step, action = SOLUTIONS[RATE_LIMIT_CODE]
        out = row(key, label, state, message, rate_limit_text(hold), str(hold.get('detail') or ''), action=action)
        out['code'] = RATE_LIMIT_CODE
        out['risk_hold'] = public_hold(hold)
        return out
    state, message, step, _ = SOLUTIONS['RISK_HOLD']
    cause = str(hold.get('code') or '')
    action = 'login' if cause == 'NOT_LOGGED_IN' else 'verify'
    if action == 'login':
        state, message, step = 'expired', SOLUTIONS['NOT_LOGGED_IN'][1], SOLUTIONS['NOT_LOGGED_IN'][2]
    elif cause == 'ACCOUNT_RISK':
        step = SOLUTIONS['ACCOUNT_RISK'][2]
    else:
        step = SOLUTIONS['CAPTCHA_REQUIRED'][2]
    since = str(hold.get('since') or '')
    detail = ' · '.join(x for x in (cause, hold_text(hold) or since, str(hold.get('detail') or '')) if x)
    out = row(key, label, state, message, step, detail, action=action)
    out['code'] = 'RISK_HOLD'
    out['risk_hold'] = public_hold(hold)
    return out


# login --status --json 的 login_state（契约名 state，见 run_login 的说明）
LOGIN_STATES = {'logged_in': 0, 'guest': 3, 'unknown': 4, 'risk_hold': 5}
AUTH_PUBLIC_KEYS = ('state', 'observed_at', 'evidence', 'nickname', 'stale', 'offline', 'last_known')


def idle_row() -> dict:
    """浅查时读取服务没在运行 / 还不知道登录状态：如实说「还没确认」，不拉起服务、不开页（S4）。"""
    out = row('xhs', '小红书账号', 'idle', '还没确认', '读取服务没在运行；点「检查」会启动它并确认登录', action='retry')
    out['code'] = ''
    return out


def _iso_ts(text) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp() if text else None
    except ValueError:
        return None


def sub_cooldown_row(session: dict) -> tuple[dict, str] | None:
    """冷启动还没实测登录（auth=unknown）、没有全局或收藏限制，而楼中楼正在冷却中：直说「楼中楼自动恢复中」，
    不给检查 / 扫码按钮诱发多余开页；一旦登录已确认或已失效，就走真实登录结论。"""
    if not isinstance(session, dict) or session.get('verifying') or session.get('state') == 'waiting':
        return None
    facts = session_facts(session)
    if facts['auth'].get('state') != 'unknown' or _pick(facts['restrictions'], 'favorites'):
        return None
    sub = next((r for r in facts['restrictions'] if restriction_scope(r) == 'comments' and r.get('until')), None)
    until = _iso_ts(sub.get('until')) if sub else None
    if not until or until <= time.time():
        return None
    when = datetime.fromtimestamp(until).astimezone().strftime('%m-%d %H:%M')
    out = row('xhs', '小红书账号', 'idle', '楼中楼自动恢复中',
              f'正文仍可收录；回复暂停到 {when} 后自动接着补，无需重新登录。')
    out['code'] = ''
    return _decorate(out, facts), 'unknown'


def _decorate(out: dict, facts: dict, *, auth_state: str = '') -> dict:
    """账号状态行带上四维事实（契约 §5）：auth_state / auth / restrictions（公开视图，无本机路径）/ build_info / runtime_info。
    收藏 / 楼中楼范围的限制只附在行上，不改登录结论。"""
    auth = facts.get('auth') if isinstance(facts.get('auth'), dict) else {}
    out['auth_state'] = auth_state or str(auth.get('state') or 'unknown')
    out['auth'] = {k: auth[k] for k in AUTH_PUBLIC_KEYS if k in auth}
    out['restrictions'] = public_restrictions(facts.get('restrictions'))
    out['build_info'] = facts.get('build_info')
    out['runtime_info'] = runtime_info()
    out['admission'] = admission_info()
    op = facts.get('active_operation')
    if isinstance(op, dict):
        out['active_operation'] = {k: op.get(k) for k in ('kind', 'trigger', 'priority', 'state', 'started_at') if k in op}
    for r in facts.get('restrictions') or []:
        if restriction_scope(r) == 'comments' and r.get('until'):
            out['sub_comments_until'] = r['until']   # 兼容老插件：楼中楼冷却到点
    if out.get('checked_at') is None and auth.get('observed_at'):
        out['checked_at'] = auth['observed_at']
    return out


def _side_notes(facts: dict) -> str:
    """收藏 / 楼中楼范围的限制：一句如实的附注（不是掉登录）。"""
    return '；'.join(restriction_text(r) for r in facts.get('restrictions') or []
                    if restriction_scope(r) in ('favorites', 'comments'))


def status_report(*, deep=True, launch=True) -> tuple[dict, str]:
    """(界面那一行, login_state)。login_state ∈ logged_in / guest / unknown / risk_hold。

    1212 契约：登录结论只来自读取组件的 auth（真实页面证据）。超时 / 忙 / 服务离线 / 冷启动不知道 / 收藏或楼中楼限制
    一律不说「未登录」：只有 auth.state=logged_out 或 NOT_LOGGED_IN 才出「扫码」。本函数不写任何账号结论（不 account_ok）。
    launch=False（设置页浅查、夜里的登录观察）：只问一次 /login/session，服务没起不拉起、不知道就说「还没确认」。
    deep=True 且 launch=True（用户点「重新检查」/ doctor）：没有拦截时真开一页 /login/status 看（拿账号锁；号被占 / 服务忙如实说查不清）。
    """
    if not ever_logged_in():
        out = row('xhs', '小红书账号', 'idle', '未配置', '请先扫码登录。', action='login')
        out['configured'] = False
        return _decorate(out, {'auth': {'state': 'unknown'}, 'restrictions': []}), 'unknown'
    try:
        session = ensure_reader() if launch else api('GET', '/api/v1/login/session', timeout=5)
        if not isinstance(session, dict):
            session = {}
    except ReaderError as exc:
        facts = offline_facts(exc.code)
        hold = _pick(facts['restrictions'], 'general')
        if hold:
            return _decorate(hold_row(hold), facts), 'risk_hold'
        if exc.code == 'DISCONNECTED' and not launch:
            return _decorate(idle_row(), facts), 'unknown'
        return _decorate(error_row(exc), facts), 'risk_hold' if exc.code in RISK_CODES else 'unknown'
    except Exception as exc:  # noqa: BLE001 - 状态检查永不抛给界面
        return _decorate(error_row(exc), offline_facts(errtext(exc))), 'unknown'
    facts = session_facts(session)
    try:
        return _status_from_facts(session, facts, deep=deep and launch)
    except ReaderError as exc:
        if exc.code in RISK_CODES:
            hold = exc.hold or {'code': exc.code, 'detail': exc.detail}
            return _decorate(hold_row(hold) if exc.code == 'RISK_HOLD' else error_row(exc), facts), 'risk_hold'
        if exc.code == 'NOT_LOGGED_IN':
            return _decorate(error_row(exc), facts, auth_state='logged_out'), 'guest'
        return _decorate(error_row(exc), facts), 'unknown'
    except Exception as exc:  # noqa: BLE001 - 状态检查永不抛给界面（锁被占 → AccountBusyError 也在这）
        return _decorate(error_row(exc), facts), 'unknown'


def _status_from_facts(session: dict, facts: dict, *, deep: bool) -> tuple[dict, str]:
    hold = _pick(facts['restrictions'], 'general')
    if hold:
        out = hold_row(hold)
        # 掉登录类的全局限制：读取组件同时把 auth 记成 logged_out（老组件没有 auth 时按限制本身如实说）
        auth_state = 'logged_out' if str(hold.get('code') or '') == 'NOT_LOGGED_IN' else ''
        return _decorate(out, facts, auth_state=auth_state), 'risk_hold'
    if session.get('state') == 'waiting':
        return _decorate(error_row(ReaderError('LOGIN_IN_PROGRESS')), facts), 'unknown'
    if session.get('verifying'):
        return _decorate(error_row(ReaderError('VERIFY_WINDOW_OPEN')), facts), 'unknown'
    auth = facts['auth']
    state = str(auth.get('state') or 'unknown')
    name = str(auth.get('nickname') or '') or str(config().get('nickname', '') or '')
    checked_at = str(auth.get('observed_at') or session.get('checked_at') or '')
    if deep:
        # 用户亲手点的「重新检查」：真开一页看。号被占 / 服务忙 → 查不清（不排队，不把超时说成掉登录）
        holder = lock_holder()
        if holder:
            return _decorate(error_row(AccountBusyError(holder)), facts), 'unknown'
        if isinstance(session.get('lock'), dict) and session['lock']:
            busy = ReaderError('BUSY', detail=f"读取服务正在处理「{session['lock'].get('owner')}」")
            return _decorate(error_row(busy), facts), 'unknown'
        with account_session('login-status', wait_s=0), operation('login_check', priority='manual'):
            data = api('GET', '/api/v1/login/status', timeout=45)
        if data.get('login_pending'):
            return _decorate(error_row(ReaderError('LOGIN_IN_PROGRESS')), facts), 'unknown'
        checked_at = datetime.now().astimezone().isoformat(timespec='seconds')
        if data.get('is_logged_in') is True:
            state = 'logged_in'
            if data.get('username'):
                name = data['username']
                save({'nickname': name, 'user_id': data.get('user_id', '')})
        elif data.get('is_logged_in') is False:
            state = 'logged_out'
            _note_account('NOT_LOGGED_IN', '登录检查：页面上是未登录')
        facts = {**facts, 'auth': {**auth, 'state': state, 'observed_at': checked_at, 'evidence': 'login_status'}}
    if state == 'logged_in':
        out = row('xhs', '小红书账号', 'ready', '已登录' + (f'：{name}' if name else ''), _side_notes(facts), account=name)
        out['checked_at'] = checked_at
        out['code'] = ''
        return _decorate(out, facts), 'logged_in'
    if state == 'logged_out':
        if config().get('nickname'):
            out = error_row(ReaderError('NOT_LOGGED_IN'))
        else:
            out = row('xhs', '小红书账号', 'not_logged_in', '未登录', '点击「扫码登录」，用收藏所在的账号扫码。',
                      action='login')
            out['code'] = 'NOT_LOGGED_IN'
        out['checked_at'] = checked_at
        return _decorate(out, facts, auth_state='logged_out'), 'guest'
    # 读取组件还没实测过（冷启动）/ 不明：如实说「还没确认」，附上收藏 / 楼中楼限制，绝不说未登录
    if cooldown := sub_cooldown_row(session):
        return cooldown
    out = idle_row()
    out['message'] = '还没确认登录'
    out['next_step'] = '；'.join(x for x in ('读取服务还没实测过登录；点「检查」确认（会开一页）', _side_notes(facts)) if x)
    return _decorate(out, facts), 'unknown'


def xhs_status(*, deep=True) -> dict:
    """一个账号一行。deep=False 只看服务内存状态（不开浏览器，毫秒级）。"""
    return status_report(deep=deep)[0]


def _login_page(message: str, image: str = '', *, done=False, ok=False) -> str:
    color = '#1f9d55' if ok else ('#c0392b' if done else '#ff2442')
    img = f'<img src="{html.escape(image, quote=True)}" alt="二维码">' if image and not done else ''
    refresh = '' if done else '<meta http-equiv="refresh" content="2">'
    return f'''<!doctype html><meta charset="utf-8">{refresh}<title>小红书登录</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f6f7;
font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#222}}
.card{{background:#fff;border-radius:18px;padding:36px 40px;box-shadow:0 8px 30px rgba(0,0,0,.08);text-align:center;width:340px}}
.logo{{display:inline-block;background:#ff2442;color:#fff;font-weight:700;border-radius:10px;padding:4px 12px;letter-spacing:1px}}
img{{width:240px;height:240px;margin:22px 0 8px;image-rendering:pixelated}}
.msg{{color:{color};font-weight:600;margin-top:14px}} .tip{{color:#888;font-size:13px}}</style>
<div class="card"><span class="logo">小红书</span>{img}<div class="msg">{html.escape(message)}</div>
<div class="tip">{'打开小红书 App → 左上角 ≡ → 扫一扫。扫码后在手机上确认登录。' if not done else '可以关闭此页面。'}</div></div>'''


def _finish_login(s: dict) -> dict:
    if not s.get('user_id'):
        raise ReaderError('LOGIN_UNCONFIRMED', '尚未确认登录账号，未保存账号信息')
    name = s.get('nickname') or ''
    previous = config().get('user_id')
    save({'nickname': name, 'user_id': s.get('user_id', '')})
    switched = previous and s.get('user_id') and previous != s.get('user_id')
    return row('xhs', '小红书账号', 'ready', '已登录' + (f'：{name}' if name else ''),
               '已切换账号：收藏同步将读取这个号的收藏。' if switched else '', account=name)


def _after_login(s: dict) -> dict:
    """扫码成功：记下账号。登录只解除 NOT_LOGGED_IN（契约 §2.2）——验证 / 安全页 / 收藏页签上的限制还在就如实说
    「已登录，但……的暂停还在」，别让插件接着自动同步。"""
    done = _finish_login(s)
    try:
        facts = session_facts(api('GET', '/api/v1/login/session', timeout=10)) \
            if not (isinstance(s.get('restrictions'), list) or 'risk_hold' in s) else session_facts(s)
    except Exception:  # noqa: BLE001 - 读不到就看本机文件
        facts = offline_facts('AFTER_LOGIN')
    hold = _pick(facts['restrictions'], 'general')
    if hold and str(hold.get('code') or '') != 'NOT_LOGGED_IN':
        out = hold_row(hold)
        out.update(message='已登录，但安全验证的暂停还在', account=done.get('account', ''))
        return _decorate(out, facts, auth_state='logged_in')
    _login_resolved()
    if not facts.get('offline') and not any(restriction_scope(r) == 'global' for r in facts['restrictions']):
        # Phase 3b（CC P1-17）：读取组件亲口说没有全局限制了——以前 423 按 RISK_HOLD 记下的掉登录（「风控暂停中」假卡）
        # 和停在它上面的同步状态一并消掉。只认在线事实（读不到 session 退回本机文件时不动）；验证 / 风控类卡片不在这里动。
        _login_cleared_hold_cards(facts['restrictions'])
    notes = _side_notes(facts)
    if notes:
        done['next_step'] = '；'.join(x for x in (done.get('next_step'), notes) if x)
    return _decorate(done, facts, auth_state='logged_in')


def _login_resolved() -> None:
    """真扫码登录成功（读取组件的登录窗口 / 二维码同域证据）：只消掉「掉登录」那一类账号问题。永不抛。"""
    try:
        from ... import problems, sync_state
        sync_state.account_ok()
        changed = False
        for r in problems.load():
            if r.get('step') == 'login' and str(r.get('code') or '').split('.')[-1] == 'NOT_LOGGED_IN':
                changed = bool(problems.resolve(r.get('step'), r.get('item'), r.get('code'))) or changed
        if changed:
            problems.write_summary()
    except Exception:  # noqa: BLE001
        pass


def _login_cleared_hold_cards(active: list[dict] | None = None) -> None:
    """登录成功且读取组件说没有全局限制：消掉残留的「掉登录被记成 RISK_HOLD」的账号卡片和 sync-status。永不抛。"""
    try:
        from ... import problems, sync_state
        changed = False
        for r in problems.load():
            if r.get('step') == 'login' and str(r.get('code') or '').split('.')[-1] in ('RISK_HOLD', 'NOT_LOGGED_IN'):
                changed = bool(problems.resolve(r.get('step'), r.get('item'), r.get('code'))) or changed
        if changed:
            problems.write_summary()
        sync_state.restrictions_cleared(public_restrictions(active), codes=('RISK_HOLD', 'NOT_LOGGED_IN'))
    except Exception:  # noqa: BLE001
        pass


FIRST_LAUNCH_WAIT_S = float(os.environ.get('LWA_READER_FIRST_LAUNCH_WAIT_S') or 300)


def first_launch() -> bool:
    """读取服务在这台电脑上还没起过（浏览器目录还不存在 = 内置浏览器还没下载）。"""
    try:
        return not profile_dir().is_dir()
    except Exception:  # noqa: BLE001
        return False


def login_wait_s() -> float:
    """点「登录」时等读取服务多久：第一次要先下载内置浏览器（约 150 MB）再启动，40 秒远远不够（GPT 审查 B1）；之后照旧 40 秒。"""
    return FIRST_LAUNCH_WAIT_S if first_launch() else 40.0


# 1212：人工登录 / 验证入口零阻断（契约 §2.2）——以前「有非掉登录熔断就拒绝打开登录窗口」（_check_login_hold）已删。
# 读取组件打开登录 / 验证窗口前自己抢占后台操作；登录成功只解除 NOT_LOGGED_IN，不会顺带清验证类限制。


def login(*, timeout=420) -> dict:  # 服务端最长：等锁 60 秒 + 扫码 300 秒，再留余量
    """打开小红书官方登录窗口，人在官方页面扫码；这里只轮询服务内存态，窗口由服务关闭并落盘。"""
    ensure_reader(wait=login_wait_s())
    with operation('login_window', priority='manual') as op, active_turn(op):
        api('POST', '/api/v1/login/window', timeout=20)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(1.5)
            s = api('GET', '/api/v1/login/session', timeout=10)
            state = s.get('state')
            if state == 'success':
                return _after_login(s)
            if state == 'cancelled':
                return row('xhs', '小红书账号', 'not_logged_in', '已取消登录', '需要时再点「扫码登录」。', action='login')
            if state == 'failed':
                hold = hold_from_session(s)
                if hold:
                    return hold_row(hold)
                return row('xhs', '小红书账号', 'error', '登录没有完成', '登录未确认，已停止；没有自动重新扫码。', action='login')
            if state == 'timeout':
                break
        return row('xhs', '小红书账号', 'not_logged_in', '登录窗口已超时', '点「扫码登录」重新打开。', action='login')


def logout() -> dict:
    with operation('logout', priority='manual'):
        api('POST', '/api/v1/login/logout', timeout=90)
    data = config()
    for key in ('nickname', 'user_id', 'sync_account'):  # 主动换号/退出 = 下次同步认新号
        data.pop(key, None)
    home().mkdir(parents=True, exist_ok=True)
    _atomic_write_text(home() / 'accounts.json', json.dumps(data, ensure_ascii=False, indent=2))
    return row('xhs', '小红书账号', 'not_logged_in', '已退出登录', '点「扫码登录」登录新的账号。', action='login')


def login_qr(*, timeout=270, open_browser=True) -> dict:
    """远程扫码用（如把二维码发到手机）：出码成网页 → 只轮询内存状态 → 成功时服务已把登录态落盘。"""
    ensure_reader(wait=login_wait_s())
    with operation('login_qrcode', priority='manual'):
        qr = api('GET', '/api/v1/login/qrcode', timeout=90)
    if qr.get('is_logged_in'):
        return _after_login(api('GET', '/api/v1/login/session', timeout=10))
    image = qr.get('img', '')
    if not image.startswith('data:image/'):
        raise ReaderError('QR_FAILED', '读取服务没有返回二维码，请重试。')
    home().mkdir(parents=True, exist_ok=True)
    page = home() / 'login.html'
    page.write_text(_login_page('等待扫码…', image), 'utf-8')
    if open_browser and not webbrowser.open(page.as_uri()):
        raise ReaderError('QR_FAILED', '无法打开扫码页面，请手动打开 ' + str(page))
    deadline = time.monotonic() + timeout
    result = None
    try:
        while time.monotonic() < deadline:
            time.sleep(2)
            s = api('GET', '/api/v1/login/session', timeout=10)
            if s.get('state') == 'success':
                result = _after_login(s)
                page.write_text(_login_page(result['message'], done=True, ok=result['state'] == 'ready'), 'utf-8')
                return result
            if s.get('state') in ('failed', 'cancelled'):
                hold = hold_from_session(s)
                result = hold_row(hold) if hold else row('xhs', '小红书账号', 'error', '登录没有完成', '登录未确认，已停止；没有自动重新扫码。', action='login')
                page.write_text(_login_page(result['message'], done=True), 'utf-8')
                return result
            if s.get('state') == 'timeout':
                break
        result = row('xhs', '小红书账号', 'not_logged_in', '二维码已过期',
                     '点击「扫码登录」获取新的二维码。', action='login')
        page.write_text(_login_page('二维码已过期，请回到 Obsidian 重新点「扫码登录」', done=True), 'utf-8')
        return result
    except Exception:
        page.write_text(_login_page('登录中断，请回到 Obsidian 查看提示', done=True), 'utf-8')
        raise


VERIFY_WAIT_SECONDS = 13 * 60   # 读取服务验证窗口最长 12 分钟，再留 1 分钟
VERIFY_POLL_SECONDS = 2.0
# /login/session 的 verify_result（读取组件）→ 关窗后给用户的话。not_logged_in 优先于 no_captcha_seen（服务端已排好）。
# 1212：限制只认读取组件在窗口里看到的同域证据解除；没看到就如实说「还在」，不劝用户去强行「恢复」。
VERIFY_RESULT_TEXT = {
    'no_captcha_seen': ('captcha', '窗口里没看到验证，限制还在',
                        '读取组件只在窗口里真看到验证出现又消失（收藏限制：或收藏页签正常读出）才解除。可以再点「打开验证」、'
                        '在窗口里点一下「收藏」页签看看；先放着也行，夜里用号的步骤会跳过，不会伤号。'),
    'fav_tab_not_verified': ('captcha', '窗口里没到收藏页签，收藏的限制还在',
                             '再点「打开验证」，窗口打开后点一下「收藏」页签；出现滑块就拖完、看到收藏列表正常再关窗。'
                             '单篇笔记、评论、附件不受影响。'),
    'not_logged_in': ('expired', '关窗前没看到已登录，限制还在', '点「扫码登录」用收藏所在的号重新登录。'),
    'still_risk': ('captcha', '关窗时页面上还有验证，限制还在', '再点「打开验证」，把滑块拖完、看到页面正常再关窗。'),
    'not_read': ('captcha', '验证窗口里没读到页面，限制还在', '再点一次「打开验证」；还不行就先放着，今晚夜跑会跳过用号的步骤。'),
    'window_failed': ('captcha', '验证窗口没打开成功，限制还在', '稍后再点一次「打开验证」。'),
}


def _verify_target(session: dict | None) -> dict | None:
    """「打开验证」要处理的那条：global 的（限频冷却除外，那个只能等）优先，其次收藏页签上的。楼中楼冷却只等时间。"""
    restrictions = session_facts(session)['restrictions']
    for want in ('global', 'favorites'):
        for r in restrictions:
            if restriction_scope(r) == want and not is_rate_limited(r):
                return r
    return None


_LOGIN_HOLD_PROBLEM_CODES = (*RISK_CODES, 'NIGHT_CAPTCHA', 'ACCOUNT_BLOCKED', RATE_LIMIT_CODE)


def _resolve_cleared_restrictions(restrictions: list[dict] | None) -> None:
    """验证窗口 / 亲手确认解了限制后：按剩余限制把问题面板上对应的风控 / 验证卡片刷掉（绝不误清掉登录）。"""
    try:
        from ... import problems
        active = [r for r in (restrictions or []) if isinstance(r, dict)]
        has_global = any(restriction_scope(r) == 'global' and str(r.get('code') or '') != 'NOT_LOGGED_IN' for r in active)
        has_fav = any(restriction_scope(r) in ('global', 'favorites') for r in active)
        changed = False
        if not has_global:
            for code in _LOGIN_HOLD_PROBLEM_CODES:
                if problems.resolve('login', None, code):
                    changed = True
        if not has_fav:
            if problems.resolve('sync.favorites', None, 'NEEDS_HUMAN.CAPTCHA_REQUIRED'):
                changed = True
        if changed:
            problems.write_summary()
    except Exception:  # noqa: BLE001
        pass


def _hold_cleared_row(message: str) -> dict:
    """限制已经没了：只看内存里的登录态（不开页）把面板刷绿——不裸调 account_ok()（没登录时会把掉登录也误清掉）。"""
    out, _ = status_report(deep=False)
    _resolve_cleared_restrictions(out.get('restrictions'))
    try:
        # Phase 3b（CC P1-19）：sync-status.json 还停在这条已解除的限制上（blocked / CAPTCHA_REQUIRED 等）→ 一并复位，
        # 不然下一次同码事故被「同码不重复登记」吞掉
        from ... import sync_state
        sync_state.restrictions_cleared(out.get('restrictions') or [])
    except Exception:  # noqa: BLE001
        pass
    if out.get('state') == 'ready':
        out['message'] = message
        out['next_step'] = _side_notes({'restrictions': out.get('restrictions') or []}) if out.get('restrictions') else ''
    return out


def _note_verify(result: str) -> None:
    """把验证窗口的结论记到问题记录那条（面板据此如实说「还在 / 已解除」）。永不抛异常。"""
    try:
        from ... import problems
        now = datetime.now().astimezone().isoformat(timespec='seconds')
        for r in problems.load():
            if r.get('step') == 'login' and str(r.get('code') or '').split('.')[-1] in RISK_CODES:
                problems.annotate(r, verify_result=result, verify_at=now)
    except Exception:  # noqa: BLE001
        pass


def open_verify(*, wait: bool = False) -> dict:
    """「打开验证」（B1 A1/A2）：先只读看一眼有没有要验证的限制——没有就不开窗口，直接把面板刷掉（「已经好了」）；
    有才开窗口（读取组件自己先让后台操作安全让路）。wait=True 时只轮询 /login/session（内存，不开页、不拿锁）等窗口关掉，
    再按读取组件的 verify_result 如实回报：只有它在窗口里看到同域证据才算解除。"""
    session = ensure_reader()
    target = _verify_target(session)
    if not target:
        return _hold_cleared_row('暂停已经解除了，不用再验证')
    with operation('verify_window', priority='manual') as op, active_turn(op):
        opened = api('POST', '/api/v1/verify/window', timeout=20)
        if isinstance(opened, dict) and opened.get('result') == 'no_hold':
            return _hold_cleared_row('暂停已经解除了，不用再验证')
        if not wait:
            return row('xhs', '小红书账号', 'busy', '验证窗口已打开', SOLUTIONS['CAPTCHA_REQUIRED'][2], action='wait')
        deadline = time.monotonic() + VERIFY_WAIT_SECONDS
        s = session
        while time.monotonic() < deadline:
            time.sleep(VERIFY_POLL_SECONDS)
            try:
                s = api('GET', '/api/v1/login/session', timeout=10)
            except ReaderError:
                continue
            if not s.get('verifying'):
                break
        still = _verify_target(s)
        result = str(s.get('verify_result') or '')
        scope = restriction_scope(target)
        if not still:
            _note_verify('cleared')
            # 1202：用户亲自打开验证窗口、读取组件看到同域证据解了限制——收藏页签上挂着的验证卡片一并消掉
            try:
                from ... import problems
                if problems.resolve('sync.favorites', None, 'NEEDS_HUMAN.CAPTCHA_REQUIRED'):
                    problems.write_summary()
            except Exception:  # noqa: BLE001
                pass
            return _hold_cleared_row('验证完成，收藏的限制已解除' if scope == 'favorites' else '验证完成，暂停已解除')
        _note_verify(result or 'still_held')
        state, message, step = VERIFY_RESULT_TEXT.get(result, ('captcha', '验证窗口关了，限制还在', SOLUTIONS['CAPTCHA_REQUIRED'][2]))
        out = hold_row(still)
        out.update(state=state, message=message, next_step=step, verify_result=result,
                   action='login' if result == 'not_logged_in' else 'verify')
        return _decorate(out, session_facts(s))


def search_note_token(note_id: str, keyword: str) -> dict:
    """1011：用标题搜一次（读取服务开一页搜索结果），按笔记 id 认出这篇、拿新的 xsec_token → {found, xsec_token, count}。
    节奏（每篇每天一次、开页间隔、账号锁）由调用方管（restricted.find_fresh_token）。会开页：走 PAGE_ROUTES 的 pace_done。"""
    ensure_reader()
    return api('POST', '/api/v1/notes/search-token', timeout=150, body={'note_id': note_id, 'keyword': keyword})


VERIFY_NOTE_RESULT_TEXT = {
    # /login/session 的 verify_result（笔记验证窗口，读取组件 1011）→ (过了没, 给用户的一句话)
    'note_ok': (True, '过了，这篇能打开了'),
    'note_not_seen': (False, '窗口里一直没看到这篇打开（还要验证，或没过完就关了）：可以再点一次「打开验证」'),
    'still_risk': (False, '关窗时页面上还有验证：号的验证暂停已经打开，点问题入口「打开验证」把它过完'),
    'not_logged_in': (False, '窗口里是没登录的样子：点「扫码登录」用收藏所在的号重新登录'),
    'not_read': (False, '窗口里没读到页面：再点一次「打开验证」'),
    'window_failed': (False, '验证窗口没打开成功（读取服务正忙）：稍后再点一次「打开验证」'),
}


def open_note_verify(note_id: str, token: str = '', *, wait: bool = True) -> dict:
    """1011：「打开验证」（这一篇）：先只读看一眼有没有熔断——号本身要验证就先走原来的熔断验证（号的事更要紧）；
    没有熔断就开笔记验证窗口（读取组件开有界面的浏览器到这篇），wait=True 时只轮询 /login/session（内存，不开页、不拿锁）
    等窗口关掉，再按 verify_result / verify_note 如实回报。返回 {mode, result, ok, token, message}。"""
    session = ensure_reader()
    hold = hold_from_session(session)
    if hold and is_rate_limited(hold):
        return {'mode': 'hold', 'result': 'rate_limited', 'ok': False, 'token': '', 'message': rate_limit_text(hold)}
    # Phase 3b（CC P1-20）：要不要先开号的验证窗口按 _verify_target 判（global 优先，其次收藏页签上的）——收藏范围的限制
    # 读取组件也会先开号的验证窗口，以前这里只看 global，结果把它回的 mode≠note 说成「读取组件还是旧版」
    target = _verify_target(session)
    if target:
        out = open_verify(wait=wait)
        lead = '收藏页签上有验证，要先过：' if restriction_scope(target) == 'favorites' else '号本身要先过验证：'
        return {'mode': 'hold', 'result': str(out.get('verify_result') or ''), 'ok': False, 'token': '',
                'message': lead + ' '.join(x for x in (out.get('message'), out.get('next_step')) if x),
                'row': out}
    with operation('verify_note_window', priority='manual') as op, active_turn(op):
        opened = api('POST', '/api/v1/verify/window', timeout=20, body={'note_id': note_id, 'xsec_token': token or ''})
        mode = str((opened or {}).get('mode') or '') if isinstance(opened, dict) else ''
        if mode != 'note':
            # 旧读取组件不认笔记验证窗口（没有熔断时只回 no_hold、不开窗）
            return {'mode': mode or 'unsupported', 'result': str((opened or {}).get('result') or ''), 'ok': False, 'token': '',
                    'message': '读取组件还是旧版，开不了这一篇的验证窗口：更新读取组件后再点'}
        if not wait:
            return {'mode': 'note', 'result': 'opened', 'ok': False, 'token': '', 'message': '验证窗口已打开：过完验证、看到笔记后关掉窗口'}
        deadline = time.monotonic() + VERIFY_WAIT_SECONDS
        s = session
        while time.monotonic() < deadline:
            time.sleep(VERIFY_POLL_SECONDS)
            try:
                s = api('GET', '/api/v1/login/session', timeout=10)
            except ReaderError:
                continue
            if not s.get('verifying'):
                break
        pace_done()  # 窗口开过这一篇：之后的开页间隔从这里算起
        result = str(s.get('verify_result') or '')
        note = s.get('verify_note') if isinstance(s.get('verify_note'), dict) else {}
        if note and str(note.get('note_id') or '') != note_id:
            result = 'not_read'  # 不是这一次的窗口（被别的窗口顶掉了）：不认
        ok_flag, text = VERIFY_NOTE_RESULT_TEXT.get(result, (False, '验证窗口关了，这篇还没打开：可以再点一次「打开验证」'))
        ok = bool(ok_flag and note.get('ok'))
        hold = hold_from_session(s)
        if hold:  # 关窗时页面上还要验证 / 是游客：读取组件已按风控写了熔断（号的事），目录页的「!」跟着亮
            _note_account(str(hold.get('code') or 'RISK_HOLD'), f'{hold_text(hold)}：笔记验证窗口')
        return {'mode': 'note', 'result': result, 'ok': ok, 'token': str(note.get('token') or '') if ok else '', 'message': text}


CLEAR_SCOPES = ('global', 'favorites', 'all')


def _clear_target(session: dict | None, scope: str) -> dict | None:
    """这次亲手解除要处理的那条：不给范围 = _verify_target 的老口径；global / favorites = 只看那个范围；all = 任意一条。
    限频冷却只能等，不算。"""
    if not scope:
        return _verify_target(session)
    for r in session_facts(session)['restrictions']:
        if is_rate_limited(r):
            continue
        if scope == 'all' or restriction_scope(r) == scope:
            return r
    return None


def clear_hold(*, by_owner: bool, scope: str = '') -> dict:
    """「没看到验证，恢复」（B1 A5）：只有用户亲手点、带 --by-owner 才发 POST /api/v1/risk/clear（一次）；
    在问题记录留痕「你确认没看到验证」，再按内存登录态刷面板。绝不进「全部修一遍」或夜跑。
    Phase 3b（GPT P1-7）：scope ∈ global|favorites|all 时请求体带 {"scope": scope}，读取组件只清那个范围
    （「只解除全局暂停」不会顺带解掉收藏页签上的验证）；不给 scope 保持老请求（无 body）。"""
    scope = str(scope or '').strip().lower()
    if scope and scope not in CLEAR_SCOPES:
        out = row('xhs', '小红书账号', 'error', '没有恢复', f'解除范围只能是 {" / ".join(CLEAR_SCOPES)}。', action='none')
        out['code'] = 'BAD_SCOPE'
        return out
    if not by_owner:
        out = row('xhs', '小红书账号', 'error', '没有恢复', '只有你亲手确认（--by-owner）才会解除暂停。', action='none')
        out['code'] = 'NOT_CONFIRMED'
        return out
    session = ensure_reader()
    if not _clear_target(session, scope):
        return _hold_cleared_row('暂停已经解除了，不用再恢复')
    with operation('risk_clear', priority='manual'):   # 唯一调 /risk/clear 的地方：人亲手确认（契约 §2.2）
        api('POST', '/api/v1/risk/clear', timeout=20, body={'scope': scope} if scope else None)
    try:
        from ... import problems
        now = datetime.now().astimezone()
        for r in problems.load():
            if r.get('step') == 'login' and str(r.get('code') or '').split('.')[-1] in (*RISK_CODES, 'ACCOUNT_BLOCKED'):
                problems.annotate(r, verify_result='owner_cleared', verify_at=now.isoformat(timespec='seconds'),
                                  repair_note=f'你确认没看到验证，{now:%m-%d %H:%M} 亲手恢复')
    except Exception:  # noqa: BLE001
        pass
    return _hold_cleared_row('已恢复（你确认没看到验证）')


def run_login(args) -> int:
    """`login`。`--status` 的退出码（1001 契约）：0 已登录 · 3 游客 · 4 查不清（忙 / 超时 / 连不上 / 锁被占）· 5 熔断中。

    `--status --json` 仍输出插件账号面板要的那一行（state=ready/expired/…，插件按它画按钮），
    另加 `login_state`（logged_in / guest / unknown / risk_hold）、`code`、`detail`、`hold_cause` 给脚本用。
    脚本（xhs-login-check.ps1）判 `login_state` 或退出码，**不要判 `state`**（那是插件的取值）。
    """
    from ...read import dump_json
    if getattr(args, 'stop_task', None):
        out = stop_task(args.stop_task, wait_ms=args.wait_ms)
        dump_json(out)
        return 0 if out['ok'] else 1
    if getattr(args, 'cancel_active', False) or getattr(args, 'cancel_background', False):
        dump_json({'ok': False, 'released': False, 'code': 'TASK_REQUIRED',
                   'message': '没有任务编号，未取消任何操作。请重载插件后再试'})
        return 1
    if getattr(args, 'status', False) and not any(getattr(args, k, False) for k in ('verify', 'logout', 'qr', 'clear_hold')):
        shallow = getattr(args, 'shallow', False)
        result, login_state = status_report(deep=not shallow, launch=not shallow)
        hold = result.get('risk_hold') if isinstance(result.get('risk_hold'), dict) else {}
        result = {**result, 'login_state': login_state, 'code': result.get('code') or '',
                  'detail': result.get('detail') or '',
                  # 熔断的起因（NOT_LOGGED_IN / ACCOUNT_RISK / CAPTCHA_REQUIRED）：脚本据此选「掉登录去扫码」还是「要验证」
                  'hold_cause': (str(hold.get('code') or '') or
                                 (result.get('code') if result.get('code') != 'RISK_HOLD' else '') or '')
                  if login_state == 'risk_hold' else ''}
        if release_pending():
            result.update(released=False, message=RELEASE_MESSAGE, detail=RELEASE_MESSAGE)
        if args.json:
            dump_json(result)
        else:
            print(result['message'] + ('\n下一步：' + result['next_step'] if result['next_step'] else ''))
        return LOGIN_STATES[login_state]
    try:
        if getattr(args, 'clear_hold', False):
            result = clear_hold(by_owner=getattr(args, 'by_owner', False), scope=getattr(args, 'scope', '') or '')
        elif getattr(args, 'verify', False):
            result = open_verify(wait=getattr(args, 'wait', False))
        elif getattr(args, 'logout', False):
            result = logout()
        elif getattr(args, 'qr', False):
            result = login_qr(timeout=args.timeout)
        else:
            result = xhs_status(deep=False) if not args.force else None
            if result is None or result['state'] != 'ready':
                result = login()
    except Exception as exc:  # noqa: BLE001
        result = error_row(exc)
    if args.json:
        dump_json(result)
    else:
        print(result['message'] + ('\n下一步：' + result['next_step'] if result['next_step'] else ''))
    return 0 if result['state'] in ('ready', 'busy') or result['message'] == '已退出登录' else 1
