// 1221 GPT 审查找到的几条，各留一个最小回归：收藏和发弹幕共用一把锁；装到一半 / 新库 / 连点的判断
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const P = path.join(__dirname, '..', 'obsidian-plugins', 'link-brain-actions');
const DM = require(path.join(P, 'danmaku.js'));
const tick = (ms = 0) => new Promise(r => setTimeout(r, ms));

(async () => {
  // ① 收藏（后台整份读改写）进行中，弹幕排在它后面写，两边都不丢
  {
    const app = {}, file = '._archive/bilibili/BV1aa/notes.json';
    let disk = JSON.stringify({ starred: false, annotations: [] });
    const adapter = { exists: async () => true, read: async () => disk, write: async (_p, t) => { disk = t; } };
    const star = DM.withNotesLocks(app, ['bili-BV1aa'], async () => {
      const d = JSON.parse(disk); await tick(30); d.starred = true; disk = JSON.stringify(d);
    });
    const send = DM.appendNoteDanmaku({ adapter, plugin: { app, settings: {} }, notesPath: file, itemKey: 'bili-BV1aa', text: '合成弹幕', videoT: 1 });
    await Promise.all([star, send]);
    const d = JSON.parse(disk);
    assert.equal(d.starred, true, '收藏还在'); assert.equal(d.annotations.length, 1, '弹幕还在');
  }
  // ② 两次批量收藏的篇目交叉，不互相等死；里面出错也放锁
  {
    const app = {}, log = [];
    const a = DM.withNotesLocks(app, ['xhs-1', 'xhs-2'], async () => { await tick(5); log.push('a'); });
    const b = DM.withNotesLocks(app, ['xhs-2', 'xhs-1'], async () => { log.push('b'); throw new Error('x'); }).catch(() => {});
    const c = DM.withNotesLocks(app, ['xhs-1'], async () => { log.push('c'); });
    await Promise.race([Promise.all([a, b, c]), tick(1000).then(() => { throw new Error('锁没放'); })]);
    assert.deepEqual(log, ['a', 'b', 'c']);
  }
  console.log('PASS review 1221: star and danmaku share the notes lock; crossed batches do not deadlock; a failure releases the lock');
})().catch(e => { console.error(e); process.exit(1); });
