// 真实 Obsidian 大库目录体验性能基准脚本（独立 --user-data-dir + CDP，严格只清理自有进程）
// 用法：
//   node tests/perf/bench_catalog_obsidian.mjs \
//     --obsidian <Obsidian.exe路径> \
//     --vault <合成库路径> \
//     --user-data <独立user-data-dir> \
//     --lb-home <独立LINK_BRAIN_HOME> \
//     --out <结果JSON路径> \
//     [--label candidate] [--port 9341] [--cold-runs 3] [--refresh-runs 25]
//
// 测项：
//   1. 冷启动打开目录（N 次独立 Obsidian 进程冷启动：启动到 layoutReady、插件 onloadMs、首次打开目录到封面解码）
//   2. 再次打开目录（park 复用 5 次 + 清空 park 冷重画 3 次）
//   3. 滚动到底（3 次冷填卡滚动到底，记帧耗时 p50/p95/max、>50ms 掉帧率、长任务、空白封面、内存增量）
//   4. 切换筛选（3 轮：大类、类型、星标、来源/平台切换的同步耗时与到下一帧绘制耗时）
//   5. 搜索（首次冷加载检索索引 + 3 轮多词/模糊/无结果/#tag/清空 + 边打边搜 3 轮）
//   6. 打开笔记再返回（3 次：开笔记耗时、返回耗时、搜索词/筛选/滚动位置是否保住）
//   7. 连续刷新 25 次（7A 数据变更刷新 25 次 + 7B 同版本重跑 25 次，逐次记耗时、JSHeap、DOM Nodes、EventListeners、OS 内存与 GC 后留存）

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';

function getFreeRamMB() {
  return Math.round((os.freemem() / 1048576) * 10) / 10;
}

function parseArgs(argv) {
  const out = {
    obsidian: process.env.OBSIDIAN_EXE || '',
    vault: '',
    userData: '',
    lbHome: '',
    outFile: '',
    label: 'run',
    port: 9341,
    coldRuns: 3,
    reopenParked: 5,
    reopenFresh: 3,
    scrollRuns: 3,
    filterRounds: 3,
    searchRounds: 3,
    typingRounds: 3,
    noteRuns: 3,
    refreshRuns: 25,
    skipWarmup: false,
    warmupOnly: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], v = argv[i + 1];
    if (a === '--obsidian') { out.obsidian = v; i++; }
    else if (a === '--vault') { out.vault = v; i++; }
    else if (a === '--user-data') { out.userData = v; i++; }
    else if (a === '--lb-home') { out.lbHome = v; i++; }
    else if (a === '--out') { out.outFile = v; i++; }
    else if (a === '--label') { out.label = v; i++; }
    else if (a === '--port') { out.port = Number(v); i++; }
    else if (a === '--cold-runs') { out.coldRuns = Number(v); i++; }
    else if (a === '--reopen-parked') { out.reopenParked = Number(v); i++; }
    else if (a === '--reopen-fresh') { out.reopenFresh = Number(v); i++; }
    else if (a === '--refresh-runs') { out.refreshRuns = Number(v); i++; }
    else if (a === '--scroll-runs') { out.scrollRuns = Number(v); i++; }
    else if (a === '--filter-rounds') { out.filterRounds = Number(v); i++; }
    else if (a === '--search-rounds') { out.searchRounds = Number(v); i++; }
    else if (a === '--typing-rounds') { out.typingRounds = Number(v); i++; }
    else if (a === '--note-runs') { out.noteRuns = Number(v); i++; }
    else if (a === '--skip-warmup') { out.skipWarmup = true; }
    else if (a === '--warmup-only') { out.warmupOnly = true; }
  }
  if (!out.obsidian || !out.vault || !out.userData || !out.outFile) {
    console.error('Usage: node bench_catalog_obsidian.mjs --obsidian <exe> --vault <dir> --user-data <dir> --out <json> [--lb-home <dir>] [--label <name>] [--port 9341]');
    process.exit(1);
  }
  out.vault = path.resolve(out.vault);
  out.userData = path.resolve(out.userData);
  out.lbHome = path.resolve(out.lbHome || path.join(path.dirname(out.vault), '.lbhome-perf'));
  out.outFile = path.resolve(out.outFile);
  return out;
}

const CFG = parseArgs(process.argv.slice(2));
const sleep = ms => new Promise(r => setTimeout(r, ms));

function stats(arr) {
  const nums = arr.filter(x => typeof x === 'number' && Number.isFinite(x)).sort((a, b) => a - b);
  if (!nums.length) return { n: 0, min: null, median: null, p95: null, max: null, mean: null, raw: arr };
  const mid = Math.floor(nums.length / 2);
  const median = nums.length % 2 ? nums[mid] : Math.round(((nums[mid - 1] + nums[mid]) / 2) * 10) / 10;
  const p95 = nums[Math.min(nums.length - 1, Math.ceil(nums.length * 0.95) - 1)];
  const mean = Math.round((nums.reduce((s, x) => s + x, 0) / nums.length) * 10) / 10;
  return { n: nums.length, min: nums[0], median, p95, max: nums[nums.length - 1], mean, raw: arr };
}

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
$matched = @($all | Where-Object { $pidSet.Contains([int]$_.ProcessId) })
$res = @()
foreach ($m in $matched) {
  $gp = Get-Process -Id $m.ProcessId -ErrorAction SilentlyContinue
  if ($gp) {
    $res += [PSCustomObject]@{
      pid = $m.ProcessId
      ppid = $m.ParentProcessId
      wsMB = [math]::Round($gp.WorkingSet64 / 1MB, 1)
      pmMB = [math]::Round($gp.PrivateMemorySize64 / 1MB, 1)
      type = if ($m.CommandLine -match '--type=([a-z-]+)') { $Matches[1] } else { 'browser' }
    }
  }
}
$res | ConvertTo-Json -Compress -Depth 3
`;
  try {
    const out = execFileSync('powershell.exe', ['-NoProfile', '-Command', ps], { encoding: 'utf8', timeout: 15000 }).trim();
    if (!out) return [];
    const parsed = JSON.parse(out);
    return Array.isArray(parsed) ? parsed : [parsed];
  } catch {
    return [];
  }
}

function summarizeProcs(procs) {
  const totalWsMB = Math.round(procs.reduce((s, p) => s + (p.wsMB || 0), 0) * 10) / 10;
  const totalPmMB = Math.round(procs.reduce((s, p) => s + (p.pmMB || 0), 0) * 10) / 10;
  const renderer = procs.filter(p => p.type === 'renderer').sort((a, b) => b.wsMB - a.wsMB)[0] || null;
  return { count: procs.length, totalWsMB, totalPmMB, rendererWsMB: renderer?.wsMB ?? null, rendererPmMB: renderer?.pmMB ?? null };
}

function killOwnObsidianProcs(userDataDir) {
  const procs = getOwnObsidianProcs(userDataDir);
  for (const p of procs) {
    try {
      execFileSync('powershell.exe', ['-NoProfile', '-Command', `Stop-Process -Id ${p.pid} -Force -ErrorAction SilentlyContinue`], { timeout: 5000 });
    } catch {}
  }
  return procs.length;
}

function writeCleanWorkspace(vaultDir) {
  const wsPath = path.join(vaultDir, '.obsidian', 'workspace.json');
  const ws = {
    main: {
      id: 'perf-main',
      type: 'split',
      children: [{ id: 'perf-tabs', type: 'tabs', children: [{ id: 'perf-leaf', type: 'leaf', state: { type: 'empty', state: {} } }] }],
      direction: 'vertical',
    },
    left: { id: 'perf-left', type: 'split', children: [], direction: 'horizontal', width: 260, collapsed: true },
    right: { id: 'perf-right', type: 'split', children: [], direction: 'horizontal', width: 260, collapsed: true },
    active: 'perf-leaf',
    lastOpenFiles: [],
  };
  fs.writeFileSync(wsPath, JSON.stringify(ws, null, 2), 'utf8');
}

function ensureUserData(userDataDir, vaultDir) {
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(
    path.join(userDataDir, 'obsidian.json'),
    JSON.stringify({
      vaults: { perf20261219lwa: { path: vaultDir, ts: Date.now(), open: true } },
      language: 'zh',
      cli: false,
    }),
    'utf8',
  );
}

async function launchObsidian({ resetWorkspace = true } = {}) {
  killOwnObsidianProcs(CFG.userData);
  await sleep(900);
  ensureUserData(CFG.userData, CFG.vault);
  if (resetWorkspace) writeCleanWorkspace(CFG.vault);
  fs.mkdirSync(CFG.lbHome, { recursive: true });

  const env = {
    ...process.env,
    LINK_BRAIN_HOME: CFG.lbHome,
    LINK_BRAIN_VAULT: CFG.vault,
    LINK_BRAIN_XHS_EXE: path.join(CFG.lbHome, 'no-such-reader.exe'),
  };
  delete env.LINK_BRAIN_ALERT_CMD;
  delete env.LINK_BRAIN_XHS_ENDPOINT;

  const launchAt = Date.now();
  const child = spawn(
    CFG.obsidian,
    [`--user-data-dir=${CFG.userData}`, `--remote-debugging-port=${CFG.port}`],
    { detached: true, stdio: 'ignore', env },
  );
  child.unref();

  let page = null;
  for (let i = 0; i < 400 && !page; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${CFG.port}/json/list`);
      const list = await res.json();
      page = list.find(t => t.type === 'page' && !t.url.startsWith('devtools://'));
    } catch {}
    if (!page) await sleep(50);
  }
  if (!page) {
    killOwnObsidianProcs(CFG.userData);
    throw new Error(`CDP not reachable on port ${CFG.port} after 20s`);
  }

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let seq = 0;
  const pend = new Map();
  const consoleErrors = [];
  ws.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.id && pend.has(m.id)) {
      pend.get(m.id)(m);
      pend.delete(m.id);
    }
    if (m.method === 'Runtime.exceptionThrown') {
      const text = m.params.exceptionDetails?.exception?.description || m.params.exceptionDetails?.text || 'exception';
      if (consoleErrors.length < 40) consoleErrors.push({ type: 'exception', text: String(text).slice(0, 300) });
    } else if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') {
      const text = (m.params.args || []).map(a => a.value ?? a.description ?? '').join(' ').slice(0, 300);
      if (consoleErrors.length < 40) consoleErrors.push({ type: 'error', text });
    }
  };
  const send = (method, params = {}) => new Promise((res, rej) => {
    const id = ++seq;
    const timer = setTimeout(() => {
      if (pend.has(id)) {
        pend.delete(id);
        rej(new Error(`CDP timeout: ${method}`));
      }
    }, 120000);
    pend.set(id, msg => { clearTimeout(timer); res(msg); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  const ev = async (expr) => {
    const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.result?.exceptionDetails) {
      throw new Error(`Eval error: ${r.result.exceptionDetails.exception?.description || r.result.exceptionDetails.text}`);
    }
    return r.result?.result?.value;
  };
  const metrics = async () => {
    const r = await send('Performance.getMetrics');
    const map = {};
    for (const m of r.result?.metrics || []) map[m.name] = m.value;
    return {
      jsHeapUsedMB: map.JSHeapUsedSize != null ? Math.round((map.JSHeapUsedSize / 1048576) * 100) / 100 : null,
      jsHeapTotalMB: map.JSHeapTotalSize != null ? Math.round((map.JSHeapTotalSize / 1048576) * 100) / 100 : null,
      nodes: map.Nodes ?? null,
      listeners: map.JSEventListeners ?? null,
      documents: map.Documents ?? null,
      layoutCount: map.LayoutCount ?? null,
      scriptDuration: map.ScriptDuration ?? null,
      layoutDuration: map.LayoutDuration ?? null,
      recalcStyleDuration: map.RecalcStyleDuration ?? null,
      taskDuration: map.TaskDuration ?? null,
    };
  };
  const gc = async () => {
    try { await send('HeapProfiler.collectGarbage'); } catch {}
  };

  await new Promise(r => { ws.onopen = r; });
  await send('Runtime.enable');
  await send('Performance.enable');
  await send('HeapProfiler.enable');

  let layoutMs = null;
  for (let i = 0; i < 600; i++) {
    const ok = await ev(`!!(window.app && app.workspace && app.workspace.layoutReady)`);
    if (ok) {
      layoutMs = Date.now() - launchAt;
      break;
    }
    await sleep(50);
  }
  if (layoutMs === null) {
    ws.close();
    killOwnObsidianProcs(CFG.userData);
    throw new Error('Obsidian layoutReady timed out');
  }

  // 等插件就绪（仅在社区插件已解锁时）
  let pluginReadyMs = null;
  for (let i = 0; i < 200; i++) {
    const st = await ev(`JSON.stringify({
      enabled: app.plugins?.isEnabled?.() ?? false,
      loaded: !!(app.plugins?.plugins?.['link-brain-actions']),
      ready: !!(app.plugins?.plugins?.['link-brain-actions']?.pageHost)
    })`);
    const o = JSON.parse(st);
    if (!o.enabled) break;
    if (o.loaded && o.ready) {
      pluginReadyMs = Date.now() - launchAt;
      break;
    }
    await sleep(50);
  }

  // 停掉后台定时（防止中途触发 catalog --if-dirty 干扰延迟采样），并挂 LongTask 观察器
  const bootInfo = await ev(`(() => {
    const lb = app.plugins?.plugins?.['link-brain-actions'] || null;
    if (lb) {
      if (lb.freshTimer) { clearTimeout(lb.freshTimer); lb.freshTimer = null; }
      if (lb.onboardTimer) { clearTimeout(lb.onboardTimer); lb.onboardTimer = null; }
      if (lb.capsTimer) { clearTimeout(lb.capsTimer); lb.capsTimer = null; }
      if (lb.fillTimer) { clearTimeout(lb.fillTimer); lb.fillTimer = null; }
    }
    if (!window.__perfLT) {
      window.__perfLT = [];
      try {
        const po = new PerformanceObserver(list => {
          for (const e of list.getEntries()) window.__perfLT.push({ start: Math.round(e.startTime), dur: Math.round(e.duration) });
        });
        po.observe({ type: 'longtask', buffered: false });
      } catch {}
    }
    return JSON.stringify({
      pluginsEnabled: app.plugins?.isEnabled?.() ?? null,
      loadedPlugins: Object.keys(app.plugins?.plugins || {}),
      onloadMs: lb?.onloadMs ?? null,
      loadedFiles: app.vault?.getAllLoadedFiles?.().length ?? -1,
      viewport: { w: window.innerWidth, h: window.innerHeight },
    });
  })()`);

  return {
    launchAt,
    layoutMs,
    pluginReadyMs,
    bootInfo: JSON.parse(bootInfo),
    consoleErrors,
    ws,
    send,
    ev,
    metrics,
    gc,
    close: async () => {
      try {
        await Promise.race([ev(`(() => { window.close(); return true; })()`), sleep(1000)]);
      } catch {}
      try { ws.close(); } catch {}
      for (let i = 0; i < 20; i++) {
        if (getOwnObsidianProcs(CFG.userData).length === 0) break;
        await sleep(300);
      }
      killOwnObsidianProcs(CFG.userData);
      await sleep(1000);
    },
  };
}

async function ensureUnlocked() {
  console.log(`[${CFG.label}] Warmup & unlock community plugins...`);
  const s = await launchObsidian({ resetWorkspace: true });
  const unlocked = await s.ev(`(async () => {
    const before = app.plugins.isEnabled();
    if (!before) await app.plugins.setEnable(true);
    await new Promise(r => setTimeout(r, 1500));
    const after = app.plugins.isEnabled();
    const loaded = Object.keys(app.plugins?.plugins || {});
    return JSON.stringify({ before, after, loaded });
  })()`);
  console.log(`[${CFG.label}] Warmup done:`, unlocked, `layoutMs=${s.layoutMs}`);
  await sleep(1000);
  await s.close();
}

async function measureColdOpen(session) {
  await sleep(400);
  const raw = await session.ev(`(async () => {
    const waitFor = async (fn, ms = 25000) => {
      const t0 = performance.now();
      while (performance.now() - t0 < ms) {
        const v = fn();
        if (v) return v;
        await new Promise(r => requestAnimationFrame(r));
      }
      return null;
    };
    const role = r => app.vault.getMarkdownFiles().find(f => app.metadataCache.getFileCache(f)?.frontmatter?.['lb-page'] === r);
    const catFile = role('catalog') || app.vault.getAbstractFileByPath('小红书收藏目录.md');
    if (!catFile) return JSON.stringify({ error: 'catalog file not found' });
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    window.__perfLT = [];
    const t0 = performance.now();
    await leaf.openFile(catFile, { state: { mode: 'preview' } });
    const openDoneMs = Math.round(performance.now() - t0);
    const firstCard = await waitFor(() => C()?.querySelector('.lbc-card'));
    const firstCardMs = Math.round(performance.now() - t0);
    const cover = await waitFor(() => {
      const imgs = C()?.querySelectorAll('.lbc-cover') || [];
      for (const im of imgs) if (im.complete && im.naturalWidth > 0) return im;
      return null;
    });
    const firstCoverMs = Math.round(performance.now() - t0);
    await new Promise(r => setTimeout(r, 600));
    const el = C();
    const imgs = [...(el?.querySelectorAll('.lbc-cover') || [])];
    const cardsNow = el?.querySelectorAll('.lbc-card').length || 0;
    const moreAttr = el?.querySelector('.lbc-grid')?.getAttribute('data-lbc-more') || null;
    const lts = (window.__perfLT || []).slice();
    return JSON.stringify({
      openDoneMs,
      firstCardMs,
      firstCoverMs,
      hasCover: !!cover,
      cardsInitial: cardsNow,
      deferredRemaining: moreAttr ? Number(moreAttr) : 0,
      coversLoaded: imgs.filter(i => i.complete && i.naturalWidth > 0).length,
      coversTotal: imgs.length,
      lbPerfMarks: window.__lbPerf?.catalog?.marks || null,
      longTaskCount: lts.length,
      longTaskTotalMs: lts.reduce((s, x) => s + x.dur, 0),
      longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
    });
  })()`);
  return JSON.parse(raw);
}

async function measureReopen(session, parkedCount = 5, freshCount = 3) {
  const raw = await session.ev(`(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const waitFor = async (fn, ms = 20000) => {
      const t0 = performance.now();
      while (performance.now() - t0 < ms) {
        const v = fn();
        if (v) return v;
        await new Promise(r => requestAnimationFrame(r));
      }
      return null;
    };
    const role = r => app.vault.getMarkdownFiles().find(f => app.metadataCache.getFileCache(f)?.frontmatter?.['lb-page'] === r);
    const catFile = role('catalog') || app.vault.getAbstractFileByPath('小红书收藏目录.md');
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;

    const parkedRuns = [];
    for (let i = 0; i < ${parkedCount}; i++) {
      await leaf.setViewState({ type: 'empty' });
      await sleep(350);
      window.__perfLT = [];
      const t0 = performance.now();
      await leaf.openFile(catFile, { state: { mode: 'preview' } });
      await waitFor(() => {
        const im = C()?.querySelector('.lbc-cover');
        return im && im.complete && im.naturalWidth > 0 ? im : null;
      });
      const ms = Math.round(performance.now() - t0);
      await sleep(150);
      const lts = (window.__perfLT || []).slice();
      parkedRuns.push({
        ms,
        marks: window.__lbPerf?.catalog?.marks || null,
        longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
      });
    }

    const freshCacheRuns = [];
    for (let i = 0; i < ${freshCount}; i++) {
      await leaf.setViewState({ type: 'empty' });
      await sleep(300);
      if (globalThis.__lbPark?.catalog) {
        try { globalThis.__lbPark.catalog.drop?.(); } catch {}
        delete globalThis.__lbPark.catalog;
      }
      await sleep(200);
      window.__perfLT = [];
      const t0 = performance.now();
      await leaf.openFile(catFile, { state: { mode: 'preview' } });
      await waitFor(() => {
        const im = C()?.querySelector('.lbc-cover');
        return im && im.complete && im.naturalWidth > 0 ? im : null;
      });
      const ms = Math.round(performance.now() - t0);
      await sleep(250);
      const lts = (window.__perfLT || []).slice();
      freshCacheRuns.push({
        ms,
        marks: window.__lbPerf?.catalog?.marks || null,
        cardsInitial: C()?.querySelectorAll('.lbc-card').length || 0,
        longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
      });
    }
    return JSON.stringify({ parkedRuns, freshCacheRuns });
  })()`);
  return JSON.parse(raw);
}

async function measureScrollToBottom(session, runs) {
  const results = [];
  for (let r = 0; r < runs; r++) {
    // 每次滚动测试前清掉 park 重开目录，确保测到真实的 3500 卡懒加载补卡滚动
    const beforeMem = await session.metrics();
    const beforeOs = summarizeProcs(getOwnObsidianProcs(CFG.userData));
    const raw = await session.ev(`(async () => {
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const waitFor = async (fn, ms = 20000) => {
        const t0 = performance.now();
        while (performance.now() - t0 < ms) {
          const v = fn();
          if (v) return v;
          await new Promise(r => requestAnimationFrame(r));
        }
        return null;
      };
      const role = r => app.vault.getMarkdownFiles().find(f => app.metadataCache.getFileCache(f)?.frontmatter?.['lb-page'] === r);
      const catFile = role('catalog') || app.vault.getAbstractFileByPath('小红书收藏目录.md');
      const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
      await leaf.setViewState({ type: 'empty' });
      await sleep(250);
      if (globalThis.__lbPark?.catalog) {
        try { globalThis.__lbPark.catalog.drop?.(); } catch {}
        delete globalThis.__lbPark.catalog;
      }
      // 避免恢复上次的滚动位置
      try { sessionStorage.removeItem('lb:catalog'); } catch {}
      await sleep(150);
      await leaf.openFile(catFile, { state: { mode: 'preview' } });
      const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
      await waitFor(() => C()?.querySelector('.lbc-card'));
      await sleep(400);

      const sc = C().querySelector('.markdown-preview-view') || C();
      const grid = C().querySelector('.lbc-grid');
      sc.scrollTop = 0;
      await sleep(200);

      window.__perfLT = [];
      const frames = [];
      let prev = performance.now();
      const tStart = prev;
      let stallFrames = 0;
      const stepPx = 1200; // 模拟快速拖滚动条/连续疾滚，兼顾 3500 卡高度（~20万 px）与逐批补卡
      let maxLoops = 2400;

      await new Promise(done => {
        const tick = now => {
          frames.push(now - prev);
          prev = now;
          const remaining = Number(grid.getAttribute('data-lbc-more') || 0);
          const filling = grid.hasAttribute('data-lbc-filling');
          const atBottom = sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 8;
          if (atBottom && remaining === 0 && !filling) {
            done();
            return;
          }
          if (!atBottom) {
            sc.scrollTop = Math.min(sc.scrollHeight, sc.scrollTop + stepPx);
            stallFrames = 0;
          } else {
            // 到底部边缘但还有 deferred 卡未补完：轻触 scroll 事件等待 pumpFill 追加
            sc.dispatchEvent(new Event('scroll'));
            stallFrames++;
          }
          if (--maxLoops <= 0 || stallFrames > 300 || now - tStart > 60000) {
            done();
            return;
          }
          requestAnimationFrame(tick);
        };
        requestAnimationFrame(tick);
      });

      const totalMs = Math.round(performance.now() - tStart);
      await sleep(300);
      const vr = sc.getBoundingClientRect();
      const visCovers = [...C().querySelectorAll('.lbc-cover')].filter(im => {
        const b = im.getBoundingClientRect();
        return b.bottom > vr.top && b.top < vr.bottom;
      });
      const blankAfter300ms = visCovers.filter(im => !(im.complete && im.naturalWidth > 0)).length;
      const f = frames.slice(1).sort((a, b) => a - b);
      const p50 = f.length ? Math.round(f[Math.floor(f.length * 0.5)] * 10) / 10 : 0;
      const p95 = f.length ? Math.round(f[Math.min(f.length - 1, Math.ceil(f.length * 0.95) - 1)] * 10) / 10 : 0;
      const maxFrame = f.length ? Math.round(f[f.length - 1] * 10) / 10 : 0;
      const over50 = f.filter(x => x > 50).length;
      const over100 = f.filter(x => x > 100).length;
      const lts = (window.__perfLT || []).slice();
      return JSON.stringify({
        totalMs,
        scrollHeight: Math.round(sc.scrollHeight),
        finalScrollTop: Math.round(sc.scrollTop),
        cardsRendered: C().querySelectorAll('.lbc-card').length,
        deferredRemaining: Number(grid.getAttribute('data-lbc-more') || 0),
        frames: f.length,
        p50FrameMs: p50,
        p95FrameMs: p95,
        maxFrameMs: maxFrame,
        over50Count: over50,
        over50Pct: f.length ? Math.round((over50 / f.length) * 1000) / 10 : 0,
        over100Count: over100,
        blankAfter300ms,
        visibleCovers: visCovers.length,
        longTaskCount: lts.length,
        longTaskTotalMs: lts.reduce((s, x) => s + x.dur, 0),
        longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
      });
    })()`);
    const afterMem = await session.metrics();
    const afterOs = summarizeProcs(getOwnObsidianProcs(CFG.userData));
    const parsed = JSON.parse(raw);
    results.push({
      run: r + 1,
      ...parsed,
      heapBeforeMB: beforeMem.jsHeapUsedMB,
      heapAfterMB: afterMem.jsHeapUsedMB,
      heapDeltaMB: Math.round((afterMem.jsHeapUsedMB - beforeMem.jsHeapUsedMB) * 100) / 100,
      scriptMs: beforeMem.scriptDuration != null && afterMem.scriptDuration != null ? Math.round((afterMem.scriptDuration - beforeMem.scriptDuration) * 1000) : null,
      layoutMs: beforeMem.layoutDuration != null && afterMem.layoutDuration != null ? Math.round((afterMem.layoutDuration - beforeMem.layoutDuration) * 1000) : null,
      recalcStyleMs: beforeMem.recalcStyleDuration != null && afterMem.recalcStyleDuration != null ? Math.round((afterMem.recalcStyleDuration - beforeMem.recalcStyleDuration) * 1000) : null,
      taskMs: beforeMem.taskDuration != null && afterMem.taskDuration != null ? Math.round((afterMem.taskDuration - beforeMem.taskDuration) * 1000) : null,
      nodesBefore: beforeMem.nodes,
      nodesAfter: afterMem.nodes,
      osTotalWsBeforeMB: beforeOs.totalWsMB,
      osTotalWsAfterMB: afterOs.totalWsMB,
    });
    console.log(`[${CFG.label}] scroll run ${r + 1}: ${parsed.totalMs}ms cards=${parsed.cardsRendered} rem=${parsed.deferredRemaining} p95=${parsed.p95FrameMs}ms max=${parsed.maxFrameMs}ms >50ms=${parsed.over50Pct}% heap=${beforeMem.jsHeapUsedMB}->${afterMem.jsHeapUsedMB}MB`);
  }
  return results;
}

async function measureFilters(session, rounds = 3) {
  const raw = await session.ev(`(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const frame2 = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    const sc = C().querySelector('.markdown-preview-view') || C();
    sc.scrollTop = 0;
    await sleep(250);

    const findBtn = (sel, textMatch) => {
      const btns = [...C().querySelectorAll(sel)];
      return btns.find(b => {
        const t = (b.textContent || '').trim();
        return textMatch instanceof RegExp ? textMatch.test(t) : t.includes(textMatch);
      }) || null;
    };

    const actions = [
      { name: 'cat_ai', find: () => findBtn('.lbc-cats .lbc-cat', /AI|数码/) },
      { name: 'cat_food', find: () => findBtn('.lbc-cats .lbc-cat', /美食|做饭/) },
      { name: 'cat_all', find: () => findBtn('.lbc-cats .lbc-cat', /^全部/) },
      { name: 'type_video', find: () => findBtn('.lbc-ctl button', /^视频/) },
      { name: 'type_video_off', find: () => findBtn('.lbc-ctl button', /^视频/) },
      { name: 'star_on', find: () => findBtn('.lbc-ctl button, .lbc-cats button', /已收藏|星标/) },
      { name: 'star_off', find: () => findBtn('.lbc-ctl button, .lbc-cats button', /已收藏|星标/) },
      { name: 'plat_bili', find: () => findBtn('.lbc-plat-sw button', /B\\s*站/) },
      { name: 'plat_xhs', find: () => findBtn('.lbc-plat-sw button', /小红书/) },
    ];

    const available = actions.map(a => ({ name: a.name, found: !!a.find() }));
    const byAction = {};
    for (const a of actions) byAction[a.name] = [];

    for (let round = 0; round < ${rounds}; round++) {
      for (const a of actions) {
        const btn = a.find();
        if (!btn) continue;
        window.__perfLT = [];
        const t0 = performance.now();
        btn.click();
        const syncMs = Math.round((performance.now() - t0) * 10) / 10;
        await frame2();
        const paintMs = Math.round((performance.now() - t0) * 10) / 10;
        await sleep(120);
        const lts = (window.__perfLT || []).slice();
        byAction[a.name].push({
          round: round + 1,
          syncMs,
          paintMs,
          cards: C().querySelectorAll('.lbc-card').length,
          more: Number(C().querySelector('.lbc-grid')?.getAttribute('data-lbc-more') || 0),
          longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
        });
      }
    }
    return JSON.stringify({ available, byAction });
  })()`);
  return JSON.parse(raw);
}

async function measureSearch(session, searchRounds = 3, typingRounds = 3) {
  const raw = await session.ev(`(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const frame2 = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    const input = () => C().querySelector('.lbc-search');
    const enter = q => {
      const el = input();
      el.value = q;
      el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    };

    // 1) 首次冷搜索（会触发 catalog-search-index.json 懒加载）
    const p = app.plugins?.plugins?.['link-brain-actions'];
    if (p) delete p.searchIndexCache;
    window.__perfLT = [];
    const tCold0 = performance.now();
    enter('咖啡');
    const coldSyncMs = Math.round((performance.now() - tCold0) * 10) / 10;
    await frame2();
    const coldFirstPaintMs = Math.round((performance.now() - tCold0) * 10) / 10;
    // 等检索索引加载完成并触发二次刷新
    const deadline = performance.now() + 15000;
    while (performance.now() < deadline) {
      if (p?.searchIndexCache?.index) break;
      await sleep(40);
    }
    await frame2();
    const coldIndexReadyMs = Math.round((performance.now() - tCold0) * 10) / 10;
    const coldLT = (window.__perfLT || []).slice();
    const coldSearch = {
      coldSyncMs,
      coldFirstPaintMs,
      coldIndexReadyMs,
      indexLoaded: !!p?.searchIndexCache?.index,
      indexItemCount: p?.searchIndexCache?.index ? Object.keys(p.searchIndexCache.index).length : 0,
      cardsAfter: C().querySelectorAll('.lbc-card').length,
      longTaskMaxMs: coldLT.reduce((m, x) => Math.max(m, x.dur), 0),
    };
    enter('');
    await frame2();
    await sleep(250);

    // 2) 热索引下 Enter 搜索（3 轮 × 6 类查询）
    const queries = [
      { key: 'common_cn', q: '咖啡' },
      { key: 'multi_and', q: '悉尼 徒步' },
      { key: 'pinyin_fuzzy', q: 'xini' },
      { key: 'zero_hit_fuzzy', q: '不存在的检索词xyz' },
      { key: 'tag_hash', q: '#AI' },
      { key: 'clear_all', q: '' },
    ];
    const warmByQuery = {};
    for (const item of queries) warmByQuery[item.key] = [];
    for (let round = 0; round < ${searchRounds}; round++) {
      for (const item of queries) {
        window.__perfLT = [];
        const t0 = performance.now();
        enter(item.q);
        const syncMs = Math.round((performance.now() - t0) * 10) / 10;
        await frame2();
        const paintMs = Math.round((performance.now() - t0) * 10) / 10;
        await sleep(100);
        const lts = (window.__perfLT || []).slice();
        warmByQuery[item.key].push({
          round: round + 1,
          q: item.q,
          syncMs,
          paintMs,
          cards: C().querySelectorAll('.lbc-card').length,
          more: Number(C().querySelector('.lbc-grid')?.getAttribute('data-lbc-more') || 0),
          longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
        });
      }
    }

    // 3) 边打边搜（与 lb-measure.js 同口径：60ms/字，末字 input → 网格变动后的下一帧，共 9 次）
    const typingWords = ['悉尼海岸徒步', '电饭煲鸡肉饭', '本地大模型部'];
    const typingSamples = [];
    for (let round = 0; round < ${typingRounds}; round++) {
      for (const w of typingWords) {
        const el = input();
        el.value = '';
        el.dispatchEvent(new Event('input', { bubbles: true }));
        await sleep(250);
        let last = 0, hit = 0;
        const mo = new MutationObserver(() => {
          if (last && !hit) {
            requestAnimationFrame(() => { if (!hit) hit = performance.now(); });
          }
        });
        mo.observe(C().querySelector('.lbc-grid'), { childList: true, subtree: true });
        for (const ch of [...w].slice(0, 6)) {
          el.value += ch;
          last = performance.now();
          hit = 0;
          el.dispatchEvent(new Event('input', { bubbles: true }));
          await sleep(60);
        }
        await sleep(600);
        mo.disconnect();
        typingSamples.push({ round: round + 1, word: w, ms: hit ? Math.round(hit - last) : null });
      }
    }
    enter('');
    await frame2();
    return JSON.stringify({ coldSearch, warmByQuery, typingSamples });
  })()`);
  return JSON.parse(raw);
}

async function measureOpenNoteAndReturn(session, noteRuns = 3) {
  const raw = await session.ev(`(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const frame2 = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const waitFor = async (fn, ms = 15000) => {
      const t0 = performance.now();
      while (performance.now() - t0 < ms) {
        const v = fn();
        if (v) return v;
        await new Promise(r => requestAnimationFrame(r));
      }
      return null;
    };
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    const scroller = () => C().querySelector('.markdown-preview-view') || C();
    const role = r => app.vault.getMarkdownFiles().find(f => app.metadataCache.getFileCache(f)?.frontmatter?.['lb-page'] === r);
    const catFile = role('catalog') || app.vault.getAbstractFileByPath('小红书收藏目录.md');

    const runs = [];
    const queries = ['咖啡', '大模型', 'Python', '徒步', '收纳'];
    for (let i = 0; i < ${noteRuns}; i++) {
      const q = queries[i % queries.length];
      const inp = C().querySelector('.lbc-search');
      inp.value = q;
      inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
      await frame2();
      await sleep(250);
      const sc = scroller();
      const targetScroll = Math.min(1400, Math.max(400, sc.scrollHeight - sc.clientHeight - 100));
      sc.scrollTop = targetScroll;
      sc.dispatchEvent(new Event('scroll'));
      await sleep(350);
      const scrollBefore = Math.round(sc.scrollTop);
      const wrapBefore = C().querySelector('.lbc-wrap');

      // 挑视口内可见的卡片点击
      const vr = sc.getBoundingClientRect();
      const cards = [...C().querySelectorAll('.lbc-card')];
      const visCard = cards.find(c => {
        const r = c.getBoundingClientRect();
        return r.top >= vr.top + 80 && r.bottom <= vr.bottom + 200;
      }) || cards[0];

      const tOpen = performance.now();
      visCard.click();
      const noteEl = await waitFor(() => C()?.querySelector('.lb-note'));
      const openNoteMs = Math.round(performance.now() - tOpen);
      await sleep(500);

      window.__perfLT = [];
      const tBack = performance.now();
      if (leaf.history?.back) leaf.history.back();
      else await leaf.openFile(catFile, { state: { mode: 'preview' } });
      await waitFor(() => C()?.querySelector('.lbc-card'));
      await waitFor(() => {
        const im = C()?.querySelector('.lbc-cover');
        return im && im.complete && im.naturalWidth > 0 ? im : null;
      });
      const returnMs = Math.round(performance.now() - tBack);
      await sleep(1600); // 等 restoreScroll holdMs 完成

      const scAfter = scroller();
      const scrollAfter = Math.round(scAfter?.scrollTop || 0);
      const searchAfter = C().querySelector('.lbc-search')?.value || '';
      const sameDom = C().querySelector('.lbc-wrap') === wrapBefore;
      const lts = (window.__perfLT || []).slice();
      runs.push({
        run: i + 1,
        query: q,
        noteRendered: !!noteEl,
        openNoteMs,
        returnMs,
        searchKept: searchAfter === q,
        searchAfter,
        scrollBefore,
        scrollAfter,
        scrollDeltaPx: scrollAfter - scrollBefore,
        sameDom,
        returnLongTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
        marks: window.__lbPerf?.catalog?.marks || null,
      });
    }
    // 复原空搜索
    const inp = C().querySelector('.lbc-search');
    if (inp) {
      inp.value = '';
      inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    }
    await frame2();
    return JSON.stringify(runs);
  })()`);
  return JSON.parse(raw);
}

async function measureConsecutiveRefreshes(session, count) {
  // 清空搜索回顶部，先做一次基线 GC 和采样
  await session.ev(`(async () => {
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    const sc = C().querySelector('.markdown-preview-view') || C();
    if (sc) sc.scrollTop = 0;
    await new Promise(r => setTimeout(r, 300));
  })()`);
  await session.gc();
  await sleep(300);

  const dataPath = path.join(CFG.vault, '_archive', 'catalog-data.json');
  const origRaw = fs.readFileSync(dataPath, 'utf8');
  const dataObj = JSON.parse(origRaw);

  // ── 7A: 25 次数据变更刷新（每次改 built_at 写盘 → 触发 pageHost.refreshAll() → 等待版本推进 + 绘制完成）──
  const dataChangedSeries = [];
  const baseMemA = await session.metrics();
  const baseOsA = summarizeProcs(getOwnObsidianProcs(CFG.userData));

  try {
    for (let k = 1; k <= count; k++) {
      // 写盘前先记下当前版本号，避免 dataWatcher 抢在 30ms 内已先刷新导致 beforeVer 撞上新版本
      const beforeVer = await session.ev(`(() => {
        const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
        const C = leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
        return C?.querySelector('.block-language-lb-page')?.__lbView?.version || null;
      })()`);
      // 微调 built_at 使 mtime & size/content 变化，贴近真实 catalog.build 产出
      dataObj.built_at = new Date(Date.now() + k * 1000).toISOString();
      const pad = ' '.repeat(k % 7); // 同时让 size 微变，保证即使同毫秒 mtime 也能被 mtime:size 识别
      fs.writeFileSync(dataPath, JSON.stringify(dataObj) + pad, 'utf8');
      await sleep(30);

      const raw = await session.ev(`(async () => {
        const frame2 = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        const waitFor = async (fn, ms = 20000) => {
          const t0 = performance.now();
          while (performance.now() - t0 < ms) {
            const v = fn();
            if (v) return v;
            await new Promise(r => setTimeout(r, 15));
          }
          return null;
        };
        const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
        const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
        const container = C().querySelector('.block-language-lb-page');
        const beforeVer = ${JSON.stringify(beforeVer)};
        const beforeWrap = C().querySelector('.lbc-wrap');
        const lb = app.plugins?.plugins?.['link-brain-actions'];
        window.__perfLT = [];
        const t0 = performance.now();
        if (lb?.pageHost?.refreshAll) lb.pageHost.refreshAll();
        else app.workspace.trigger('link-brain:refresh-pages');
        const updated = await waitFor(() => {
          const v = container?.__lbView?.version || null;
          return v && v !== beforeVer && !container?.__lbView?.updating;
        }, 20000);
        await frame2();
        const ms = Math.round(performance.now() - t0);
        const lts = (window.__perfLT || []).slice();
        return JSON.stringify({
          ms,
          updated: !!updated,
          sameWrap: C().querySelector('.lbc-wrap') === beforeWrap,
          cards: C().querySelectorAll('.lbc-card').length,
          longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
          marks: window.__lbPerf?.catalog?.marks || null,
        });
      })()`);
      const item = JSON.parse(raw);
      const mem = await session.metrics();
      let osMem = null;
      if (k % 5 === 0 || k === 1 || k === count) {
        osMem = summarizeProcs(getOwnObsidianProcs(CFG.userData));
      }
      dataChangedSeries.push({ iter: k, ...item, ...mem, osMem });
      if (k === 1 || k % 5 === 0 || k === count) {
        console.log(`[${CFG.label}] refresh(data-changed) #${k}/${count}: ${item.ms}ms updated=${item.updated} heap=${mem.jsHeapUsedMB}MB nodes=${mem.nodes} listeners=${mem.listeners} osWs=${osMem?.totalWsMB}MB`);
      }
      await sleep(80);
    }
  } finally {
    // 还原原始 catalog-data.json
    fs.writeFileSync(dataPath, origRaw, 'utf8');
  }

  await session.gc();
  await sleep(400);
  const postGcMemA = await session.metrics();
  const postGcOsA = summarizeProcs(getOwnObsidianProcs(CFG.userData));

  // ── 7B: 25 次同版本刷新（link-brain:refresh-pages → reuseDom 路径）──
  // 先跑 1 次让磁盘还原后的版本同步
  await session.ev(`(async () => {
    const lb = app.plugins?.plugins?.['link-brain-actions'];
    if (lb?.pageHost?.refreshAll) lb.pageHost.refreshAll();
    await new Promise(r => setTimeout(r, 800));
  })()`);
  await session.gc();
  await sleep(300);

  const sameVerSeries = [];
  const baseMemB = await session.metrics();
  const baseOsB = summarizeProcs(getOwnObsidianProcs(CFG.userData));

  for (let k = 1; k <= count; k++) {
    const raw = await session.ev(`(async () => {
      const frame2 = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
      const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
      const beforeAt = window.__lbPerf?.catalog?.at || 0;
      const beforeWrap = C().querySelector('.lbc-wrap');
      window.__perfLT = [];
      const t0 = performance.now();
      app.workspace.trigger('link-brain:refresh-pages');
      const deadline = performance.now() + 10000;
      while (performance.now() < deadline) {
        const cur = window.__lbPerf?.catalog;
        if (cur && cur.at > beforeAt && (cur.marks || []).some(m => m[0] === 'total')) break;
        await new Promise(r => setTimeout(r, 10));
      }
      await frame2();
      const ms = Math.round(performance.now() - t0);
      const lts = (window.__perfLT || []).slice();
      return JSON.stringify({
        ms,
        sameWrap: C().querySelector('.lbc-wrap') === beforeWrap,
        longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
        marks: window.__lbPerf?.catalog?.marks || null,
      });
    })()`);
    const item = JSON.parse(raw);
    const mem = await session.metrics();
    let osMem = null;
    if (k % 5 === 0 || k === 1 || k === count) {
      osMem = summarizeProcs(getOwnObsidianProcs(CFG.userData));
    }
    sameVerSeries.push({ iter: k, ...item, ...mem, osMem });
    if (k === 1 || k % 5 === 0 || k === count) {
      console.log(`[${CFG.label}] refresh(same-ver) #${k}/${count}: ${item.ms}ms heap=${mem.jsHeapUsedMB}MB nodes=${mem.nodes} listeners=${mem.listeners}`);
    }
    await sleep(60);
  }

  await session.gc();
  await sleep(400);
  const postGcMemB = await session.metrics();
  const postGcOsB = summarizeProcs(getOwnObsidianProcs(CFG.userData));

  return {
    dataChanged: {
      baseline: { mem: baseMemA, os: baseOsA },
      postGc: { mem: postGcMemA, os: postGcOsA },
      latencyStats: stats(dataChangedSeries.map(x => x.ms)),
      first5MedianMs: stats(dataChangedSeries.slice(0, 5).map(x => x.ms)).median,
      last5MedianMs: stats(dataChangedSeries.slice(-5).map(x => x.ms)).median,
      series: dataChangedSeries,
    },
    sameVersion: {
      baseline: { mem: baseMemB, os: baseOsB },
      postGc: { mem: postGcMemB, os: postGcOsB },
      latencyStats: stats(sameVerSeries.map(x => x.ms)),
      first5MedianMs: stats(sameVerSeries.slice(0, 5).map(x => x.ms)).median,
      last5MedianMs: stats(sameVerSeries.slice(-5).map(x => x.ms)).median,
      series: sameVerSeries,
    },
  };
}

async function main() {
  const report = {
    label: CFG.label,
    vault: CFG.vault,
    timestamp: new Date().toISOString(),
    freeRamMB: { start: getFreeRamMB() },
    coldStarts: [],
    reopen: null,
    scrollToBottom: null,
    filters: null,
    search: null,
    openNoteAndReturn: null,
    consecutiveRefreshes: null,
    consoleErrors: [],
  };

  if (!CFG.skipWarmup) {
    await ensureUnlocked();
  }
  if (CFG.warmupOnly) {
    console.log(`[${CFG.label}] Warmup-only done.`);
    return;
  }

  let keepSession = null;
  for (let i = 0; i < CFG.coldRuns; i++) {
    console.log(`[${CFG.label}] Cold start run ${i + 1}/${CFG.coldRuns} (freeRAM=${getFreeRamMB()}MB)...`);
    const freeRamBeforeMB = getFreeRamMB();
    const s = await launchObsidian({ resetWorkspace: true });
    if (!s.bootInfo.pluginsEnabled || !s.bootInfo.loadedPlugins.includes('link-brain-actions')) {
      await s.close();
      throw new Error(`link-brain-actions plugin not loaded on cold run ${i + 1}: ${JSON.stringify(s.bootInfo)}`);
    }
    const open = await measureColdOpen(s);
    const mem = await s.metrics();
    const osMem = summarizeProcs(getOwnObsidianProcs(CFG.userData));
    const freeRamAfterMB = getFreeRamMB();
    const entry = {
      run: i + 1,
      layoutMs: s.layoutMs,
      pluginReadyMs: s.pluginReadyMs,
      onloadMs: s.bootInfo.onloadMs,
      loadedFiles: s.bootInfo.loadedFiles,
      viewport: s.bootInfo.viewport,
      freeRamBeforeMB,
      freeRamAfterMB,
      ...open,
      mem,
      osMem,
    };
    report.coldStarts.push(entry);
    console.log(`[${CFG.label}] Cold #${i + 1}: layout=${s.layoutMs}ms onload=${entry.onloadMs}ms firstCard=${open.firstCardMs}ms firstCover=${open.firstCoverMs}ms cards=${open.cardsInitial} heap=${mem.jsHeapUsedMB}MB osWs=${osMem.totalWsMB}MB freeRAM=${freeRamAfterMB}MB`);
    if (i < CFG.coldRuns - 1) {
      await s.close();
    } else {
      keepSession = s;
    }
  }

  try {
    console.log(`[${CFG.label}] Measuring reopen (parked=${CFG.reopenParked}, fresh=${CFG.reopenFresh})...`);
    report.reopen = await measureReopen(keepSession, CFG.reopenParked, CFG.reopenFresh);
    report.freeRamMB.afterReopen = getFreeRamMB();
    console.log(`[${CFG.label}] Reopen parked:`, report.reopen.parkedRuns.map(x => x.ms), 'freshCache:', report.reopen.freshCacheRuns.map(x => x.ms));

    console.log(`[${CFG.label}] Measuring scroll to bottom (${CFG.scrollRuns} runs)...`);
    report.scrollToBottom = await measureScrollToBottom(keepSession, CFG.scrollRuns);
    report.freeRamMB.afterScroll = getFreeRamMB();

    console.log(`[${CFG.label}] Measuring filter switching (${CFG.filterRounds} rounds)...`);
    report.filters = await measureFilters(keepSession, CFG.filterRounds);
    report.freeRamMB.afterFilters = getFreeRamMB();

    console.log(`[${CFG.label}] Measuring search (warm=${CFG.searchRounds}, typing=${CFG.typingRounds})...`);
    report.search = await measureSearch(keepSession, CFG.searchRounds, CFG.typingRounds);
    report.freeRamMB.afterSearch = getFreeRamMB();

    console.log(`[${CFG.label}] Measuring open note and return (${CFG.noteRuns} runs)...`);
    report.openNoteAndReturn = await measureOpenNoteAndReturn(keepSession, CFG.noteRuns);
    report.freeRamMB.afterOpenNote = getFreeRamMB();
    console.log(`[${CFG.label}] Open note & return:`, report.openNoteAndReturn.map(x => ({ open: x.openNoteMs, back: x.returnMs, searchKept: x.searchKept, dScroll: x.scrollDeltaPx })));

    console.log(`[${CFG.label}] Measuring ${CFG.refreshRuns} consecutive refreshes...`);
    report.consecutiveRefreshes = await measureConsecutiveRefreshes(keepSession, CFG.refreshRuns);
    report.freeRamMB.afterRefresh = getFreeRamMB();

    report.consoleErrors = keepSession.consoleErrors.slice();
  } finally {
    await keepSession.close();
    report.freeRamMB.end = getFreeRamMB();
  }

  // 汇总统计
  report.summary = {
    coldLayoutMs: stats(report.coldStarts.map(x => x.layoutMs)),
    pluginOnloadMs: stats(report.coldStarts.map(x => x.onloadMs)),
    coldOpenToCoverMs: stats(report.coldStarts.map(x => x.firstCoverMs)),
    reopenParkedMs: stats(report.reopen.parkedRuns.map(x => x.ms)),
    reopenFreshCacheMs: stats(report.reopen.freshCacheRuns.map(x => x.ms)),
    scrollTotalMs: stats(report.scrollToBottom.map(x => x.totalMs)),
    scrollP95FrameMs: stats(report.scrollToBottom.map(x => x.p95FrameMs)),
    scrollMaxFrameMs: stats(report.scrollToBottom.map(x => x.maxFrameMs)),
    typingSearchMs: stats(report.search.typingSamples.map(x => x.ms)),
    openNoteMs: stats(report.openNoteAndReturn.map(x => x.openNoteMs)),
    returnToCatalogMs: stats(report.openNoteAndReturn.map(x => x.returnMs)),
    refreshDataChangedMs: report.consecutiveRefreshes.dataChanged.latencyStats,
    refreshSameVerMs: report.consecutiveRefreshes.sameVersion.latencyStats,
  };

  fs.mkdirSync(path.dirname(CFG.outFile), { recursive: true });
  fs.writeFileSync(CFG.outFile, JSON.stringify(report, null, 2), 'utf8');
  console.log(`[${CFG.label}] ALL DONE -> ${CFG.outFile}`);
}

main().catch(e => {
  console.error(e);
  killOwnObsidianProcs(CFG.userData);
  process.exit(1);
});
