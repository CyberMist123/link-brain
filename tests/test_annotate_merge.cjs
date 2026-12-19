// 1001 审计 ingest/note-9、ui/ui-6：批注块两处同时开着（两个窗格 / 手机经 WebDAV 同步回来）不互相冲掉；
// notes.json 读坏了不当空、另存 .corrupt、暂停保存。直接跑生产那份 assets/annotate-view.js（和 bootstrap 一样用 AsyncFunction 起）。
const fs = require('fs');
const path = require('path');
const assert = require('assert/strict');

const code = fs.readFileSync(path.join(__dirname, '..', 'link_brain', 'assets', 'annotate-view.js'), 'utf8');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

function el(tag, cls = '', text = '') {
  const e = {
    tag, cls, text, children: [], style: {}, value: '', placeholder: '', disabled: false, parent: null,
    classList: { add(c) { e.cls += ' ' + c; }, toggle() {} },
    createEl(t, o = {}) { const c = el(t, o.cls || '', o.text || ''); c.parent = e; e.children.push(c); return c; },
    setText(t) { e.text = t; }, empty() { e.children = []; }, closest() { return null; },
    all(sel) {
      const want = sel.replace(/^\./, ''); const out = [];
      (function walk(n) { for (const c of n.children) { if (c.cls.split(/\s+/).includes(want)) out.push(c); walk(c); } })(e);
      return out;
    },
    querySelector(sel) { return e.all(sel)[0] || null; }, querySelectorAll(sel) { return e.all(sel); },
    appendChild(c) { e.children.push(c); }, remove() {}, focus() {}, setSelectionRange() {},
  };
  return e;
}

const disk = new Map();
const adapter = {
  async exists(p) { return disk.has(p); },
  async read(p) { if (!disk.has(p)) throw new Error('ENOENT ' + p); return disk.get(p); },
  async write(p, s) { disk.set(p, s); },
};
const notices = [];
globalThis.Notice = class { constructor(m) { notices.push(m); } };
const NOTE = '_archive/xiaohongshu/n1/notes.json';
const app = { vault: { adapter }, plugins: { plugins: {} }, workspace: { on() { return {}; } } };

async function openView() {
  const dv = { container: el('div'), component: { registerEvent() {} } };
  await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv, app, 'xhs-n1', NOTE);
  const ta = dv.container.querySelector('.lba-annot-input');
  return {
    dv, ta,
    async write(text) { ta.value = text; await ta.onblur(); },
    async del(text) {
      const item = dv.container.all('.lba-annot-item').find(i => i.querySelector('.lba-annot-text').text === text);
      assert.ok(item, '界面上应有这条：' + text);
      await item.querySelector('.lba-del').onclick({ stopPropagation() {} });
    },
    texts() { return dv.container.all('.lba-annot-text').map(x => x.text); },
  };
}
const onDisk = () => JSON.parse(disk.get(NOTE));
const diskTexts = () => onDisk().annotations.map(a => a.text);

(async () => {
  // ---- 两个视图同时开着：各写各的，谁也不吞谁 ----
  disk.set(NOTE, JSON.stringify({ starred: false, annotations: [{ ts: '2026-09-01T00:00:00Z', text: '旧的' }] }));
  const A = await openView();
  const B = await openView();
  await A.write('A 写的');
  await B.write('B 写的');
  assert.deepEqual(diskTexts(), ['旧的', 'A 写的', 'B 写的']);
  assert.ok(onDisk().annotations.slice(1).every(a => a.id), '新批注带 id');
  assert.deepEqual(B.texts(), ['旧的', 'A 写的', 'B 写的'], 'B 保存后把 A 那条也显示出来');

  // B 删掉老批注；A 还是旧视图（内存里有「旧的」），它再写一条不能把删掉的复活
  await B.del('旧的');
  assert.deepEqual(diskTexts(), ['A 写的', 'B 写的']);
  assert.ok(onDisk().deleted.length === 1, '删除记墓碑');
  await A.write('A 第二条');
  assert.deepEqual(diskTexts(), ['A 写的', 'B 写的', 'A 第二条']);

  // 手机经 WebDAV 同步回来一条 + Python 点了 ⭐：电脑上那个一直开着的视图打个草稿也不冲掉
  const phone = onDisk();
  phone.annotations.push({ id: 'aphone1', ts: '2099-01-01T00:00:00Z', text: '手机写的' });
  phone.starred = true;
  disk.set(NOTE, JSON.stringify(phone));
  A.ta.value = '还没写完';
  await A.ta.oninput();
  await new Promise(r => setTimeout(r, 650));  // 草稿 500ms 防抖
  assert.deepEqual(diskTexts(), ['A 写的', 'B 写的', 'A 第二条', '手机写的']);
  assert.equal(onDisk().starred, true);
  assert.equal(onDisk().draft, '还没写完');

  // ---- B1 回归：左栏批注改草稿 + 删老批注 与 全屏弹幕 appendNoteDanmaku 双向先后入锁交错写盘，都不丢数据 ----
  {
    const DM = require(path.join(__dirname, '..', 'obsidian-plugins', 'link-brain-actions', 'danmaku.js'));
    const BILI_NOTE = '_archive/bilibili/BV1race/notes.json';
    for (const dir of ['sidebar-first', 'fullscreen-first']) {
      disk.set(BILI_NOTE, JSON.stringify({
        starred: true,
        draft: 'old',
        annotations: [{ id: 'a0', ts: '2026-10-01T00:00:00Z', text: '要删的原批注' }],
      }));
      const dv = { container: el('div'), component: { registerEvent() {} } };
      await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv, app, 'bili-BV1race', BILI_NOTE);
      const ta = dv.container.querySelector('.lba-annot-input');
      ta.value = 'new-draft';
      ta.oninput();
      const delBtn = dv.container.all('.lba-annot-item')[0].querySelector('.lba-del');
      const runFs = () => DM.appendNoteDanmaku({
        adapter,
        app,
        plugin: { app, settings: { nickname: '她' } },
        notesPath: BILI_NOTE,
        itemKey: 'bili-BV1race',
        text: '全屏并发新弹幕',
        videoT: 42.5,
      });
      const jobs = dir === 'sidebar-first'
        ? [delBtn.onclick({ stopPropagation() {} }), runFs()]
        : [runFs(), delBtn.onclick({ stopPropagation() {} })];
      await Promise.all(jobs);
      const merged = JSON.parse(disk.get(BILI_NOTE));
      assert.equal(merged.starred, true, dir + '：保留 starred');
      assert.equal(merged.draft, 'new-draft', dir + '：新草稿不回退成 old');
      assert.ok(Array.isArray(merged.deleted) && merged.deleted.includes('a0'), dir + '：删除墓碑不丢');
      assert.deepEqual(merged.annotations.map(a => a.text), ['全屏并发新弹幕'], dir + '：删掉的不复活、全屏新弹幕不丢');
    }

    // B2 回归：左栏草稿自动保存正在 await write 挂起时，全屏发 DM 且左栏正式提交 submitted → 放行后 submitted 与 DM 都保留，旧草稿清空
    const B2_NOTE = '_archive/bilibili/BV1b2/notes.json';
    disk.set(B2_NOTE, JSON.stringify({ starred: true, highlights: [{ text: 'h' }], annotations: [] }));
    const dv2 = { container: el('div'), component: { registerEvent() {} } };
    await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv2, app, 'bili-BV1b2', B2_NOTE);
    const ta2 = dv2.container.querySelector('.lba-annot-input');
    let releaseDraftWrite = null;
    const origWrite = adapter.write;
    let blockFirst = true;
    adapter.write = async (p, s) => {
      if (p === B2_NOTE && blockFirst) {
        blockFirst = false;
        await new Promise(r => { releaseDraftWrite = r; });
      }
      return origWrite(p, s);
    };
    ta2.value = 'draft';
    ta2.oninput();
    await new Promise(r => setTimeout(r, 380)); // 触发草稿自动保存并挂在 adapter.write 上
    assert.ok(releaseDraftWrite, '第一次草稿保存已进入 write');
    const pDm = DM.appendNoteDanmaku({
      adapter, app, plugin: { app, settings: { nickname: '她' } },
      notesPath: B2_NOTE, itemKey: 'bili-BV1b2', text: 'DM', videoT: 10,
    });
    ta2.value = 'submitted';
    const pCommit = ta2.onblur();
    releaseDraftWrite();
    await Promise.all([pDm, pCommit]);
    await new Promise(r => setTimeout(r, 30));
    adapter.write = origWrite;
    const b2Doc = JSON.parse(disk.get(B2_NOTE));
    assert.equal(b2Doc.starred, true);
    assert.equal(b2Doc.draft, '', '正式提交后旧草稿必须清空');
    assert.deepEqual(b2Doc.annotations.map(a => a.text).sort(), ['DM', 'submitted'], '全屏弹幕与左栏正式提交均不丢失');

    // M8 回归：合法 JSON 但 annotations / deleted 结构异常时，左栏同样另存 .corrupt 并暂停保存，绝不覆盖异常数据
    const M8_NOTE = '_archive/bilibili/BV1m8/notes.json';
    const badSchema = JSON.stringify({ annotations: { a: { text: 'precious' } }, deleted: 'a' });
    disk.set(M8_NOTE, badSchema);
    const dv3 = { container: el('div'), component: { registerEvent() {} } };
    await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv3, app, 'bili-BV1m8', M8_NOTE);
    const ta3 = dv3.container.querySelector('.lba-annot-input');
    assert.equal(ta3.disabled, true, '异常字段结构触发暂停保存');
    assert.equal(disk.get(M8_NOTE + '.corrupt'), badSchema, '原异常结构另存 .corrupt');
    ta3.value = '试图覆盖';
    await ta3.onblur();
    assert.equal(disk.get(M8_NOTE), badSchema, '原文件保持不动');

    // B3 回归：全屏弹幕在草稿写盘前合并入 base，紧接着左栏正式提交失败（disk full）再重试 → 已保存的全屏弹幕绝不被打删除墓碑
    const B3_NOTE = '_archive/bilibili/BV1b3/notes.json';
    disk.set(B3_NOTE, JSON.stringify({ starred: true, highlights: [{ text: 'h' }], annotations: [] }));
    const dv4 = { container: el('div'), component: { registerEvent() {} } };
    await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv4, app, 'bili-BV1b3', B3_NOTE);
    const ta4 = dv4.container.querySelector('.lba-annot-input');
    const origWrite4 = adapter.write;
    let step4 = 0, releaseDm = null, releaseDraft = null;
    adapter.write = async (p, s) => {
      if (p !== B3_NOTE) return origWrite4(p, s);
      step4++;
      if (step4 === 1) { await new Promise(r => { releaseDm = r; }); return origWrite4(p, s); }
      if (step4 === 2) { await new Promise(r => { releaseDraft = r; }); return origWrite4(p, s); }
      if (step4 === 3) { throw new Error('disk full'); }
      return origWrite4(p, s);
    };
    ta4.value = 'draft-before';
    ta4.oninput();
    const pDm4 = DM.appendNoteDanmaku({
      adapter, app, plugin: { app, settings: { nickname: '她' } },
      notesPath: B3_NOTE, itemKey: 'bili-BV1b3', text: 'DM', videoT: 15,
    });
    await new Promise(r => setTimeout(r, 380)); // 草稿保存进入锁等待
    releaseDm();
    await pDm4;
    await new Promise(r => setTimeout(r, 20));  // 草稿保存拿到锁并挂在 step4===2 write
    ta4.value = 'submitted';
    const pFailCommit = ta4.onblur();           // 排队等待草稿完成后进入 step4===3 报错
    releaseDraft();
    await pFailCommit;
    // 磁盘恢复，再次提交 submitted
    adapter.write = origWrite4;
    await ta4.onblur();
    const b3Doc = JSON.parse(disk.get(B3_NOTE));
    assert.deepEqual(b3Doc.annotations.map(a => a.text).sort(), ['DM', 'submitted'], 'B3：重试后 DM 与 submitted 均完好存在');
    assert.ok(!b3Doc.deleted || b3Doc.deleted.length === 0, 'B3：绝不给 DM 错误生成删除墓碑');

    // M10 回归：左栏 Ctrl+Enter 提交期间继续输入第二条，第一条写完后绝不清空第二条及其后续草稿
    const M10_NOTE = '_archive/bilibili/BV1m10/notes.json';
    disk.set(M10_NOTE, JSON.stringify({ starred: false, annotations: [] }));
    const dv5 = { container: el('div'), component: { registerEvent() {} } };
    await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv5, app, 'bili-BV1m10', M10_NOTE);
    const ta5 = dv5.container.querySelector('.lba-annot-input');
    let releaseFirst = null, blockM10 = true;
    adapter.write = async (p, s) => {
      if (p === M10_NOTE && blockM10) {
        blockM10 = false;
        await new Promise(r => { releaseFirst = r; });
      }
      return origWrite4(p, s);
    };
    ta5.value = 'first';
    ta5.onkeydown({ ctrlKey: true, key: 'Enter', preventDefault() {} });
    assert.equal(ta5.value, '', 'Ctrl+Enter 提交瞬间腾空输入框，接着打字不会粘着 first');
    await new Promise(r => setTimeout(r, 20));
    ta5.value += 'second'; // 模拟用户在腾空后的输入框直接继续敲字
    ta5.oninput();
    releaseFirst();
    await new Promise(r => setTimeout(r, 450));
    adapter.write = origWrite4;
    const m10Doc = JSON.parse(disk.get(M10_NOTE));
    assert.equal(ta5.value, 'second', 'M10：输入框里的第二条不消失且不残留 first');
    assert.equal(m10Doc.draft, 'second', 'M10：第二条草稿正常落盘');
    assert.deepEqual(m10Doc.annotations.map(a => a.text), ['first'], 'M10：第一条正式落盘');

    // Major 回归：Ctrl+Enter 提交挂起期间紧跟失焦（点视频或其他区域），绝不把同一条重复提交成两条
    const DUP_NOTE = '_archive/bilibili/BV1dup/notes.json';
    disk.set(DUP_NOTE, JSON.stringify({ starred: false, annotations: [] }));
    const dv6 = { container: el('div'), component: { registerEvent() {} } };
    await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv6, app, 'bili-BV1dup', DUP_NOTE);
    const ta6 = dv6.container.querySelector('.lba-annot-input');
    let releaseDup = null, blockDup = true;
    adapter.write = async (p, s) => {
      if (p === DUP_NOTE && blockDup) {
        blockDup = false;
        await new Promise(r => { releaseDup = r; });
      }
      return origWrite4(p, s);
    };
    ta6.value = 'only-once';
    ta6.onkeydown({ ctrlKey: true, key: 'Enter', preventDefault() {} });
    await new Promise(r => setTimeout(r, 15));
    const pBlur = ta6.onblur(); // 写盘返回前失焦
    releaseDup();
    await pBlur;
    await new Promise(r => setTimeout(r, 30));
    adapter.write = origWrite4;
    const dupDoc = JSON.parse(disk.get(DUP_NOTE));
    assert.deepEqual(dupDoc.annotations.map(a => a.text), ['only-once'], 'Ctrl+Enter 后紧跟失焦只落盘 1 条，绝不重复提交');

    // 第五轮回归：第一条 Ctrl+Enter 写盘挂起期间连续提交第二条 Ctrl+Enter，第一条失败、第二条成功 → 第一条回填到输入框不丢失
    const R5_NOTE = '_archive/bilibili/BV1r5/notes.json';
    disk.set(R5_NOTE, JSON.stringify({ starred: false, annotations: [] }));
    const dv7 = { container: el('div'), component: { registerEvent() {} } };
    await new AsyncFunction('dv', 'app', 'itemId', 'notePath', code)(dv7, app, 'bili-BV1r5', R5_NOTE);
    const ta7 = dv7.container.querySelector('.lba-annot-input');
    let rejectFirstR5 = null, r5Count = 0;
    adapter.write = async (p, s) => {
      if (p === R5_NOTE && ++r5Count === 1) {
        await new Promise((_, rej) => { rejectFirstR5 = rej; });
      }
      return origWrite4(p, s);
    };
    ta7.value = 'first';
    const pFirst = commitViaKey(ta7);
    await new Promise(r => setTimeout(r, 15));
    ta7.value = 'second';
    ta7.oninput();
    const pSecond = commitViaKey(ta7);
    rejectFirstR5(new Error('disk full'));
    await Promise.all([pFirst, pSecond]);
    await new Promise(r => setTimeout(r, 30));
    adapter.write = origWrite4;
    const r5Doc = JSON.parse(disk.get(R5_NOTE));
    assert.deepEqual(r5Doc.annotations.map(a => a.text), ['second'], '第二条正常落盘');
    assert.equal(ta7.value, 'first', '失败的第一条回填回空输入框，不因 inputSeq 变化而漏恢复');
    function commitViaKey(t) { t.onkeydown({ ctrlKey: true, key: 'Enter', preventDefault() {} }); return new Promise(r => setTimeout(r, 40)); }
  }

  // ---- notes.json 读坏了：不当空、另存 .corrupt、暂停保存 ----
  const broken = '{"starred": false, "annotations": [{"ts": "2026-09-0';
  disk.set(NOTE, broken);
  notices.length = 0;
  const C = await openView();
  assert.equal(disk.get(NOTE + '.corrupt'), broken, '原文件另存 .corrupt');
  assert.ok(notices.some(m => m.includes('corrupt')), '提示用户');
  assert.equal(C.ta.disabled, true);
  await C.write('不该被存');
  assert.equal(disk.get(NOTE), broken, '读坏期间绝不拿空数据盖回去');

  console.log('PASS annotate merge: 两视图并集合并、删除墓碑不复活、保留手机/⭐、坏文件另存 .corrupt 且暂停保存');
})().catch(e => { console.error(e); process.exitCode = 1; });
