// 真实 Obsidian 的启动时间线基准（issue 2）：有插件 / 没插件交替启动，回答「插件让 Obsidian 启动多花多少、花在哪」。
// 独立 --user-data-dir + CDP，只清理自己起的 Obsidian 进程（进程查杀沿用 bench_catalog_obsidian.mjs 的做法）。
//
// ⚠ 这份脚本是在没有 Windows / Obsidian 的环境里写的，写完没在真实 Obsidian 里跑过（纯函数部分有 node 单测）。
//    第一次跑请先 --rounds 1 试一遍；跑不通的地方照 bench_catalog_obsidian.mjs 的同名函数对一下。
//
// 用法：
//   node tests/perf/bench_startup_obsidian.mjs \
//     --obsidian <Obsidian.exe> --vault <合成库> --user-data <独立 user-data-dir> --out <结果.json> \
//     [--lb-home <独立 LINK_BRAIN_HOME>] [--label cand] [--port 9351] [--rounds 5] \
//     [--cpu-profile 2] [--save-profiles <目录>] [--open] [--quiet-ms 1000]
//
// 做什么：
//   0. 预热一次（解锁第三方插件，和 bench_catalog_obsidian.mjs 一样）。
//   1. 有插件 / 没插件交替冷启动各 rounds 次（没插件 = 把 .obsidian/community-plugins.json 临时写成 []，跑完还原）；
//      再把先后顺序对调，同样轮数再跑一遍。两种顺序分开报、再合并报。
//      每次记：启动到布局就绪（外部时钟 + 页面时钟）、布局就绪后主线程第一次连续 quiet-ms 没有长任务的时刻（「安静下来」）、
//      启动头几秒的长任务、插件自己的时间线（plugin.bootTimeline()：main.js 执行 → onload 各段 → 布局就绪 → 页面脚本 / 目录数据）。
//      「插件让启动多花的时间」= 有插件的中位数 − 没插件的中位数，布局就绪和安静下来各给一个。
//   2. --cpu-profile N：再带 CPU profile 冷启动 N 次（有插件），从 CDP 连上起采到安静下来，按脚本归类自身时间：
//      lwa-plugin（插件 main.js）/ lwa-page:<脚本>（目录页等页面脚本）/ obsidian（app.js）/ other-plugin / gc / program / idle。
//      profile 本身会拖慢执行，这几次只看占比和排在前面的函数，不和第 1 步的毫秒数混着比。--save-profiles 把原始 profile 存下来（能拖进 DevTools）。
//   3. --open：最后一次有插件的启动里，接着量「首次打开目录」（到第一张卡 / 第一张封面，连同页面自己的 read / parse / render 分段）
//      和「首次打开一篇笔记」（到正文、第一张图、批注框可输入）。
//
// 口径提醒：新旧版对比时，两版各跑一遍本脚本，同样要交替并对调先后（后跑的一方会平白慢 20%～50%）。

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';
import { stats, delta, quietAfter, summarizeCpuProfile } from './_startup_lib.mjs';

const sleep = ms => new Promise(r => setTimeout(r, ms));
const PLUGIN_ID = 'link-brain-actions';

function parseArgs(argv) {
  const out = { obsidian: process.env.OBSIDIAN_EXE || '', vault: '', userData: '', lbHome: '', outFile: '', label: 'run', port: 9351,
    rounds: 5, cpuProfile: 0, saveProfiles: '', open: false, quietMs: 1000, skipWarmup: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], v = argv[i + 1];
    if (a === '--obsidian') { out.obsidian = v; i++; }
    else if (a === '--vault') { out.vault = v; i++; }
    else if (a === '--user-data') { out.userData = v; i++; }
    else if (a === '--lb-home') { out.lbHome = v; i++; }
    else if (a === '--out') { out.outFile = v; i++; }
    else if (a === '--label') { out.label = v; i++; }
    else if (a === '--port') { out.port = Number(v); i++; }
    else if (a === '--rounds') { out.rounds = Math.max(1, Number(v) || 1); i++; }
    else if (a === '--cpu-profile') { out.cpuProfile = Math.max(0, Number(v) || 0); i++; }
    else if (a === '--save-profiles') { out.saveProfiles = v; i++; }
    else if (a === '--quiet-ms') { out.quietMs = Math.max(200, Number(v) || 1000); i++; }
    else if (a === '--open') out.open = true;
    else if (a === '--skip-warmup') out.skipWarmup = true;
  }
  if (!out.obsidian || !out.vault || !out.userData || !out.outFile) {
    console.error('Usage: node bench_startup_obsidian.mjs --obsidian <exe> --vault <dir> --user-data <dir> --out <json> [--lb-home <dir>] [--label <name>] [--port 9351] [--rounds 5] [--cpu-profile 2] [--open]');
    process.exit(1);
  }
  out.vault = path.resolve(out.vault);
  out.userData = path.resolve(out.userData);
  out.lbHome = path.resolve(out.lbHome || path.join(path.dirname(out.vault), '.lbhome-perf'));
  out.outFile = path.resolve(out.outFile);
  if (out.saveProfiles) out.saveProfiles = path.resolve(out.saveProfiles);
  return out;
}
const CFG = parseArgs(process.argv.slice(2));

// ── 只认自己起的 Obsidian（命令行里带这个 user-data-dir 的，连同它的子进程）──
function getOwnObsidianProcs(userDataDir) {
  const escaped = userDataDir.replace(/'/g, "''");
  const ps = `
$target = '${escaped}'
$all = Get-CimInstance Win32_Process -Filter "Name='Obsidian.exe'"
$rootPids = @($all | Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($target, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } | Select-Object -ExpandProperty ProcessId)
$pidSet = New-Object 'System.Collections.Generic.HashSet[int]'
foreach ($p in $rootPids) { [void]$pidSet.Add([int]$p) }
$changed = $true
while ($changed) {
  $changed = $false
  foreach ($proc in $all) {
    if ($pidSet.Contains([int]$proc.ParentProcessId) -and -not $pidSet.Contains([int]$proc.ProcessId)) {
      [void]$pidSet.Add([int]$proc.ProcessId)
      $changed = $true
    }
  }
}
@($all | Where-Object { $pidSet.Contains([int]$_.ProcessId) } | Select-Object -ExpandProperty ProcessId) | ConvertTo-Json -Compress
`;
  try {
    const out = execFileSync('powershell.exe', ['-NoProfile', '-Command', ps], { encoding: 'utf8', timeout: 15000 }).trim();
    if (!out) return [];
    const parsed = JSON.parse(out);
    return (Array.isArray(parsed) ? parsed : [parsed]).map(Number).filter(Number.isFinite);
  } catch { return []; }
}
function killOwnObsidianProcs(userDataDir) {
  const pids = getOwnObsidianProcs(userDataDir);
  for (const pid of pids) {
    try { execFileSync('powershell.exe', ['-NoProfile', '-Command', `Stop-Process -Id ${pid} -Force -ErrorAction SilentlyContinue`], { timeout: 5000 }); } catch {}
  }
  return pids.length;
}

function writeCleanWorkspace(vaultDir) {
  const ws = {
    main: { id: 'perf-main', type: 'split', direction: 'vertical',
      children: [{ id: 'perf-tabs', type: 'tabs', children: [{ id: 'perf-leaf', type: 'leaf', state: { type: 'empty', state: {} } }] }] },
    left: { id: 'perf-left', type: 'split', children: [], direction: 'horizontal', width: 260, collapsed: true },
    right: { id: 'perf-right', type: 'split', children: [], direction: 'horizontal', width: 260, collapsed: true },
    active: 'perf-leaf', lastOpenFiles: [],
  };
  fs.writeFileSync(path.join(vaultDir, '.obsidian', 'workspace.json'), JSON.stringify(ws, null, 2), 'utf8');
}
function ensureUserData(userDataDir, vaultDir) {
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(userDataDir, 'obsidian.json'),
    JSON.stringify({ vaults: { perf20261220lwaboot: { path: vaultDir, ts: Date.now(), open: true } }, language: 'zh', cli: false }), 'utf8');
}

// 有插件 / 没插件：改库里的启用清单（跑完由 main() 还原成原样）
const PLUGINS_FILE = path.join(CFG.vault, '.obsidian', 'community-plugins.json');
let pluginsOriginal = null;
function setPluginEnabled(on) {
  if (pluginsOriginal === null) { try { pluginsOriginal = fs.readFileSync(PLUGINS_FILE, 'utf8'); } catch { pluginsOriginal = ''; } }
  let list = [];
  try { list = JSON.parse(pluginsOriginal || '[]'); } catch { list = []; }
  if (!Array.isArray(list)) list = [];
  const want = on ? [...new Set([...list, PLUGIN_ID])] : list.filter(id => id !== PLUGIN_ID);
  fs.writeFileSync(PLUGINS_FILE, JSON.stringify(want), 'utf8');
}
function restorePlugins() {
  if (pluginsOriginal === null) return;
  try { if (pluginsOriginal) fs.writeFileSync(PLUGINS_FILE, pluginsOriginal, 'utf8'); else fs.rmSync(PLUGINS_FILE, { force: true }); } catch {}
}

async function launch({ profile = false } = {}) {
  killOwnObsidianProcs(CFG.userData);
  await sleep(900);
  ensureUserData(CFG.userData, CFG.vault);
  writeCleanWorkspace(CFG.vault);
  fs.mkdirSync(CFG.lbHome, { recursive: true });
  const env = { ...process.env, LINK_BRAIN_HOME: CFG.lbHome, LINK_BRAIN_VAULT: CFG.vault, LINK_BRAIN_XHS_EXE: path.join(CFG.lbHome, 'no-such-reader.exe') };
  delete env.LINK_BRAIN_ALERT_CMD;
  delete env.LINK_BRAIN_XHS_ENDPOINT;

  const launchAt = Date.now();
  const child = spawn(CFG.obsidian, [`--user-data-dir=${CFG.userData}`, `--remote-debugging-port=${CFG.port}`], { detached: true, stdio: 'ignore', env });
  child.unref();

  let page = null;
  for (let i = 0; i < 800 && !page; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${CFG.port}/json/list`);
      page = (await res.json()).find(t => t.type === 'page' && !t.url.startsWith('devtools://'));
    } catch {}
    if (!page) await sleep(25);
  }
  if (!page) { killOwnObsidianProcs(CFG.userData); throw new Error(`CDP not reachable on port ${CFG.port} after 20s`); }
  const cdpAt = Date.now() - launchAt;

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let seq = 0;
  const pend = new Map();
  ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); } };
  const send = (method, params = {}) => new Promise((res, rej) => {
    const id = ++seq;
    const timer = setTimeout(() => { if (pend.has(id)) { pend.delete(id); rej(new Error(`CDP timeout: ${method}`)); } }, 120000);
    pend.set(id, msg => { clearTimeout(timer); res(msg); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  const ev = async expr => {
    const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.result?.exceptionDetails) throw new Error(`Eval error: ${r.result.exceptionDetails.exception?.description || r.result.exceptionDetails.text}`);
    return r.result?.result?.value;
  };
  await new Promise(r => { ws.onopen = r; });
  await send('Runtime.enable');
  let profiling = false;
  if (profile) {
    try { await send('Profiler.enable'); await send('Profiler.setSamplingInterval', { interval: 250 }); await send('Profiler.start'); profiling = true; } catch (e) { console.warn(`[${CFG.label}] CPU profile 没开起来：${e.message}`); }
  }

  // 布局就绪：外部时钟（从拉起进程算）+ 页面时钟（performance.now()，从这个窗口开始加载算）
  let layoutMs = null, layoutAtPage = null;
  for (let i = 0; i < 1600; i++) {
    let got = null;
    try { got = await ev(`(() => (window.app && app.workspace && app.workspace.layoutReady) ? performance.now() : 0)()`); } catch {}
    if (got) { layoutMs = Date.now() - launchAt; layoutAtPage = Math.round(got); break; }
    await sleep(25);
  }
  if (layoutMs === null) { try { ws.close(); } catch {} killOwnObsidianProcs(CFG.userData); throw new Error('Obsidian layoutReady timed out'); }

  // 长任务：带 buffered 把连上之前的也拿到（Chromium 留最近 200 条）；之后接着记
  await ev(`(() => {
    if (window.__lbBootLT) return true;
    window.__lbBootLT = [];
    try {
      const po = new PerformanceObserver(list => { for (const e of list.getEntries()) window.__lbBootLT.push({ start: Math.round(e.startTime), dur: Math.round(e.duration) }); });
      po.observe({ type: 'longtask', buffered: true });
    } catch {}
    return true;
  })()`);

  // 等主线程安静下来（连续 quietMs 没有长任务），最多等 20 秒
  let quietAtPage = null, snap = null;
  const waitStart = Date.now();
  while (Date.now() - waitStart < 20000) {
    await sleep(250);
    snap = JSON.parse(await ev(`JSON.stringify({ now: performance.now(), lt: window.__lbBootLT || [] })`));
    quietAtPage = quietAfter(snap.lt, layoutAtPage, CFG.quietMs, snap.now);
    if (quietAtPage != null) break;
  }

  let cpu = null;
  if (profiling) {
    try {
      const r = await send('Profiler.stop');
      const prof = r.result?.profile;
      if (prof) {
        cpu = summarizeCpuProfile(prof);
        if (CFG.saveProfiles) {
          fs.mkdirSync(CFG.saveProfiles, { recursive: true });
          fs.writeFileSync(path.join(CFG.saveProfiles, `${CFG.label}-boot-${Date.now()}.cpuprofile`), JSON.stringify(prof));
        }
      }
    } catch (e) { console.warn(`[${CFG.label}] CPU profile 没取到：${e.message}`); }
  }

  const info = JSON.parse(await ev(`JSON.stringify((() => {
    const lb = app.plugins?.plugins?.['${PLUGIN_ID}'] || null;
    if (lb) for (const k of ['freshTimer', 'onboardTimer', 'capsTimer', 'fillTimer']) { if (lb[k]) { clearTimeout(lb[k]); lb[k] = null; } }
    let boot = null;
    try { boot = lb && typeof lb.bootTimeline === 'function' ? lb.bootTimeline() : null; } catch {}
    const nav = performance.getEntriesByType('navigation')[0] || null;
    return {
      pluginsEnabled: app.plugins?.isEnabled?.() ?? null,
      loaded: Object.keys(app.plugins?.plugins || {}),
      onloadMs: lb?.onloadMs ?? null,
      boot,
      nav: nav ? { domContentLoaded: Math.round(nav.domContentLoadedEventEnd), load: Math.round(nav.loadEventEnd) } : null,
      loadedFiles: app.vault?.getAllLoadedFiles?.().length ?? -1,
      longTasks: (window.__lbBootLT || []).slice(0, 200),
    };
  })())`));

  const lt = info.longTasks || [];
  const ltAfterLayout = lt.filter(t => t.start + t.dur > layoutAtPage);
  return {
    ev, send, ws, launchAt, cdpAt, layoutMs, layoutAtPage, quietAtPage,
    quietAfterLayoutMs: quietAtPage == null ? null : Math.max(0, quietAtPage - layoutAtPage),
    longTaskMsAfterLayout: Math.round(ltAfterLayout.reduce((s, t) => s + t.dur, 0)),
    longTaskMaxAfterLayout: Math.round(Math.max(0, ...ltAfterLayout.map(t => t.dur))),
    info, cpu,
    close: async () => {
      try { await Promise.race([ev(`(() => { window.close(); return true; })()`), sleep(1000)]); } catch {}
      try { ws.close(); } catch {}
      for (let i = 0; i < 20; i++) { if (getOwnObsidianProcs(CFG.userData).length === 0) break; await sleep(300); }
      killOwnObsidianProcs(CFG.userData);
      await sleep(1000);
    },
  };
}

async function ensureUnlocked() {
  setPluginEnabled(true);
  const s = await launch();
  const unlocked = await s.ev(`(async () => {
    const before = app.plugins.isEnabled();
    if (!before) await app.plugins.setEnable(true);
    await new Promise(r => setTimeout(r, 1500));
    return JSON.stringify({ before, after: app.plugins.isEnabled(), loaded: Object.keys(app.plugins?.plugins || {}) });
  })()`);
  console.log(`[${CFG.label}] 预热 / 解锁第三方插件：`, unlocked, `layoutMs=${s.layoutMs}`);
  await sleep(1000);
  await s.close();
}

// 首次打开目录：到第一张卡 / 第一张封面；连同页面自己的分段（window.__lbPerf.catalog.marks）和插件时间线
async function measureFirstCatalog(session) {
  return JSON.parse(await session.ev(`(async () => {
    const waitFor = async (fn, ms = 25000) => { const t0 = performance.now(); while (performance.now() - t0 < ms) { const v = fn(); if (v) return v; await new Promise(r => requestAnimationFrame(r)); } return null; };
    const role = r => app.vault.getMarkdownFiles().find(f => app.metadataCache.getFileCache(f)?.frontmatter?.['lb-page'] === r);
    const catFile = role('catalog') || app.vault.getAbstractFileByPath('小红书收藏目录.md');
    if (!catFile) return JSON.stringify({ error: 'catalog file not found' });
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    const lt0 = (window.__lbBootLT || []).length;
    const t0 = performance.now();
    await leaf.openFile(catFile, { state: { mode: 'preview' } });
    const openDoneMs = Math.round(performance.now() - t0);
    await waitFor(() => C()?.querySelector('.lbc-card'));
    const firstCardMs = Math.round(performance.now() - t0);
    const cover = await waitFor(() => { for (const im of C()?.querySelectorAll('.lbc-cover') || []) if (im.complete && im.naturalWidth > 0) return im; return null; });
    const firstCoverMs = Math.round(performance.now() - t0);
    await new Promise(r => setTimeout(r, 800));
    const lts = (window.__lbBootLT || []).slice(lt0);
    const lb = app.plugins?.plugins?.['${PLUGIN_ID}'];
    return JSON.stringify({ openDoneMs, firstCardMs, firstCoverMs, hasCover: !!cover, startedAtPage: Math.round(t0),
      pageMarks: window.__lbPerf?.catalog?.marks || null,
      longTaskMs: lts.reduce((s, x) => s + x.dur, 0), longTaskMax: Math.max(0, ...lts.map(x => x.dur)),
      boot: lb && typeof lb.bootTimeline === 'function' ? lb.bootTimeline() : null });
  })()`));
}

// 首次打开一篇笔记：到正文（.lb-note）、第一张图解码完、批注框可输入
async function measureFirstNote(session) {
  return JSON.parse(await session.ev(`(async () => {
    const waitFor = async (fn, ms = 20000) => { const t0 = performance.now(); while (performance.now() - t0 < ms) { const v = fn(); if (v) return v; await new Promise(r => requestAnimationFrame(r)); } return null; };
    const note = app.vault.getMarkdownFiles().find(f => app.metadataCache.getFileCache(f)?.frontmatter?.link_brain?.item_id);
    if (!note) return JSON.stringify({ error: 'no archived note found' });
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl;
    const lt0 = (window.__lbBootLT || []).length;
    const t0 = performance.now();
    await leaf.openFile(note, { state: { mode: 'preview' } });
    const openDoneMs = Math.round(performance.now() - t0);
    await waitFor(() => C()?.querySelector('.lb-note'));
    const bodyMs = Math.round(performance.now() - t0);
    const img = await waitFor(() => { for (const im of C()?.querySelectorAll('.lb-note img') || []) if (im.complete && im.naturalWidth > 0) return im; return null; }, 8000);
    const imageMs = img ? Math.round(performance.now() - t0) : null;
    const box = await waitFor(() => { const ta = C()?.querySelector('.lba-annot-input'); return ta && !ta.disabled ? ta : null; }, 12000);
    const annotateMs = box ? Math.round(performance.now() - t0) : null;
    await new Promise(r => setTimeout(r, 500));
    const lts = (window.__lbBootLT || []).slice(lt0);
    return JSON.stringify({ openDoneMs, bodyMs, imageMs, annotateMs,
      pageMarks: window.__lbPerf?.annotate?.marks || null,
      longTaskMs: lts.reduce((s, x) => s + x.dur, 0), longTaskMax: Math.max(0, ...lts.map(x => x.dur)) });
  })()`));
}

function pick(run) {
  return { mode: run.mode, order: run.order, round: run.round, cdpAt: run.cdpAt, layoutMs: run.layoutMs, layoutAtPage: run.layoutAtPage, quietAtPage: run.quietAtPage,
    quietAfterLayoutMs: run.quietAfterLayoutMs, longTaskMsAfterLayout: run.longTaskMsAfterLayout, longTaskMaxAfterLayout: run.longTaskMaxAfterLayout,
    onloadMs: run.info.onloadMs, loadedFiles: run.info.loadedFiles, nav: run.info.nav, boot: run.info.boot, loaded: run.info.loaded };
}

async function main() {
  console.log(`[${CFG.label}] vault=${CFG.vault}\n[${CFG.label}] userData=${CFG.userData}\n[${CFG.label}] lbHome=${CFG.lbHome}`);
  const report = { tool: 'tests/perf/bench_startup_obsidian.mjs', label: CFG.label, vault: CFG.vault, timestamp: new Date().toISOString(),
    host: `${os.platform()} ${os.release()}`, quietMs: CFG.quietMs, rounds: CFG.rounds, runs: [], cpuProfiles: [], firstCatalog: null, firstNote: null };
  try {
    if (!CFG.skipWarmup) await ensureUnlocked();
    const orders = [['off-first', ['off', 'on']], ['on-first', ['on', 'off']]];
    for (const [order, seq] of orders) {
      for (let i = 0; i < CFG.rounds; i++) {
        for (const mode of seq) {
          setPluginEnabled(mode === 'on');
          const s = await launch();
          const loadedLwa = s.info.loaded.includes(PLUGIN_ID);
          if ((mode === 'on') !== loadedLwa) { await s.close(); throw new Error(`想量「${mode}」，但插件${loadedLwa ? '加载了' : '没加载'}：${JSON.stringify(s.info.loaded)}`); }
          const row = { ...pick(s), mode, order, round: i + 1 };
          report.runs.push(row);
          console.log(`[${CFG.label}] ${order} #${i + 1} ${mode}: layout=${s.layoutMs}ms（页面时钟 ${s.layoutAtPage}）quiet+${s.quietAfterLayoutMs}ms longTask=${s.longTaskMsAfterLayout}ms onload=${s.info.onloadMs}`);
          await s.close();
        }
      }
    }
    for (let i = 0; i < CFG.cpuProfile; i++) {
      setPluginEnabled(true);
      const s = await launch({ profile: true });
      report.cpuProfiles.push({ run: i + 1, layoutMs: s.layoutMs, quietAfterLayoutMs: s.quietAfterLayoutMs, cpu: s.cpu });
      console.log(`[${CFG.label}] CPU profile #${i + 1}:`, s.cpu ? JSON.stringify(s.cpu.byOwner) : '没取到');
      await s.close();
    }
    if (CFG.open) {
      setPluginEnabled(true);
      const s = await launch();
      try {
        await sleep(400);
        report.firstCatalog = await measureFirstCatalog(s);
        console.log(`[${CFG.label}] 首次打开目录：`, JSON.stringify({ card: report.firstCatalog.firstCardMs, cover: report.firstCatalog.firstCoverMs, marks: report.firstCatalog.pageMarks }));
        report.firstNote = await measureFirstNote(s);
        console.log(`[${CFG.label}] 首次打开笔记：`, JSON.stringify({ body: report.firstNote.bodyMs, image: report.firstNote.imageMs, annotate: report.firstNote.annotateMs }));
      } finally { await s.close(); }
    }
  } finally {
    restorePlugins();
    killOwnObsidianProcs(CFG.userData);
  }

  const of = (mode, order, key) => report.runs.filter(r => r.mode === mode && (!order || r.order === order)).map(r => r[key]);
  const block = order => ({
    layoutMs: delta(of('on', order, 'layoutMs'), of('off', order, 'layoutMs')),
    layoutAtPage: delta(of('on', order, 'layoutAtPage'), of('off', order, 'layoutAtPage')),
    quietAtPage: delta(of('on', order, 'quietAtPage'), of('off', order, 'quietAtPage')),
    longTaskMsAfterLayout: delta(of('on', order, 'longTaskMsAfterLayout'), of('off', order, 'longTaskMsAfterLayout')),
  });
  report.summary = {
    note: 'medianDelta = 有插件的中位数 − 没插件的中位数（毫秒）。验收口径「插件让 Obsidian 启动多花的时间」看 all.quietAtPage 和 all.layoutAtPage。',
    all: block(null), offFirst: block('off-first'), onFirst: block('on-first'),
    pluginOnloadMs: stats(of('on', null, 'onloadMs')),
  };
  fs.mkdirSync(path.dirname(CFG.outFile), { recursive: true });
  fs.writeFileSync(CFG.outFile, JSON.stringify(report, null, 2), 'utf8');
  console.log(`[${CFG.label}] 插件让启动多花（中位数差）：布局就绪 ${report.summary.all.layoutAtPage.medianDelta}ms · 安静下来 ${report.summary.all.quietAtPage.medianDelta}ms`);
  console.log(`[${CFG.label}] ALL DONE -> ${CFG.outFile}`);
}

main().catch(e => {
  console.error(e);
  restorePlugins();
  killOwnObsidianProcs(CFG.userData);
  process.exit(1);
});
