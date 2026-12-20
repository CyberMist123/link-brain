// 插件启动 / 页面首开「插件自己占多少」的 node 基准（issue 2）。不要 Windows、不要 Obsidian、不联网、不起 Python。
//
// 量什么（每一项都是「插件自己的代码」在假 Obsidian 里花的，不含 Obsidian 本体、不含真实渲染）：
//   启动：main.js 读盘 / 编译 / 顶层执行 / onload / 布局就绪回调里同步占的时间；onload 期间读了几次 data.json；
//         启动后 25 秒内排了哪些延后的事、其中拉起几次 Python；空闲预热（有的话）读了什么。
//   目录首开的数据链路：从 lb-page 块开始处理，到页面脚本拿到解析好的目录数据为止（找仓根 → 读 / 编译页面脚本 → 读 / 解析 catalog-data）。
//         页面脚本 = 被测版本的 lb-page-lib.js + catalog-search.js + 一小段探针 + catalog-view.js（只编译、不执行渲染：
//         渲染要真实浏览器，这里量不了）。记：耗时、adapter 调用次数、整份目录数据读了几次 / 解析了几次。
//   打开一篇笔记时批注块的载入前半段（page-host 找仓根 + 核对脚本版本）：adapter 调用次数和耗时。
//
// 量不了的（要在真实 Obsidian 里用 tests/perf/bench_catalog_obsidian.mjs 复测）：Obsidian 自己的启动、样式和布局、
//   卡片渲染、封面解码、Windows 上冷盘 / 杀毒扫描的读盘时间。--io-ms / --mb-ms 可以给每次 adapter 调用加一段模拟的等待，
//   用来看「调用次数少了、读盘并行了」在慢盘上值多少——那是模型，不是实测，结果里单独标出。
//
// 新旧版对比：新旧交替跑、每次量都起一个新的 node 进程；跑完再把先后顺序对调跑一遍（同样的轮数），两种顺序分开报、再合并报。
//
// 用法：
//   node tests/perf/bench_plugin_boot.mjs --vault <合成库> [--base-rev <git 版本，默认 origin/main>] [--rounds 8] [--out result.json]
//   node tests/perf/bench_plugin_boot.mjs --vault <合成库> --no-base            只量当前工作区
//   选项：--base-dir <另一份检出的仓> 代替 --base-rev；--io-ms 5 --mb-ms 30 加模拟读盘等待；--scenarios boot,cold,idle,two,note
// 合成库：python tests/perf/build_large_vault.py --out <目录> --n 3500
// 先跑 npm run build（被测的是 obsidian-plugins/link-brain-actions/main.js 这个构建产物）。

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { createRequire } from 'node:module';
import { execFileSync, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');
const require = createRequire(import.meta.url);
const PLUGIN_REL = 'obsidian-plugins/link-brain-actions';
const ASSET_REL = 'link_brain/assets';
const ASSETS = ['lb-page-lib.js', 'catalog-search.js', 'catalog-view.js'];
const ALL_SCENARIOS = ['boot', 'cold', 'idle', 'two', 'note'];
const now = () => Number(process.hrtime.bigint()) / 1e6;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const round = (x, n = 1) => (typeof x === 'number' && Number.isFinite(x) ? Math.round(x * 10 ** n) / 10 ** n : null);

function parseArgs(argv) {
  const o = { vault: '', baseRev: 'origin/main', baseDir: '', noBase: false, rounds: 8, out: '', ioMs: 0, mbMs: 0, scenarios: ALL_SCENARIOS, child: '' };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], v = argv[i + 1];
    if (a === '--vault') { o.vault = v; i++; }
    else if (a === '--base-rev') { o.baseRev = v; i++; }
    else if (a === '--base-dir') { o.baseDir = v; i++; }
    else if (a === '--no-base') o.noBase = true;
    else if (a === '--rounds') { o.rounds = Math.max(1, Number(v) || 1); i++; }
    else if (a === '--out') { o.out = v; i++; }
    else if (a === '--io-ms') { o.ioMs = Math.max(0, Number(v) || 0); i++; }
    else if (a === '--mb-ms') { o.mbMs = Math.max(0, Number(v) || 0); i++; }
    else if (a === '--scenarios') { o.scenarios = String(v).split(',').map(s => s.trim()).filter(s => ALL_SCENARIOS.includes(s)); i++; }
    else if (a === '--child') { o.child = v; i++; }
  }
  return o;
}

// ───────────────────────── 子进程：量一次 ─────────────────────────

// 被测版本的页面脚本：页面库 + 搜索 + 探针 + 目录页（探针拿到数据就返回，后面的目录页代码只被编译、不执行）
function probePageScript(dir, role) {
  const read = f => fs.readFileSync(path.join(dir, f), 'utf8');
  const probe = `\n{ const __lbProbeLB = lbPageLib(dv, app, ${JSON.stringify(role)}); const __lbProbeData = await __lbProbeLB.data.load();`
    + ` if (typeof globalThis.__lbBenchProbe === 'function') { globalThis.__lbBenchProbe(${JSON.stringify(role)}, __lbProbeData); return; } }\n`;
  return read('lb-page-lib.js') + '\n' + read('catalog-search.js') + '\n' + probe + read('catalog-view.js') + '\n';
}
// 批注块的替身：只有页面库 + 探针（量的是 page-host 这一侧：找仓根、核对脚本版本）
function probeNoteScript(dir) {
  return fs.readFileSync(path.join(dir, 'lb-page-lib.js'), 'utf8')
    + `\nif (typeof globalThis.__lbBenchProbe === 'function') globalThis.__lbBenchProbe('note', null);\n`;
}

async function childMain(cfg) {
  const { makeDom, makeWorkspace } = require(path.join(ROOT, 'tests', '_fakedom.cjs'));
  const { makeObsidian } = require(path.join(ROOT, 'tests', '_fakeobsidian.cjs'));
  const VAULT = cfg.vault;
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'lb-boot-'));
  process.env.LINK_BRAIN_HOME = path.join(tmp, 'lbhome');   // recordObsidianDir 之类只写这里，不碰真的 ~/.link-brain
  fs.mkdirSync(process.env.LINK_BRAIN_HOME, { recursive: true });
  const overlay = {   // 库里的页面脚本换成被测版本的（库本身不动）
    '_archive/catalog-page.js': path.join(tmp, 'catalog-page.js'),
    '_archive/chat-page.js': path.join(tmp, 'chat-page.js'),
    '_archive/annotate-view.js': path.join(tmp, 'annotate-view.js'),
  };
  fs.writeFileSync(overlay['_archive/catalog-page.js'], probePageScript(cfg.assets, 'catalog'));
  fs.writeFileSync(overlay['_archive/chat-page.js'], probePageScript(cfg.assets, 'chat'));
  fs.writeFileSync(overlay['_archive/annotate-view.js'], probeNoteScript(cfg.assets));

  // adapter：真读盘 + 计数 + 可选的模拟等待
  const io = { exists: 0, stat: 0, read: 0, list: 0, bytes: 0, dataReads: 0, log: [] };
  const real = p => overlay[p] || path.join(VAULT, p);
  const lag = async (kind, p, bytes = 0) => {
    io[kind]++; io.log.push(kind + ' ' + p);
    const ms = cfg.ioMs + (bytes ? cfg.mbMs * bytes / 1048576 : 0);
    if (ms > 0) await sleep(ms);
  };
  const adapter = {
    getBasePath: () => VAULT,
    async exists(p) { await lag('exists', p); return fs.existsSync(real(p)); },
    async stat(p) { await lag('stat', p); try { const s = await fs.promises.stat(real(p)); return { type: s.isDirectory() ? 'folder' : 'file', mtime: Math.round(s.mtimeMs), ctime: Math.round(s.ctimeMs), size: s.size }; } catch { return null; } },
    async list(p) { await lag('list', p); const out = { files: [], folders: [] }; try { for (const e of await fs.promises.readdir(real(p), { withFileTypes: true })) (e.isDirectory() ? out.folders : out.files).push((p ? p + '/' : '') + e.name); } catch {} return out; },
    async read(p) {
      const text = await fs.promises.readFile(real(p), 'utf8');
      if (/catalog-data\.json$/.test(p)) io.dataReads++;
      io.bytes += Buffer.byteLength(text);
      await lag('read', p, Buffer.byteLength(text));
      return text;
    },
    async append() {}, async write() {}, async mkdir() {},
  };

  const dom = makeDom();
  const obs = makeObsidian(dom.document, { notices: [] });
  const deferred = [];   // 1 秒以上的定时器不真等：记下来，量完启动后按时间顺序挑着跑
  const spawns = [];
  const ctx = {
    module: { exports: {} }, process, clearTimeout, clearInterval, console: { ...console, debug() {}, log() {}, warn() {}, error() {} }, Buffer, URL, performance,
    setTimeout: (fn, ms, ...a) => { if (Number(ms) >= 1000) { const t = { ms: Number(ms), fn: () => fn(...a), unref() {}, ref() {}, cancelled: false }; deferred.push(t); return t; } return setTimeout(fn, ms, ...a); },
    setInterval: () => ({ unref() {}, ref() {} }),   // 每秒轮询状态文件之类：基准里不跑
    queueMicrotask, document: dom.document, window: { confirm: () => false, addEventListener() {}, removeEventListener() {} },
    MutationObserver: class { observe() {} disconnect() {} takeRecords() { return []; } },
    require: n => {
      if (n === 'obsidian') return obs;
      if (n === 'electron' || n === '@electron/remote') return { shell: { openPath: async () => '', openExternal: async () => {}, showItemInFolder() {} }, webUtils: {} };
      if (n === 'child_process') return { spawn(...a) { spawns.push(a); throw new Error('基准里不起进程'); }, execFile() { throw new Error('基准里不起进程'); } };
      return require(n);
    },
  };
  ctx.clearTimeout = t => { if (t && typeof t === 'object' && 'cancelled' in t) t.cancelled = true; else clearTimeout(t); };
  vm.createContext(ctx);
  // 数「整份目录数据解析了几次」：页面脚本和插件都在这个上下文里跑
  vm.runInContext(`(() => { const p = JSON.parse; globalThis.__lbBigParses = 0; JSON.parse = function (t, r) { if (typeof t === 'string' && t.length > 1000000) globalThis.__lbBigParses++; return p(t, r); }; })();`, ctx);

  const res = { rev: cfg.label, scenario: cfg.scenario, ioMs: cfg.ioMs, mbMs: cfg.mbMs };
  let t = now();
  const src = fs.readFileSync(cfg.main, 'utf8');
  res.mainBytes = Buffer.byteLength(src);
  res.readMs = round(now() - t, 2);
  t = now();
  const script = new vm.Script(src, { filename: 'main.js' });
  res.compileMs = round(now() - t, 2);
  t = now();
  script.runInContext(ctx);
  res.evalMs = round(now() - t, 2);
  const Plugin = ctx.module.exports;

  const localStore = cfg.firstLaunch ? {} : { 'lb-catalog-read': JSON.stringify({ 'catalog-page.js': 1, 'chat-page.js': 1 }), 'lb-catalog-opened': JSON.stringify(Date.now() - 3600000) };
  const ws = makeWorkspace();
  const layoutCbs = [];
  ws.layoutReady = false;
  ws.onLayoutReady = cb => { if (ws.layoutReady === true) cb(); else layoutCbs.push(cb); };
  const app = {
    workspace: ws,
    vault: { configDir: '.obsidian', adapter, on: () => ({}), offref() {}, getAbstractFileByPath: () => null, getMarkdownFiles: () => [], cachedRead: async () => '' },
    metadataCache: { getFileCache: () => null, getCache: () => null, on: () => ({}), offref() {} },
    plugins: { manifests: {}, enabledPlugins: new Set(), plugins: {} },
    // 按库的 localStorage：量的是「不是第一次用这一版」的启动——上一次启动已经认出页面脚本用的是新页面库
    //（插件只为认出来的页面脚本预取目录数据；第一次启动和旧版一样不预取）。旧版插件不读这个记号。
    loadLocalStorage: k => (k in localStore ? JSON.parse(localStore[k]) : null),
    saveLocalStorage: (k, v) => { localStore[k] = JSON.stringify(v); },
  };
  const p = new Plugin(app, { id: 'link-brain-actions', version: 'bench', dir: '.obsidian/plugins/link-brain-actions' });
  app.plugins.plugins['link-brain-actions'] = p;
  // 老用户的设置：该写的都写过了，onload 不用再存盘
  const features = Object.fromEntries((Plugin.FEATURE_KEYS || []).map(k => [k, false]));
  const settings = { pageFormats: ['lb-page', 'dataviewjs'], features, onboarding: { done: true, guideDone: true }, setup: { selected: [], aiSynced: true, firstRunAt: '2026-01-01T00:00:00+10:00' } };
  let loads = 0, saves = 0;
  p.loadData = async () => { loads++; return JSON.parse(JSON.stringify(settings)); };
  p.saveData = async () => { saves++; };
  const pyCalls = [];
  p.spawnPy = async args => { pyCalls.push((args || []).join(' ')); return { code: 0, json: { ok: true }, out: '', err: '', all: '', timedOut: false }; };

  t = now();
  await p.onload();
  res.onloadMs = round(now() - t, 2);
  res.onloadSelfMs = p.onloadMs ?? null;
  res.loadDataDuringOnload = loads;
  res.saveDataDuringOnload = saves;
  // 合成库旁边没有后端程序：基准里当它装好了（否则「后端没装」会挡住启动后那次目录补建，量不出它拉不拉 Python）
  p.currentBackend = () => ({ mode: 'managed', exe: 'link-brain', args: [], cwd: null });
  t = now();
  ws.layoutReady = true;
  for (const cb of layoutCbs.splice(0)) { try { cb(); } catch {} }
  res.layoutCallbacksSyncMs = round(now() - t, 2);
  res.startupCpuMs = round(res.compileMs + res.evalMs + res.onloadMs + res.layoutCallbacksSyncMs, 2);
  await sleep(30);   // 让 onload 里放出去的小读（同步状态等）落地
  const afterBoot = { ...io, log: undefined };

  const runDeferred = async (pick) => {
    const ran = [];
    for (const d of [...deferred].sort((a, b) => a.ms - b.ms)) {
      if (d.cancelled || d.done || !pick(d)) continue;
      d.done = true;
      const a = now();
      try { await d.fn(); } catch {}
      await sleep(60);
      ran.push({ ms: d.ms, tookMs: round(now() - a - 60, 1) });
    }
    return ran;
  };

  const el = () => dom.document.body.createEl('div', { cls: 'block-language-lb-page' });
  const owner = new obs.Component(); owner.load();
  const mdCtx = sourcePath => ({ sourcePath, addChild: c => owner.addChild(c) });
  const probes = new Map();   // 角色 → 这一次打开在等的回调（两张页同时开时各等各的）
  ctx.__lbBenchProbe = (r, data) => { const h = probes.get(r); if (h) { probes.delete(r); h(data); } };
  const openPage = (source, sourcePath, role) => new Promise((resolve, reject) => {
    const before = { exists: io.exists, stat: io.stat, read: io.read, dataReads: io.dataReads, parses: ctx.__lbBigParses };
    const t0 = now();
    const timer = setTimeout(() => { probes.delete(role); reject(new Error('探针 15 秒没回来：' + source)); }, 15000);
    probes.set(role, data => {
      clearTimeout(timer);
      resolve({ ms: round(now() - t0, 2), items: data && Array.isArray(data.items) ? data.items.length : null,
        calls: { exists: io.exists - before.exists, stat: io.stat - before.stat, read: io.read - before.read },
        dataReads: io.dataReads - before.dataReads, dataParses: ctx.__lbBigParses - before.parses });
    });
    p.pageHost.process(source, el(), mdCtx(sourcePath)).catch(reject);
  });

  if (cfg.scenario === 'boot') {
    // 启动后 25 秒内排了什么（1.5 秒的启动检查会去找 / 装后端，基准里不跑它；其余按时间顺序跑一遍，数拉起几次 Python）
    res.deferredTimers = deferred.filter(d => !d.cancelled).map(d => d.ms).sort((a, b) => a - b);
    const parsesBefore = ctx.__lbBigParses, readsBefore = io.dataReads;
    res.deferredRan = await runDeferred(d => d.ms !== 1500 && d.ms <= 25000);
    res.pythonSpawnsIn25s = pyCalls.length;
    res.pythonArgs = pyCalls;
    res.processSpawnAttempts = spawns.length;
    res.idleDataReads = io.dataReads - readsBefore;
    res.idleDataParses = ctx.__lbBigParses - parsesBefore;
    res.adapterCallsAtBoot = { exists: afterBoot.exists, stat: afterBoot.stat, read: afterBoot.read, list: afterBoot.list };
  } else if (cfg.scenario === 'cold') {
    res.open = await openPage('catalog-page.js', '小红书收藏目录.md', 'catalog');
  } else if (cfg.scenario === 'idle') {
    res.deferredRan = await runDeferred(d => d.ms !== 1500 && d.ms !== 20000 && d.ms <= 25000);
    await sleep(150);
    res.open = await openPage('catalog-page.js', '小红书收藏目录.md', 'catalog');
  } else if (cfg.scenario === 'two') {
    const t0 = now();
    const [a, b] = await Promise.all([openPage('catalog-page.js', '小红书收藏目录.md', 'catalog'), openPage('chat-page.js', '收藏搜索.md', 'chat')]);
    res.open = { ms: round(now() - t0, 2), items: a.items, calls: b.calls, dataReads: Math.max(a.dataReads, b.dataReads), dataParses: Math.max(a.dataParses, b.dataParses) };
  } else if (cfg.scenario === 'note') {
    const note = 'annotate-view.js\nitemId: "xhs-bench"\nnotePath: "_archive/xiaohongshu/bench/notes.json"';
    const first = await openPage(note, 'Web/Xiaohongshu/第一篇.md', 'note');
    const second = await openPage(note, 'Web/Xiaohongshu/第二篇.md', 'note');
    res.open = { ms: second.ms, firstMs: first.ms, calls: second.calls, firstCalls: first.calls };
  }
  try { res.boot = typeof p.bootTimeline === 'function' ? p.bootTimeline() : null; } catch { res.boot = null; }
  process.stdout.write('\n@@RESULT@@' + JSON.stringify(res) + '\n');
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch {}
  process.exit(0);
}

// ───────────────────────── 父进程：新旧交替 + 对调顺序 ─────────────────────────

function gitShow(rev, rel) {
  return execFileSync('git', ['-C', ROOT, 'show', `${rev}:${rel}`], { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
}
function materializeRev(rev) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lb-bench-rev-'));
  fs.writeFileSync(path.join(dir, 'main.js'), gitShow(rev, PLUGIN_REL + '/main.js'));
  for (const f of ASSETS) fs.writeFileSync(path.join(dir, f), gitShow(rev, ASSET_REL + '/' + f));
  return { main: path.join(dir, 'main.js'), assets: dir, cleanup: () => fs.rmSync(dir, { recursive: true, force: true }) };
}
function revFromDir(dir) {
  return { main: path.join(dir, PLUGIN_REL, 'main.js'), assets: path.join(dir, ASSET_REL), cleanup() {} };
}
function runChild(cfg) {
  const r = spawnSync(process.execPath, [fileURLToPath(import.meta.url), '--child', JSON.stringify(cfg)], { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
  const m = /@@RESULT@@(.*)/.exec(r.stdout || '');
  if (!m) throw new Error(`子进程没给结果（${cfg.label} / ${cfg.scenario}）：${(r.stderr || r.stdout || '').slice(-800)}`);
  return JSON.parse(m[1]);
}
function stats(arr) {
  const a = arr.filter(x => typeof x === 'number' && Number.isFinite(x)).sort((x, y) => x - y);
  if (!a.length) return null;
  const mid = Math.floor(a.length / 2);
  return { n: a.length, median: round(a.length % 2 ? a[mid] : (a[mid - 1] + a[mid]) / 2, 2), min: round(a[0], 2), max: round(a[a.length - 1], 2) };
}
const METRICS = {
  boot: { compileMs: r => r.compileMs, evalMs: r => r.evalMs, onloadMs: r => r.onloadMs, layoutCallbacksSyncMs: r => r.layoutCallbacksSyncMs, startupCpuMs: r => r.startupCpuMs,
    loadDataDuringOnload: r => r.loadDataDuringOnload, pythonSpawnsIn25s: r => r.pythonSpawnsIn25s, idleDataReads: r => r.idleDataReads },
  open: { ms: r => r.open?.ms, exists: r => r.open?.calls?.exists, stat: r => r.open?.calls?.stat, read: r => r.open?.calls?.read, dataReads: r => r.open?.dataReads, dataParses: r => r.open?.dataParses },
};
function summarize(runs) {
  const out = {};
  for (const scenario of [...new Set(runs.map(r => r.scenario))]) {
    out[scenario] = {};
    const metrics = scenario === 'boot' ? METRICS.boot : METRICS.open;
    for (const rev of [...new Set(runs.map(r => r.rev))]) {
      out[scenario][rev] = {};
      for (const order of ['base-first', 'cand-first', 'all']) {
        const rows = runs.filter(r => r.scenario === scenario && r.rev === rev && (order === 'all' || r.order === order));
        if (!rows.length) continue;
        out[scenario][rev][order] = Object.fromEntries(Object.entries(metrics).map(([k, f]) => [k, stats(rows.map(f))]));
      }
    }
  }
  return out;
}

async function parentMain(o) {
  if (!o.vault || !fs.existsSync(path.join(o.vault))) {
    console.error('用法：node tests/perf/bench_plugin_boot.mjs --vault <合成库> [--base-rev origin/main | --base-dir <仓> | --no-base] [--rounds 8] [--out result.json] [--io-ms 0] [--mb-ms 0]');
    process.exit(1);
  }
  const vault = path.resolve(o.vault);
  const revs = { cand: revFromDir(ROOT) };
  if (!o.noBase) revs.base = o.baseDir ? revFromDir(path.resolve(o.baseDir)) : materializeRev(o.baseRev);
  const names = Object.keys(revs);
  const runs = [];
  const orders = names.length > 1 ? [['base-first', ['base', 'cand']], ['cand-first', ['cand', 'base']]] : [['cand-first', ['cand']]];
  try {
    for (const scenario of o.scenarios) {
      for (const [order, seq] of orders) {
        for (let i = 0; i < o.rounds; i++) {
          for (const label of seq) {
            const r = runChild({ label, scenario, vault, main: revs[label].main, assets: revs[label].assets, ioMs: o.ioMs, mbMs: o.mbMs });
            r.order = order; r.round = i + 1;
            runs.push(r);
          }
        }
        process.stderr.write(`[bench_plugin_boot] ${scenario} · ${order} · ${o.rounds} 轮\n`);
      }
    }
  } finally { for (const r of Object.values(revs)) r.cleanup(); }
  const report = {
    tool: 'tests/perf/bench_plugin_boot.mjs',
    note: '只量插件自己的代码在假 Obsidian（node）里花的时间和读盘次数；不含 Obsidian 本体、渲染和真实磁盘。io-ms / mb-ms 不为 0 时的毫秒数是模型。',
    at: new Date().toISOString(), node: process.version, platform: `${process.platform} ${os.release()}`, cpus: os.cpus().length,
    vault: path.basename(vault), baseRev: o.noBase ? null : (o.baseDir ? 'dir' : o.baseRev), rounds: o.rounds, ioMs: o.ioMs, mbMs: o.mbMs,
    mainBytes: Object.fromEntries(names.map(n => [n, runs.find(r => r.rev === n)?.mainBytes ?? null])),
    summary: summarize(runs),
    sample: Object.fromEntries(names.map(n => [n, runs.find(r => r.rev === n && r.scenario === 'boot') || null])),
    runs: runs.map(r => ({ ...r, boot: undefined })),
  };
  if (o.out) { fs.mkdirSync(path.dirname(path.resolve(o.out)), { recursive: true }); fs.writeFileSync(path.resolve(o.out), JSON.stringify(report, null, 1)); }
  const line = (scenario, key) => names.map(n => `${n} ${JSON.stringify(report.summary[scenario]?.[n]?.all?.[key]?.median ?? null)}`).join(' · ');
  for (const scenario of o.scenarios) {
    const keys = scenario === 'boot' ? Object.keys(METRICS.boot) : Object.keys(METRICS.open);
    console.log(`\n== ${scenario}（中位数，${o.rounds} 轮 × ${orders.length} 种顺序）==`);
    for (const k of keys) console.log(`  ${k.padEnd(24)} ${line(scenario, k)}`);
  }
  if (o.out) console.log(`\n结果写到 ${path.resolve(o.out)}`);
}

const opts = parseArgs(process.argv.slice(2));
if (opts.child) childMain(JSON.parse(opts.child)).catch(e => { console.error(e); process.exit(1); });
else parentMain(opts).catch(e => { console.error(e); process.exit(1); });
