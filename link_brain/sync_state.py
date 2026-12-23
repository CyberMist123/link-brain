"""Last sync outcome for the local UI, independent of notification integrations."""
import os
import re
import sys
from datetime import datetime

from . import procs, storage
from .errtext import errtext


def is_task_id(task):
    return bool(re.fullmatch("[a-f0-9]{32}", task))


def task_path(task):
    if not is_task_id(task):
        raise ValueError("任务编号应为 32 位小写十六进制")
    return storage.locks_dir() / f"task-{task}.json"


def scope_stopped(state, scope):
    return any(scope.startswith(prefix) for prefix in state.get("stop", []))


def task_state(task):
    try:
        return storage.read_json(task_path(task))
    except FileNotFoundError:
        return {}


def unconfirmed(state, scope):
    return "unconfirmed_scope" in state and state["unconfirmed_scope"].startswith(scope)


def apply_release(result, *, task=None):
    """根命令与子命令都只消费所属分支登记的释放事实。"""
    scope = "" if task else os.environ.get(procs.SCOPE_ENV, "")
    task = task or os.environ.get(procs.TASK_ENV)
    if task and unconfirmed(task_state(task), scope):
        if result.get("released") is not False:
            result["message"] = "本次账号释放未确认，等读取组件确认空闲后再试；" + result.get("message", "")
        result.update(released=False, end_reason="release_unconfirmed")
        if "ok" in result:
            result["ok"] = False
        if result.get("exit") == 0:
            result["exit"] = 1


def check_stop():
    task = os.environ.get(procs.TASK_ENV)
    if task and scope_stopped(task_state(task), os.environ.get(procs.SCOPE_ENV, "")):
        raise procs.TaskStopped()


def path():
    return storage.archive_root() / 'sync-status.json'


# sync-status.json 的读改写都在这把锁里（同步进程、插件、夜跑、登录检查都会写它）
LOCK = 'sync-status'
LOCK_WAIT_S = 30


def _alive(pid, created=None, *, updated=None) -> bool:
    """只查不杀，判活只认 storage.pid_state（查不清 = 当活着，不把别人的进程当死）。

    created = 写 running 时记下的进程创建时间：给了就再核一次，pid 被别的进程复用了算死。"""
    if not pid:
        return False
    if created is None and updated is not None:
        # 旧记录没有进程创建时间，借最近一次写入时间排除已复用的 PID。
        from . import procs
        proc = next((p for p in procs.process_table() if p["pid"] == int(pid)), None)
        if proc is None:
            return storage.pid_state(pid) != "dead"
        return (str(proc.get("name", "")).lower().startswith("python") and
                (proc.get("created") is None or proc["created"] <= updated + 5))
    if storage.pid_state(pid) == 'dead':
        return False
    if created is None:
        return True  # 旧状态文件没记创建时间：只能信 pid
    from . import procs
    now = procs.created_of(int(pid))
    if now is None:
        return True  # 拿不到创建时间（拒绝访问 / 快照失败）：查不清 = 当活着
    return abs(now - float(created)) < 1


def _status_alive(status) -> bool:
    created = status.get('pid_created')
    return _alive(status.get('pid')) if created is None else _alive(status.get('pid'), created)


INTERRUPTED_MESSAGE = '上次同步中途被打断（Obsidian 关闭或进程被结束），已抓的都在；再点一次同步会接着来'


def _read_raw():
    try:
        status = storage.read_json(path())
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def _interrupted(status):
    return {**status, 'state': 'failed', 'end_reason': 'interrupted', 'code': 'INTERRUPTED', 'message': INTERRUPTED_MESSAGE,
            'detail': status.get('progress', '')}


def load():
    """sync-status.json，读的时候核一下进程还在不在（只读，不落盘）。

    0929：同步进程被打断（关 Obsidian / 结束进程）时来不及写结果，状态会永远停在「正在同步」。
    第 4 批：「pid 还活着」只在 Python 这一份判（CONVENTIONS §3 迁移点），页面不再自己 process.kill(pid, 0)；
    页面拿到的是 problems-summary.json 的 sync 段（page_state），或调 `problems summary` 让 current() 落盘。"""
    status = _read_raw()
    if status.get('state') == 'running' and status.get('pid') and not _status_alive(status):
        status = _interrupted(status)
    return status


def current():
    """和 load() 一样，但发现「running + 进程已死」时把 INTERRUPTED 落盘进 sync-status.json（页面不用自判）、
    登记一条 TRANSIENT.INTERRUPTED（下次同步成功自动解决），并刷新 problems-summary.json。永不抛异常。"""
    try:
        with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S):
            raw = _read_raw()
            if not (raw.get('state') == 'running' and raw.get('pid') and not _status_alive(raw)):
                return load()
            status = {**_interrupted(raw), 'updated_at': datetime.now().astimezone().isoformat()}
            storage.write_json(path(), status)
    except (storage.LockBusy, OSError):
        return load()
    _problem('sync.favorites', 'INTERRUPTED', status['message'] + (f"（停在：{status['detail']}）" if status.get('detail') else ''))
    _refresh_summary()
    return status


def clear_legacy_wrong_account() -> int:
    """1026：旧版停在「登错号」的 sync-status 改回 ready（现在登哪个号就同步哪个号）。改了返回 1，否则 0。"""
    try:
        with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S, owner='link_brain.sync_state.clear_legacy_wrong_account'):
            raw = _read_raw()
            if not (raw.get('state') == 'blocked' and raw.get('code') == 'WRONG_ACCOUNT'):
                return 0
            storage.write_json(path(), {**raw, 'state': 'ready', 'code': '', 'detail': '',
                                        'message': '登哪个号就同步哪个号，下次同步照常进行',
                                        'updated_at': datetime.now().astimezone().isoformat()})
    except (storage.LockBusy, OSError):
        return 0
    _refresh_summary()
    return 1


def page_state():
    """problems-summary.json 的 sync 段（只读）：修正后的状态 + 上次同步时间 + 本次新收几篇 + 还剩几篇逐晚处理。

    {state, code, message, label, hover, detail, updated_at, last_success, favorites, new, deferred, progress, running}
    label / hover 来自 problems 登记表（code 为空时是空串）；new / deferred 是这次同步才开始记的字段，旧文件没有就是 null。"""
    from . import problems
    status = load()
    code = str(status.get('code') or '')
    shown = problems.describe(code, status.get('detail') or status.get('message')) if code else {}
    return {
        'state': status.get('state') or '', 'code': code, 'message': status.get('message') or '',
        'label': shown.get('label', ''), 'hover': shown.get('hover', ''),
        'updated_at': status.get('updated_at'), 'last_success': status.get('last_success'),
        'favorites': status.get('favorites'), 'new': status.get('new'), 'deferred': status.get('deferred'),
        'detail': status.get('detail') or '', 'progress': status.get('progress') or '',
        'running': status.get('state') == 'running',
        'trigger': status.get('trigger') if status.get('state') == 'running' else None,
        'live': status.get('live') if status.get('state') == 'running' and isinstance(status.get('live'), dict) else None,
        'done': status.get('done'), 'total': status.get('total'),
        # 1212 诚实进度（各管各的，互不冒充）：发现 / 正文入库 / 媒体没下全 / 永久待办；收藏页签限制单独一项
        **{k: status.get(k) for k in PROGRESS_FIELDS},
        'finished_at': status.get('finished_at'), 'last_list_read_at': status.get('last_list_read_at'),
        'snapshot_only': status.get('snapshot_only'), 'end_reason': status.get('end_reason'),
        'list_read': status.get('list_read'), 'restriction': status.get('restriction'),
        'remaining': max(0, status['total'] - status['done']) if status.get('total') is not None and status.get('done') is not None else None,
    }


def _problem(step, code, reason, **kw):
    """问题记录（fail-open：记录失败绝不影响 sync-status.json）。"""
    try:
        from . import problems
        return problems.report(step, code, reason, **kw)
    except Exception as exc:  # noqa: BLE001
        print(f'[sync_state] 问题记录没写上（{errtext(exc)}）', file=sys.stderr)
        return None


def _resolve(step, code=None):
    try:
        from . import problems
        return problems.resolve(step, None, code)
    except Exception:  # noqa: BLE001
        return 0


def _refresh_summary():
    try:
        from . import problems
        problems.write_summary()
    except Exception:  # noqa: BLE001
        pass


def progress_log():
    return storage.archive_root() / 'sync-progress.log'


def progress(text, done=None, total=None, live=None):
    """同步走到哪一步：写进状态（设置页显示）并追加到 _archive/sync-progress.log（事后查卡在哪）。

    live（1011）：结构化进度（favorites._Live 拼好的 dict），整段换掉 sync-status.json 的 `live`；不给就保留上一次的
    （「已存好」「查附件」这些中间句不动进度条）。record() 重写状态时 live 自然没了 = 进度条收起。"""
    now = datetime.now().astimezone()
    try:
        with progress_log().open('a', encoding='utf-8') as f:
            f.write(f"{now:%Y-%m-%d %H:%M:%S}  {text}\n")
        with storage.file_lock(LOCK, wait_s=5):  # 进度只是一句话：等不到锁这次就不写，别拖慢同步
            status = storage.read_json(path())
            if status.get('state') != 'running':
                return
            counts = {key: value for key, value in {'done': done, 'total': total}.items() if value is not None}
            if live is not None:
                counts['live'] = {**live, 'at': now.isoformat()}
            storage.write_json(path(), {**status, **counts, 'message': f'正在同步收藏：{text}', 'progress': text,
                                        'updated_at': now.isoformat()})
        _refresh_summary()
    except (OSError, ValueError, storage.LockBusy):
        pass


def manual_stop_result(run_id):
    result = {"end_reason": "cancelled", "cancelled": True, "message": "已手动停止", "ok": False}
    if is_task_id(run_id):
        apply_release(result, task=run_id)
    return result


def stopped_by_user(run_id, result=None):
    with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S, owner='sync_state.stop'):
        status = _read_raw()
        if (not run_id or status.get('run_id') != run_id or
                status.get('state') != 'running' or _status_alive(status)):
            return False
        result = result or manual_stop_result(run_id)
        storage.write_json(path(), {**status, **result, 'state': 'failed', 'code': 'CANCELLED',
                                    'message': result["message"] + '，已入库的不受影响',
                                    'updated_at': datetime.now().astimezone().isoformat()})
    _refresh_summary()
    return True


# 1212 诚实进度（蓝图 §5.3 / 任务书 Step 5.3）：分开记，谁也不冒充谁
#   last_discovered_at   上次真读到收藏列表（≥1 条）的时刻——第 0 页就被滑块拦住、按名单补抓、没读列表都不刷新
#   last_ingested_at     上次真有正文新存进库的时刻
#   discovered_count     这一趟从收藏列表读到几条（没读列表 = 0）
#   body_saved_count     这一趟正文新存几篇
#   media_incomplete_count  这一趟新存的里面原图 / 视频 / 评论媒体没下全的几篇（明确登记待补，不冒称齐全）
#   pending_preserve_count  当前号还剩几篇「发现了、还没保存进库」的永久待办
PROGRESS_FIELDS = ('last_discovered_at', 'last_ingested_at', 'discovered_count', 'body_saved_count',
                   'media_incomplete_count', 'pending_preserve_count')
# 跨次保留的字段：last_favorites = 上次**正常**读到的收藏条数（判「读少了一大截」的基准）；
# suspect_favorites = 最近几晚连着读到的可疑条数 {count, nights}；进度那几项这一趟没给就沿用上一次的
_CARRY = ('last_list_read_at', 'last_favorites', 'suspect_favorites', *PROGRESS_FIELDS)
# 这次根本没跑成（刚同步过 / 号被别的任务占着）：状态回到这次之前的样子，不冲掉之前的失败、不改上次成功
NOT_RUN_CODES = ('RATE_LIMITED', 'ACCOUNT_BUSY')
# 1212：收藏页签上的滑块（读取组件 scope=favorites）只管读收藏列表 / 专辑，不是掉登录、不挡单篇导入
FAVORITES_RESTRICTED_TEXT = '收藏同步暂缓（待过滑块）· 单篇导入与本地浏览正常'


def blocked_message(code, scope=''):
    """同步被拦时那句话（1212：只有真掉登录 NOT_LOGGED_IN 才说登录 / 扫码；其余各说各的，不再一律「恢复登录或连接」）。"""
    code = str(code or '')
    if scope == 'favorites':
        return FAVORITES_RESTRICTED_TEXT
    if code == 'NOT_LOGGED_IN':
        return '小红书登录已失效：重新扫码登录后再同步'
    if code == 'XHS_RATE_LIMITED':
        return '小红书限频冷却中，到点自动再试（不用处理）'
    if code in ('CAPTCHA_REQUIRED', 'RISK_HOLD', 'NIGHT_CAPTCHA'):
        return '小红书要求安全验证，自动同步已暂停（不是掉登录）：打开验证窗口处理'
    if code == 'ACCOUNT_RISK':
        return '小红书账号受限，自动同步已暂停（不是掉登录）：先在手机 App 看看账号状态'
    if code in ('DISCONNECTED', 'TIMEOUT', 'BUSY', 'FAVORITES_FAILED', 'NOT_INSTALLED') or code.startswith('HTTP_'):
        return '读取服务暂时没连上，同步这次停下，下次自动再试（不是掉登录）'
    return f'同步这次停下了（{code}），见问题记录' if code else '同步这次停下了，见问题记录'
# 10-04 F1：「明显低于基准」= 不到基准的这个比例（和读取服务判 below_expect 用的同一个数）
BASELINE_DROP_RATIO = 0.95


def _update_baseline(status, payload):
    """1001 / 10-04 F1：基准（last_favorites）只认「靠得住的全量」。

    - 只读到一截（partial）/ 可疑（suspicious）/ 0 条：一律不动基准（不然第二晚再截断就不报了，还会把 expect 带歪）；
    - 读取服务明说读到底了（stop_reason=has_more_false）：认，哪怕比上次少很多（用户真删了收藏）；
    - 其余：不比基准明显低（≥ BASELINE_DROP_RATIO）才认；明显低于基准、又没读到底的数不参与基准更新。
    以前「连着 3 晚同一个数就认作新基准」会把读取服务每晚只读到的 50 条认成基准（10-03 实证），已去掉；
    suspect_favorites 只记最近几晚读到的可疑条数（给人看），不再拿它顶基准。"""
    total = payload.get('favorites_total')
    if not total or payload.get('incremental'):
        return  # 1011：增量读 / 按名单补抓不是总数，不动基准
    last = int(status.get('last_favorites') or 0)
    bottom = payload.get('stop_reason') == 'has_more_false' and not payload.get('partial')
    trusted = not payload.get('partial') and not payload.get('suspicious')
    if trusted and (bottom or not last or total >= last * BASELINE_DROP_RATIO):
        status['last_favorites'] = total
        status.pop('suspect_favorites', None)
        return
    prev = status.get('suspect_favorites') if isinstance(status.get('suspect_favorites'), dict) else {}
    count = prev.get('count') or 0
    same = count and abs(total - count) <= max(2, count * 0.1)
    nights = (int(prev.get('nights') or 0) + 1) if same else 1
    status['suspect_favorites'] = {'count': total, 'nights': nights}


def _update_progress(status, payload, now):
    """1212：把这一趟的诚实进度写进状态。发现时刻只在真读到收藏列表（≥1 条）时刷新；正文入库时刻只在真有新存的时刷新。"""
    discovered = int(payload.get('discovered_count') or 0)
    saved = len(payload.get('fetched_new') or []) if payload.get('body_saved_count') is None \
        else int(payload.get('body_saved_count') or 0)
    status['discovered_count'] = discovered
    status['body_saved_count'] = saved
    status['media_incomplete_count'] = int(payload.get('media_incomplete_count') or 0)
    if payload.get('pending_preserve_count') is not None:
        status['pending_preserve_count'] = int(payload['pending_preserve_count'])
    # Phase 3b（GPT P2-1）：发现时刻只看列表阶段——真读到了列表（list_read）且发现 ≥1 条就刷新，
    # 之后某一篇正文受限（status=blocked）不该把「刚刚发现过」抹掉
    listed = bool(payload.get('list_read', True))
    if listed and discovered > 0:
        status['last_discovered_at'] = payload.get('list_read_at') or now
    if saved > 0:
        status['last_ingested_at'] = now


def end_reason(payload, exit_code):
    """收藏同步这次的结束原因。释放 / 取消 / 退出码 / 延期的通用判断只在 procs.result_reason 一处（1212 集成：以前这里另有一张
    退出码表）；这里只补收藏自己的细分：限频跳过 = waiting，延期写具体原因（budget / daily_limit / run_limit / busy …）。"""
    general = {'released': payload.get('released'), 'deferred': payload.get('deferred'),
               'end_reason': 'cancelled' if payload.get('cancelled') else None}
    reason = procs.result_reason(exit_code, general)
    if reason in ('release_unconfirmed', 'cancelled'):
        return reason
    if payload.get('code') == 'RATE_LIMITED':
        return 'waiting'
    if reason == 'deferred':
        return payload.get('deferred_reason') or 'deferred'
    return reason


def record(state, *, payload=None, message='', account=None, code=''):
    """写这次同步的状态。锁只包 sync-status.json 的读改写；登记问题、刷新摘要在锁外（它们要等 problems 锁，
    拿着 sync-status 锁去等会把别的进程卡到 LockBusy——复审 runtime#4）。"""
    with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S, owner='link_brain.sync_state.record'):
        status, conclude = _record_locked(state, payload=payload, message=message, account=account, code=code)
    if conclude:
        try:
            _record_problems(status)
        except Exception as exc:  # noqa: BLE001 - 状态已写上；问题记录登记不上不能让同步收尾崩掉
            print(f'[sync_state] 问题记录没写上（{errtext(exc)}）', file=sys.stderr)
        _refresh_summary()
    return status


def _record_locked(state, *, payload=None, message='', account=None, code=''):
    """（已拿 sync-status 锁）读改写状态文件。返回 (状态, 要不要登记结论 + 刷新摘要)。"""
    previous = load()
    finished = state == 'finished'
    now = datetime.now().astimezone().isoformat()
    payload = payload or {}
    # known_bad = 以前就抓不到的收藏（已删 / 仅作者可见）又没抓到：不算这次同步失败（1001）
    errors = [item for item in payload.get('items', [])
              if item.get('status') in ('blocked', 'error') and not item.get('known_bad')]
    detail = errors[0].get('error', '') if errors else ''
    restriction = payload.get('restriction') if isinstance(payload.get('restriction'), dict) else None
    scope = (restriction or {}).get('scope') or ''
    if state == 'finished':
        state = 'blocked' if any(x.get('status') == 'blocked' for x in errors) else ('failed' if errors else 'ready')
        account = payload.get('login_account', errors[0].get('login_account') if errors else None)
        code = payload.get('code') or (errors[0].get('code') if errors else '') or ''
        if scope == 'favorites':
            # 1212：收藏页签限制——同步「暂缓」，不是完成、也不是掉登录；按名单补抓的照常算数，上次成功时间不刷新
            state, code, account = 'blocked', str(restriction.get('code') or 'CAPTCHA_REQUIRED'), 'xhs'
            message = FAVORITES_RESTRICTED_TEXT
            if payload.get('fetched_new'):
                message += f"；按名单补抓新入库 {len(payload['fetched_new'])} 篇"
            detail = detail or str(restriction.get('text') or '')
        elif state == 'blocked':
            blocked = [x for x in errors if x.get('status') == 'blocked']
            message = blocked_message(blocked[0].get('code') or code if blocked else code)
        else:
            message = '部分收藏未同步成功' if errors else '收藏同步完成'
        if code in NOT_RUN_CODES:
            # 1001（审计 state-4）：限频 = 这次根本没读，别把之前的失败 / 掉登录「!」冲掉，也别改 last_success。
            # running 那一刻存下的 before 才是「这次之前」的真实状态。
            before = previous.get('before') if previous.get('state') == 'running' else previous
            before = before if isinstance(before, dict) else {}
            if before.get('state') not in (None, 'ready', 'running'):
                keep = {k: before.get(k) for k in ('state', 'message', 'account', 'code', 'detail', 'last_success',
                                                   'favorites', 'synced', 'updated_at')}
                status = {**keep, **{k: previous.get(k) for k in _CARRY if k in previous}}
                storage.write_json(path(), status)
                return status, False
            if code == 'ACCOUNT_BUSY' and before.get('state') in (None, 'ready', 'running'):
                status = {k: before.get(k) for k in ('state', 'message', 'account', 'code', 'detail', 'last_success',
                                                      'favorites', 'synced', 'updated_at')}
                status['state'] = before.get('state') if before.get('state') == 'ready' else 'ready'
                status['message'] = before.get('message') or '号被别的任务占着，这次没同步，稍后再试'
                status.update({k: previous[k] for k in _CARRY if k in previous})
                storage.write_json(path(), status)
                return status, False
            status = {'state': 'ready', 'list_read': False, 'end_reason': 'waiting', 'finished_at': now,
                      'message': payload.get('paused') or '刚刚同步过，本次跳过（收藏与专辑至少间隔 30 分钟，稍后再试）',
                      'account': None, 'updated_at': now, 'last_success': before.get('last_success'),
                      'favorites': before.get('favorites'), 'synced': before.get('synced'), 'code': code, 'detail': ''}
            status.update({k: previous[k] for k in _CARRY if k in previous})
            storage.write_json(path(), status)
            return status, False
        if state in ('ready', 'failed') and payload.get('suspicious'):
            # 只读到一截 / 0 条 / 比上次少一半以上：照常处理读到的，但不能算「同步完成」。
            # 10-04：同一件事只登记一条（sync.favorites），原因一句话不重复；另有几篇没抓到的附在后面
            state, code, message = 'failed', payload.get('suspicious_code') or 'FAVORITES_SUSPICIOUS', payload['suspicious']
            detail = (f"另有 {len(errors)} 篇没抓到：{errors[0].get('error', '')}"[:300] if errors
                      else payload['suspicious'])
        elif state == 'ready' and payload.get('deferred'):
            if payload.get('deferred_reason') == 'budget':
                message = f"今天先到这，剩 {payload['deferred']} 篇明天继续"
            elif payload.get('deferred_reason') == 'run_limit':
                message = f"这次收满 {payload.get('run_limit')} 篇，还有 {payload['deferred']} 篇下次同步接着收"
            else:
                message = f"今天已新抓 {payload.get('daily_limit')} 篇，还有 {payload['deferred']} 篇明天继续"
    snapshot = payload.get('read_mode') == 'snapshot'
    if snapshot and state == 'ready':
        message = '未读收藏列表，按名单补抓' + ('，' + message if payload.get('deferred') else '')
    status = {'state': state, 'message': message, 'account': account, 'updated_at': now,
              'last_success': now if state == 'ready' and payload.get('list_read', True) and not snapshot else previous.get('last_success'),
              'favorites': payload.get('favorites'), 'synced': payload.get('synced'),
              'code': code, 'detail': detail}
    status.update({k: previous[k] for k in _CARRY if k in previous})
    if state != 'running':
        status.update(finished_at=now, snapshot_only=snapshot,
                      end_reason="cancelled" if code == "CANCELLED" else end_reason(payload, 6 if code == 'ACCOUNT_BUSY' else
                                            3 if restriction or payload.get('suspicious') else
                                            {'ready': 0, 'blocked': 5}.get(state, 1)))
    # 抓取刚开始就取消时，空 items 不是统计结果；不把未知篇数写成 0。
    empty_cancel = (code == 'CANCELLED' and not snapshot and payload.get('list_read') is False
                    and not payload.get('items') and 'fetched_new' not in payload and 'body_saved_count' not in payload)
    has_counts = (finished or (state == 'failed' and payload)) and not empty_cancel
    if has_counts:
        if payload.get('list_read') and not any(payload.get(k) for k in ('partial', 'suspicious', 'ledger_error')):
            status['last_list_read_at'] = payload.get('list_read_at') or now
        _update_progress(status, payload, now)
        if restriction:
            status['restriction'] = {k: restriction[k] for k in ('scope', 'code', 'text', 'since') if restriction.get(k)}
        if 'list_read' in payload:
            status['list_read'] = bool(payload['list_read'])
    if state != "running":
        apply_release(status)
    _update_baseline(status, payload)
    if has_counts:
        # 第 4 批：目录页顶部的同步概况要「本次新收几篇 / 还剩几篇逐晚处理」（新增字段，旧字段不动）
        status['new'] = len(payload.get('fetched_new') or [])
        status['deferred'] = int(payload.get('deferred') or 0)
    if state == 'running':
        status['pid'] = os.getpid()
        try:  # 记下创建时间：之后判活时 pid 被别的进程复用了也认得出
            from . import procs
            created = procs.created_of(os.getpid())
            if created is not None:
                status['pid_created'] = created
        except Exception:  # noqa: BLE001
            pass
        # 1011：谁起的这一趟（命令行 / 夜跑 / 定时 / 插件「立即同步」），插件「这里停不了」那句照实说
        try:
            from . import synclog
            status['trigger'] = synclog.default_trigger()
            status['run_id'] = synclog.current_run_id()
        except Exception:  # noqa: BLE001
            pass
        if previous.get('state') != 'running':
            status['before'] = {k: v for k, v in previous.items() if k != 'before'}
        elif isinstance(previous.get('before'), dict):
            status['before'] = previous['before']
    storage.write_json(path(), status)
    return status, True


def _record_problems(status):
    """这次同步的结论进问题记录（CONVENTIONS §2 迁移点）：sync-status.json 照写，这里只多登记 / 解决一次。

    - ready → 收藏同步和账号的问题全部标已解决（读到了收藏 = 号和服务都好着）；
    - blocked → 账号类（掉登录 / 验证 / 风控 / 熔断 / 登错号）NEEDS_HUMAN 记在 login；服务类 TRANSIENT 记在 sync.favorites；
    - failed → FAVORITES_SUSPICIOUS（读取服务只读到一截，下次自动再读）TRANSIENT；TOO_MANY_FAILURES / 没码的失败（部分收藏没抓到、
      同步进程出错）TRANSIENT：下次同步自动再来，连续 3 天还这样才升级推送。"""
    from . import problems
    state, code = status.get('state'), str(status.get('code') or '')
    if state == 'running' or code == 'CANCELLED':
        return
    if state == 'ready':
        if code in NOT_RUN_CODES or status.get('released') is False:
            return
        if status.get('list_read') is False:
            if status.get('body_saved_count'):
                _resolve('sync.favorites', 'TRANSIENT.INTERRUPTED')
            return
        _resolve('sync.favorites')
        _resolve('login', 'NOT_LOGGED_IN')
        return
    if (status.get('restriction') or {}).get('scope') == 'favorites':
        # 1212：收藏页签限制只记在收藏同步这一步，不进 login（不是掉登录、不挡单篇）；没人看着时只进列表不推
        quiet = bool(str(os.environ.get('LINK_BRAIN_UNATTENDED') or '').strip())
        _problem('sync.favorites', 'NEEDS_HUMAN.CAPTCHA_REQUIRED', str(status.get('message') or FAVORITES_RESTRICTED_TEXT),
                 quiet=quiet)
        return
    # 10-04：message 和 detail 常是同一句（可疑那条两边都写原因）——去重，原因只说一遍
    reason = '；'.join(dict.fromkeys(x for x in (str(status.get('message') or ''), str(status.get('detail') or '')) if x))
    if state == 'blocked' or code in problems.ACCOUNT_CODES:
        problems.report_blocked('sync.favorites', code, reason, service=status.get('account') != 'xhs')
        return
    try:
        problems.normalize(code or 'TRANSIENT.SYNC_FAILED')
    except problems.BadCode:
        code = ''
    _problem('sync.favorites', code or 'TRANSIENT.SYNC_FAILED', reason or '同步没做完')


def running_elsewhere() -> bool:
    """别的活进程正在同步（状态 running 且 pid 活着、不是本进程）：这时别去改状态文件。"""
    status = load()
    return status.get('state') == 'running' and status.get('pid') not in (None, os.getpid())


ACCOUNT_CODES = ('NOT_LOGGED_IN', 'CAPTCHA_REQUIRED', 'ACCOUNT_RISK', 'RISK_HOLD')


def account_message(code):
    """账号类状态的那句话：唯一文案源是 problems.STATE_REGISTRY（第 4 批，三处合一；页面经 catalog-data 的
    state_registry 读同一份）。未知码按「要安全验证」说。"""
    from . import problems
    try:
        shown = problems.describe(code if code in ACCOUNT_CODES else 'CAPTCHA_REQUIRED')
    except Exception:  # noqa: BLE001
        return '小红书账号要处理：点目录页顶部的问题入口检查'
    return shown['hover']


def account_problem(code, detail=''):
    """任何环节（同步 / 附件下载 / 附件补查 / 登录检查）撞见掉登录或安全验证，都记到目录页顶部的问题入口上（第 4 批：「!」并进了问题入口）。

    0927：以前只有同步收藏会写这里，下载附件时掉登录只发手机提醒、目录页照样显示正常。
    """
    message = account_message(code)
    # 锁只包读改写；登记问题 / 刷新摘要在锁外（复审 runtime#4）
    with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S, owner='link_brain.sync_state.account_problem'):
        previous = load()
        if previous.get('state') == 'blocked' and previous.get('code') == code:
            return previous
        status = {**previous, 'state': 'blocked', 'message': message, 'account': 'xhs', 'code': code,
                  'detail': str(detail)[:300], 'updated_at': datetime.now().astimezone().isoformat()}
        storage.write_json(path(), status)
    try:
        from . import problems
        problems.report_blocked('login', code, f'{message}（{str(detail)[:150]}）' if detail else message)
    except Exception:  # noqa: BLE001
        pass
    _refresh_summary()
    return status


# 平台限制类的同步停车码（验证窗口 / 亲手确认解除后，sync-status 停在这些码上就复位）
RESTRICTION_STOP_CODES = ('CAPTCHA_REQUIRED', 'ACCOUNT_RISK', 'RISK_HOLD', 'XHS_RATE_LIMITED')


def restrictions_cleared(active=None, *, codes=RESTRICTION_STOP_CODES):
    """读取组件说限制已经解除（验证窗口通过 / 亲手确认 / 登录后没有全局限制）之后调（Phase 3b，CC P1-19）：
    sync-status.json 还停在那条已解除的限制上就复位成 ready（下次同步照常；同码的新事故也能重新登记）。
    active = 还在生效的限制（公开视图：带 scope / code）；还有拦它的就不动。只改状态文件，不解除任何限制。永不抛。"""
    try:
        rows = [r for r in (active or []) if isinstance(r, dict)]
        has_global = any(str(r.get('scope') or 'global') == 'global' for r in rows)
        has_fav = has_global or any(str(r.get('scope') or '') == 'favorites' for r in rows)
        with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S, owner='link_brain.sync_state.restrictions_cleared'):
            previous = load()
            if previous.get('state') != 'blocked':
                return previous
            restriction = previous.get('restriction') if isinstance(previous.get('restriction'), dict) else {}
            if restriction.get('scope') == 'favorites':
                if has_fav:
                    return previous
            elif str(previous.get('code') or '') not in codes or has_global:
                return previous
            status = {k: v for k, v in previous.items() if k != 'restriction'}
            status.update(state='ready', code='', detail='', message='限制已解除，下次同步照常进行',
                          updated_at=datetime.now().astimezone().isoformat())
            storage.write_json(path(), status)
    except Exception as exc:  # noqa: BLE001
        print(f'[sync_state] 限制解除后复位同步状态没成（{errtext(exc)}）', file=sys.stderr)
        return None
    _refresh_summary()
    return status


def account_ok():
    """读取组件的登录事实确认「已登录」之后调：只撤掉**因掉登录 / 服务断连**而停下的那条任务状态和问题。

    1212（契约 §2.2）：登录成功不解除平台限制——验证码 / 账号风控 / 收藏页签滑块 / 限频冷却的问题原样留着，
    要等读取组件看到同域证据（验证窗口）或用户确认才算好；这里也不写「已重新登录」这种恢复事实。"""
    resolved = sum(_resolve('login', c) for c in ('NOT_LOGGED_IN', 'NOT_INSTALLED'))
    resolved += _resolve('sync.favorites', 'DISCONNECTED')
    # 上面在锁外解决问题（要等 problems 锁）；sync-status 锁只包读改写（复审 runtime#4）
    with storage.file_lock(LOCK, wait_s=LOCK_WAIT_S, owner='link_brain.sync_state.account_ok'):
        previous = load()
        status = None
        if previous.get('state') == 'blocked' and previous.get('code') in ('NOT_LOGGED_IN', '', 'DISCONNECTED'):
            status = {**previous, 'state': 'ready', 'code': '', 'detail': '',
                      'message': '上次同步因掉登录 / 断连停下，下次同步照常进行',
                      'updated_at': datetime.now().astimezone().isoformat()}
            storage.write_json(path(), status)
    if status is not None:
        _refresh_summary()
        return status
    if resolved:
        _refresh_summary()
    return previous
