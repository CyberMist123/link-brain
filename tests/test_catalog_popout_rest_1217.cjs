// 1217 弹出窗口遗留（GPT 复审 20261217-205122 第四节）：目录在 Obsidian 弹出窗口里——全局 innerWidth / document / window 是主窗口的，
//   ① 窄屏（≤700px）分界按页面所在窗口的宽度：列间距、吸顶工具条（主窗口宽、弹出窗口窄，反过来也一样）
//   ② 重绘时保焦点读页面自己文档的 activeElement：分类行、范围 tab、主题行输入框、收藏墙重摆、编排调宽的边、编排条、就地改标题选中
//   ③ 页面级快捷键（Ctrl+F、Ctrl+±、按住 Ctrl 挂滚轮）装在页面所在的窗口上；主窗口、弹出窗口各开一份目录时谁也不顶掉谁
// GPT 复审（20261217-213030）补：同一窗格两份可见目录一次快捷键只动一份；暂存接回不叠加分发器；跨 700px 列数不变也换列距；
//   边栏定时刷新看页面所在窗口藏没藏；弹出窗口用能登记监听的 window 替身（走到「挂在页面窗口上」那条分支、核捕获阶段和 blur）
// 逐项撤修（17 处）每处都失败在自己那条断言上；重摆前后比 body / 比焦点那两处（4050、4053）撤了也看不出差别，不单测
// 模拟方式同 test_catalog_popout_1217：全局 document 的 body / 查询 / 监听 / 焦点 / 选区走主窗口文档，建元素走弹出窗口文档
'use strict';
const assert = require('node:assert/strict');
const { tick, item, catalogData, code, DATA, ev } = require('./_fake_l1.cjs');
const { makeDom, makeApp, dataviewBlock } = require('./_fakedom.cjs');

const MAIN_KEYS = new Set(['body', 'querySelector', 'querySelectorAll', 'addEventListener', 'removeEventListener', 'dispatchEvent', 'activeElement', 'listeners', 'getSelection', 'hidden']);
// 弹出窗口的 window 替身：能登记监听（记下第三个参数），GPT 复审：没有它，测试走不到「挂在页面窗口上」那条分支
function makeWin(doc, w, h) {
  return { document: doc, innerWidth: w, innerHeight: h, listeners: {}, opts: {},
    addEventListener(t, fn, o) { (this.listeners[t] = this.listeners[t] || []).push(fn); (this.opts[t] = this.opts[t] || []).push(o); },
    removeEventListener(t, fn) { const l = this.listeners[t] || [], i = l.indexOf(fn); if (i >= 0) { l.splice(i, 1); this.opts[t].splice(i, 1); } } };
}
const reset = () => { delete globalThis.__lbState; delete globalThis.__lbListeners; delete globalThis.__lbPark; delete globalThis.__lbCatalogKeys; };
// 在弹出窗口里开一份目录（main / made 可传进来，和主窗口那份共用一个 app）
async function openPopout({ items, plugin, files = {}, popW = 400, popH = 300, mainW = 1200, main = makeDom(), made = null, data = null, pop = makeDom(), params = {} }) {
  const M = main.document, P = pop.document;
  const win = P.defaultView || (P.defaultView = makeWin(P, popW, popH));
  let sel = null;
  P.getSelection = () => ({ selectAllChildren(n) { sel = n; } });
  M.getSelection = () => ({ selectAllChildren() { throw new Error('主窗口的选区选不了弹出窗口的节点'); } });
  const globalDoc = new Proxy(P, { get(t, k) { if (MAIN_KEYS.has(k)) { const v = M[k]; return typeof v === 'function' ? v.bind(M) : v; } const v = t[k]; return typeof v === 'function' ? v.bind(t) : v; } });
  made = made || makeApp({ files: { [DATA]: JSON.stringify(data || catalogData(items)), '_archive/sync-status.json': '{}', ...files }, plugin });
  const A = dataviewBlock({ dom: pop, app: made.app, code: code(), params: { document: globalDoc, innerWidth: mainW, ...params } });
  await A.run(); await tick(5);
  A.activate();
  const $ = s => A.section.querySelector(s), $$ = s => A.section.querySelectorAll(s);
  return { A, M, P, win, pop, main, made, app: made.app, $, $$, sel: () => sel, card: id => $$('.lbc-card').find(c => c._lbItem.id === id) };
}
const dropPark = () => { const P = globalThis.__lbPark || {}; for (const k of Object.keys(P)) { try { P[k].drop(); } catch {} delete P[k]; } };
const press = (D, o = {}) => { const e = { key: 'f', code: 'KeyF', ctrlKey: true, metaKey: false, altKey: false, shiftKey: false, target: D.body || D.document?.body, defaultPrevented: false, ...o,
  preventDefault() { this.defaultPrevented = true; }, stopPropagation() {}, stopImmediatePropagation() {} };
  for (const fn of [...(D.listeners?.[o.type || 'keydown'] || [])]) fn(e); return e; };
function mkPlugin() {
  return {
    settings: { hiddenCats: [], features: { bilibili: true, personalWiki: true, categoryWiki: true, arrange: true }, catalogLayout: null, catalogTitle: '', catalogColumns: 0, catalogStyles: [], catalogStyleCur: '' },
    openLibraryPage() {}, openAttachments() {}, notify() { return { hide() {} }; },
    async saveSettings() {}, markSettingDirty() {},
  };
}
const gapOf = W => W.$('.lbc-grid-inner')?.style.getPropertyValue('--lbc-gap');

(async () => {
  const items = [item('xhs-a', '一篇'), item('xhs-b', '两篇', { cats: ['吃的'] }), item('xhs-c', '三篇')];

  // ① 弹出窗口 400 宽、主窗口 1200 宽：按窄屏排（列距 14）；反过来弹出窗口 1000 宽、主窗口 500 宽：按宽屏排（列距 24）
  {
    reset();
    const W = await openPopout({ items, plugin: mkPlugin(), popW: 400, mainW: 1200 });
    assert.equal(gapOf(W), '14px', `① 窄的弹出窗口按窄屏的列距（${gapOf(W)}）`);
    assert.ok(W.$('.lbc-top').classList.contains('is-tools-static'), '① 窄的弹出窗口里工具条不钉右上角（窄屏吸顶）');
    W.A.detach(); dropPark();
    reset();
    const V = await openPopout({ items, plugin: mkPlugin(), popW: 1000, mainW: 500 });
    assert.equal(gapOf(V), '24px', `① 宽的弹出窗口按宽屏的列距（${gapOf(V)}）`);
    V.A.detach(); dropPark();
  }

  // ③ 快捷键在弹出窗口里收得到：Ctrl+F 聚焦搜索框、Ctrl+- 改列数、按住 Ctrl 挂滚轮 / 松开摘
  {
    reset();
    const W = await openPopout({ items, plugin: mkPlugin() });
    const search = W.$('.lbc-search');
    W.P.activeElement = W.P.body;
    const e = press(W.win);
    assert.ok(e.defaultPrevented, '③ 弹出窗口里 Ctrl+F 拦下');
    assert.ok(W.P.activeElement === search, '③ 聚焦目录搜索框');
    press(W.win, { key: '-', code: 'Minus' });
    assert.equal(W.$('.lbc-grid').style.getPropertyValue('--lbc-cols'), '2', '③ 弹出窗口里 Ctrl+- 改列数');
    const wrap = W.$('.lbc-wrap');
    for (const fn of wrap.listeners.mouseenter || []) fn({});
    press(W.win, { key: 'Control', code: 'ControlLeft' });
    assert.equal((wrap.listeners.wheel || []).length, 1, '③ 弹出窗口里按住 Ctrl：挂上滚轮监听');
    press(W.win, { type: 'keyup', key: 'Control', code: 'ControlLeft' });
    assert.equal((wrap.listeners.wheel || []).length, 0, '③ 松开 Ctrl：摘掉');
    press(W.win, { key: 'Control', code: 'ControlLeft' });
    assert.equal((wrap.listeners.wheel || []).length, 1);
    press(W.win, { type: 'blur' });
    assert.equal((wrap.listeners.wheel || []).length, 0, '③ 弹出窗口失焦：摘掉滚轮监听');
    assert.equal((W.win.listeners.keydown || []).length, 1, '③ 弹出窗口上只有一套快捷键分发器');
    assert.ok(W.win.opts.keydown[0]?.capture === true, '③ 快捷键在捕获阶段（抢在 Obsidian 自己的快捷键前面）');
    W.A.detach(); dropPark();
  }

  // ③ 主窗口先开一份、弹出窗口再开一份（共用一个 app）：两边的 Ctrl+F 各管各的，后开的不把先开的顶掉；关掉一份另一份照常
  {
    reset();
    const main = makeDom();
    const made = makeApp({ files: { [DATA]: JSON.stringify(catalogData(items)), '_archive/sync-status.json': '{}' }, plugin: mkPlugin() });
    const A = dataviewBlock({ dom: main, app: made.app, code: code() });
    await A.run(); await tick(5);
    const W = await openPopout({ items, main, made });
    const sA = A.section.querySelector('.lbc-search'), sW = W.$('.lbc-search');
    A.activate(); main.document.activeElement = main.document.body;
    assert.ok(press(main.document).defaultPrevented, '③ 弹出窗口开了之后，主窗口那份的 Ctrl+F 还在');
    assert.ok(main.document.activeElement === sA, '③ 聚焦主窗口那份的搜索框');
    W.A.activate(); W.P.activeElement = W.P.body;
    assert.ok(press(W.win).defaultPrevented, '③ 弹出窗口那份的 Ctrl+F');
    assert.ok(W.P.activeElement === sW, 'W.P.activeElement === sW');
    A.activate(); W.P.activeElement = W.P.body;
    assert.equal(press(W.win).defaultPrevented, false, '③ 当前页在主窗口：弹出窗口里的 Ctrl+F 不拦');
    W.A.detach(); dropPark(); await tick(0);
    A.activate(); main.document.activeElement = main.document.body;
    assert.ok(press(main.document).defaultPrevented, '③ 关掉弹出窗口那份：主窗口那份照常');
    assert.equal([...globalThis.__lbCatalogKeys].length, 1, '③ 关掉的那份从分发名单里摘掉');
    A.detach(); dropPark(); await tick(0);
    assert.equal([...globalThis.__lbCatalogKeys].length, 0);
  }

  // ② 页头重建保焦点（分类行 / 范围 tab / 主题行输入框）：点一个分类 tab（不挪焦点）引起整排重建，焦点回到弹出窗口里同一个位置
  {
    reset();
    const tItems = [item('xhs-a', '一篇', { topics: ['咖啡'] }), item('xhs-b', '两篇', { cats: ['吃的'], topics: ['做饭'] }), item('xhs-c', '三篇')];
    const plugin = { ...mkPlugin(), async run() { return { code: 0, json: { status: 'ok' } }; } };
    const W = await openPopout({ items: tItems, plugin, data: catalogData(tItems, { topics: ['咖啡', '做饭'] }) });
    const cat = t => W.$$('.lbc-cat').find(b => b.textContent === t);
    const rebuild = () => { cat('城市').onclick(); cat('全部').onclick(); };
    // 分类行
    cat('吃的').focus();
    assert.ok(W.P.activeElement === cat('吃的'), "W.P.activeElement === cat('吃的')");
    rebuild();
    assert.ok(W.P.activeElement === cat('吃的'), '② 分类行重建：焦点回到同名 tab');
    // 范围 tab
    const scope = k => W.$$('.lbc-scope-tab').find(b => b.dataset.scope === k);
    scope('topic:咖啡').focus();
    rebuild();
    assert.ok(W.P.activeElement === scope('topic:咖啡'), '② 范围行重建：焦点回到同一个 tab');
    // 主题行的新主题输入框：正在打字时重建，字和焦点都还在
    scope('topic:咖啡').onclick();
    W.$('.lbc-topic-add').onclick();
    const input = () => W.$('input.lbc-topic-new');
    assert.ok(W.P.activeElement === input(), '新主题输入框拿到焦点');
    input().value = '电饭';
    cat('城市').onclick();
    assert.ok(input(), '主题行还在');
    assert.equal(input().value, '电饭', '② 主题行重建：字还在');
    assert.ok(W.P.activeElement === input(), '② 主题行重建：焦点还在输入框');
    W.A.detach(); dropPark();
  }

  // ② 收藏墙重摆（列数变了，卡片换列）：网格里有焦点的按钮摆完还回去
  {
    reset();
    const many = Array.from({ length: 8 }, (_, i) => item('xhs-' + i, '第' + i + '篇'));
    const W = await openPopout({ items: many, plugin: mkPlugin(), popW: 1000 });
    const ck = W.card('xhs-5').querySelector('.lbc-check');
    ck.focus();
    assert.ok(W.P.activeElement === ck, 'W.P.activeElement === ck');
    press(W.win, { key: '-', code: 'Minus' }); press(W.win, { key: '-', code: 'Minus' });
    assert.equal(W.$('.lbc-grid').style.getPropertyValue('--lbc-cols'), '3', '列数变了');
    assert.ok(W.P.activeElement === ck, '② 重摆后焦点还在那张卡的按钮上');
    W.A.detach(); dropPark();
  }

  // ② 编排：键盘调宽时那道边重画后焦点放回；编排条重画（点「Aa 样式」）焦点放回；就地改标题选中的是弹出窗口里的字
  {
    reset();
    const W = await openPopout({ items, plugin: mkPlugin() });
    await tick(450);
    W.$('.lb-manage').onclick(ev()); await tick(5);
    W.P.body.querySelectorAll('.lbc-menu-item').find(x => x.textContent === '编排').onclick(ev()); await tick(5);
    const edge = () => W.$$('.lbc-col-edge').find(e => e.parentNode === W.$('.lbc-board'));
    edge().focus();
    const old = edge();
    edge().onkeydown({ key: 'ArrowRight', preventDefault() {} });
    await tick(100);   // 调完宽 60ms 后整排重摆、边再重画一次（paintEdges 自己保焦点）
    assert.ok(edge() !== old, '边重画了');
    assert.ok(W.P.activeElement === edge(), '② 调宽的边重画后焦点放回');
    const style = () => W.$('.lbc-arrange-tray [data-act="style"]');
    style().focus();
    const oldStyle = style();
    style().onclick(ev());
    assert.ok(style() !== oldStyle, '编排条重画了');
    assert.ok(W.P.activeElement === style(), '② 编排条重画后焦点放回「Aa 样式」');
    const title = W.$('.lbc-title-text');
    for (const fn of title.listeners?.click || []) fn(ev());
    assert.ok(title.classList.contains('is-editing'), '进了就地改标题');
    assert.ok(W.sel() === title, '② 选中的是弹出窗口文档里的标题字');
    W.A.detach(); dropPark();
  }

  // GPT 复审 #1：同一个活动窗格里有两份看得见的目录（stopImmediatePropagation 停不了分发器自己的循环）：一次 Ctrl+- 只动一份
  {
    reset();
    const pop = makeDom();
    const W = await openPopout({ items, plugin: mkPlugin(), pop });
    const V = await openPopout({ items, pop, made: W.made });
    W.app.workspace.activeLeaf = { view: { containerEl: W.P.body } };   // 两份都在「当前窗格」里
    const colsOf = X => X.$('.lbc-grid').style.getPropertyValue('--lbc-cols');
    const e = press(W.win, { key: '-', code: 'Minus' });
    assert.ok(e.defaultPrevented);
    assert.equal([colsOf(W), colsOf(V)].filter(c => c === '2').length, 1, `#1：只有一份改了列数（${colsOf(W)} / ${colsOf(V)}）`);
    // Ctrl+F 同理：只有一份去聚焦自己的搜索框
    let focused = 0;
    for (const X of [W, V]) { const sb = X.$('.lbc-search'), f = sb.focus.bind(sb); sb.focus = (...a) => { focused++; return f(...a); }; }
    assert.ok(press(W.win).defaultPrevented);
    assert.equal(focused, 1, `#1：一次 Ctrl+F 只有一份聚焦搜索框（${focused}）`);
    W.A.detach(); V.A.detach(); dropPark();
  }

  // GPT 复审 #6：暂存（切到别的笔记）再接回同一个弹出窗口：分发器不叠加、名单里还是一份，接回后快捷键只处理一次
  {
    reset();
    const pop = makeDom();
    const W = await openPopout({ items, plugin: mkPlugin(), pop });
    const wrap = W.$('.lbc-wrap');
    W.A.detach(); await tick(0);
    assert.equal(Object.keys(globalThis.__lbPark || {}).length, 1, '暂存着');
    const V = await openPopout({ items, pop, made: W.made });
    assert.ok(V.$('.lbc-wrap') === wrap, '接回的是同一份页面');
    assert.equal([...globalThis.__lbCatalogKeys].length, 1, '#6：分发名单里还是一份');
    assert.equal((W.win.listeners.keydown || []).length, 1, '#6：弹出窗口上还是一套分发器');
    press(W.win, { key: '-', code: 'Minus' });
    assert.equal(V.$('.lbc-grid').style.getPropertyValue('--lbc-cols'), '2', '#6：接回后 Ctrl+- 照常、只走一步（走两步会是 3 列）');
    V.A.detach(); dropPark();
  }

  // GPT 复审 #2：弹出窗口跨过 700px 分界、列数没变（手动定了 2 列）：列距也跟着换
  {
    reset();
    const plugin = mkPlugin(); plugin.settings.catalogColumns = 2;
    const W = await openPopout({ items, plugin, popW: 690 });
    assert.equal(W.$('.lbc-grid').style.getPropertyValue('--lbc-cols'), '2');
    assert.equal(gapOf(W), '14px', '690 宽：窄屏列距');
    W.win.innerWidth = 750;
    W.A.resize.trigger(740, 600); await tick(5);
    assert.equal(gapOf(W), '24px', `#2：拉宽过 700，列数没变也换成宽屏列距（${gapOf(W)}）`);
    const layouts = () => globalThis.__lbPerf?.catalog?.counts?.layout;
    const n0 = layouts();
    assert.ok(n0 > 0, '能数到重摆次数');
    W.A.resize.trigger(741, 600); await tick(5);
    assert.equal(layouts(), n0, '#2：宽度小变、列数和列距都没变：不重摆（记下了上次的列距）');
    W.win.innerWidth = 690; W.A.resize.trigger(680, 600); await tick(5);
    assert.equal(gapOf(W), '14px', '#2：再窄回 700 以下：换回窄屏列距');
    W.A.detach(); dropPark();
  }

  // GPT 复审 #5：边栏半分钟一次的刷新看页面所在窗口藏没藏——主窗口最小化、弹出窗口还看得见时照常走
  {
    reset();
    const timers = [];
    const setInterval_ = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
    let nowCalls = 0;
    const RealDate = Date;
    class SpyDate extends RealDate { static now() { nowCalls++; return RealDate.now(); } }
    const W = await openPopout({ items, plugin: mkPlugin(), popW: 1200, popH: 800, params: { setInterval: setInterval_, clearInterval() {}, Date: SpyDate } });
    const side = timers.find(t => t.ms === 30000);
    assert.ok(side, '边栏的半分钟定时器');
    const fire = () => { nowCalls = 0; side.fn(); return nowCalls; };
    W.M.hidden = false; W.P.hidden = false;
    assert.ok(fire() > 0, '都看得见：照常重画（不然下面「不画」说明不了问题）');
    W.M.hidden = true;
    assert.ok(fire() > 0, '#5：主窗口藏了、弹出窗口看得见：照常重画');
    W.M.hidden = false; W.P.hidden = true;
    assert.equal(fire(), 0, '#5：弹出窗口藏了：不画');
    W.A.detach(); dropPark();
  }

  console.log('PASS 1217 popout rest: narrow breakpoint by page window width, redraw keeps focus on the page document, page shortcuts on the page window (main + popout catalogs both keep theirs)');
})().catch(e => { console.error(e); process.exit(1); });
