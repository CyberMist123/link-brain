// issue 2（Obsidian 启动和页面首次打开）：插件侧的启动行为，用打好的 main.js 在假 Obsidian 里跑一遍冷启动来锁。
//   1) 启动时间线：main.js 执行 → onload 各段 → 布局就绪 → 页面脚本，各记一个点、顺序对、同一页面脚本只记第一次；
//      页面脚本带名字（lb-page/<脚本>），报错堆栈里认得出是哪张页。
//   2) 启动时只做必须做的：onload 只读一次 data.json（remote 段照样挂上）；布局就绪的回调里不同步读写 ~/.link-brain/config.json，
//      等空闲时才记；启动 20 秒后的目录补建先看有没有 catalog-dirty.json，没有就不起 Python；开库时给每个文件发的 create 不触发页面重跑。
//   3) 目录数据只读一遍：page-host 读页面脚本的同时先把 catalog-data.json 读起来，页面库来取同一份；两张页同时开只读一次、只解析一次；
//      只为认出来用新页面库的页面脚本预取（旧页面脚本不白读）；预取之后文件又变了就重读；仓根只找一次（布局变了 / 读不到脚本时重找）。
//   4) 空闲预热：最近用过目录页的库，界面出来几秒后把目录页的脚本和数据备好，真打开时不再读盘 / 解析；没用过 / 手机上不做。
//      插件自己要目录数据（状态文案登记表）走同一份缓存，不另读一遍。
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { makeDom, makeWorkspace, ROOT } = require('./_fakedom.cjs');
const { makeObsidian } = require('./_fakeobsidian.cjs');

const MAIN_JS = path.join(ROOT, 'obsidian-plugins', 'link-brain-actions', 'main.js');
const PAGE_LIB = fs.readFileSync(path.join(ROOT, 'link_brain', 'assets', 'lb-page-lib.js'), 'utf8');
// 用真页面库读目录数据的一张小页：读到就把数据交给 globalThis.__got[role]
const dataPage = role => PAGE_LIB + `\nconst LB = lbPageLib(dv, app, ${JSON.stringify(role)});\nconst d = await LB.data.load();\n(globalThis.__got = globalThis.__got || {})[${JSON.stringify(role)}] = d;\n`;
// 旧页面库的样子：不认识 plugin.catalogRead，自己读、自己放缓存
const OLD_LIB_PAGE = `const raw = await app.vault.adapter.read('_archive/catalog-data.json');\nconst p = app.plugins.plugins['link-brain-actions'];\nconst st = await app.vault.adapter.stat('_archive/catalog-data.json');\np.catalogCache = { version: st.mtime + ':' + st.size, root: '', data: JSON.parse(raw) };\n`;
const DATA = n => JSON.stringify({ schema: 1, built_at: '2026-12-20T00:00:00+11:00', items: Array.from({ length: n }, (_, i) => ({ id: 'xhs-' + i, title: '第 ' + i + ' 篇' })) });
const tick = (ms = 20) => new Promise(r => setTimeout(r, ms));

// 一个临时库 + 假 Obsidian + 打好的插件。timers：1 秒以上的定时器不真等，记在 deferred 里由用例挑着跑。
function boot({ files = {}, settings = null, idle = false, local = {} } = {}) {
  local = Object.fromEntries(Object.entries(local).map(([k, v]) => [k, JSON.stringify(v)]));
  const vault = fs.mkdtempSync(path.join(os.tmpdir(), 'lb-issue2-'));
  const home = path.join(vault, '.lbhome');
  fs.mkdirSync(home, { recursive: true });
  const write = (rel, text) => { const f = path.join(vault, rel); fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, text); };
  fs.mkdirSync(path.join(vault, '.obsidian', 'plugins', 'link-brain-actions'), { recursive: true });
  for (const [rel, text] of Object.entries(files)) write(rel, text);
  const dom = makeDom();
  const obs = makeObsidian(dom.document, { notices: [] });
  const io = { exists: [], stat: [], read: [] };
  const adapter = {
    getBasePath: () => vault,
    async exists(p) { io.exists.push(p); return fs.existsSync(path.join(vault, p)); },
    async stat(p) { io.stat.push(p); try { const s = fs.statSync(path.join(vault, p)); return { type: s.isDirectory() ? 'folder' : 'file', mtime: Math.round(s.mtimeMs), size: s.size }; } catch { return null; } },
    async list(p) { const out = { files: [], folders: [] }; try { for (const e of fs.readdirSync(path.join(vault, p), { withFileTypes: true })) (e.isDirectory() ? out.folders : out.files).push((p ? p + '/' : '') + e.name); } catch {} return out; },
    async read(p) { io.read.push(p); return fs.readFileSync(path.join(vault, p), 'utf8'); },
    async write(p, text) { write(p, text); }, async append() {}, async mkdir() {},
  };
  const deferred = [], required = [], errors = [];
  const env = { ...process.env, LINK_BRAIN_HOME: home };
  const ctx = {
    module: { exports: {} }, process: { ...process, env, platform: process.platform, versions: process.versions, pid: process.pid }, console: { ...console, debug() {}, error: (...a) => errors.push(a.map(x => (x && x.message) || String(x)).join(' ')) },
    Buffer, URL, clearInterval, setInterval: () => ({ unref() {} }), queueMicrotask,
    setTimeout: (fn, ms, ...a) => { if (Number(ms) >= 1000) { const t = { ms: Number(ms), fn: () => fn(...a), cancelled: false, unref() {} }; deferred.push(t); return t; } return setTimeout(fn, ms, ...a); },
    clearTimeout: t => { if (t && typeof t === 'object' && 'cancelled' in t) t.cancelled = true; else clearTimeout(t); },
    document: dom.document, window: { confirm: () => false, addEventListener() {}, removeEventListener() {} },
    MutationObserver: class { observe() {} disconnect() {} takeRecords() { return []; } },
    require: n => {
      required.push(n);
      if (n === 'obsidian') return obs;
      if (n === 'electron' || n === '@electron/remote') return { shell: { openPath: async () => '', openExternal: async () => {}, showItemInFolder() {} }, webUtils: {} };
      if (n === 'child_process') return { spawn() { throw new Error('测试里不许起进程'); } };
      return require(n);
    },
  };
  if (idle) ctx.requestIdleCallback = fn => setTimeout(() => fn({ timeRemaining: () => 50, didTimeout: false }), 0);
  vm.createContext(ctx);
  // 数「目录数据解析了几次」（带 "items" 的那种大对象）
  vm.runInContext(`(() => { const p = JSON.parse; globalThis.__dataParses = 0; JSON.parse = function (t, r) { if (typeof t === 'string' && t.includes('"items"') && t.includes('"built_at"')) globalThis.__dataParses++; return p(t, r); }; })();`, ctx);
  vm.runInContext(fs.readFileSync(MAIN_JS, 'utf8'), ctx, { filename: 'main.js' });
  const Plugin = ctx.module.exports;
  const ws = makeWorkspace();
  const vaultOn = {};   // vault 事件的监听（用例用 vaultEmit 发）
  const vaultEmit = (ev, file) => { for (const fn of [...(vaultOn[ev] || [])]) fn(file); };
  const layoutCbs = [];
  ws.layoutReady = false;
  ws.onLayoutReady = cb => { if (ws.layoutReady === true) cb(); else layoutCbs.push(cb); };
  const app = {
    workspace: ws,
    vault: { configDir: '.obsidian', adapter, on: (ev, fn) => { (vaultOn[ev] = vaultOn[ev] || []).push(fn); return { ev, fn }; }, offref(ref) { if (ref && vaultOn[ref.ev]) vaultOn[ref.ev] = vaultOn[ref.ev].filter(f => f !== ref.fn); },
      getAbstractFileByPath: () => null, getMarkdownFiles: () => [], cachedRead: async () => '' },
    metadataCache: { getFileCache: () => null, getCache: () => null, on: () => ({}), offref() {} },
    plugins: { manifests: {}, enabledPlugins: new Set(), plugins: {} },
    loadLocalStorage: k => (k in local ? JSON.parse(local[k]) : null),
    saveLocalStorage: (k, v) => { local[k] = JSON.stringify(v); },
  };
  const p = new Plugin(app, { id: 'link-brain-actions', version: 'test', dir: '.obsidian/plugins/link-brain-actions' });
  app.plugins.plugins['link-brain-actions'] = p;
  const base = settings || { pageFormats: ['lb-page', 'dataviewjs'], features: Object.fromEntries(Plugin.FEATURE_KEYS.map(k => [k, false])),
    onboarding: { done: true, guideDone: true }, setup: { selected: [], aiSynced: true, firstRunAt: '2026-01-01T00:00:00+10:00' }, remote: { enabled: true, domain: 'https://lwa.example.com', port: 18099, folders: ['@xhs'] } };
  const counts = { loads: 0, saves: 0 };
  p.loadData = async () => { counts.loads++; return JSON.parse(JSON.stringify(base)); };
  // 这里的库是真的临时目录：插件盯 data.json 用的是真 fs.watch，而用例收尾会把目录删掉——
  // Windows 上删掉正被盯着的目录，watcher 会抛 EPERM（没人接就整个进程退 1）。盯设置文件不在这份用例的范围里，关掉。
  p.watchSettingsFile = () => {};
  p.saveData = async () => { counts.saves++; };
  const py = [];
  p.spawnPy = async args => { py.push((args || []).join(' ')); return { code: 0, json: { ok: true }, out: '', err: '', all: '', timedOut: false }; };
  const layoutReady = () => { ws.layoutReady = true; for (const cb of layoutCbs.splice(0)) cb(); };
  const runDeferred = async pick => { for (const d of [...deferred].sort((a, b) => a.ms - b.ms)) { if (d.cancelled || d.done || !pick(d)) continue; d.done = true; await d.fn(); await tick(30); } };
  const owner = new obs.Component(); owner.load();
  const openBlock = (source, sourcePath) => p.pageHost.process(source, dom.document.body.createEl('div', { cls: 'block-language-lb-page' }), { sourcePath, addChild: c => owner.addChild(c) });
  const cleanup = () => { try { p.unloading = true; p.onunload(); } catch {} fs.rmSync(vault, { recursive: true, force: true }); };
  const localGet = k => (k in local ? JSON.parse(local[k]) : null);
  return { vault, home, dom, obs, ctx, Plugin, p, app, ws, io, counts, py, deferred, required, errors, write, layoutReady, runDeferred, openBlock, cleanup, vaultEmit, localGet, adapter };
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('启动时间线：main.js 执行 → onload 各段 → 布局就绪 → 页面脚本，顺序对、每张页只记第一次', async () => {
  const S = boot({ files: {
    '_archive/catalog-data.json': '{"schema":1,"items":[]}',
    '_archive/test-page.js': 'globalThis.__ran = (globalThis.__ran || 0) + 1;',
    '目录.md': '',
  } });
  try {
    await S.p.onload();
    S.layoutReady();
    const names = () => Array.from(S.p.bootTimeline().marks, m => m.name);   // 换成本域的数组（插件跑在 vm 里，数组原型不同）
    const want = ['main.js:eval', 'main.js:evaluated', 'onload:start', 'onload:settings', 'onload:located', 'onload:ready', 'onload:attached', 'onload:end', 'layout-ready'];
    assert.deepEqual(names().filter(n => want.includes(n)), want, '启动各段按顺序各记一次');
    const tl = S.p.bootTimeline();
    assert.equal(tl.onloadMs, S.p.onloadMs);
    assert.ok(['performance', 'date'].includes(tl.clock));
    for (let i = 1; i < tl.marks.length; i++) assert.ok(tl.marks[i].at >= tl.marks[i - 1].at, '时刻不倒退');
    assert.ok(tl.marks.every(m => typeof m.d === 'number' && m.d >= 0), '每个点带距上一个点的毫秒数');

    await S.openBlock('test-page.js', '目录.md');
    await S.openBlock('test-page.js', '目录.md');
    assert.equal(S.ctx.__ran, 2, '块跑了两次');
    const pageMarks = names().filter(n => n.startsWith('page:'));
    assert.deepEqual(pageMarks, ['page:block:test-page.js', 'page:loaded:test-page.js', 'page:ran:test-page.js'], '同一张页的三个点只记第一次');
    assert.equal(S.p.bootMarkOnce('page:block:test-page.js'), null);
    assert.ok(S.p.bootMark('自定义'), 'bootMark 每次都记');
  } finally { S.cleanup(); }
});

test('页面脚本带名字：报错堆栈里是 lb-page/<脚本>', async () => {
  const S = boot({ files: { '_archive/broken-page.js': 'function inner() { throw new Error("坏了"); }\ninner();', '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    const entry = await S.openBlock('broken-page.js', '目录.md');
    assert.ok(entry && entry.lastError, '脚本抛错记在 entry.lastError');
    assert.match(String(entry.lastError.stack), /lb-page\/broken-page\.js/, '堆栈里有页面脚本的名字');
  } finally { S.cleanup(); }
});

test('只读一次设置：onload 读一遍 data.json，remote 段照样挂上；外部改动后重读也只读一遍', async () => {
  const S = boot();
  try {
    await S.p.onload();
    assert.equal(S.counts.loads, 1, 'onload 期间 data.json 只读一次（以前 remote-ui 再读一遍）');
    assert.equal(S.counts.saves, 0, '老用户的设置不用在启动时再存');
    assert.equal(S.p.settings.remote.port, 18099, 'remote 段挂上了');
    assert.equal(S.p.settings.remote.domain, 'https://lwa.example.com');
    assert.deepEqual(Array.from(S.p.settings.remote.folders), ['@xhs']);
    S.counts.loads = 0;
    await S.p.onExternalSettingsChange();
    assert.equal(S.counts.loads, 1, '外部改了设置：重读一遍，remote 用同一份');
    assert.equal(S.p.settings.remote.port, 18099);
    S.counts.loads = 0;
    await S.p.remoteUI.attach();
    assert.equal(S.counts.loads, 1, '不带参数的 attach 照旧自己读盘（旧调用方）');
  } finally { S.cleanup(); }
});

test('布局就绪不做重活：Obsidian 目录等空闲时才记（不在回调里同步读写配置）', async () => {
  const S = boot({ files: { '_archive/catalog-data.json': '{"schema":1,"items":[]}' } });
  try {
    await S.p.onload();
    const cfg = path.join(S.home, 'config.json');
    S.layoutReady();
    await tick(30);
    assert.equal(fs.existsSync(cfg), false, '布局就绪那一刻还没碰 ~/.link-brain/config.json');
    assert.ok(S.deferred.some(d => d.ms === 3000 && !d.cancelled), '排在布局就绪 3 秒后');
    await S.runDeferred(d => d.ms === 3000);
    assert.ok(fs.existsSync(cfg), '空闲时记下了');
    const dirs = JSON.parse(fs.readFileSync(cfg, 'utf8')).obsidian_dirs;
    assert.equal(Object.values(dirs)[0], path.join(S.vault, '.obsidian'));
  } finally { S.cleanup(); }
});

test('空闲任务：插件卸载后不再跑；有 requestIdleCallback 时走它', async () => {
  const S = boot({ idle: true });
  try {
    await S.p.onload();
    let ran = 0;
    S.p.afterStartupIdle(() => { ran++; }, 1000);
    const cancel = S.p.afterStartupIdle(() => { ran += 10; }, 1000);
    cancel();
    await S.runDeferred(d => d.ms === 1000);
    await tick(30);
    assert.equal(ran, 1, '到点后经 requestIdleCallback 跑一次；取消的那个不跑');
    S.p.afterStartupIdle(() => { ran += 100; }, 1000);
    S.p.unloading = true;
    await S.runDeferred(d => d.ms === 1000);
    await tick(30);
    assert.equal(ran, 1, '卸载后不跑');
    S.p.unloading = false;
    S.p.afterStartupIdle(() => { throw new Error('里面出错'); }, 1000);
    S.p.afterStartupIdle(async () => { throw new Error('异步出错'); }, 1000);
    await S.runDeferred(d => d.ms === 1000);
    await tick(30);
    assert.equal(S.errors.filter(e => /空闲任务没做完/.test(e)).length, 2, '出错只记日志');
  } finally { S.cleanup(); }
});

test('启动后的目录补建：没有 catalog-dirty.json 不起 Python，有才起', async () => {
  const S = boot({ files: { '_archive/catalog-data.json': '{"schema":1,"items":[]}' } });
  try {
    await S.p.onload();
    S.p.currentBackend = () => ({ mode: 'managed', exe: 'link-brain', args: [], cwd: null });   // 后端装好了
    S.layoutReady();
    assert.ok(S.deferred.some(d => d.ms === 20000), '还是排在 20 秒后');
    await S.runDeferred(d => d.ms === 20000);
    assert.deepEqual(S.py, [], '目录没落后：不起进程');
    assert.equal(await S.p.rebuildCatalogIfDirty(), 'clean');
    S.write('_archive/catalog-dirty.json', '{"seq":1,"reasons":["sync"]}');
    assert.equal(await S.p.rebuildCatalogIfDirty(), 'spawned');
    assert.deepEqual(S.py, ['-m link_brain catalog --if-dirty'], '有待重建记号：照旧交给后端补建');
    // 查不了记号（adapter 出错）：照旧交给后端判断
    S.py.length = 0;
    S.app.vault.adapter.exists = async () => { throw new Error('EIO'); };
    assert.equal(await S.p.rebuildCatalogIfDirty(), 'spawned');
    assert.equal(S.py.length, 1);
  } finally { S.cleanup(); }
});

test('开库时的 create 不算改动：布局就绪前的 vault 事件不排页面重跑', async () => {
  const S = boot({ files: { '_archive/test-page.js': 'globalThis.__ran2 = (globalThis.__ran2 || 0) + 1;', '目录.md': '' } });
  try {
    await S.p.onload();
    await S.openBlock('test-page.js', '目录.md');
    assert.equal(S.ctx.__ran2, 1);
    const reruns = () => S.deferred.filter(d => d.ms === 2500 && !d.cancelled && !d.done).length;
    for (let i = 0; i < 50; i++) S.vaultEmit('create', { path: `Web/Xiaohongshu/n${i}.md` });
    assert.equal(reruns(), 0, '布局没就绪：不排重跑');
    S.layoutReady();
    S.vaultEmit('modify', { path: 'Web/Xiaohongshu/n1.md' });
    assert.equal(reruns(), 1, '布局就绪之后 .md 变了：照旧 2.5 秒后重跑');
    S.vaultEmit('modify', { path: '_archive/x.json' });
    assert.equal(reruns(), 1, '不是 .md 的照旧不理');
  } finally { S.cleanup(); }
});

const KNOWN = { 'lb-catalog-read': { 'catalog-page.js': 1, 'chat-page.js': 1 } };   // 上次启动已经认出这两张页用新页面库
const reads = (S, re) => S.io.read.filter(p => re.test(p)).length;

test('目录数据并行读：page-host 先把数据读起来，页面库取同一份（只读一次、只解析一次）', async () => {
  const S = boot({ local: KNOWN, files: { '_archive/catalog-data.json': DATA(40), '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    const entry = await S.openBlock('catalog-page.js', '目录.md');
    assert.ok(entry && !entry.lastError, String(entry && entry.lastError));
    assert.equal(S.ctx.__got.catalog.items.length, 40, '页面拿到了数据');
    assert.equal(reads(S, /catalog-data\.json$/), 1, '整份数据只读一次');
    assert.equal(S.ctx.__dataParses, 1, '只解析一次');
    const names = Array.from(S.p.bootTimeline().marks, m => m.name);
    assert.ok(names.indexOf('catalog:read-start') >= 0 && names.indexOf('catalog:read-start') < names.indexOf('page:loaded:catalog-page.js'), '数据在页面脚本读好之前就读起来了');
    assert.ok(S.io.read.indexOf('_archive/catalog-data.json') <= S.io.read.indexOf('_archive/catalog-page.js') + 1, '读数据不排在「读完 + 编译完页面脚本」后面');
    assert.equal(S.p.catalogCache.data, S.ctx.__got.catalog, '解析好的照旧放 catalogCache');
    await tick(5);
    assert.equal(S.p._catalogRead, null, '文本交出去下一拍就放手');
    // 再开一次：走缓存，不读、不预取
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(reads(S, /catalog-data\.json$/), 1);
    assert.equal(S.ctx.__dataParses, 1);
  } finally { S.cleanup(); }
});

test('两张页同时开：目录数据只读一次、只解析一次', async () => {
  const S = boot({ local: KNOWN, files: { '_archive/catalog-data.json': DATA(25), '_archive/catalog-page.js': dataPage('catalog'), '_archive/chat-page.js': dataPage('chat'), '目录.md': '', '问.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    await Promise.all([S.openBlock('catalog-page.js', '目录.md'), S.openBlock('chat-page.js', '问.md')]);
    assert.equal(S.ctx.__got.catalog.items.length, 25);
    assert.equal(S.ctx.__got.chat, S.ctx.__got.catalog, '两张页拿到的是同一个对象');
    assert.equal(reads(S, /catalog-data\.json$/), 1, '只读一次');
    assert.equal(S.ctx.__dataParses, 1, '只解析一次');
  } finally { S.cleanup(); }
});

test('第一次用新页面库：这次不预取，页面库自己来取（合并成一次读），并记下下次可以预取', async () => {
  const S = boot({ files: { '_archive/catalog-data.json': DATA(5), '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.ctx.__got.catalog.items.length, 5);
    assert.equal(reads(S, /catalog-data\.json$/), 1);
    assert.ok(!Array.from(S.p.bootTimeline().marks, m => m.name).includes('catalog:read-start'), '没认出来之前不预取');
    assert.deepEqual(S.localGet('lb-catalog-read'), { 'catalog-page.js': 1 }, '认出来了：记在本机');
  } finally { S.cleanup(); }
});

test('旧页面脚本（不认识 catalogRead）：不为它预取；记号是错的就自己纠正', async () => {
  const S = boot({ local: KNOWN, files: { '_archive/catalog-data.json': DATA(5), '_archive/catalog-page.js': OLD_LIB_PAGE, '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.p.catalogCache.data.items.length, 5, '旧页面照旧自己读到了');
    assert.deepEqual(S.localGet('lb-catalog-read'), { 'chat-page.js': 1 }, '这张页没来取：记号抹掉，下次启动不再为它白读');
    assert.equal(reads(S, /catalog-data\.json$/), 2, '这一次白读了一遍（记号是上一版留下的），仅此一次');
    await S.runDeferred(d => d.ms === 4000);
    assert.equal(S.p._catalogRead, null, '没人取的文本不留着');
    // 同样的旧页面、没有记号：一遍都不多读
    const T = boot({ files: { '_archive/catalog-data.json': DATA(5), '_archive/catalog-page.js': OLD_LIB_PAGE, '目录.md': '' } });
    try {
      await T.p.onload(); T.layoutReady();
      await T.openBlock('catalog-page.js', '目录.md');
      assert.equal(reads(T, /catalog-data\.json$/), 1);
      assert.equal(T.localGet('lb-catalog-read'), null, '没证据就不记');
    } finally { T.cleanup(); }
  } finally { S.cleanup(); }
});

test('预取之后文件又变了：版本对不上就重读，页面拿到新的', async () => {
  const S = boot({ local: KNOWN, files: { '_archive/catalog-data.json': DATA(3), '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    const file = '_archive/catalog-data.json';
    assert.equal(S.p.catalogPrefetch({ file, script: 'catalog-page.js' }), true);
    assert.equal(S.p.catalogPrefetch({ file, script: 'catalog-page.js' }), false, '已经在读：不重复发起');
    await S.p._catalogRead.text;
    await tick(15);
    S.write(file, DATA(9));   // 另一个进程重建了目录
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.ctx.__got.catalog.items.length, 9, '拿到的是新内容');
    const st = fs.statSync(path.join(S.vault, file));
    assert.equal(S.p.catalogCache.version, `${Math.round(st.mtimeMs)}:${st.size}`, '缓存记在新版本名下');
    // 读不到：catalogRead 抛给页面库，页面库退回自己读（照旧报错）；不留在途记录
    fs.rmSync(path.join(S.vault, file));
    await assert.rejects(S.p.catalogRead({ file, version: '1:1' }));
    await tick(5);
    assert.equal(S.p._catalogRead, null);
    assert.equal(S.p.catalogPrefetch({ file: '', script: 'catalog-page.js' }), false);
    assert.equal(S.p.catalogPrefetch({ file, script: '没见过的页.js' }), false);
  } finally { S.cleanup(); }
});

test('页面库兼容：插件的 catalogRead 出错 / 没有这个方法时照旧自己读', async () => {
  const S = boot({ files: { '_archive/catalog-data.json': DATA(4), '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    S.p.catalogRead = async () => { throw new Error('坏了'); };
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.ctx.__got.catalog.items.length, 4, 'catalogRead 抛错：页面库自己读');
    S.p.catalogCache = null; S.ctx.__got = {};
    S.p.catalogRead = undefined;   // 旧插件
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.ctx.__got.catalog.items.length, 4, '旧插件没有 catalogRead：页面库自己读');
    assert.equal(S.p.catalogCache.data, S.ctx.__got.catalog);
  } finally { S.cleanup(); }
});

test('仓根只找一次：同一目录的块再跑不再问盘；布局变了 / 读不到脚本时重找', async () => {
  const S = boot({ files: { '_archive/note-box.js': 'globalThis.__box = (globalThis.__box || 0) + 1;', 'Web/Xiaohongshu/a.md': '', 'Web/Xiaohongshu/b.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    S.io.exists.length = 0;
    await S.openBlock('note-box.js', 'Web/Xiaohongshu/a.md');
    const first = S.io.exists.length;
    assert.equal(first, 6, '第一次：从笔记所在目录往上找，每层问两次');
    await S.openBlock('note-box.js', 'Web/Xiaohongshu/b.md');
    assert.equal(S.io.exists.length, first, '同一目录的第二篇：不再问盘');
    assert.equal(S.ctx.__box, 2);
    // 插件认出的布局变了（换成隐藏布局）：记住的作废，重找
    fs.renameSync(path.join(S.vault, '_archive'), path.join(S.vault, '._archive'));
    S.p.archiveDir = '._archive'; S.p.trashDir = '._trash'; S.p.archiveLayout = 'hidden';
    await S.openBlock('note-box.js', 'Web/Xiaohongshu/a.md');
    assert.equal(S.ctx.__box, 3, '换了布局照样找得到脚本');
    assert.ok(S.io.exists.length > first, '重找了一次');
    // 在 Obsidian 外面又换回去、插件还不知道：用记住的位置读不到脚本 → 重找一次 → 照样跑
    fs.renameSync(path.join(S.vault, '._archive'), path.join(S.vault, '_archive'));
    const entry = await S.openBlock('note-box.js', 'Web/Xiaohongshu/b.md');
    assert.ok(entry && !entry.lastError, String(entry && entry.lastError));
    assert.equal(S.ctx.__box, 4);
    // 脚本本来就不在：照原样报，不反复找
    const n = S.io.exists.length;
    const miss = await S.openBlock('no-such-page.js', 'Web/Xiaohongshu/b.md');
    assert.ok(miss && miss.lastError, '读不到照旧记在 lastError');
    assert.equal(S.io.exists.length, n + 6, '只重找一次');
  } finally { S.cleanup(); }
});

test('空闲预热：最近用过目录页 → 界面出来后把脚本和数据备好，真打开时一次盘都不再读', async () => {
  const local = { ...KNOWN, 'lb-catalog-opened': Date.now() - 3600 * 1000 };
  const S = boot({ local, files: { '_archive/catalog-data.json': DATA(30), '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    assert.equal(reads(S, /catalog-(data\.json|page\.js)$/), 0, 'onload 不读目录数据、不读页面脚本');
    S.layoutReady();
    await tick(30);
    assert.equal(reads(S, /catalog-(data\.json|page\.js)$/), 0, '布局就绪那一刻也不读：排在 4 秒后的空闲时段');
    assert.ok(S.deferred.some(d => d.ms === 4000 && !d.cancelled));
    await S.runDeferred(d => d.ms === 4000);
    await tick(30);
    assert.equal(S.p.catalogCache.data.items.length, 30, '数据解析好了，放在 catalogCache');
    assert.equal(S.p.catalogCache.root, '');
    assert.equal(reads(S, /catalog-data\.json$/), 1);
    assert.equal(reads(S, /catalog-page\.js$/), 1, '页面脚本读好、编译好了');
    const names = Array.from(S.p.bootTimeline().marks, m => m.name);
    assert.ok(names.includes('prewarm:start') && names.includes('prewarm:done'));
    const statsBefore = S.io.stat.length;
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.ctx.__got.catalog, S.p.catalogCache.data, '页面用的就是预热好的那份');
    assert.equal(reads(S, /catalog-data\.json$/), 1, '打开目录：不再读数据');
    assert.equal(reads(S, /catalog-page\.js$/), 1, '也不再读、不再编译脚本');
    assert.equal(S.ctx.__dataParses, 1, '只解析过一次');
    assert.ok(S.io.stat.length - statsBefore <= 2, '只核对两个版本（脚本、数据）');
    assert.equal(await S.p.prewarmCatalog(), 'warm', '已经备好：再调什么都不读');
    assert.equal(reads(S, /catalog-(data\.json|page\.js)$/), 2);
  } finally { S.cleanup(); }
});

test('空闲预热的边界：没用过目录页的库不做；打开过才记时间；数据不在不炸', async () => {
  const S = boot({ files: { '_archive/catalog-data.json': DATA(3), '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    await S.runDeferred(d => d.ms === 4000);
    assert.equal(S.p.catalogCache, undefined, '最近没打开过目录页：不预热');
    assert.equal(reads(S, /catalog-(data\.json|page\.js)$/), 0);
    assert.equal(await S.p.prewarmCatalog(), 'not-used-lately');
    await S.openBlock('catalog-page.js', '目录.md');
    assert.ok(Date.now() - S.localGet('lb-catalog-opened') < 5000, '真打开了一次：记下时间，下次启动才预热');
    // 两周前打开的不算最近
    const T = boot({ local: { 'lb-catalog-opened': Date.now() - 15 * 24 * 3600 * 1000 }, files: { '_archive/catalog-data.json': DATA(3) } });
    try { await T.p.onload(); assert.equal(await T.p.prewarmCatalog(), 'not-used-lately'); } finally { T.cleanup(); }
    // 记号在、数据却不在（库被清空）：不炸，记一个失败的点
    const U = boot({ local: { 'lb-catalog-opened': Date.now() } });
    try {
      await U.p.onload();
      assert.equal(await U.p.prewarmCatalog(), 'failed');
      assert.ok(Array.from(U.p.bootTimeline().marks, m => m.name).includes('prewarm:failed'));
      U.p.unloading = true;
      assert.equal(await U.p.prewarmCatalog(), 'skip');
    } finally { U.cleanup(); }
  } finally { S.cleanup(); }
});

test('插件自己要目录数据：状态文案登记表走同一份缓存，不另读另解析', async () => {
  const withReg = JSON.stringify({ schema: 1, built_at: '2026-12-20T00:00:00+11:00', items: [{ id: 'xhs-1', title: '一' }], state_registry: { 'NEEDS_HUMAN.X': { label: '要人处理' } } });
  const S = boot({ files: { '_archive/catalog-data.json': withReg, '_archive/catalog-page.js': dataPage('catalog'), '目录.md': '' } });
  try {
    await S.p.onload();
    S.layoutReady();
    const reg = await S.p.stateRegistry();
    assert.equal(reg['NEEDS_HUMAN.X'].label, '要人处理');
    assert.equal(reads(S, /catalog-data\.json$/), 1);
    assert.equal(S.p.catalogCache.data.items.length, 1, '读到的整份留在 catalogCache，不扔');
    await S.p.stateRegistry();
    await S.openBlock('catalog-page.js', '目录.md');
    assert.equal(S.ctx.__got.catalog, S.p.catalogCache.data, '随后打开目录页：用同一份');
    assert.equal(reads(S, /catalog-data\.json$/), 1, '全程只读一次');
    assert.equal(S.ctx.__dataParses, 1, '只解析一次');
    assert.equal((await S.p.loadCatalogData()).items.length, 1);
    // 数据不在：登记表给空对象，不抛
    const T = boot();
    try { await T.p.onload(); assert.deepEqual({ ...(await T.p.stateRegistry()) }, {}); await assert.rejects(T.p.loadCatalogData()); } finally { T.cleanup(); }
  } finally { S.cleanup(); }
});

(async () => {
  for (const [name, fn] of tests) {
    try { await fn(); }
    catch (e) { console.error('FAIL ' + name); console.error(e); process.exit(1); }
  }
  console.log(`PASS startup issue 2: ${tests.length} 项（${tests.map(t => t[0].split('：')[0]).join(' · ')}）`);
  process.exit(0);
})();
