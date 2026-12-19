// 1217 GPT 全天六审三处低优先级：
//   #1 元数据监听：宿主没 registerEvent 不抛 ReferenceError；读 catalog-data.json 时关页不留监听
//   #2 同步进度定时器：读 index-data.json 时关页，之后的 paintSyncProg 不再起定时器
//   #3 弹出窗口：菜单建在页面自己的文档上，外部点击、Esc、退出多选的焦点也认这个文档
//      （同步记录小浮层同样改了，但它只在手机上出，手机没有弹出窗口，这里不测）
'use strict';
const assert = require('node:assert/strict');
const { tick, item, catalogData, code, DATA, ev } = require('./_fake_l1.cjs');
const { makeDom, makeApp, dataviewBlock } = require('./_fakedom.cjs');

const plug = ({ settings = {}, ...rest } = {}) => ({ openLibraryPage() {}, openAttachments() {}, ...rest, settings: { hiddenCats: [], ...settings } });
// 假 metadataCache 补上 on / offref，数着还挂着几条
function withMetaEvents(app) {
  const live = new Set();
  app.metadataCache.on = (name, fn) => { const ref = { name, fn, e: app.metadataCache }; live.add(ref); return ref; };
  app.metadataCache.offref = ref => { live.delete(ref); };
  return live;
}
// 读某个文件时挂住：返回 { hit(), go() }
function gateRead(app, re) {
  const read = app.vault.adapter.read.bind(app.vault.adapter);
  let go, hit = false; const gate = new Promise(r => { go = r; });
  app.vault.adapter.read = async f => { if (!hit && re.test(f)) { hit = true; await gate; app.vault.adapter.read = read; } return read(f); };
  return { hit: () => hit, go: () => go() };
}
// 暂存着的目录真拆掉（并从暂存表里拿走，免得下一份同文档的目录把它接回来）
const dropPark = () => { const P = globalThis.__lbPark || {}; for (const k of Object.keys(P)) { try { P[k].drop(); } catch {} delete P[k]; } };
const files = items => ({ [DATA]: JSON.stringify(catalogData(items)), '_archive/sync-status.json': '{}', '_archive/index-data.json': '{}' });

(async () => {
  const items = [item('xhs-a', '一篇'), item('xhs-b', '两篇')];

  // #1a：宿主组件没有 registerEvent（metadataCache.on 在）→ 目录照常画出来，不抛 ReferenceError
  {
    delete globalThis.__lbState; delete globalThis.__lbListeners;
    const dom = makeDom();
    const { app } = makeApp({ files: files(items), plugin: plug() });
    const live = withMetaEvents(app);
    const A = dataviewBlock({ dom, app, code: code() });
    delete A.component.registerEvent;
    await A.run(); await tick(5);
    assert.equal(A.section.querySelectorAll('.lbc-card').length, 2, '#1a：没 registerEvent 也画出目录');
    assert.equal(live.size, 1, '元数据监听挂上了');
    A.detach(); await tick(0);
    assert.equal(live.size, 1, '画完再关 = 暂存：监听留着（回来接着用）');
    dropPark(); await tick(0);
    assert.equal(live.size, 0, '#1a：真拆时摘掉');
  }

  // #1b：读 catalog-data.json 时关页、之后放行 → 不多出一条没人摘的元数据监听
  {
    delete globalThis.__lbState; delete globalThis.__lbListeners;
    const dom = makeDom();
    const { app } = makeApp({ files: files(items), plugin: plug() });
    const live = withMetaEvents(app);
    const g = gateRead(app, /catalog-data\.json$/);
    const A = dataviewBlock({ dom, app, code: code() });
    const p = A.run();
    for (let i = 0; i < 20 && !g.hit(); i++) await tick(1);
    assert.ok(g.hit(), '卡在读 catalog-data.json');
    A.detach();
    g.go(); await p; await tick(10);
    assert.equal(live.size, 0, '#1b：加载中关页，元数据监听不残留');
  }

  // #2：开着同步进度、读 index-data.json 时关页 → 恢复后不再起同步进度定时器
  {
    delete globalThis.__lbState; delete globalThis.__lbListeners;
    const dom = makeDom();
    const timers = new Map(); let seq = 0;
    const setInterval_ = (fn, ms) => { const id = ++seq; timers.set(id, { fn, ms, h: setInterval(() => {}, 1 << 30) }); return id; };
    const clearInterval_ = id => { const t = timers.get(id); if (t) { clearInterval(t.h); timers.delete(id); } };
    const plugin = plug({ settings: { devSyncLog: true }, syncProgressView: () => ({ running: true, tip: '同步中' }), renderSyncProgress(el) { el.hidden = false; } });
    const { app } = makeApp({ files: files(items), plugin });
    const progTimers = () => [...timers.values()].filter(t => t.fn && t.fn.name === 'paintSyncProg');
    // 先确认正常开着时确实会起这个定时器（不然下面「没有」不说明问题）
    {
      const B = dataviewBlock({ dom, app, code: code(), params: { setInterval: setInterval_, clearInterval: clearInterval_ } });
      await B.run(); await tick(10);
      assert.equal(progTimers().length, 1, '正常打开：同步进度定时器在跑');
      B.detach(); dropPark(); await tick(0);
      assert.equal(progTimers().length, 0, '真拆：清掉');
    }
    delete globalThis.__lbState; delete globalThis.__lbListeners;
    const g = gateRead(app, /index-data\.json$/);
    const A = dataviewBlock({ dom, app, code: code(), params: { setInterval: setInterval_, clearInterval: clearInterval_ } });
    const p = A.run();
    for (let i = 0; i < 40 && !g.hit(); i++) await tick(1);
    assert.ok(g.hit(), '卡在读 index-data.json');
    A.detach();
    g.go(); await p; await tick(20);
    assert.equal(progTimers().length, 0, '#2：加载中关页，同步进度定时器没被重新建起来');
    for (const id of [...timers.keys()]) clearInterval_(id);
  }

  // #3：弹出窗口——全局 document 是主窗口的，页面在弹出窗口的文档里
  {
    delete globalThis.__lbState; delete globalThis.__lbListeners;
    const main = makeDom(), pop = makeDom();
    const M = main.document, P = pop.document;
    // 全局 document：body / 查询 / 监听 / 焦点都是主窗口的；建元素照常（真浏览器里会被收养进弹出窗口）
    const MAIN_KEYS = new Set(['body', 'querySelector', 'querySelectorAll', 'addEventListener', 'removeEventListener', 'activeElement', 'listeners']);
    const globalDoc = new Proxy(P, { get(t, k) { if (MAIN_KEYS.has(k)) { const v = M[k]; return typeof v === 'function' ? v.bind(M) : v; } const v = t[k]; return typeof v === 'function' ? v.bind(t) : v; } });
    const { app } = makeApp({ files: files(items), plugin: plug() });
    const A = dataviewBlock({ dom: pop, app, code: code(), params: { document: globalDoc } });
    await A.run(); await tick(5);
    A.activate();
    const wrap = A.section.querySelector('.lbc-wrap');
    assert.equal(wrap.ownerDocument, P, '页面在弹出窗口的文档里');
    const docClick = (D, target) => { for (const f of [...(D.listeners?.click || [])]) f({ target, preventDefault() {}, stopPropagation() {} }); };
    const esc = D => { for (const f of [...(D.listeners?.keydown || [])]) f({ key: 'Escape', target: D.body, preventDefault() {}, stopPropagation() {} }); };

    // 时间菜单：建在弹出窗口、点外面关
    A.section.querySelector('.lbc-time').onclick(ev()); await tick(5);
    assert.ok(P.body.querySelector('.lbc-menu'), '#3：菜单建在弹出窗口的文档里');
    assert.ok(!M.body.querySelector('.lbc-menu'), '#3：主窗口里没有菜单');
    docClick(P, P.body); await tick(0);
    assert.ok(!P.body.querySelector('.lbc-menu'), '#3：在弹出窗口里点菜单外面就关');
    // 再开一次：弹出窗口里按 Esc 先关菜单
    A.section.querySelector('.lbc-time').onclick(ev()); await tick(5);
    assert.ok(P.body.querySelector('.lbc-menu'));
    esc(P); await tick(0);
    assert.ok(!P.body.querySelector('.lbc-menu'), '#3：Esc 查得到、关得掉弹出窗口里的菜单');

    // 退出多选：焦点在弹出窗口文档里的选中按钮上 → Esc 退出多选后拿走
    const card = A.section.querySelectorAll('.lbc-card').find(c => c._lbItem.id === 'xhs-a');
    const ck = card.querySelector('.lbc-check');
    ck.focus();
    ck.onclick({ detail: 0, preventDefault() {}, stopPropagation() {} }); await tick(0);
    assert.ok(card.classList.contains('is-selected'));
    assert.strictEqual(P.activeElement, ck, '键盘选中后焦点还在按钮上（弹出窗口的文档）');
    esc(P); await tick(0);
    assert.ok(!card.classList.contains('is-selected'), 'Esc 退出多选');
    assert.notStrictEqual(P.activeElement, ck, '#3：退出多选后弹出窗口里的焦点从卡片按钮上拿走');
    A.detach();
  }

  console.log('PASS 1217 lowpri: metadata listener via LB.onUnload, no sync-progress timer after unload, popout menus/focus on page document');
})().catch(e => { console.error(e); process.exit(1); });
