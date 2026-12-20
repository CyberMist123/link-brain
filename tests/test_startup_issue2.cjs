// issue 2（Obsidian 启动和页面首次打开）：插件侧的启动行为，用打好的 main.js 在假 Obsidian 里跑一遍冷启动来锁。
//   1) 启动时间线：main.js 执行 → onload 各段 → 布局就绪 → 页面脚本，各记一个点、顺序对、同一页面脚本只记第一次；
//      页面脚本带名字（lb-page/<脚本>），报错堆栈里认得出是哪张页。
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { makeDom, makeWorkspace, ROOT } = require('./_fakedom.cjs');
const { makeObsidian } = require('./_fakeobsidian.cjs');

const MAIN_JS = path.join(ROOT, 'obsidian-plugins', 'link-brain-actions', 'main.js');
const tick = (ms = 20) => new Promise(r => setTimeout(r, ms));

// 一个临时库 + 假 Obsidian + 打好的插件。timers：1 秒以上的定时器不真等，记在 deferred 里由用例挑着跑。
function boot({ files = {}, settings = null, idle = false } = {}) {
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
  vm.runInContext(fs.readFileSync(MAIN_JS, 'utf8'), ctx, { filename: 'main.js' });
  const Plugin = ctx.module.exports;
  const ws = makeWorkspace();
  const layoutCbs = [];
  ws.layoutReady = false;
  ws.onLayoutReady = cb => { if (ws.layoutReady === true) cb(); else layoutCbs.push(cb); };
  const app = {
    workspace: ws,
    vault: { configDir: '.obsidian', adapter, on: () => ({}), offref() {}, getAbstractFileByPath: () => null, getMarkdownFiles: () => [], cachedRead: async () => '' },
    metadataCache: { getFileCache: () => null, getCache: () => null, on: () => ({}), offref() {} },
    plugins: { manifests: {}, enabledPlugins: new Set(), plugins: {} },
  };
  const p = new Plugin(app, { id: 'link-brain-actions', version: 'test', dir: '.obsidian/plugins/link-brain-actions' });
  app.plugins.plugins['link-brain-actions'] = p;
  const base = settings || { pageFormats: ['lb-page', 'dataviewjs'], features: Object.fromEntries(Plugin.FEATURE_KEYS.map(k => [k, false])),
    onboarding: { done: true, guideDone: true }, setup: { selected: [], aiSynced: true, firstRunAt: '2026-01-01T00:00:00+10:00' }, remote: { enabled: true, domain: 'https://lwa.example.com', port: 18099, folders: ['@xhs'] } };
  const counts = { loads: 0, saves: 0 };
  p.loadData = async () => { counts.loads++; return JSON.parse(JSON.stringify(base)); };
  p.saveData = async () => { counts.saves++; };
  const py = [];
  p.spawnPy = async args => { py.push((args || []).join(' ')); return { code: 0, json: { ok: true }, out: '', err: '', all: '', timedOut: false }; };
  const layoutReady = () => { ws.layoutReady = true; for (const cb of layoutCbs.splice(0)) cb(); };
  const runDeferred = async pick => { for (const d of [...deferred].sort((a, b) => a.ms - b.ms)) { if (d.cancelled || d.done || !pick(d)) continue; d.done = true; await d.fn(); await tick(30); } };
  const owner = new obs.Component(); owner.load();
  const openBlock = (source, sourcePath) => p.pageHost.process(source, dom.document.body.createEl('div', { cls: 'block-language-lb-page' }), { sourcePath, addChild: c => owner.addChild(c) });
  const cleanup = () => { try { p.unloading = true; p.onunload(); } catch {} fs.rmSync(vault, { recursive: true, force: true }); };
  return { vault, home, dom, obs, ctx, Plugin, p, app, ws, io, counts, py, deferred, required, errors, write, layoutReady, runDeferred, openBlock, cleanup };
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

(async () => {
  for (const [name, fn] of tests) {
    try { await fn(); }
    catch (e) { console.error('FAIL ' + name); console.error(e); process.exit(1); }
  }
  console.log(`PASS startup issue 2: ${tests.length} 项（${tests.map(t => t[0].split('：')[0]).join(' · ')}）`);
  process.exit(0);
})();
