"""下载视频、为旧 RAW 新建版本；转写作为独立命令，不阻塞导入。"""
from __future__ import annotations
import os
import tempfile
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
import httpx
from . import storage, index, render
from .adapters import xiaohongshu as xhs
from .read import dump_json


def download(video, raw, prefix, client=None):
    entry = {'role': 'video', 'index': 1, 'file': None, 'original_url': video.get('video_url'),
             'mime': 'video/mp4', 'bytes': None, 'width': video.get('width'), 'height': video.get('height'),
             'download_status': 'failed', 'error': '没有可用视频地址'}
    urls = list(dict.fromkeys([video.get('video_url'), *(video.get('backup_urls') or [])]))
    assets = raw / 'assets'; assets.mkdir(parents=True, exist_ok=True)
    target = assets / 'video.mp4'
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=90)
    try:
        for url in filter(None, urls):
            try:
                with client.stream('GET', url, follow_redirects=True, timeout=90) as response:
                    response.raise_for_status()
                    with target.open('wb') as out:
                        for chunk in response.iter_bytes():
                            out.write(chunk)
                if target.stat().st_size < 32 or b'ftyp' not in target.open('rb').read(32):
                    raise ValueError('响应不是 MP4')
                entry.update(file=prefix+'/assets/video.mp4', bytes=target.stat().st_size,
                             download_status='ok', error=None)
                break
            except (httpx.HTTPError, OSError, ValueError) as exc:
                target.unlink(missing_ok=True)
                entry['error'] = f'视频下载失败：{type(exc).__name__}'
    finally:
        if own: client.close()
    return entry


def backfill(row):
    """给旧 RAW 补视频。整段在这篇的单篇锁里（1025 第二波 PR④）：读 meta → 下载 → 发布 → 改 meta 之间别的入口
    （删除、续读）进不来，删除也就不会在下载中途把对象目录挪走再被这里建回来。拿不到锁 = 别人正写这篇，这次跳过如实报。"""
    try:
        with storage.file_lock(storage.obj_lock_name(row['item_id']), wait_s=30, owner='videos backfill'):
            return _backfill(row)
    except storage.LockBusy:
        return {'item_id': row['item_id'], 'status': 'busy', 'bytes': 0, 'error': '这篇正被别的任务写入，下次再补'}


def _backfill(row):
    if row['source'] != xhs.SOURCE:   # 1029：B 站视频在导入时就下好了（没下到不发布），这里不补
        return {'item_id': row['item_id'], 'status': 'skipped', 'bytes': 0}
    obj = storage.object_dir(row['source'], row['source_id'])
    meta = storage.read_json(obj/'meta.json')
    old = storage.raw_dir(row['source'], row['source_id'], meta['current_version'])
    source = storage.read_json(old/'source.json')
    manifest = storage.read_json(old/'manifest.json')
    existing = next((m for m in manifest['media'] if m['role']=='video' and m.get('file') and (obj/m['file']).exists()), None)
    if existing:
        return {'item_id': row['item_id'], 'status':'hit', 'bytes':existing['bytes']}
    raw = storage.read_json(old/'mcp_raw.json')
    note = (raw.get('data') or {}).get('note') or {}
    video = xhs._video(note) or source['note'].get('video') or {}
    if not video.get('video_url'):
        return {'item_id':row['item_id'], 'status':'missing_url', 'bytes':0}
    # 1025 第二波 PR④：下载写进暂存目录，manifest 写好再一次改名成 vNNNN——下载中崩了磁盘上不留半截版本。
    # 旧资产继续指向原版本；新版本只新增视频，旧 RAW 字节不动。
    with storage.stage_version(row['source'], row['source_id']) as stg:
        entry = download(video, stg.path, 'raw/' + stg.path.name)
        source['note']['video'] = {**video,'downloaded':entry['download_status']=='ok'}
        shutil.copyfile(old/'mcp_raw.json',stg.path/'mcp_raw.json')

        def finalize(v):
            if entry.get('file'):
                entry['file'] = f'raw/{storage.version_name(v)}/assets/video.mp4'
            manifest['media'] = [m for m in manifest['media'] if m['role']!='video'] + [entry]
            manifest['version'] = v
            storage.write_json(stg.path/'source.json',source)
            return manifest
        version = stg.publish(finalize)
    dest = storage.raw_dir(row['source'],row['source_id'],version)
    # 1024：只改版本这两个键，单篇锁里重读再写（下载期间别的入口写进 meta 的键不被旧副本盖掉）
    meta = storage.update_json(obj/'meta.json', lambda m: m.update(current_version=version,
        versions=storage.existing_versions(row['source'],row['source_id'])), lock_name=storage.obj_lock_name(row['item_id']))
    conn=index.connect()
    try:
        with index.write_txn(conn):   # 1218：对象行 + 版本行一笔提交
            index.upsert_object(conn,meta,source,commit=False)
            # source_sha256 是旧 schema 的必填列；本轮不生成或匹配 SHA。
            index.add_source_version(conn,item_id=row['item_id'],version=version,raw_dir=dest,
                captured_at=source['capture']['captured_at'],adapter=source['capture']['adapter'],
                input_url=source['capture'].get('input_url'),input_kind=source['capture'].get('input_kind'),source_sha256='',
                commit=False)
    finally: conn.close()
    render.render_object(row['source'],row['source_id'])
    return {'item_id':row['item_id'],'status':entry['download_status'],'bytes':entry['bytes'] or 0,'error':entry['error']}


def screen_text_enabled():
    """设置「识图接口 → 视频画面文字」；关了就只做语音转写。"""
    from . import ai_config
    return (ai_config.load().get('visionAI') or {}).get('videoScreenText', True) is not False


# 1001 审计 A-6 / xc-5：转写失败要留下原因；「没人声 / 没音轨」是结论不是失败；
# 同一原因连续失败 GIVE_UP_AFTER 次就退避 BACKOFF_DAYS 天，退避中不重试、不算失败（这步不再天天 exit=2）。
# 语音这层有结论了。1209：B 站「没站点字幕」（no_subtitle，1029 起不起 ASR）和小红书「画面字幕够了就不转语音」
# （screen_only，1203 起）都不算——那是为了省事在获取这一步把语音丢了，作者要的是信息全留、去噪放后面。
# 现在一律转语音；背景乐歌词混进转写的问题在机读版呈现时提示（render），不在获取时丢。
DONE_STATUSES = ('ok', 'no_speech', 'no_audio')
# skipped = 语音识别没开 / 没配（CONVENTIONS §4.4）：不算失败，不计次数；开了以后下次自然补上
# deferred（1205）：到了 --budget-min 时限、这篇留到下次——不是失败；长音频转到一半的进度存在 transcript-partial.json
# busy（1209）：别的进程正在转这一条（夜跑和「补转写视频」同时跑），跳过不重复转
QUIET_STATUSES = ('ok', 'hit', 'no_speech', 'no_audio', 'no_subtitle', 'backoff', 'skipped', 'deferred', 'busy')


def speech_done(doc):
    return (doc or {}).get('status') in DONE_STATUSES and not (doc or {}).get('screen_only')


def screen_stale(doc, duration):
    """画面文字还要（重）扫：没扫过、上次失败；或 1209 前的版本只抽了前 3 分钟、而视频比这长。"""
    from . import screentext
    screen = (doc or {}).get('screen')
    if not screen or screen.get("status") == "failed":
        return True
    return (screen.get('status') == 'ok' and int(screen.get('v') or 0) < screentext.VERSION
            and float(duration or 0) > screentext.LEGACY_COVER_S)
GIVE_UP_AFTER = 3
BACKOFF_DAYS = 7
_NO_AUDIO = ('does not contain any stream', 'matches no streams', 'Output file is empty')


def _last_line(text, limit=300):
    lines = [x.strip() for x in str(text or '').splitlines() if x.strip()]
    line = lines[-1] if lines else ''
    return line[:limit]


def _now():
    return datetime.now().astimezone()


def _failed(prev, reason, now, code='TRANSIENT.SERVICE_BUSY', engine=''):
    """同一原因连着失败就累计；够次数写 retry_after。"""
    same = prev.get('status') == 'failed' and prev.get('error') == reason
    count = int(prev.get('fail_count') or 1) + 1 if same else 1
    doc = {'status': 'failed', 'text': '', 'engine': engine, 'error': reason, 'code': code,
           'fail_count': count, 'last_tried': now.isoformat(timespec='seconds')}
    if count >= GIVE_UP_AFTER:
        doc['retry_after'] = (now + timedelta(days=BACKOFF_DAYS)).isoformat(timespec='seconds')
    return doc


def _backing_off(prev, now):
    try:
        return prev.get('status') == 'failed' and bool(prev.get('retry_after')) \
            and datetime.fromisoformat(prev['retry_after']) > now
    except (TypeError, ValueError):
        return False


def _speech(audio, prev, now, cfg, *, resume=None, deadline=None, on_progress=None):
    """语音识别执行器（asr.transcribe，设置里的「语音识别」），返回要写进 transcript.json 的结论（不含 screen）。
    1209：长音频到 deadline 只转了一部分 → status=partial（进度由 on_progress 逐段存，下次当 resume 传回）。"""
    from . import asr
    got = asr.transcribe(audio, cfg, resume=resume, deadline=deadline, on_progress=on_progress)
    if got.get('status') == 'partial':
        return got
    engine = got.get('engine') or cfg.get('mode') or ''
    if got.get('status') == 'ok' and (got.get('text') or '').strip():
        return {'status': 'ok', 'text': got['text'].strip(), 'engine': engine, 'error': None}
    if got.get('status') == 'ok':
        # 纯音乐 / 没人声：识别出空文本——这是结论，画面文字照抽
        return {'status': 'no_speech', 'text': '', 'engine': engine, 'error': None,
                'last_tried': now.isoformat(timespec='seconds')}
    if got.get('status') == 'skipped':
        return {'status': 'skipped', 'text': '', 'engine': engine, 'code': got.get('code'), 'error': got.get('error'),
                'last_tried': now.isoformat(timespec='seconds')}
    return _failed(prev, got.get('error') or '语音识别失败', now, got.get('code') or 'TRANSIENT.SERVICE_BUSY', engine)


def _wants_screen(result):
    """画面文字：设置开着就抽；关着时，没人声 / 没音轨的视频也抽（否则这条视频一个字都没有）。本地 OCR，不花钱。"""
    return screen_text_enabled() or result.get('status') in ('no_speech', 'no_audio')


def _report(row, result):
    """转写结论进问题记录：失败 / 没音轨 / 没人声按码登记，没开记一条步骤级 SKIPPED，转出来了就清掉这篇的记录。"""
    from . import problems
    item_id, title = row['item_id'], (row['title'] if 'title' in row.keys() else None)
    status = result.get('status')
    try:  # 10-03 同步记录：转写这次的结果（没人声 / 没音轨也算处理完了）；没开的不记
        from . import synclog
        if status in ('ok', 'no_speech', 'no_audio'):
            synclog.note('video', item_id, True, title=title)
        elif status == 'failed':
            synclog.note('video', item_id, False, title=title, reason=result.get('error') or '语音识别失败',
                         code=result.get('code') or '')
    except Exception as exc:  # noqa: BLE001
        print(f'[synclog] {type(exc).__name__}: {exc}', file=__import__('sys').stderr)
    if status == 'ok':
        problems.resolve('videos.transcribe', item_id)
        problems.resolve('videos.transcribe', None, 'SKIPPED.NOT_CONFIGURED')
    elif status == 'skipped':
        problems.report('videos.transcribe', result.get('code') or 'SKIPPED.NOT_CONFIGURED',
                        result.get('error') or '语音识别没开', action='skipped')
    elif status in ('no_speech', 'no_audio'):
        # 1004：没人声但画面字幕读出来了 = 有文字可用，不算问题
        # 1031 作者：视频没人说话是正常的，连字幕也没读到也不报——结论不是故障，以前登记的一并撤掉
        problems.resolve('videos.transcribe', item_id)
    elif status == 'failed':
        problems.report('videos.transcribe', result.get('code') or 'TRANSIENT.SERVICE_BUSY',
                        result.get('error') or '语音识别失败', item_id=item_id, title=title,
                        next_at=result.get('retry_after'))


_ASR_START = {'tried': False, 'ok': False, 'note': ''}  # 一次运行只试着拉起一次转写服务


def _asr_ready(cfg):
    """转写服务能不能用；capswriter 没开就当场试着拉起一次（10-04 当场自愈），一次运行只拉一次。"""
    from . import asr
    if asr.available(cfg):
        return True
    if cfg.get('mode') != 'capswriter':
        return False
    if not _ASR_START['tried']:
        _ASR_START['tried'] = True
        ok, note = asr.ensure_running(cfg)
        _ASR_START.update(ok=ok, note=note)
        print(f"[videos] 转写服务没开，当场拉起：{note or ('好了' if ok else '没成')}", file=__import__('sys').stderr)
    return _ASR_START['ok'] and asr.available(cfg)


MIN_START_S = 60   # S4 §5.3：剩余预算不到这么多秒就不再开始抽音轨 / 抽帧 OCR（开始了也只等到截止，到点算待续）


def _short(deadline, need=MIN_START_S):
    """剩余预算不够开始一个慢动作。"""
    return deadline is not None and deadline - time.monotonic() < need


def _cap(natural, deadline):
    """子进程最多等多久：动作自身上限和整批剩余取较小者。"""
    return natural if deadline is None else max(1.0, min(float(natural), deadline - time.monotonic()))


def _duration(row, meta):
    """源数据里的视频时长（秒）；没有 = None（抽帧时当场读）。"""
    try:
        source = storage.read_json(storage.raw_dir(row['source'], row['source_id'], meta['current_version']) / 'source.json')
        return float(((source.get('note') or {}).get('video') or {}).get('duration_sec') or 0) or None
    except Exception:  # noqa: BLE001
        return None


def transcribe(row, *, rescreen=False, deadline=None):
    """deadline（time.monotonic 时刻）：过了就不再开始慢活（OCR / 抽音轨），语音识别在段与段之间停，返回 deferred。
    1209：同一条视频一次只让一个进程转（夜跑和「补转写视频」可能同时跑）；别人在转 → busy。"""
    holding = False
    try:
        with storage.file_lock(f"transcribe-{row['item_id']}", wait_s=0, owner="videos.transcribe"):
            holding = True
            return _transcribe_one(row, rescreen=rescreen, deadline=deadline)
    except storage.ObjectGone:
        # 转写途中这篇被删了（或删除中）：结果丢弃，不计失败、不登记问题、不中止整批
        return {'item_id': row['item_id'], 'status': 'skipped', 'error': '已删除或正在删除'}
    except storage.LockBusy:
        if holding:
            raise
        return {'item_id': row['item_id'], 'status': 'busy'}


def _transcribe_one(row, *, rescreen=False, deadline=None):
    obj=storage.object_dir(row['source'],row['source_id'])
    output=obj/'derived/transcript.json'
    partial_path=obj/'derived/transcript-partial.json'
    epoch = storage.object_epoch(row["source"], row["source_id"])

    def current():
        return storage.write_back(row["source"], row["source_id"], epoch=epoch)

    def guarded_write(path, doc):
        with current():
            storage.write_json(path, doc)

    with current():
        try:
            meta = storage.read_json(obj/'meta.json')
        except FileNotFoundError:
            missing = (obj/'meta.json').relative_to(storage.vault_root()).as_posix()
            result = {'status':'failed','code':'PERMANENT.META_MISSING','error':f'存档缺 meta.json：{missing}'}
            _report(row, result)
            return {'item_id': row['item_id'], **result}
        manifest=storage.read_json(storage.raw_dir(row['source'],row['source_id'],meta['current_version'])/'manifest.json')
        entry=next((m for m in manifest['media'] if m['role']=='video' and m.get('file')),None)
        duration=_duration(row, meta)
        prev=storage.read_json(output) if output.exists() else {}
    if rescreen and prev.get('status') in ('no_speech','no_audio') and (prev.get('screen') or {}).get('status')!='ok':
        prev.pop('screen',None)  # 当场自愈（问题列表「现在修」）：没人声 / 没音轨、上次也没读出字幕的，重读一次画面字幕
    if speech_done(prev):
        # 0926：语音转写过的视频补「画面文字」（烧录字幕 / 文字卡），不重转语音；1209：只抽了前 3 分钟的长视频按全片重扫
        if not (entry and screen_stale(prev, duration) and _wants_screen(prev)):
            return {'item_id':row['item_id'],'status':'hit'}
        out = {"item_id": row["item_id"], "status": "ok"}
        _scan_screen(obj / entry["file"], duration, deadline, output, prev, out, write=guarded_write)
        if out["screen"] == "deferred":
            out["status"] = "deferred"
            return out
        with current():
            _report(row, out if out["status"] == "failed" else prev)
            render.render_object(row['source'],row['source_id'])
        return out
    if not entry:return {'item_id':row['item_id'],'status':'no_video'}
    now=_now()
    if _backing_off(prev, now):
        return {'item_id':row['item_id'],'status':'backoff','error':prev.get('error'),'retry_after':prev['retry_after']}
    if _short(deadline):
        return {'item_id':row['item_id'],'status':'deferred'}
    from . import asr, providers
    cfg=providers.resolve('asrAI')
    if cfg is None or not _asr_ready(cfg):
        # 语音识别没开 / 没配：先不抽音轨（别白跑 ffmpeg），不写 transcript.json（开了以后自然补上）
        got=asr.not_running(cfg) if cfg else providers.skipped_for('asrAI')
        why=got['error']+(f"（当场拉起：{_ASR_START['note']}）" if cfg and _ASR_START['note'] else '')
        result={'status':'skipped','code':got['code'],'error':why}
        with current():
            _report(row,result)
        return {'item_id':row['item_id'],'status':'skipped','error':got['error']}
    import shutil
    ff = 'ffmpeg'
    if not shutil.which('ffmpeg'):
        try:
            import imageio_ffmpeg
            _b = imageio_ffmpeg.get_ffmpeg_exe()
            if _b and Path(_b).is_file():
                ff = _b
        except Exception:  # noqa: BLE001
            pass
    # 中间音轨不放在对象下，删除时不把临时文件搬到回收站。
    workspace = tempfile.TemporaryDirectory()
    audio = Path(workspace.name) / 'audio.wav'
    # 1209：长视频（B 站几小时的）抽音轨要更久；上限 15 分钟，留在夜跑这一步 25 分钟的硬限以内
    extract_timeout=min(900,max(180,int((duration or 0)/20)))
    try:
        resume=storage.read_json(partial_path) if partial_path.exists() else None
    except (OSError,ValueError):
        resume=None
    # S4 §5.3：抽音轨也服从整批剩余预算；被预算截停 = 待续（不记失败），不是被它自己的上限截停
    wait=_cap(extract_timeout,deadline)
    try:
        try:
            subprocess.run([ff,'-v','error','-y','-i',str(obj/entry['file']),'-vn','-ac','1','-ar','16000',str(audio)],check=True,capture_output=True,timeout=wait)
        except subprocess.CalledProcessError as exc:
            err=(exc.stderr or b'').decode('utf-8','replace') if isinstance(exc.stderr,bytes) else str(exc.stderr or '')
            if any(x in err for x in _NO_AUDIO):
                result={'status':'no_audio','text':'','error':None,'last_tried':now.isoformat(timespec='seconds')}
            else:
                result=_failed(prev,'抽音轨失败：'+(_last_line(err) or f'ffmpeg 退出码 {exc.returncode}'),now)
        else:
            result=_speech(audio,prev,now,cfg,resume=resume,deadline=deadline,
                           on_progress=lambda p: guarded_write(partial_path,p))
    except subprocess.TimeoutExpired as exc:
        if wait<extract_timeout:
            result={'status':'partial','prep':'audio'}   # 预算截的：和语音转到一半一样按待续处理
        else:
            result=_failed(prev,f'超时（{int(exc.timeout or 0)} 秒）：{Path(str(exc.cmd[0] if exc.cmd else "")).name}',now,
                           'TRANSIENT.STEP_TIMEOUT')
    except (subprocess.SubprocessError,OSError) as exc:
        result=_failed(prev,f'{type(exc).__name__}: {exc}'[:300],now)
    finally:workspace.cleanup()
    if result['status']=='partial':
        # 1209：长音频到时限只转了一部分——进度已逐段存进 transcript-partial.json，下次从断点接着转；不算失败
        # S4：抽音轨被预算截停（prep=audio）同样待续；超长视频若单次抽音轨就超过可用预算，见 DEROT-S4-HANDOFF 未完成项
        out={'item_id':row['item_id'],'status':'deferred','done_segments':result.get('done_segments'),
             'total_segments':result.get('segments')}
        if result.get('prep'):out['prep']=result['prep']
        return out
    if result['status']=='skipped':
        # 识别服务半路没了（探测时还在）：不写 transcript.json，下次再来
        with current():
            _report(row,result)
        return {'item_id':row['item_id'],'status':'skipped','error':result.get('error')}
    old_screen=prev.get('screen') or {}
    rescan=_wants_screen(result)
    if rescan and old_screen.get('status')=='ok':
        # 画面文字与语音并存：重试转写或前面已扫过就沿用；只扫了前 3 分钟的旧版也先留着，新扫成了再替换（S4：不丢已取得文字）
        result['screen']=old_screen
        rescan=screen_stale(prev,duration)
    # S4 §5.3：语音结论先落盘，再做画面 OCR——OCR 被预算 / 外限停掉也不丢已转好的语音
    with current():
        storage.write_json(output,result)
        if result['status'] in DONE_STATUSES:
            partial_path.unlink(missing_ok=True)   # 转完了，断点进度不再要；失败的留着，重试接着转
    out = {"item_id": row["item_id"], "status": result["status"], "chars": len(result["text"])}
    for key in ("error", "retry_after"):
        if result.get(key):
            out[key] = result[key]
    if rescan:
        _scan_screen(obj / entry["file"], duration, deadline, output, result, out, write=guarded_write)
    with current():
        if out.get("screen") != "deferred" or result["status"] == "failed":
            _report(row, out if out["status"] != result["status"] else result)
        render.render_object(row['source'],row['source_id'])
    return out


def _scan_screen(video, duration, deadline, output, speech, out, write=None):
    """语音结论独立保留，画面重扫失败或延期不能覆盖已有文字。"""
    from .screentext import extract
    screen = {"status": "deferred"} if _short(deadline) else extract(video, duration=duration, deadline=deadline)
    status = out["screen"] = screen["status"]
    if status == "deferred":
        return
    if status == "failed" and out["status"] != "failed":
        out.update(status="failed", error=screen.get("error") or "画面文字提取失败")
    if status == "ok":
        out["screen_chars"] = len(screen.get("text", ""))
    if status == "ok" or (speech.get("screen") or {}).get("status") != "ok":
        speech["screen"] = screen
        (write or storage.write_json)(output, speech)


def _select(row, *, now, named=False, rescreen=False, screen_on=None):
    """S4 §5.1：这条视频按统一选材排在哪（enrich.tier / order_key）；不用做 → None。只读本地文件，不动它。
    首次缺失：语音还没结论（含有断点的、B 站无站点字幕的）、从没扫过画面文字；重做：旧版只扫了前 3 分钟的重扫、--rescreen。
    同级里先语音后画面。退避中的不选（到点自然回来）。"""
    from . import enrich
    at = row['first_archived_at'] if 'first_archived_at' in row.keys() else None
    obj = storage.object_dir(row['source'], row['source_id'])
    try:
        out = obj / 'derived/transcript.json'
        prev = storage.read_json(out) if out.exists() else {}
    except Exception:  # noqa: BLE001 - 读不到就当没转过
        prev = {}
    if not isinstance(prev, dict):
        prev = {}
    if named:
        return enrich.NAMED, enrich.order_key(enrich.NAMED, at)
    if speech_done(prev):
        screen = prev.get('screen')
        wants = (screen_on if screen_on is not None else screen_text_enabled()) or prev.get('status') in ('no_speech', 'no_audio')
        if rescreen and prev.get('status') in ('no_speech', 'no_audio') and (screen or {}).get('status') != 'ok':
            t = enrich.REDO
        elif not wants:
            return None
        elif not screen:
            t = enrich.tier(at, first_missing=True, now=now)
        elif screen_stale(prev, _duration(row, storage.read_json(obj / 'meta.json')) if screen.get('status') == 'ok' else None):
            t = enrich.REDO
        else:
            return None
        return t, enrich.order_key(t, at, 1)
    if _backing_off(prev, now):
        return None
    t = enrich.tier(at, first_missing=True, resumable=(obj / 'derived/transcript-partial.json').exists(), now=now)
    return t, enrich.order_key(t, at, 0)


def _plan(rows, *, named=False, rescreen=False):
    """[(tier, row)]，按统一选材排好。"""
    now = _now()
    screen_on = screen_text_enabled()
    picked = []
    for row in rows:
        try:
            got = _select(row, now=now, named=named, rescreen=rescreen, screen_on=screen_on)
        except Exception:  # noqa: BLE001 - 一条读不动不挡整批：照旧交给 transcribe 去如实报
            from . import enrich
            got = enrich.OLD_FIRST, enrich.order_key(enrich.OLD_FIRST, None, 0)
        if got is not None:
            picked.append((got[1], got[0], row))
    picked.sort(key=lambda x: x[0])
    return [(t, row) for _, t, row in picked]


def run(args):
    started=time.monotonic()
    conn=index.connect()
    rows=index.live_objects(conn, where="o.kind='video'", order="")
    conn.close()
    if args.target:rows=[r for r in rows if r['item_id']==args.target]
    if not args.transcribe:
        results=[]
        for row in rows:
            result=backfill(row)
            results.append(result)
            why=f" {result['error']}" if result.get('error') else ''
            print(row['item_id']+' '+result['status']+why,file=__import__('sys').stderr,flush=True)
        from .catalog import build
        build()
        dump_json({'results':results,'bytes':sum(r.get('bytes',0) for r in results)})
        return 0 if all(r['status'] in QUIET_STATUSES for r in results) else 2
    return _run_transcribe(args, rows, started)


def _run_transcribe(args, rows, started=None):
    """S4 §5.1/§5.2：统一选材 + 新旧分时（enrich.run_by_priority）。
    --budget-min：这一次调用的工作预算；only_new（夜跑「先新内容」那次）：只做新这一侧、给旧缺口留出那份，
    输出 used_s，夜跑第二次调用（剩余候选）用「这一步当晚总预算 − used_s」。"""
    import sys
    from . import enrich
    rescreen=getattr(args,'rescreen',False)
    budget=getattr(args,'budget_min',None)
    if started is None:started=time.monotonic()
    deadline=started+budget*60 if budget else None
    # 修复、重试可能没有显式工作预算，给不可抢占的单帧 OCR 和落盘留收尾时间。
    limit = float(os.environ.get(storage.ENV_STEP_LIMIT) or 0) * 60
    if limit > 0:
        cutoff = started + limit - min(MIN_START_S, limit / 4)
        deadline = min(deadline, cutoff) if deadline is not None else cutoff
    items=_plan(rows,named=bool(args.target),rescreen=rescreen)
    done=enrich.run_by_priority(items,lambda row,until:transcribe(row,rescreen=rescreen,deadline=until),
                                deadline=deadline,only_new=bool(getattr(args,'only_new',False)))
    results=[]
    for t,row,result in done:
        result={'item_id':row['item_id'],**result,'tier':t}
        results.append(result)
        if result['status']=='deferred':continue  # 留到下次的不逐条刷日志，末尾汇总一行
        why=f" {result['error']}" if result.get('error') else ''
        print(row['item_id']+' '+result['status']+why,file=sys.stderr,flush=True)
    kinds=enrich.tally(done,('ok','no_speech','no_audio','hit'),('skipped','backoff'))
    if kinds['deferred']:
        print(f"[videos] 到了时限（{budget or 0:g} 分钟），还有 {kinds['deferred']} 条留到下次接着做（新视频先做）",
              file=sys.stderr,flush=True)
    from .catalog import build
    build()
    args.command_result = batch_result(results, kinds, round(time.monotonic()-started,1))
    dump_json(args.command_result)
    return 0 if all(r['status'] in QUIET_STATUSES for r in results) else 2


def batch_result(results, kinds, used_s):
    checkpoints = [{k: r[k] for k in ("item_id", "done_segments", "total_segments") if k in r}
                   for r in results if r.get("done_segments") is not None]
    deferred = kinds["deferred"]
    busy = kinds.get("busy", 0)
    return {"results": results, "bytes": 0, "kinds": kinds, "used_s": used_s, "checkpoints": checkpoints,
            "deferred": deferred, "screen_pending": sum(r.get("screen") == "deferred" for r in results),
            "deferred_reason": "budget" if deferred else "",
            "busy": busy, "end_reason": "failed" if kinds["failed"] else "busy" if busy else "deferred" if deferred else "completed"}
