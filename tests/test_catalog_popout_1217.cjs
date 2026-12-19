// 1217 弹出窗口专项（GPT 低优先级复审第二节遗留）：目录在 Obsidian 弹出窗口里——全局 document / innerWidth 是主窗口的，
//   ① 菜单按所在窗口的尺寸卡边（弹出窗口比主窗口小时不出界）
//   ② 对话框（存成选集 / 移到…选分类 / 加标签起名字）建在页面自己的文档上，Enter / Esc 认这个文档的焦点和键盘
//   ③ 编排拖动：移动 / 松手监听装在页面自己的文档上（拖得动），拖完吞掉的那一下 click 也在这个文档上
//   ④ 编排时 Esc 退出：键盘监听装在页面自己的文档上；暂存着的目录不管 Esc
//   ⑤ 编排拖到下边缘自动滚动、辅助线高度：按页面所在窗口的高度
// 模拟方式同 test_catalog_lowpri_1217：全局 document 的 body / 查询 / 监听 / 焦点走主窗口文档，建元素走弹出窗口文档
'use strict';
const assert = require('node:assert/strict');
const { tick, item, catalogData, code, DATA, ev } = require('./_fake_l1.cjs');
const { makeDom, makeApp, dataviewBlock } = require('./_fakedom.cjs');

const MAIN_KEYS = new Set(['body', 'querySelector', 'querySelectorAll', 'addEventListener', 'removeEventListener', 'dispatchEvent', 'activeElement', 'listeners']);
async function openPopout({ items, plugin, files = {} }) {
  delete globalThis.__lbState; delete globalThis.__lbListeners; delete globalThis.__lbPark;
  const main = makeDom(), pop = makeDom();
  const M = main.document, P = pop.document;
  P.defaultView = { innerWidth: 400, innerHeight: 300 };   // 弹出窗口比主窗口（1200×800）小
  const globalDoc = new Proxy(P, { get(t, k) { if (MAIN_KEYS.has(k)) { const v = M[k]; return typeof v === 'function' ? v.bind(M) : v; } const v = t[k]; return typeof v === 'function' ? v.bind(t) : v; } });
  const made = makeApp({ files: { [DATA]: JSON.stringify(catalogData(items)), '_archive/sync-status.json': '{}', ...files }, plugin });
  const A = dataviewBlock({ dom: pop, app: made.app, code: code(), params: { document: globalDoc } });
  await A.run(); await tick(5);
  A.activate();
  const $ = s => A.section.querySelector(s), $$ = s => A.section.querySelectorAll(s);
  return { A, M, P, app: made.app, V: made.V, $, $$, card: id => $$('.lbc-card').find(c => c._lbItem.id === id) };
}
// 暂存着的目录真拆掉
const dropPark = () => { const P = globalThis.__lbPark || {}; for (const k of Object.keys(P)) { try { P[k].drop(); } catch {} delete P[k]; } };
const key = (D, k, target) => { const e = { key: k, target: target || D.body, isComposing: false, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} }; for (const f of [...(D.listeners?.keydown || [])]) f(e); return e; };
function mkPlugin() {
  return {
    settings: { hiddenCats: [], features: { bilibili: true, personalWiki: true, categoryWiki: true, arrange: true }, catalogLayout: null, catalogTitle: '', catalogColumns: 0, catalogStyles: [], catalogStyleCur: '' },
    openLibraryPage() {}, openAttachments() {}, notify() { return { hide() {} }; },
    async saveSettings() {}, markSettingDirty() {},
  };
}

(async () => {
  const items = [item('xhs-a', '一篇'), item('xhs-b', '两篇'), item('xhs-c', '三篇')];

  // ① 菜单卡边按弹出窗口的尺寸
  {
    const W = await openPopout({ items, plugin: mkPlugin() });
    const tab = W.$('.lbc-time');
    tab._rect = { left: 1000, top: 600, width: 60, height: 24 };   // 按钮在右下（主窗口坐标系里还没出界）
    tab.onclick(ev()); await tick(5);
    const m = W.P.body.querySelector('.lbc-menu');
    assert.ok(m, '菜单在弹出窗口里');
    assert.ok(parseFloat(m.style.left) <= 400 - 8, `① 左边不超出弹出窗口宽度（left=${m.style.left}）`);
    assert.ok(parseFloat(m.style.top) <= 300 - 8, `① 上边不超出弹出窗口高度（top=${m.style.top}）`);
    W.A.detach();
  }

  // ② 存成选集对话框：建在弹出窗口里；Enter 存、Esc 关
  {
    const W = await openPopout({ items, plugin: mkPlugin() });
    W.card('xhs-a').querySelector('.lbc-check').onclick(ev()); await tick(0);
    W.$('.lbc-aisel').onclick(ev()); await tick(0);
    const back = () => W.P.body.querySelector('.lbc-dialog-back');
    assert.ok(back(), '② 对话框建在弹出窗口的文档里');
    assert.ok(!W.M.body.querySelector('.lbc-dialog-back'), '② 主窗口里没有对话框');
    key(W.P, 'Escape', back().querySelector('input')); await tick(0);
    assert.ok(!back(), '② 弹出窗口里按 Esc 关掉对话框');
    W.$('.lbc-aisel').onclick(ev()); await tick(0);
    const input = back().querySelector('input');
    assert.strictEqual(W.P.activeElement, input, '输入框拿到焦点（弹出窗口的文档）');
    const e = key(W.P, 'Enter', input); await tick(10);
    assert.ok(e.defaultPrevented, '② Enter 认得弹出窗口里的焦点');
    assert.ok(!back(), '② Enter 存完关掉');
    assert.ok(Object.keys(W.V.writes || {}).some(f => /selections\.json$/.test(f)), '存进了选集文件：' + JSON.stringify(W.V.writes));
    W.A.detach();
  }

  // ② 改归类的两个对话框：右键「移到…」选分类、「标签 → 加一个标签…」起名字——都建在弹出窗口里，Enter 认弹出窗口里的焦点
  {
    const indexData = { version: 1, roots: ['美食', '设计'], nodes: [
      { path: '美食', name: '美食', depth: 1, parent: '', children: ['美食/烘焙'], count: 1, own_count: 0, items: ['xhs-a'], line: 1 },
      { path: '美食/烘焙', name: '烘焙', depth: 2, parent: '美食', children: [], count: 1, own_count: 1, items: ['xhs-a'], line: 2 },
      { path: '设计', name: '设计', depth: 1, parent: '', children: [], count: 0, own_count: 0, items: [], line: 3 },
    ], unclassified: { count: 2, items: ['xhs-b', 'xhs-c'] }, assign: { 'xhs-a': ['美食/烘焙'] } };
    const calls = [];
    const plugin = { ...mkPlugin(),
      async indexAssign(ids, op, path) { calls.push(['assign', ids, op, path]); return { ok: true, message: '好了' }; },
      async indexFacet(ids, path, op, name) { calls.push(['facet', ids, path, op, name]); return { ok: true, message: '好了' }; } };
    const W = await openPopout({ items, plugin, files: { '_archive/index-data.json': JSON.stringify(indexData) } });
    const menuItem = t => W.P.body.querySelectorAll('.lbc-menu-item').find(b => b.textContent === t);
    // 移到…
    W.card('xhs-b').oncontextmenu(ev({ clientX: 50, clientY: 50 })); await tick(5);
    assert.ok(menuItem('移到…（只放这一类）'), '右键菜单在弹出窗口里、有「移到…」');
    menuItem('移到…（只放这一类）').onclick(ev()); await tick(5);
    let back = W.P.body.querySelector('.lbc-dialog-back');
    assert.ok(back && back.querySelector('.lbi-pick-dialog'), '② 选分类对话框建在弹出窗口里');
    assert.ok(!W.M.body.querySelector('.lbc-dialog-back'), '② 主窗口里没有');
    let input = back.querySelector('input');
    assert.strictEqual(W.P.activeElement, input);
    input.value = '设计'; input.oninput(); await tick(0);
    key(W.P, 'Enter', input); await tick(10);
    assert.ok(!W.P.body.querySelector('.lbc-dialog-back'), '② Enter 选中第一个、关掉');
    assert.deepEqual(calls.find(c => c[0] === 'assign')?.slice(1), [['xhs-b'], 'move', '设计'], '② 移到了「设计」');
    // 加一个标签…
    W.card('xhs-c').oncontextmenu(ev({ clientX: 50, clientY: 50 })); await tick(5);
    menuItem('加一个标签…').onclick(ev()); await tick(5);
    back = W.P.body.querySelector('.lbc-dialog-back');
    assert.ok(back && back.querySelector('.lbi-name-dialog'), '② 起名字对话框建在弹出窗口里');
    input = back.querySelector('input');
    input.value = '牛排';
    key(W.P, 'Enter', input); await tick(10);
    assert.ok(!W.P.body.querySelector('.lbc-dialog-back'), '② Enter 加上、关掉');
    assert.deepEqual(calls.find(c => c[0] === 'facet')?.slice(1), [['xhs-c'], '', 'add', '牛排'], '② 加上了标签');
    W.A.detach();
  }

  // ③ ④ 编排：在弹出窗口里拖得动；拖完吞掉那一下 click；Esc 退出编排
  {
    const W = await openPopout({ items, plugin: mkPlugin() });
    await tick(450);
    W.$('.lb-manage').onclick(ev()); await tick(5);
    const b = W.P.body.querySelectorAll('.lbc-menu-item').find(x => x.textContent === '编排');
    assert.ok(b, '「···」里有编排（菜单在弹出窗口里）');
    b.onclick(ev()); await tick(5);
    const wrap = W.$('.lbc-wrap');
    assert.ok(wrap.classList.contains('is-arranging'), '进了编排');
    // 从「排序」块里面按住，拖一段再松手
    const sb = W.$('.lbc-m-sort'); sb._rect = { top: 200, left: 900, width: 100, height: 40 };
    const tab = sb.querySelector('.lbc-time');
    sb.fire('pointerdown', { target: tab, clientX: 905, clientY: 205, button: 0, pointerId: 2 });
    W.P.dispatchEvent({ type: 'pointermove', clientX: 600, clientY: 140 }); await tick(5);
    assert.ok(W.$('.lbc-m-sort').classList.contains('is-dragging'), '③ 弹出窗口里的指针移动收得到：块进入拖动状态');
    W.P.dispatchEvent({ type: 'pointerup', clientX: 600, clientY: 140 });
    let stopped = false;
    for (const fn of [...(W.P.listeners.click || [])]) fn({ type: 'click', target: tab, stopPropagation() { stopped = true; }, preventDefault() {} });
    assert.ok(stopped, '③ 拖完那一下 click 在弹出窗口里被吞掉');
    assert.ok(!W.$('.lbc-m-sort').classList.contains('is-dragging'), '③ 弹出窗口里松手收得到：拖动结束');
    await tick(5);
    // ④ Esc：先取消选中，再按一次退出编排
    key(W.P, 'Escape', wrap); await tick(0);
    key(W.P, 'Escape', wrap); await tick(0);
    assert.ok(!wrap.classList.contains('is-arranging'), '④ 弹出窗口里按 Esc 退出编排');
    assert.ok(!(W.P.listeners.keydown || []).some(f => f.name === 'onArrangeKey'), '退出后编排键盘监听摘掉了');
    W.A.detach();
  }

  // GPT 复审 #2：弹出窗口（300 高）里拖到下边缘，滚动容器跟着往下滚（以前按主窗口 800 高算，拖不到那么低）
  // GPT 复审 #1：编排中的目录被暂存（切到别的笔记）后，弹出窗口里别的页面按 Esc，它不退出编排、不拦事件
  {
    const W = await openPopout({ items, plugin: mkPlugin() });
    await tick(450);
    W.$('.lb-manage').onclick(ev()); await tick(5);
    W.P.body.querySelectorAll('.lbc-menu-item').find(x => x.textContent === '编排').onclick(ev()); await tick(5);
    const wrap = W.$('.lbc-wrap');
    assert.ok(wrap.classList.contains('is-arranging'));
    const sc = W.A.scroller; sc.scrollTop = 0; sc.scrollHeight = 5000; sc.clientHeight = 300;
    const sb = W.$('.lbc-m-sort'); sb._rect = { top: 200, left: 300, width: 80, height: 40 };
    sb.fire('pointerdown', { target: sb.querySelector('.lbc-time'), clientX: 305, clientY: 205, button: 0, pointerId: 3 });
    W.P.dispatchEvent({ type: 'pointermove', clientX: 305, clientY: 290 }); await tick(5);
    assert.ok(sc.scrollTop > 0, `#2：拖到弹出窗口下边缘就往下滚（scrollTop=${sc.scrollTop}）`);
    W.P.dispatchEvent({ type: 'pointerup', clientX: 305, clientY: 290 }); await tick(5);
    for (const fn of [...(W.P.listeners.click || [])]) fn({ type: 'click', target: W.P.body, stopPropagation() {}, preventDefault() {} });
    await tick(5);
    assert.ok(wrap.classList.contains('is-arranging'), '还在编排');
    // GPT 二审补测：调宽时的吸附辅助线，高度按弹出窗口（300）卡，不按主窗口（800）
    wrap._rect = { top: 0, left: 0, width: 1200, height: 3000 };
    const board = W.$('.lbc-board'); board._rect = { top: 100, left: 0, width: 1200, height: 2000 };
    const edge = W.$$('.lbc-col-edge').find(x => x.parentNode === board);
    edge.dispatchEvent({ type: 'pointerdown', clientX: 400, clientY: 150, button: 0, pointerId: 4 });
    W.P.dispatchEvent({ type: 'pointermove', clientX: 410, clientY: 150 }); await tick(5);
    const guide = wrap.querySelector('.lbc-guide');
    assert.ok(guide && !guide.hidden, '拖边时出辅助线');
    assert.equal(guide.style.height, '300px', '辅助线高度按弹出窗口卡');
    W.P.dispatchEvent({ type: 'pointerup', clientX: 410, clientY: 150 }); await tick(5);
    W.A.detach(); await tick(0);   // 切到别的笔记：画完的目录 = 暂存（监听留着）
    assert.ok((W.P.listeners.keydown || []).some(f => f.name === 'onArrangeKey'), '暂存时编排键盘监听还在');
    const e = key(W.P, 'Escape', W.P.body); await tick(0);
    assert.ok(wrap.classList.contains('is-arranging'), '#1：暂存着的目录不因别的页面的 Esc 退出编排');
    assert.equal(e.defaultPrevented, false, '#1：也不拦别的页面的 Esc');
    dropPark();
  }

  console.log('PASS 1217 popout: menu clamps to popout size, dialogs / arrange drag / arrange Esc on the page document');
})().catch(e => { console.error(e); process.exit(1); });
