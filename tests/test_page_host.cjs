// 1102：插件自己执行 ```lb-page 块（obsidian-plugins/link-brain-actions/page-host.js），不再要 Dataview。
// 假 Obsidian 的 registerMarkdownCodeBlockProcessor + MarkdownRenderChild，验证：
//   找仓根（仓挂在别的库的子目录里）、读 _archive/<脚本>、同一版本只编译一次；容器和全局约定（dv.container / component /
//   current() / page() / el()、app、__lbCodeVer、块参数 + 以 Path 结尾的补仓根前缀）；真 lb-page-lib 的 mountHost / keep 照用；
//   重跑（component.render、库里 .md 变了 2.5 秒防抖）；脚本抛错 / 没脚本 / 块写错时 failBox 不炸；块卸载 / 插件卸载时清理；
//   lb-page-core 和 link_brain/assets/page-bootstrap.js 逐字一致（唯一源）；旧 dataviewjs 引导用同一段核心照样能跑。
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { makeDom, makeApp, asset, ROOT } = require('./_fakedom.cjs');

const HOST_FILE = path.join(ROOT, 'obsidian-plugins', 'link-brain-actions', 'page-host.js');
const pageHost = require(HOST_FILE);

// 假 Obsidian：Component（后进先出清理）+ MarkdownRenderChild + MarkdownRenderer.render
function fakeObsidian() {
  class Component {
    constructor() { this._loaded = false; this._cbs = []; this._children = []; }
    load() { if (this._loaded) return; this._loaded = true; for (const c of this._children) c.load(); }
    unload() { if (!this._loaded) return; this._loaded = false; for (const c of this._children.splice(0)) c.unload(); while (this._cbs.length) { try { this._cbs.pop()(); } catch {} } }
    addChild(c) { this._children.push(c); if (this._loaded) c.load(); return c; }
    removeChild(c) { this._children = this._children.filter(x => x !== c); c.unload(); return c; }
    register(fn) { this._cbs.push(fn); }
    registerEvent(ref) { this.register(() => ref && ref.e && ref.e.offref && ref.e.offref(ref)); }
    registerDomEvent(t, type, fn) { t.addEventListener(type, fn); this.register(() => t.removeEventListener(type, fn)); }
  }
  class MarkdownRenderChild extends Component { constructor(el) { super(); this.containerEl = el; } }
  const rendered = [];
  const MarkdownRenderer = { render(app, md, el) { rendered.push(md); el.textContent = md; return Promise.resolve(); } };
  return { Component, MarkdownRenderChild, MarkdownRenderer, rendered };
}

// 一个阅读视图的段落：section > 容器（Obsidian 给处理器的 el，class block-language-lb-page）
function setup(files, { pagePath = '目录.md', frontmatter = {} } = {}) {
  const dom = makeDom();
  const { app, V } = makeApp({ files, frontmatter });
  const obs = fakeObsidian();
  const processors = {};
  const plugin = { app, registerMarkdownCodeBlockProcessor(lang, fn) { processors[lang] = fn; }, neutralizeMarkdown: t => t };
  const host = pageHost(obs, plugin);
  const section = dom.document.body.createEl('div', { cls: 'el-pre' });
  const mkEl = () => section.createEl('div', { cls: 'block-language-lb-page' });
  const owner = new obs.Component(); owner.load();   // 这一段 Markdown 的渲染组件（ctx.addChild 挂在它下面）
  const ctx = { sourcePath: pagePath, addChild: c => owner.addChild(c) };
  const run = async (source, el = mkEl()) => ({ el, entry: await host.process(source, el, ctx) });
  return { dom, app, V, obs, plugin, host, processors, section, mkEl, owner, ctx, run };
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);
const realTimeout = setTimeout;
const flush = () => new Promise(r => realTimeout(r, 0));   // 用真的：有一条用例把 setTimeout 换成手动计时器

test('lb-page-core 和 page-bootstrap.js 逐字一致（唯一源；python tools/sync_tokens.py 拷）', () => {
  const rx = /\/\/ lb-page-core:begin[\s\S]*?\/\/ lb-page-core:end/;
  const src = asset('page-bootstrap.js').match(rx);
  const copy = fs.readFileSync(HOST_FILE, 'utf8').match(rx);
  assert.ok(src && copy, '两边都要有 lb-page-core 标记');
  // 1103：插件目录检出固定 LF（.gitattributes），link_brain/assets 在 Windows autocrlf 下是 CRLF——比内容不比换行
  const lf = s => s.replace(/\r\n/g, '\n');
  assert.strictEqual(lf(copy[0]), lf(src[0]), 'page-host.js 里的 lb-page-core 和 page-bootstrap.js 不一致：跑 python tools/sync_tokens.py');
});

test('attach 注册 lb-page 处理器；插件没有 registerMarkdownCodeBlockProcessor 时不炸', () => {
  const S = setup({});
  assert.strictEqual(S.host.attach(), true);
  assert.strictEqual(typeof S.processors['lb-page'], 'function');
  assert.strictEqual(S.host.attach(), false, '重复 attach 不再注册一次');
  const bare = pageHost(fakeObsidian(), { app: S.app });
  assert.strictEqual(bare.attach(), false);
});

test('parseBlock：脚本名 / script: / 参数 JSON / 注释 / 写错', () => {
  const p = pageHost.parseBlock;
  assert.deepStrictEqual(p('catalog-page.js\n'), { script: 'catalog-page.js', params: {}, error: '' });
  assert.deepStrictEqual(p('# 注释\nscript: wiki-page.js'), { script: 'wiki-page.js', params: {}, error: '' });
  const a = p('annotate-view.js\nitemId: "xhs-1"\nnotePath: "_archive/x/1/notes.json"\nn: 3\nraw: 不是 json');
  assert.deepStrictEqual(a.params, { itemId: 'xhs-1', notePath: '_archive/x/1/notes.json', n: 3, raw: '不是 json' });
  assert.ok(p('').error);
  assert.ok(p('../evil.js').error, '不许带路径');
  assert.ok(p('a/b.js').error);
  assert.ok(p('catalog-page.js\napp: 1').error, '保留名');
  assert.ok(p('catalog-page.js\n第二个脚本.js').error);
});

test('找仓根（挂在子目录里）→ 读脚本 → 容器和全局约定都给到；同一版本只读一次', async () => {
  const script = `globalThis.__seen = { dv: !!dv, container: dv.container, comp: typeof dv.component.register, current: dv.current(), app: app === globalThis.__app,
    page: dv.page('Lib/Inner/a.md'), ver: dv.__lbCodeVer, itemId: typeof itemId === 'undefined' ? null : itemId, notePath: typeof notePath === 'undefined' ? null : notePath };
    dv.container.createEl('p', { text: '画了' });`;
  const S = setup({ 'Lib/Inner/_archive/test-page.js': script, 'Lib/Inner/a.md': '' }, { pagePath: 'Lib/Inner/Pages/目录.md' });
  S.app.metadataCache.frontmatter['Lib/Inner/a.md'] = { tags: ['x'] };
  globalThis.__app = S.app;
  const { el, entry } = await S.run('test-page.js\nitemId: "xhs-1"\nnotePath: "_archive/xhs/1/notes.json"');
  const seen = globalThis.__seen;
  assert.ok(entry && !entry.lastError, String(entry && entry.lastError));
  assert.strictEqual(seen.container, el, 'dv.container 就是 Obsidian 给的那一块');
  assert.strictEqual(seen.comp, 'function');
  assert.deepStrictEqual(seen.current, { file: { path: 'Lib/Inner/Pages/目录.md', folder: 'Lib/Inner/Pages', name: '目录.md' } });
  assert.strictEqual(seen.app, true, 'app 是插件的 app');
  assert.deepStrictEqual(seen.page, { tags: ['x'], file: { path: 'Lib/Inner/a.md' } });
  assert.match(seen.ver, /^\d+:\d+$/, '__lbCodeVer = mtime:size');
  assert.strictEqual(seen.itemId, 'xhs-1');
  assert.strictEqual(seen.notePath, 'Lib/Inner/_archive/xhs/1/notes.json', '以 Path 结尾的参数补仓根前缀');
  assert.strictEqual(el.querySelector('p').textContent, '画了');
  assert.strictEqual(S.V.reads['Lib/Inner/_archive/test-page.js'], 1);
  await S.run('test-page.js\nitemId: "xhs-1"\nnotePath: "_archive/xhs/1/notes.json"');
  assert.strictEqual(S.V.reads['Lib/Inner/_archive/test-page.js'], 1, '同一版本复用编译好的函数，不再读');
  S.V.set('Lib/Inner/_archive/test-page.js', script + '\n// v2');
  await S.run('test-page.js\nitemId: "xhs-1"\nnotePath: "_archive/xhs/1/notes.json"');
  assert.strictEqual(S.V.reads['Lib/Inner/_archive/test-page.js'], 2, '脚本换了版本就重读');
});

test('真 lb-page-lib：mountHost / keep 照用，块卸载时 host 摘掉', async () => {
  const code = asset('lb-page-lib.js') + `
const LB = lbPageLib(dv, app, 'catalog');
if (await LB.reuseDom()) return;
const host = LB.mountHost('lb-test-host');
host.createEl('div', { cls: 'lb-test-body', text: '页面' });
LB.keep(host, { version: 'v1', update: async () => {} });
globalThis.__runs = (globalThis.__runs || 0) + 1;`;
  globalThis.__runs = 0;
  const S = setup({ '_archive/catalog-page.js': code });
  const { el, entry } = await S.run('catalog-page.js');
  assert.ok(!entry.lastError, String(entry.lastError));
  const host = el.nextElementSibling;
  assert.ok(host && host.classList.contains('lb-page-host'), '页面挂在容器后面的 host 上（§5.9）');
  assert.strictEqual(host.dataset.lbRole, 'catalog');
  assert.strictEqual(globalThis.__runs, 1);
  // 重跑（和 Dataview 的 render 一样：清空容器再跑）→ reuseDom 原样挂回，不重建
  await entry.child.render();
  assert.strictEqual(globalThis.__runs, 1, '版本没变：旧 DOM 挂回，不重建');
  assert.strictEqual(el.nextElementSibling, host);
  // 块被 Obsidian 摘掉（这一段重画 / 关页）→ component 卸载 → 页面 onUnload 摘 host；插件的 live 表里也没了
  S.owner.removeChild(entry.child);
  assert.ok(!host.parentNode, '卸载时 host 摘掉');
  assert.strictEqual(S.host.live.size, 0);
});

test('脚本抛错 / 没有脚本 / 块写错：只在这一块里说一句，不往外抛', async () => {
  const S = setup({ '_archive/boom.js': 'throw new Error("炸了");' });
  const r1 = await S.run('boom.js');
  assert.match(r1.el.querySelector('.lb-page-fail').textContent, /页面出错了（炸了）/);
  assert.match(String(r1.entry.lastError), /炸了/);
  const r2 = await S.run('missing-page.js');
  assert.match(r2.el.querySelector('.lb-page-fail').textContent, /页面脚本没读到/);
  assert.ok(r2.entry.lastError);
  const r3 = await S.run('../../etc/passwd');
  assert.strictEqual(r3.entry, null);
  assert.match(r3.el.querySelector('.lb-page-fail').textContent, /页面块写错了/);
  const r4 = await S.run('_archive/x.js'.replace('_archive/', '') + '\n???');
  assert.match(r4.el.querySelector('.lb-page-fail').textContent, /看不懂这一行/);
  // 编译不过（语法错）也一样
  S.V.set('_archive/syntax.js', 'const = ;');
  const r5 = await S.run('syntax.js');
  assert.match(r5.el.querySelector('.lb-page-fail').textContent, /页面脚本没读到/);
  // 经注册的处理器走（插件真正的入口）也不抛
  S.host.attach();
  const el = S.mkEl();
  await S.processors['lb-page']('boom.js', el, S.ctx);
  assert.ok(el.querySelector('.lb-page-fail'));
});

test('库里 .md 变了 → 2.5 秒后重跑看得见的块；json 变了、块卸载后不跑', async () => {
  const realSet = global.setTimeout, realClear = global.clearTimeout;
  const timers = [];
  global.setTimeout = (fn, ms) => { const t = { fn, ms, done: false }; timers.push(t); return t; };
  global.clearTimeout = t => { if (t) t.done = true; };
  const fire = async () => { for (const t of timers.splice(0)) if (!t.done) { t.done = true; await t.fn(); } await flush(); };
  try {
    globalThis.__count = 0;
    const S = setup({ '_archive/count.js': 'globalThis.__count++; dv.container.createEl("i");' });
    const { el, entry } = await S.run('count.js');
    assert.strictEqual(globalThis.__count, 1);
    S.V.set('_archive/catalog-data.json', '{}');
    assert.strictEqual(timers.filter(t => !t.done).length, 0, '非 .md 不触发重跑');
    S.V.set('笔记.md', 'a');
    S.V.set('笔记.md', 'b');
    const live = timers.filter(t => !t.done);
    assert.strictEqual(live.length, 1, '防抖：连着两次只留一个计时器');
    assert.strictEqual(live[0].ms, pageHost.RERUN_MS);
    await fire();
    assert.strictEqual(globalThis.__count, 2, '重跑了一次');
    assert.strictEqual(el.querySelectorAll('i').length, 1, '重跑前清空容器（和 Dataview 一样）');
    // 别处要求立刻重跑（刷新目录之后）
    S.app.workspace.trigger('link-brain:refresh-pages');
    await flush(); await flush();
    assert.strictEqual(globalThis.__count, 3);
    // 卸载后：监听摘掉，计时器清掉
    S.V.set('笔记.md', 'c');
    S.owner.removeChild(entry.child);
    await fire();
    S.V.set('笔记.md', 'd');
    await fire();
    assert.strictEqual(globalThis.__count, 3, '卸载后不再重跑');
    assert.strictEqual((S.V.handlers.modify || []).length, 0, 'vault 监听都摘了');
  } finally { global.setTimeout = realSet; global.clearTimeout = realClear; }
});

test('插件卸载（detach）：已画出的块逐个卸掉', async () => {
  const code = asset('lb-page-lib.js') + `
const LB = lbPageLib(dv, app, 'chat');
const host = LB.mountHost('x'); LB.keep(host, { version: 'v' });`;
  const S = setup({ '_archive/chat-page.js': code });
  const a = await S.run('chat-page.js');
  const hostA = a.el.nextElementSibling;
  assert.ok(hostA && hostA.classList.contains('lb-page-host'));
  assert.strictEqual(S.host.live.size, 1);
  S.host.detach();
  assert.strictEqual(S.host.live.size, 0);
  assert.ok(!hostA.parentNode, '插件卸载时页面 host 摘掉');
});

test('dv.el / paragraph：字符串按 Markdown 渲染进容器（兜底提示用）', async () => {
  const S = setup({ '_archive/p.js': 'dv.paragraph("**粗**"); dv.el("div", "x", { cls: "k" });' });
  const { el } = await S.run('p.js');
  assert.strictEqual(el.querySelector('p').textContent, '**粗**');
  assert.ok(el.querySelector('div.k'));
  assert.deepStrictEqual(S.obs.rendered, ['**粗**', 'x']);
});

test('旧 dataviewjs 引导（page-bootstrap.js）用同一段核心照样能跑', async () => {
  const dom = makeDom();
  const { app } = makeApp({ files: { 'Lib/_archive/old.js': 'globalThis.__old = { ver: dv.__lbCodeVer, app: !!app };' } });
  const container = dom.document.body.createEl('div');
  const dv = { container, current: () => ({ file: { folder: 'Lib/Pages' } }), paragraph: t => container.createEl('p', { text: t }) };
  const code = asset('page-bootstrap.js').replace(/__LB_SCRIPT__/g, 'old.js');
  await new (Object.getPrototypeOf(async function () {}).constructor)('dv', 'app', code)(dv, app);
  assert.ok(globalThis.__old && /^\d+:\d+$/.test(globalThis.__old.ver) && globalThis.__old.app);
  const code2 = asset('page-bootstrap.js').replace(/__LB_SCRIPT__/g, 'nope.js');
  await new (Object.getPrototypeOf(async function () {}).constructor)('dv', 'app', code2)(dv, app);
  assert.match(container.querySelector('p').textContent, /页面脚本没读到/);
});

test('1217 脚本换了（隐藏 ._archive 不发 modify）：checkCode 在拿到焦点 / 换标签时比版本，变了就用新代码重画那一块', async () => {
  const S = setup({ '_archive/vpage.js': "globalThis.__vrun = (globalThis.__vrun || 0) + 1; dv.container.createEl('p', { text: 'A ' + dv.__lbCodeVer });" });
  globalThis.__vrun = 0;
  const { el, entry } = await S.run('vpage.js');
  assert.ok(entry && !entry.lastError, String(entry && entry.lastError));
  assert.strictEqual(globalThis.__vrun, 1);
  await S.host.checkCode(); await S.host.idle();
  assert.strictEqual(globalThis.__vrun, 1, '没换脚本：不重跑');
  S.V.set('_archive/vpage.js', "globalThis.__vrun = (globalThis.__vrun || 0) + 1; dv.container.createEl('p', { text: 'B' });");
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__vrun, 2, '换了脚本：重跑一次');
  assert.strictEqual(el.querySelector('p').textContent, 'B', '用的是新代码');
  await S.host.checkCode(); await S.host.idle();
  assert.strictEqual(globalThis.__vrun, 2, '换完之后不再重跑');
});

test('1217（GPT 审查 #2）：新脚本出错 → 版本不推进；改好后下一次检查自动用新代码重画', async () => {
  const OK = n => `globalThis.__frun = (globalThis.__frun || 0) + 1; dv.container.createEl('p', { text: '${n}' });`;
  const S = setup({ '_archive/fpage.js': OK('A') });
  globalThis.__frun = 0;
  const { el } = await S.run('fpage.js');
  assert.strictEqual(el.querySelector('p').textContent, 'A');
  const err = console.error; console.error = () => {};
  try {
    // 同一份新脚本 B：第一次跑出错（比如读到一半 / 当时依赖没就绪），文件本身不再变
    globalThis.__fail = true;
    S.V.set('_archive/fpage.js', 'if (globalThis.__fail) throw new Error("坏了"); ' + OK('B'));
    await S.host.checkCode(); await S.host.idle(); await flush();
    assert.match(el.textContent, /页面出错了/);
  } finally { console.error = err; }
  globalThis.__fail = false;
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(el.querySelector('p') && el.querySelector('p').textContent, 'B', '版本没推进：下一次检查同一份脚本重试成功');
  const n = globalThis.__frun;
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__frun, n, '成功之后不再重跑');
});

test('1217（GPT 审查 #7）：已卸载 / 不在文档里的块，脚本换了也不跑', async () => {
  const S = setup({ '_archive/upage.js': "globalThis.__urun = (globalThis.__urun || 0) + 1;" });
  globalThis.__urun = 0;
  const { entry } = await S.run('upage.js');
  assert.strictEqual(globalThis.__urun, 1);
  entry.child.unload();
  S.V.set('_archive/upage.js', "globalThis.__urun = (globalThis.__urun || 0) + 1; /* v2 */");
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__urun, 1, '卸载的块不跑新脚本');
});

test('1217：attach 登记窗口 focus 和 active-leaf-change 两个触发', () => {
  const S = setup({});
  const dom = [], ws = [];
  S.plugin.registerDomEvent = (t, type, fn) => dom.push([t, type, typeof fn]);
  S.plugin.registerEvent = ref => ws.push(ref);
  const on = S.app.workspace.on;
  const names = [];
  S.app.workspace.on = (name, fn) => { names.push(name); return on ? on.call(S.app.workspace, name, fn) : { name }; };
  const g = globalThis.window; globalThis.window = globalThis.window || {};
  try { assert.ok(S.host.attach()); } finally { if (g === undefined) delete globalThis.window; }
  assert.ok(dom.some(([, type]) => type === 'focus'), '窗口 focus');
  assert.ok(names.includes('active-leaf-change') && ws.length >= 1, '换标签页');
});

test('1217（GPT 复审 #2）：首次渲染还在跑时被检查 → 等它跑完再比，同一版本不多跑一次', async () => {
  const S = setup({ '_archive/slow.js': "globalThis.__srun = (globalThis.__srun || 0) + 1; await new Promise(r => setTimeout(r, 30)); dv.container.createEl('p', { text: 'ok' });" });
  globalThis.__srun = 0;
  const p = S.run('slow.js');
  await flush(); await flush();
  await S.host.checkCode(); await S.host.idle();
  await p; await flush();
  assert.strictEqual(globalThis.__srun, 1, '只跑一次');
});

test('1217（GPT 复审 #3）：同一版本先跑成功、后来一次重跑失败 → 依赖恢复后检查会重试', async () => {
  const S = setup({ '_archive/same.js': "if (globalThis.__sfail) throw new Error('临时坏了'); dv.container.createEl('p', { text: 'ok ' + (globalThis.__scount = (globalThis.__scount || 0) + 1) });" });
  globalThis.__sfail = false; globalThis.__scount = 0;
  const { el, entry } = await S.run('same.js');
  assert.strictEqual(el.querySelector('p').textContent, 'ok 1');
  const err = console.error; console.error = () => {};
  try { globalThis.__sfail = true; await entry.rerun(); } finally { console.error = err; }
  assert.match(el.textContent, /页面出错了/);
  globalThis.__sfail = false;
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.ok(el.querySelector('p') && /^ok /.test(el.querySelector('p').textContent), '脚本没换，但上次失败了：照样重试成功');
  const n = globalThis.__scount;
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__scount, n, '成功之后不再重试');
});

test('1217（GPT 复审 #4）：检查发起的重跑，读脚本期间容器被摘掉（child 还在）→ 不跑新脚本', async () => {
  const S = setup({ '_archive/gone.js': "globalThis.__grun = (globalThis.__grun || 0) + 1;" });
  globalThis.__grun = 0;
  const { el } = await S.run('gone.js');
  assert.strictEqual(globalThis.__grun, 1);
  S.V.set('_archive/gone.js', "globalThis.__grun = (globalThis.__grun || 0) + 1; /* v2 */");
  const read = S.app.vault.adapter.read.bind(S.app.vault.adapter);
  S.app.vault.adapter.read = async f => { if (/gone\.js$/.test(f)) el.remove(); return read(f); };
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__grun, 1, '容器已摘掉：新脚本不跑');
});

test('1217（GPT 三审 #1）：同版本失败后的重试读脚本时容器被摘掉 → 失败记录保留，容器挂回后再检查能恢复', async () => {
  const S = setup({ '_archive/r1.js': "if (globalThis.__r1fail) throw new Error('临时坏了'); dv.container.createEl('p', { text: 'ok' });" });
  globalThis.__r1fail = false;
  const { el, entry } = await S.run('r1.js');
  const err = console.error; console.error = () => {};
  try { globalThis.__r1fail = true; await entry.rerun(); } finally { console.error = err; }
  assert.ok(entry.lastError, '留下失败记录');
  globalThis.__r1fail = false;
  // 同一版本命中编译缓存、不读文件：在加载阶段的 stat（检查自己那次之后的第 2 次）时摘掉容器
  const parent = el.parentNode, stat = S.app.vault.adapter.stat.bind(S.app.vault.adapter);
  let n = 0;
  S.app.vault.adapter.stat = async f => { const r = await stat(f); if (/r1\.js$/.test(f) && ++n === 2) el.remove(); return r; };
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.ok(entry.lastError, '这次没跑成：失败记录不清');
  parent.append(el);
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(el.querySelector('p') && el.querySelector('p').textContent, 'ok', '挂回后再检查：恢复');
});

test('1217（GPT 三审 #2）：一个页面的新脚本卡住不返回，不拖住别的页面的检查', async () => {
  const S = setup({ '_archive/hang.js': "dv.container.createEl('p', { text: 'h1' });", '_archive/other.js': "dv.container.createEl('p', { text: 'o1' });" });
  const { el: elH } = await S.run('hang.js');
  const { el: elO } = await S.run('other.js');
  let release; globalThis.__hang = new Promise(r => { release = r; });
  S.V.set('_archive/hang.js', "await globalThis.__hang; dv.container.createEl('p', { text: 'h2' });");
  S.V.set('_archive/other.js', "dv.container.createEl('p', { text: 'o2' });");
  try {
    // GPT 四审 #4：checkCode 要是等了卡住的重跑，这里会一直不返回——用真计时器 1 秒超时判失败（不然进程会以 0 提前退出、假通过）
    let tm; const late = new Promise((_, rej) => { tm = realTimeout(() => rej(new Error('checkCode 被卡住的页面拖住了')), 1000); });
    await Promise.race([S.host.checkCode(), late]); clearTimeout(tm);
    for (let i = 0; i < 10; i++) await flush();
    assert.strictEqual(elO.querySelector('p') && elO.querySelector('p').textContent, 'o2', '卡住的页不挡别的页');
  } finally { release(); }
  await S.host.idle(); await flush();
  assert.strictEqual(elH.querySelector('p').textContent, 'h2');
});

test('1217（GPT 三审 #3）：等 stat 期间普通重跑插进来 → 不再重复跑同一版本', async () => {
  const S = setup({ '_archive/r3.js': "globalThis.__r3 = (globalThis.__r3 || 0) + 1; dv.container.createEl('p', { text: 'A' });" });
  globalThis.__r3 = 0;
  const { entry } = await S.run('r3.js');
  S.V.set('_archive/r3.js', "globalThis.__r3 = (globalThis.__r3 || 0) + 1; dv.container.createEl('p', { text: 'B' });");
  const stat = S.app.vault.adapter.stat.bind(S.app.vault.adapter);
  let once = true;
  S.app.vault.adapter.stat = async f => { const r = await stat(f); if (once && /r3\.js$/.test(f)) { once = false; entry.rerun(); } return r; };
  await S.host.checkCode(); await S.host.idle(); await flush(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__r3, 2, 'A → B，不是 A → B → B');
});

test('1217（GPT 三审 #4）：检查那一轮要求连着，排在后面的普通重跑不继承', async () => {
  const S = setup({ '_archive/r4.js': "globalThis.__r4 = (globalThis.__r4 || 0) + 1;" });
  globalThis.__r4 = 0;
  const { el, entry } = await S.run('r4.js');
  S.V.set('_archive/r4.js', "globalThis.__r4 = (globalThis.__r4 || 0) + 1; /* v2 */");
  const read = S.app.vault.adapter.read.bind(S.app.vault.adapter);
  let once = true;
  S.app.vault.adapter.read = async f => { if (once && /r4\.js$/.test(f)) { once = false; el.remove(); entry.child.render(); } return read(f); };
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.strictEqual(globalThis.__r4, 2, '检查那一轮跳过（容器已摘），普通重跑照原样跑了一次');
});

test('1217（GPT 四审 #1）：两个持续失败的块不会互相触发补查、无限重试', async () => {
  const S = setup({ '_archive/fa.js': "dv.container.createEl('p', { text: 'a' });", '_archive/fb.js': "dv.container.createEl('p', { text: 'b' });" });
  await S.run('fa.js'); await S.run('fb.js');
  globalThis.__fa = 0; globalThis.__fb = 0;
  S.V.set('_archive/fa.js', "globalThis.__fa++; await new Promise(r => setTimeout(r, 5)); throw new Error('A 坏了');");
  S.V.set('_archive/fb.js', "globalThis.__fb++; await new Promise(r => setTimeout(r, 9)); throw new Error('B 坏了');");
  const err = console.error; console.error = () => {};
  try {
    await S.host.checkCode();
    await S.host.checkCode();   // 两块都还在跑时再来一次（换标签）→ 两块都记补查
    for (let i = 0; i < 30; i++) { await new Promise(r => realTimeout(r, 5)); }
    const a1 = globalThis.__fa, b1 = globalThis.__fb;
    for (let i = 0; i < 30; i++) { await new Promise(r => realTimeout(r, 5)); }
    assert.ok(a1 <= 3 && b1 <= 3, `补查有限：A ${a1} 次、B ${b1} 次`);
    assert.strictEqual(globalThis.__fa, a1, '没有外部检查后 A 不再重跑');
    assert.strictEqual(globalThis.__fb, b1, '没有外部检查后 B 不再重跑');
  } finally { console.error = err; }
});

test('1217（GPT 四审 #2）：首次加载读脚本时被检查（还没有 file）→ 不丢：跑完自己补查，用上新版本', async () => {
  const S = setup({ '_archive/first.js': "dv.container.createEl('p', { text: 'A' });" });
  const read = S.app.vault.adapter.read.bind(S.app.vault.adapter);
  let go; const gate = new Promise(r => { go = r; });
  let once = true;
  S.app.vault.adapter.read = async f => { const txt = await read(f); if (once && /first\.js$/.test(f)) { once = false; await gate; } return txt; };
  const p = S.run('first.js');
  await flush(); await flush();
  S.V.set('_archive/first.js', "dv.container.createEl('p', { text: 'B' });");
  await S.host.checkCode();
  go();
  const { el } = await p;
  for (let i = 0; i < 5; i++) { await S.host.idle(); await new Promise(r => realTimeout(r, 2)); }
  assert.strictEqual(el.querySelector('p').textContent, 'B', '首次跑完后自己补查到新版本');
});

test('1217（GPT 四审 #3）：stat 期间普通重跑已经跑完新版本 → 旧 stat 不作数，不再重复跑', async () => {
  const S = setup({ '_archive/s3.js': "globalThis.__s3 = (globalThis.__s3 || []).concat('A');" });
  globalThis.__s3 = [];
  const { entry } = await S.run('s3.js');
  S.V.set('_archive/s3.js', "globalThis.__s3 = (globalThis.__s3 || []).concat('B');");
  const stat = S.app.vault.adapter.stat.bind(S.app.vault.adapter);
  let once = true;
  S.app.vault.adapter.stat = async f => {
    const r = await stat(f);
    if (once && /s3\.js$/.test(f)) {
      once = false;
      S.V.set('_archive/s3.js', "globalThis.__s3 = (globalThis.__s3 || []).concat('C');");
      await entry.rerun();   // 普通刷新在 stat 返回前跑完了 C
    }
    return r;   // 返回的是旧的 B 版本
  };
  await S.host.checkCode(); await S.host.idle(); await flush();
  assert.deepStrictEqual(globalThis.__s3, ['A', 'C'], 'A → C，不是 A → C → C');
});

const settle = async S => { for (let i = 0; i < 6; i++) { await S.host.idle(); await new Promise(r => realTimeout(r, 3)); } };

test('1217（GPT 五审 #1）：两块共用一份脚本，第一块的 stat 期间第二块自己跑完了新版本 → 第二块不再重复跑', async () => {
  const S = setup({ '_archive/sh.js': "globalThis.__sh = (globalThis.__sh || []).concat(dv.container.dataset.k + ':A'); " });
  globalThis.__sh = [];
  const e1 = S.mkEl(); e1.dataset.k = '1'; const e2 = S.mkEl(); e2.dataset.k = '2';
  const { entry: x1 } = await S.run('sh.js', e1); const { entry: x2 } = await S.run('sh.js', e2);
  S.V.set('_archive/sh.js', "globalThis.__sh = (globalThis.__sh || []).concat(dv.container.dataset.k + ':B'); ");
  const stat = S.app.vault.adapter.stat.bind(S.app.vault.adapter);
  let once = true;
  S.app.vault.adapter.stat = async f => {
    const r = await stat(f);
    if (once && /sh\.js$/.test(f)) { once = false; S.V.set('_archive/sh.js', "globalThis.__sh = (globalThis.__sh || []).concat(dv.container.dataset.k + ':C'); "); await x2.rerun(); }
    return r;   // 旧的 B
  };
  await S.host.checkCode(); await settle(S);
  const runs2 = globalThis.__sh.filter(x => x.startsWith('2:'));
  assert.deepStrictEqual(runs2, ['2:A', '2:C'], '第二块：A → C，不是 A → C → C');
  assert.deepStrictEqual(globalThis.__sh.filter(x => x.startsWith('1:')).slice(-1), ['1:C'], '第一块最后也是 C');
});

test('1217（GPT 五审 #2）：stat 期间又成功跑了两次新版本 → 不再多跑最后那一版', async () => {
  const S = setup({ '_archive/d2.js': "globalThis.__d2 = (globalThis.__d2 || []).concat('A');" });
  globalThis.__d2 = [];
  const { entry } = await S.run('d2.js');
  S.V.set('_archive/d2.js', "globalThis.__d2 = (globalThis.__d2 || []).concat('B');");
  const stat = S.app.vault.adapter.stat.bind(S.app.vault.adapter);
  let n = 0;
  S.app.vault.adapter.stat = async f => {
    const r = await stat(f);
    if (/d2\.js$/.test(f)) {
      n++;
      if (n === 1) { S.V.set('_archive/d2.js', "globalThis.__d2 = (globalThis.__d2 || []).concat('C');"); await entry.rerun(); }   // 全局检查的 stat 期间
      if (n === 3) { S.V.set('_archive/d2.js', "globalThis.__d2 = (globalThis.__d2 || []).concat('D');"); await entry.rerun(); }   // 补查自己那次 stat 期间（第 2 次是 C 那次重跑加载时的 stat）
    }
    return r;
  };
  await S.host.checkCode(); await settle(S);
  assert.deepStrictEqual(globalThis.__d2, ['A', 'C', 'D'], 'A → C → D，不是 … → D → D');
});

test('1217（GPT 六审 #1）：两块共用脚本、第二块还在首次加载时开始检查 → 第二块首次跑完新版本后不再重复跑', async () => {
  const S = setup({ '_archive/fl.js': "globalThis.__fl = (globalThis.__fl || []).concat(dv.container.dataset.k + ':A'); " });
  globalThis.__fl = [];
  const e1 = S.mkEl(); e1.dataset.k = '1';
  const { entry: x1 } = await S.run('fl.js', e1);
  // 第二块开始首次加载，卡在 _readyPromise 上（还没 file、ver）
  let go; S.plugin._readyPromise = new Promise(r => { go = r; });
  const e2 = S.mkEl(); e2.dataset.k = '2';
  const p2 = S.run('fl.js', e2);
  await flush();
  S.V.set('_archive/fl.js', "globalThis.__fl = (globalThis.__fl || []).concat(dv.container.dataset.k + ':B'); ");
  const stat = S.app.vault.adapter.stat.bind(S.app.vault.adapter);
  let once = true;
  S.app.vault.adapter.stat = async f => {
    const r = await stat(f);
    if (once && /fl\.js$/.test(f)) {   // 检查第一块的 stat 期间：部署 C，第二块完成首次加载（跑的是 C）
      once = false;
      S.V.set('_archive/fl.js', "globalThis.__fl = (globalThis.__fl || []).concat(dv.container.dataset.k + ':C'); ");
      go(); await p2; await flush();
    }
    return r;   // 旧的 B
  };
  await S.host.checkCode(); await settle(S);
  assert.deepStrictEqual(globalThis.__fl.filter(x => x.startsWith('2:')), ['2:C'], '第二块只跑一次 C');
  assert.deepStrictEqual(globalThis.__fl.filter(x => x.startsWith('1:')).slice(-1), ['1:C']);
});

(async () => {
  let failed = 0;
  for (const [name, fn] of tests) {
    try { await fn(); console.log('ok  ' + name); }
    catch (e) { failed++; console.log('FAIL ' + name + '\n' + (e && e.stack || e)); }
  }
  console.log(`${tests.length - failed}/${tests.length} 过`);
  process.exit(failed ? 1 : 0);
})();
