"""回收站：恢复归档和批注；彻底删除仍保留同步屏蔽记录。"""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import index as index_mod, storage
from .read import EXIT_ERROR, EXIT_OK, dump_json


def _trash_path(relative: str) -> Path:
    """回收站记录里的 trash_dir（写入时的布局）→ 当前布局下的绝对路径（1202：前缀经 storage.vault_path 换算）。"""
    root = storage.trash_root().resolve()
    target = storage.vault_path(relative).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ValueError('回收站路径越界')
    return target


class TrashConflict(Exception):
    """两侧都有同一个文件、内容不同——两份都保留，不自动合并；这篇停在当前状态（删除 = pending，恢复 = 未解除屏蔽），如实报。"""


class TrashIncomplete(Exception):
    """文件还没挪完（被占用等）。删除停在 pending（屏蔽已生效，同步不会拉回），下次删除 / 恢复 / 回收站命令接着做。"""


def _same(a: Path, b: Path) -> bool:
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as left, b.open("rb") as right:
        while chunk := left.read(1024 * 1024):
            if chunk != right.read(len(chunk)):
                return False
        return not right.read(1)


def _merge_move(src: Path, dst: Path) -> list[str]:
    """把 src（文件或目录）挪到 dst，可续做、不丢文件：
    - dst 没有 → 同卷改名（要么整份过去要么不动；被占用抛 PermissionError，不再退回「先复制再逐个删」）
    - 两边都有、同内容 → 删 src 那份；内容不同 → 两份都留，记冲突
    任何时刻每个文件至少有一份完整的。返回冲突路径清单。"""
    if not src.exists():
        return []
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        return []
    if src.is_file():
        if dst.is_file() and _same(src, dst):
            src.unlink()
            return []
        return [str(src)]
    if not dst.is_dir():
        return [str(src)]
    conflicts: list[str] = []
    for child in sorted(src.iterdir()):
        conflicts += _merge_move(child, dst / child.name)
    if not conflicts:
        src.rmdir()
    return conflicts


def trash_state(conn, item_id: str) -> dict[str, Any]:
    """一篇在生命周期里的位置——四个入口（delete / finish_pending / restore / purge）和回收站页共用，只读。
    phase: live（没屏蔽）/ deleting（pending）/ deleted（done、原位置干净）/ restoring（done、原位置是它自己的对象 = 恢复到一半）/
    stray（done、原位置有删除后写进来的东西）/ purged（done、回收站目录没了）/ missing（没这篇）"""
    tomb = conn.execute('SELECT * FROM tombstones WHERE item_id = ?', (item_id,)).fetchone()
    if tomb is None:
        return {'phase': 'live' if index_mod.get_object(conn, item_id) else 'missing'}
    obj = storage.object_dir(tomb['source'], tomb['source_id'])
    trash = _trash_path(tomb['trash_dir'])
    out = {'tomb': tomb, 'obj': obj, 'trash': trash, 'has_record': (trash / 'restore.json').exists(),
           'trash_exists': trash.exists(), 'obj_exists': obj.exists()}
    if tomb['state'] == 'pending':
        out['phase'] = 'deleting'
    elif not trash.exists():
        out['phase'] = 'purged' if not obj.exists() else 'stray'
    elif obj.exists():
        try:
            mine = storage.read_json(obj / 'meta.json').get('item_id') == item_id
        except (OSError, ValueError, AttributeError):
            mine = False
        out['phase'] = 'restoring' if mine else 'stray'
    else:
        out['phase'] = 'deleted'
    return out


def _leftovers(vault: Path, obj: Path, files: list[dict]) -> list[str]:
    """删除算「做完」的唯一判据：源对象目录和源笔记都不在了。"""
    left = [obj.relative_to(vault).as_posix()] if obj.exists() else []
    return left + [f['original'] for f in files if (vault / f['original']).exists()]


def delete_item(conn, item_id: str) -> dict[str, Any]:
    """删一篇进回收站（整段在这篇的单篇锁里：1025 第二波 PR④——和同样整段拿锁的 videos backfill、以及所有改 meta 的
    update_json 互斥；ingest 整段拿锁在 PR⑤。等不到（LockBusy）由 _one 报成这一条失败，原因给用户看）。顺序见 _delete_item。"""
    with storage.file_lock(storage.obj_lock_name(item_id), wait_s=30, owner="remove"):
        return _delete_item(conn, item_id)


def _delete_item(conn, item_id: str) -> dict[str, Any]:
    """删一篇进回收站。顺序（1024 p0-tomb）：
    ① 写 restore.json（续删时沿用上次那份，不重算——已挪走的文件不在原处了，重算会把它们从恢复清单里丢掉）
    ② 写屏蔽 state=pending（先 tombstones.jsonl 再 index.db）——从这一刻起同步不会再把它拉回来
    ③ 挪文件（已挪过的跳过）
    ④ 删 objects 行 + 屏蔽标 done 一起提交，再往 jsonl 追加一行 done
    半路崩了：屏蔽一直在（pending）；再删一次 / 恢复 / 下次跑 trash 命令时从断点接着做完（finish_pending）。
    """
    row = index_mod.get_object(conn, item_id)
    if row is None:
        tomb = conn.execute("SELECT * FROM tombstones WHERE item_id = ? AND state = 'pending'", (item_id,)).fetchone()
        if tomb is not None:
            # objects 行已经删掉（④ 提交过，或 index.db 重建过）：文件要是还在原处就收进回收站，再标完成
            return _finish_without_row(conn, dict(tomb))
        return {'item_id': item_id, 'status': 'missing'}
    from .render import sanitize_title
    vault = storage.vault_root()
    storage.ensure_writable(vault)
    obj = storage.object_dir(row['source'], row['source_id'])
    relative = f"{storage.trash_rel(vault)}/{row['source']}/{row['source_id']}"
    trash = _trash_path(relative)
    trash.mkdir(parents=True, exist_ok=True)
    pending = conn.execute("SELECT * FROM tombstones WHERE item_id = ? AND state = 'pending'", (item_id,)).fetchone()
    if pending is not None and (trash / 'restore.json').exists():
        saved_restore = storage.read_json(trash / 'restore.json')
        files, visible = saved_restore['files'], saved_restore['tables']['objects'][0]['visible_note']
        cover = pending['cover'] or ''
    else:
        meta = storage.read_json(obj / 'meta.json') if (obj / 'meta.json').exists() else {}
        visible = meta.get('visible_note') or row['visible_note']
        snapshot = {table: [dict(r) for r in conn.execute(
            f'SELECT * FROM {table} WHERE item_id = ?', (item_id,))]
            for table in ('objects', 'sources', 'relations')}
        snapshot['objects'][0]['visible_note'] = visible
        files = []
        candidates = [vault / visible] if visible else []
        # 1001（审计 render-8）：用户改过名 / 挪过位置的、以前同步冒出来的重复份，按 frontmatter 的 item_id 一起收进回收站
        from .render import find_visible_by_item_id
        seen = {p.resolve() for p in candidates}
        for extra in find_visible_by_item_id(item_id):
            if extra.resolve() not in seen:
                seen.add(extra.resolve())
                candidates.append(extra)
        # 旧版 ⭐ 会把可见笔记复制到 vault 根；副本机制已删，这里仍要清扫历史遗留副本
        # 1101：文件名规则 1031 改过（# ^ [ ] 换成 _），老副本是按旧规则起的名——两种都找
        t0 = meta.get('title') or row['title'] or '未命名收藏'
        for name in dict.fromkeys((sanitize_title(t0), sanitize_title(t0, legacy=True))):
            star = vault / f"{name}.md"
            if star.exists() and star not in candidates:
                text = star.read_text(encoding='utf-8')
                if item_id in text or row['source_id'] in text:
                    candidates.append(star)
        for n, file in enumerate(candidates):
            if file.exists():
                saved = f'notes/{n}-{file.name}'
                files.append({'original': file.relative_to(vault).as_posix(), 'saved': saved})
        cover = ''
        data = storage.archive_root(vault) / 'catalog-data.json'
        if data.exists():
            entry = next((x for x in storage.read_json(data).get('items', []) if x['id'] == item_id), {})
            cover = storage.rel_in_layout(entry.get('cover') or '', vault)
        original_prefix = obj.relative_to(vault).as_posix()
        if cover.startswith(original_prefix + '/'):
            cover = relative + '/object/' + cover[len(original_prefix) + 1:]
        storage.write_json(trash / 'restore.json', {'tables': snapshot, 'files': files})
    record = {'source': row['source'], 'source_id': row['source_id'], 'item_id': item_id, 'title': row['title'],
              'url': row['canonical_url'], 'cover': cover, 'trash_dir': relative,
              'deleted_at': pending['deleted_at'] if pending is not None else datetime.now(timezone.utc).isoformat()}
    if pending is None:
        index_mod.write_tombstone(conn, {**record, 'state': 'pending'})
    _move_or_pending(vault, obj, trash, files, row['source'], row['source_id'])
    _require_moved(vault, obj, files)   # 没挪干净不标 done（以前回收站有 object/ 就当挪完了）
    conn.execute('DELETE FROM objects WHERE item_id = ?', (item_id,))
    conn.execute("UPDATE tombstones SET state = 'done' WHERE item_id = ?", (item_id,))
    conn.commit()
    out = {'item_id': item_id, 'status': 'deleted', 'note': visible}
    try:
        index_mod.write_tombstone(conn, {**record, 'state': 'done'})
    except OSError as exc:
        # ④ 已提交：文件在回收站、objects 行已删，这篇确实删了；jsonl 最后一行还是 pending，下次 connect 对齐后续删补上 done
        from .errtext import errtext
        out['warning'] = f'收尾没记完（{errtext(exc)}），下次自动补'
        print(f'[remove] {item_id} {out["warning"]}', file=sys.stderr)
    # 1008（L6·B2）：删掉这篇 = 它名下没解决的问题一并标已解决（问题面板唯一的「真删除」）；永不抛异常
    from . import problems
    problems.resolve_item(item_id)
    return out


def _move_into_trash(vault: Path, obj: Path, trash: Path, files: list[dict], source: str = '', source_id: str = '') -> None:
    """③：已经挪过的跳过（续删时用）。
    1202 隐藏布局：附件不在对象目录里（在可见的 _attachments/），对象进回收站后把它们收回 object/ 里，
    回收站里永远是自带附件的完整一份（恢复 / 切布局都不用管它在哪）。"""
    conflicts: list[str] = []
    for file in files:
        conflicts += _merge_move(vault / file['original'], trash / file['saved'])
    conflicts += _merge_move(obj, trash / 'object')   # 回收站已有半份 → 逐文件补齐，不再「有 object/ 就跳过」
    if source and source_id and (trash / 'object').exists():
        storage.export_attachments(source, source_id, trash / 'object', vault=vault)
    if conflicts:
        raise TrashConflict(f'原位置和回收站各有一份内容不同的文件（{len(conflicts)} 个），两份都保留；这篇保持屏蔽，等你处理')


def _move_or_pending(vault, obj, trash, files, source, source_id) -> None:
    """屏蔽已写（删除意图已接受）之后挪文件；被占用 = 待完成，不是失败、也不是已删。"""
    from .errtext import errtext
    try:
        _move_into_trash(vault, obj, trash, files, source, source_id)
    except PermissionError as exc:
        raise TrashIncomplete(f'文件被占用（{errtext(exc)[:80]}），已屏蔽、不会再同步回来；占用解除后再点删除或打开回收站即可完成') from exc


def _require_moved(vault: Path, obj: Path, files: list[dict]) -> None:
    left = _leftovers(vault, obj, files)
    if left:
        raise TrashIncomplete(f'还有 {len(left)} 处没挪进回收站（可能被占用），已屏蔽、下次接着删')


def _finish_without_row(conn, tomb: dict) -> dict[str, Any]:
    """pending 屏蔽、objects 行已经没了：按 restore.json 把还留在原处的文件收进回收站，再标完成。"""
    vault = storage.vault_root()
    trash = _trash_path(tomb['trash_dir'])
    saved = storage.read_json(trash / 'restore.json') if (trash / 'restore.json').exists() else {'files': []}
    obj = storage.object_dir(tomb['source'], tomb['source_id'])
    _move_or_pending(vault, obj, trash, saved['files'], tomb['source'], tomb['source_id'])
    _require_moved(vault, obj, saved['files'])
    index_mod.write_tombstone(conn, {**tomb, 'state': 'done'})
    from . import problems
    problems.resolve_item(tomb['item_id'])
    return {'item_id': tomb['item_id'], 'status': 'deleted', 'note': None}


def finish_pending(conn, skip=()) -> list[dict]:
    """把上次半路崩掉的删除接着做完（幂等）；一条出错不影响别的，原因放进结果里。skip = 这次刚处理过的。"""
    ids = [r['item_id'] for r in conn.execute("SELECT item_id FROM tombstones WHERE state = 'pending'")
           if r['item_id'] not in skip]
    return [_one(delete_item, conn, i) for i in ids]


def restore_item(conn, item_id: str) -> dict:
    # 恢复也拿单篇锁（以前只有删除拿）：和后台写回、删除互斥
    with storage.file_lock(storage.obj_lock_name(item_id), wait_s=30, owner="restore"):
        return _restore_item(conn, item_id)


def _restore_item(conn, item_id: str) -> dict:
    row = conn.execute('SELECT * FROM tombstones WHERE item_id = ?', (item_id,)).fetchone()
    if not row:
        return {'item_id': item_id, 'status': 'missing'}
    if row['state'] == 'pending':
        delete_item(conn, item_id)  # 删到一半崩了：先把删除做完，文件全在回收站里再整份挪回去
        row = conn.execute('SELECT * FROM tombstones WHERE item_id = ?', (item_id,)).fetchone()
    trash = _trash_path(row['trash_dir'])
    if not trash.exists():
        return {'item_id': item_id, 'status': 'purged', 'error': '文件已彻底删除，无法恢复'}
    if not (trash / 'restore.json').exists():
        # 回收站目录还在、只是恢复记录没了——不能说「已彻底删除」
        return {'item_id': item_id, 'status': 'failed', 'code': '',
                'error': '恢复记录缺失（文件还在回收站里），没有恢复；请别点彻底删除，等修复'}
    snapshot = storage.read_json(trash / 'restore.json')
    vault = storage.vault_root()
    st = trash_state(conn, item_id)
    if st['phase'] == 'stray':
        raise TrashConflict('原位置有这篇删除之后写进来的文件，和回收站那份不是同一轮；两份都保留，未恢复')
    obj = st['obj']
    targets = [vault / f['original'] for f in snapshot['files']]
    # 可续做——原位置已经是它自己（上次恢复到一半）就逐文件补齐；笔记同内容算已挪，内容不同才是真冲突
    conflicts = _merge_move(trash / 'object', obj)
    if not (obj / 'meta.json').is_file():
        raise TrashIncomplete('缺少存档元数据，未恢复，仍保留回收站记录')
    storage.import_attachments(row['source'], row['source_id'], obj, vault=vault)   # 1202：隐藏布局下附件回到 _attachments/
    for file, target in zip(snapshot['files'], targets):
        conflicts += _merge_move(trash / file['saved'], target)
        if not target.is_file():
            raise TrashIncomplete('回收站中的笔记缺失，未完成恢复')
    if conflicts:
        raise TrashConflict(f'原位置已有内容不同的同名文件（{len(conflicts)} 个），两份都保留；这篇还在回收站，处理后再点恢复')
    for table in ('objects', 'sources', 'relations'):
        for record in snapshot['tables'][table]:
            record = {k: v for k, v in record.items() if k != 'id'}
            if table == 'objects' and record.get('object_dir'):
                record['object_dir'] = storage.rel_in_layout(record['object_dir'], vault)
            elif table == 'sources' and record.get('raw_dir'):
                record['raw_dir'] = storage.rel_in_layout(record['raw_dir'], vault)
            if table == 'relations':
                # 1024 之前的快照里可能带着重复行：走同一个去重插入，恢复回来不再变回多行
                index_mod.add_relation(conn, **record, commit=False)
                continue
            conn.execute(f"INSERT INTO {table} ({','.join(record)}) VALUES ({','.join('?' for _ in record)})", tuple(record.values()))
    # 解除屏蔽：jsonl 先记。崩在提交前 = 文件已回原处、索引没写上，跑一次 reindex 就补回来，不会被屏蔽卡住
    index_mod.clear_tombstone(conn, row, 'restore', commit=False)
    conn.commit()
    shutil.rmtree(trash)
    return {'item_id': item_id, 'status': 'restored', 'visible_note': snapshot['tables']['objects'][0]['visible_note']}


def purge_item(conn, item_id: str) -> dict:
    with storage.file_lock(storage.obj_lock_name(item_id), wait_s=30, owner="purge"):
        row = conn.execute('SELECT * FROM tombstones WHERE item_id = ?', (item_id,)).fetchone()
        if not row:
            return {'item_id': item_id, 'status': 'missing'}
        if row['state'] == 'pending':
            # 删到一半（对象目录还在 _archive）：先把删除做完再删回收站，不然对象留在原处，下次续删又冒回回收站（复审 tomb#2）。
            # 还是挪不动就抛，如实报「没删掉」
            delete_item(conn, item_id)
        st = trash_state(conn, item_id)
        if st['phase'] in ('restoring', 'stray'):
            # 原位置还有这篇的东西——不报 purged（不提前声称物理删除完成）
            why = '这篇恢复到一半（原位置已有它），请先点恢复' if st['phase'] == 'restoring' else \
                  '原位置还有这篇删除后写进来的文件，没有删；请先处理'
            return {'item_id': item_id, 'status': 'failed', 'code': '', 'error': why}
        if st['trash_exists']:
            shutil.rmtree(st['trash'])
    return {'item_id': item_id, 'status': 'purged'}


def forget_item(conn, item_id: str) -> dict:
    """1023：已彻底删除的记录「重新导入」前先去掉屏蔽记录；文件还在的（能恢复的）不走这里，要用恢复。"""
    row = conn.execute('SELECT * FROM tombstones WHERE item_id = ?', (item_id,)).fetchone()
    if not row:
        return {'item_id': item_id, 'status': 'missing'}
    if _trash_path(row['trash_dir']).exists():
        return {'item_id': item_id, 'status': 'failed', 'code': '', 'error': '文件还在回收站里，请用「恢复」'}
    index_mod.clear_tombstone(conn, row, 'forget')  # 1024：解除屏蔽也记进 tombstones.jsonl，重建 index.db 不会又屏蔽回去
    # tombstones 表的列叫 url（以前读 canonical_url，真库上每次都抛 IndexError，重新导入一直失败）
    return {'item_id': item_id, 'status': 'forgotten', 'url': row['url']}


TRASH_SCRIPT_NAME = 'trash-page.js'


def publish_trash(vault=None):
    vault = vault or storage.vault_root()
    conn = index_mod.connect(storage.archive_root(vault) / 'index.db')
    try:
        items = [dict(r) for r in conn.execute('SELECT * FROM tombstones ORDER BY deleted_at DESC')]
    finally:
        conn.close()
    for item in items:
        # 1202：记录里的路径是写入时的布局，给页面的一律换成当前布局（封面走 getResourcePath）
        item['trash_dir'] = storage.rel_in_layout(item.get('trash_dir') or '', vault)
        if item.get('cover'):
            item['cover'] = storage.rel_in_layout(item['cover'], vault)
        item['restorable'] = (vault / item['trash_dir'] / 'restore.json').exists()
        item['has_files'] = (vault / item['trash_dir']).exists()
        item['record_missing'] = item['has_files'] and not item['restorable']   # 页面别只剩「彻底删除」
    from .catalog import _write_if_changed  # 1023：内容没变不写，不让 Dataview 重画
    _write_if_changed(storage.archive_root(vault) / 'trash-data.json', json.dumps({'items': items}, ensure_ascii=False, indent=2) + '\n')
    script = (Path(__file__).parent / 'assets/trash-view.js').read_text(encoding='utf-8')
    # 第 3 批：页头带 lb-page: trash，用户改了名也按标记找回那一份重写（不再按固定名另冒一份「回收站.md」）
    # 批次 D · C16：和目录页同一套前导（lb-page-lib 在前面：host、样式挂 head、提示 / 确认 / busy、手机只读）；
    # 标题和说明挪进页面脚本里画（cssclasses 让外框隐形规则只作用在这一页）
    # 1102：脚本不再整段烤进 md，和目录页一样存 _archive/trash-page.js、md 里只放 ```lb-page 块（catalog._page_bootstrap）
    from .catalog import _PAGE_LIB, _page_bootstrap, library_pages
    _write_if_changed(storage.archive_root(vault) / TRASH_SCRIPT_NAME, _PAGE_LIB + '\n' + script + '\n')
    page = library_pages(vault)['trash']
    _write_if_changed(vault / page, '---\nlb-page: trash\ncssclasses: [lb-trashpage]\n---\n\n' + _page_bootstrap(TRASH_SCRIPT_NAME) + '\n')


def _one(action, conn, item_id: str) -> dict[str, Any]:
    """CONVENTIONS §1.3：逐条单独 try，一条抛错不吞掉其余结果；失败那条带一句能给用户看的原因。"""
    try:
        return action(conn, item_id)
    except Exception as exc:  # noqa: BLE001 - 逐条兜底，原因交给页面
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        reason = (str(exc) or type(exc).__name__)[:200]
        if isinstance(exc, PermissionError):
            reason = '文件被占用或没有权限：' + reason
        elif isinstance(exc, storage.LockBusy):
            reason = '这篇正在被别的任务写入，稍后再试'       # 锁名 / 持有者是内部 id，不给用户看
        elif isinstance(exc, (TrashIncomplete, TrashConflict)):
            return {'item_id': item_id, 'status': 'pending' if isinstance(exc, TrashIncomplete) else 'conflict',
                    'code': '', 'error': reason}   # 如实报「待完成 / 冲突」，不是 deleted
        # 用户自己点的操作：原因当场给用户看，不进问题记录，故障码留空
        return {'item_id': item_id, 'status': 'failed', 'code': '', 'error': reason}


def _summary(outcome: dict, verb: str, ok_status: str) -> dict:
    results = outcome['results']
    done = sum(r['status'] == ok_status for r in results)
    bad = [r for r in results if r['status'] != ok_status]
    outcome['ok'] = not bad
    outcome['code'] = '' if not bad else (bad[0].get('code') or '')
    if not bad:
        outcome['message'] = f'已{verb} {done} 篇'
    else:
        why = bad[0].get('error') or ('不在库里' if bad[0]['status'] == 'missing' else bad[0]['status'])
        outcome['message'] = (f'已{verb} {done} 篇；' if done else '') + f'{len(bad)} 篇没{verb}掉：{why}'
    for r in bad:
        if r['status'] == 'missing':
            r.setdefault('error', '库里没有这一篇（可能已经删过）')
    return outcome


def delete_items(item_ids: list[str]) -> dict[str, Any]:
    conn = index_mod.connect()
    try:
        results = [_one(delete_item, conn, i) for i in item_ids]
        leftover = finish_pending(conn, skip=item_ids)
    finally:
        conn.close()
    outcome = _summary({'deleted': sum(r['status'] == 'deleted' for r in results), 'results': results}, '删', 'deleted')
    return _report_unfinished(outcome, leftover)


def _report_unfinished(outcome: dict, leftover: list[dict]) -> dict:
    """以前半路崩掉的删除这次顺带做完；还没做完的照实说（它们一直被屏蔽着，不会被同步拉回来）。
    顺带做完的放进 finished：目录快速更新要连它们一起摘（Codex 1025）。"""
    finished = [r for r in leftover if r['status'] == 'deleted']
    if finished:
        outcome['finished'] = finished
    bad = [r for r in leftover if r['status'] != 'deleted']
    if bad:
        outcome['unfinished'] = bad
        outcome['message'] = outcome.get('message', '') + f'；另有 {len(bad)} 篇上次没删完，还在屏蔽中：{bad[0].get("error") or bad[0]["status"]}'
        print('上次没删完：' + outcome['message'], file=sys.stderr)
    return outcome


def run(args) -> int:
    outcome = {'results': []}
    try:
        if args.command == 'delete':
            outcome = delete_items(args.item_ids)
        else:
            conn = index_mod.connect()
            try:
                ids = args.item_ids
                if args.action == 'empty':
                    ids = [r['item_id'] for r in conn.execute('SELECT item_id FROM tombstones')]
                action, ok_status, verb = {
                    'restore': (restore_item, 'restored', '恢复'),
                    'forget': (forget_item, 'forgotten', '解除屏蔽'),
                }.get(args.action, (purge_item, 'purged', '彻底删除'))
                outcome = _summary({'results': [_one(action, conn, i) for i in ids]}, verb, ok_status)
                _report_unfinished(outcome, finish_pending(conn, skip=ids))
            finally:
                conn.close()
    finally:
        # 前面几条可能已经进了回收站：不管后面怎样都重建目录，页面才和磁盘一致
        try:
            from . import catalog
            done = [r.get('item_id') for r in (outcome.get('results') or []) + (outcome.get('finished') or [])
                    if r.get('status') == 'deleted']
            if args.command == 'delete' and outcome.get('ok') and catalog.drop_items(done):
                publish_trash()  # 1019：删除只摘目录数据里这几篇 + 刷回收站，不整份重建（快十几秒）
            else:
                catalog.build()
        except Exception as exc:  # noqa: BLE001
            outcome['catalog_error'] = (str(exc) or type(exc).__name__)[:200]
            print('目录没重建上：' + outcome['catalog_error'], file=sys.stderr)
    dump_json(outcome)
    return EXIT_OK if outcome.get('ok') else EXIT_ERROR
