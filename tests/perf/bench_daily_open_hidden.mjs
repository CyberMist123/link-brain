// 隐藏布局 3500 篇大库：日常冷启动（均衡先手 8 轮）、60s CPU/内存与 20s 补建观测、
// 边打边搜 & onloadMs 复测、无缓存首次建索引（4 轮均衡）、换版 render --all 后首开/次开实测脚本。
// 严格只操作隔离 --user-data-dir 与隔离 LINK_BRAIN_HOME，绝不碰真库/真号/用户 Obsidian/18061。

import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';

const sleep = ms => new Promise(r => setTimeout(r, ms));

function getFreeRamMB() {
  return Math.round((os.freemem() / 1048576) * 10) / 10;
}

function stats(arr) {
  const nums = arr.filter(x => typeof x === 'number' && Number.isFinite(x)).sort((a, b) => a - b);
  if (!nums.length) return { n: 0, min: null, median: null, p95: null, max: null, mean: null, raw: arr };
  const mid = Math.floor(nums.length / 2);
  const median = nums.length % 2 ? nums[mid] : Math.round(((nums[mid - 1] + nums[mid]) / 2) * 10) / 10;
  const p95 = nums[Math.min(nums.length - 1, Math.ceil(nums.length * 0.95) - 1)];
  const mean = Math.round((nums.reduce((s, x) => s + x, 0) / nums.length) * 10) / 10;
  return { n: nums.length, min: nums[0], median, p95, max: nums[nums.length - 1], mean, raw: arr };
}

function parseArgs(argv) {
  const out = {
    mode: '',
    obsidian: '',
    baseRepo: '',
    candRepo: '',
    vault: '',
    userData: '',
    lbHome: '',
    snapDir: '',
    python: '',
    outDir: '',
    cycles: 8,
    startCycle: 1,
    port: 9345,
    minFreeRamMB: 4096,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], v = argv[i + 1];
    if (a === '--mode') { out.mode = v; i++; }
    else if (a === '--obsidian') { out.obsidian = v; i++; }
    else if (a === '--base-repo') { out.baseRepo = v; i++; }
    else if (a === '--cand-repo') { out.candRepo = v; i++; }
    else if (a === '--vault') { out.vault = v; i++; }
    else if (a === '--user-data') { out.userData = v; i++; }
    else if (a === '--lb-home') { out.lbHome = v; i++; }
    else if (a === '--snap-dir') { out.snapDir = v; i++; }
    else if (a === '--python') { out.python = v; i++; }
    else if (a === '--out-dir') { out.outDir = v; i++; }
    else if (a === '--cycles') { out.cycles = Number(v); i++; }
    else if (a === '--start-cycle') { out.startCycle = Number(v); i++; }
    else if (a === '--port') { out.port = Number(v); i++; }
    else if (a === '--min-free-ram') { out.minFreeRamMB = Number(v); i++; }
  }
  if (!out.mode || !out.obsidian || !out.baseRepo || !out.candRepo || !out.vault || !out.userData || !out.lbHome || !out.python || !out.outDir) {
    console.error('Missing required args');
    process.exit(1);
  }
  out.vault = path.resolve(out.vault);
  out.userData = path.resolve(out.userData);
  out.lbHome = path.resolve(out.lbHome);
  out.snapDir = path.resolve(out.snapDir || path.join(path.dirname(out.vault), 'snaps'));
  out.outDir = path.resolve(out.outDir);
  return out;
}

function cleanEnv(cfg, repoPath) {
  const env = { ...process.env };
  for (const k of [
    'OPENAI_API_KEY', 'DEEPSEEK_API_KEY', 'DASHSCOPE_API_KEY',
    'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'ANTHROPIC_API_KEY',
    'OPENROUTER_API_KEY', 'LINK_BRAIN_ALERT_CMD', 'LINK_BRAIN_XHS_ENDPOINT',
  ]) {
    delete env[k];
  }
  env.LINK_BRAIN_HOME = cfg.lbHome;
  env.LINK_BRAIN_VAULT = cfg.vault;
  env.LINK_BRAIN_OBSIDIAN_DIR = path.join(cfg.vault, '.obsidian');
  env.LINK_BRAIN_PAGE_BLOCK = 'lb-page';
  env.LINK_BRAIN_XHS_EXE = path.join(cfg.lbHome, 'no-such-reader.exe');
  env.PYTHONUTF8 = '1';
  if (repoPath) env.PYTHONPATH = repoPath;
  return env;
}

// 只查找匹配指定 --user-data-dir 的自有 Obsidian 进程树（及其派生 python 子进程），绝不触碰其他进程
function getOwnProcTree(userDataDir) {
  const escaped = userDataDir.replace(/'/g, "''");
  const ps = `
$target = '${escaped}'
$all = Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('Obsidian.exe','python.exe','pythonw.exe') }
$rootPids = @($all | Where-Object { $_.Name -eq 'Obsidian.exe' -and $_.CommandLine -and $_.CommandLine.IndexOf($target, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } | Select-Object -ExpandProperty ProcessId)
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
    $cpuSec = 0.0
    try { $cpuSec = [math]::Round($gp.TotalProcessorTime.TotalSeconds, 3) } catch {}
    $res += [PSCustomObject]@{
      pid = $m.ProcessId
      ppid = $m.ParentProcessId
      name = $m.Name
      wsMB = [math]::Round($gp.WorkingSet64 / 1MB, 1)
      pmMB = [math]::Round($gp.PrivateMemorySize64 / 1MB, 1)
      cpuSec = $cpuSec
      type = if ($m.Name -ne 'Obsidian.exe') { 'python' } elseif ($m.CommandLine -match '--type=([a-z-]+)') { $Matches[1] } else { 'browser' }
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

function summarizeTree(procs) {
  const ob = procs.filter(p => p.name === 'Obsidian.exe');
  const py = procs.filter(p => p.name !== 'Obsidian.exe');
  const sum = (arr, k) => Math.round(arr.reduce((s, x) => s + (x[k] || 0), 0) * 100) / 100;
  return {
    obCount: ob.length,
    obWsMB: Math.round(sum(ob, 'wsMB') * 10) / 10,
    obPmMB: Math.round(sum(ob, 'pmMB') * 10) / 10,
    obCpuSec: sum(ob, 'cpuSec'),
    pyCount: py.length,
    pyWsMB: Math.round(sum(py, 'wsMB') * 10) / 10,
    pyCpuSec: sum(py, 'cpuSec'),
    totalWsMB: Math.round(sum(procs, 'wsMB') * 10) / 10,
    totalCpuSec: sum(procs, 'cpuSec'),
  };
}

function killOwnObsidianProcs(userDataDir) {
  const procs = getOwnProcTree(userDataDir);
  for (const p of procs) {
    try {
      execFileSync('powershell.exe', ['-NoProfile', '-Command', `Stop-Process -Id ${p.pid} -Force -ErrorAction SilentlyContinue`], { timeout: 5000 });
    } catch {}
  }
  return procs.length;
}

async function waitCleanAndRam(cfg) {
  for (let i = 0; i < 30; i++) {
    if (getOwnProcTree(cfg.userData).length === 0) break;
    killOwnObsidianProcs(cfg.userData);
    await sleep(500);
  }
  await sleep(1000);
  let waitedSec = 0;
  let ram = getFreeRamMB();
  while (ram < cfg.minFreeRamMB && waitedSec < 90) {
    if (waitedSec % 10 === 0) {
      console.log(`  [wait-ram] freeRAM=${ram}MB < ${cfg.minFreeRamMB}MB, waiting... (${waitedSec}s)`);
    }
    await sleep(2000);
    waitedSec += 2;
    ram = getFreeRamMB();
  }
  return { freeRamMB: ram, waitedSec, belowThreshold: ram < cfg.minFreeRamMB };
}

function deployPluginOnly(cfg, repoPath) {
  const ob = path.join(cfg.vault, '.obsidian');
  const target = path.join(ob, 'plugins', 'link-brain-actions');
  fs.rmSync(target, { recursive: true, force: true });
  fs.cpSync(path.join(repoPath, 'obsidian-plugins', 'link-brain-actions'), target, { recursive: true });
  const dataJson = {
    onboarding: { done: true },
    pageFormats: ['lb-page', 'dataviewjs'],
    pageBlock: 'lb-page',
    voice: { capsLock: false },
    pythonPath: cfg.python,
    backend: { command: `"${cfg.python}" -m link_brain` },
    features: {
      bilibili: true,
      personalWiki: false,
      categoryWiki: false,
      arrange: false,
    },
  };
  fs.writeFileSync(path.join(target, 'data.json'), JSON.stringify(dataJson, null, 2) + '\n', 'utf8');
  fs.writeFileSync(path.join(ob, 'community-plugins.json'), JSON.stringify(['link-brain-actions'], null, 2) + '\n', 'utf8');
  fs.writeFileSync(path.join(ob, 'app.json'), JSON.stringify({ defaultViewMode: 'preview', livePreview: true }, null, 2) + '\n', 'utf8');
  fs.mkdirSync(path.join(ob, 'snippets'), { recursive: true });
  const cssSrc = path.join(repoPath, 'link_brain', 'assets', 'link-brain.css');
  if (fs.existsSync(cssSrc)) fs.copyFileSync(cssSrc, path.join(ob, 'snippets', 'link-brain.css'));
  fs.writeFileSync(path.join(ob, 'appearance.json'), JSON.stringify({ enabledCssSnippets: ['link-brain'] }) + '\n', 'utf8');
}

function applyVersionSnapshot(cfg, label, repoPath, { dirty = false } = {}) {
  deployPluginOnly(cfg, repoPath);
  const arc = path.join(cfg.vault, '._archive');
  const snap = path.join(cfg.snapDir, label);
  if (fs.existsSync(snap)) {
    for (const f of fs.readdirSync(snap)) {
      fs.copyFileSync(path.join(snap, f), path.join(arc, f));
    }
  }
  const dirtyPath = path.join(arc, 'catalog-dirty.json');
  if (dirty) {
    fs.writeFileSync(dirtyPath, JSON.stringify({ at: new Date().toISOString(), reason: 'perf-test-20s-dirty' }), 'utf8');
  } else if (fs.existsSync(dirtyPath)) {
    fs.unlinkSync(dirtyPath);
  }
}

function prepareSnapshots(cfg) {
  fs.mkdirSync(cfg.snapDir, { recursive: true });
  const arc = path.join(cfg.vault, '._archive');
  const filesToSnap = [
    'annotate-view.js', 'catalog-page.js', 'chat-page.js', 'starred-page.js',
    'trash-page.js', 'wiki-page.js', 'catalog-data.json', 'catalog-search-index.json',
    'page-blocks.json', 'index-data.json',
  ];
  for (const [label, repo] of [['cand', cfg.candRepo], ['base', cfg.baseRepo]]) {
    console.log(`[prepare] Building catalog snapshot for ${label} (${repo})...`);
    deployPluginOnly(cfg, repo);
    const t0 = Date.now();
    execFileSync(cfg.python, ['-m', 'link_brain', 'catalog'], {
      cwd: repo,
      env: cleanEnv(cfg, repo),
      stdio: 'pipe',
      encoding: 'utf8',
    });
    console.log(`[prepare] ${label} catalog built in ${((Date.now() - t0) / 1000).toFixed(1)}s`);
    const dst = path.join(cfg.snapDir, label);
    fs.mkdirSync(dst, { recursive: true });
    for (const fn of filesToSnap) {
      const src = path.join(arc, fn);
      if (fs.existsSync(src)) fs.copyFileSync(src, path.join(dst, fn));
    }
  }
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
      vaults: { perf20261219r7: { path: vaultDir, ts: Date.now(), open: true } },
      language: 'zh',
      cli: false,
    }),
    'utf8',
  );
}

async function launchObsidian(cfg, repoPath, { resetWorkspace = true, clearFreshTimer = false } = {}) {
  ensureUserData(cfg.userData, cfg.vault);
  if (resetWorkspace) writeCleanWorkspace(cfg.vault);
  fs.mkdirSync(cfg.lbHome, { recursive: true });

  const env = cleanEnv(cfg, repoPath);
  const launchAt = Date.now();
  const child = spawn(
    cfg.obsidian,
    [`--user-data-dir=${cfg.userData}`, `--remote-debugging-port=${cfg.port}`],
    { detached: true, stdio: 'ignore', env },
  );
  child.unref();

  let page = null;
  for (let i = 0; i < 600 && !page; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${cfg.port}/json/list`);
      const list = await res.json();
      page = list.find(t => t.type === 'page' && !t.url.startsWith('devtools://'));
    } catch {}
    if (!page) await sleep(50);
  }
  if (!page) {
    killOwnObsidianProcs(cfg.userData);
    throw new Error(`CDP not reachable on port ${cfg.port} after 30s`);
  }
  const cdpReadyMs = Date.now() - launchAt;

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
  const ev = async expr => {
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
      nodes: map.Nodes ?? null,
      listeners: map.JSEventListeners ?? null,
    };
  };

  await new Promise(r => { ws.onopen = r; });
  await send('Runtime.enable');
  await send('Performance.enable');

  // 立即安装 metadataCache resolved 监听器 + 轮询 layoutReady & initialized & pluginReady & inProgressTaskCount
  await ev(`(() => {
    window.__r7LaunchAt = ${launchAt};
    window.__r7Meta = {
      firstResolvedAt: null,
      lastResolvedAt: null,
      resolvedCount: 0,
      initializedAt: null,
      alreadyInitializedAtAttach: false,
      maxInProgress: 0,
    };
    const attachMeta = () => {
      const mc = window.app?.metadataCache;
      if (!mc) return false;
      if (typeof mc.inProgressTaskCount === 'number' && mc.inProgressTaskCount > window.__r7Meta.maxInProgress) {
        window.__r7Meta.maxInProgress = mc.inProgressTaskCount;
      }
      if (mc.initialized && !window.__r7Meta.initializedAt) {
        window.__r7Meta.initializedAt = Date.now();
        window.__r7Meta.alreadyInitializedAtAttach = true;
      }
      if (!window.__r7MetaHooked && typeof mc.on === 'function') {
        window.__r7MetaHooked = true;
        mc.on('resolved', () => {
          const t = Date.now();
          window.__r7Meta.resolvedCount++;
          if (!window.__r7Meta.firstResolvedAt) window.__r7Meta.firstResolvedAt = t;
          window.__r7Meta.lastResolvedAt = t;
          if (mc.initialized && !window.__r7Meta.initializedAt) window.__r7Meta.initializedAt = t;
        });
      }
      return true;
    };
    attachMeta();
    window.__r7MetaPoll = setInterval(() => {
      attachMeta();
      const mc = window.app?.metadataCache;
      if (mc?.initialized && !window.__r7Meta.initializedAt) window.__r7Meta.initializedAt = Date.now();
    }, 30);
    window.__perfLT = [];
    try {
      const po = new PerformanceObserver(list => {
        for (const e of list.getEntries()) {
          window.__perfLT.push({ wallTs: Date.now(), start: Math.round(e.startTime), dur: Math.round(e.duration) });
        }
      });
      po.observe({ type: 'longtask', buffered: true });
    } catch {}
  })()`);

  let layoutMs = null;
  let pluginReadyMs = null;
  let metaInitMs = null;
  let metaResolvedMs = null;
  let zeroInProgSince = null;
  const maxWaitMs = 120000;
  while (Date.now() - launchAt < maxWaitMs) {
    const st = JSON.parse(await ev(`JSON.stringify({
      layoutReady: !!(window.app && window.app.workspace && window.app.workspace.layoutReady),
      pluginsEnabled: window.app?.plugins?.isEnabled?.() ?? false,
      pluginLoaded: !!(window.app?.plugins?.plugins?.['link-brain-actions']),
      pluginReady: !!(window.app?.plugins?.plugins?.['link-brain-actions']?.pageHost),
      metaInitialized: !!(window.app?.metadataCache?.initialized),
      meta: window.__r7Meta || null,
      inProgress: window.app?.metadataCache?.inProgressTaskCount ?? null,
      fileCacheCount: window.app?.metadataCache?.fileCache ? Object.keys(window.app.metadataCache.fileCache).length : -1,
      metaCacheCount: window.app?.metadataCache?.metadataCache ? Object.keys(window.app.metadataCache.metadataCache).length : -1,
    })`));
    const now = Date.now();
    if (layoutMs === null && st.layoutReady) layoutMs = now - launchAt;
    if (pluginReadyMs === null && st.pluginLoaded && st.pluginReady) pluginReadyMs = now - launchAt;
    if (metaInitMs === null && (st.metaInitialized || st.meta?.initializedAt)) {
      metaInitMs = (st.meta?.initializedAt || now) - launchAt;
    }
    const pluginDone = !st.pluginsEnabled || pluginReadyMs !== null;
    if (layoutMs !== null && pluginDone && metaInitMs !== null) {
      if (st.inProgress === 0 && (st.fileCacheCount <= 0 || st.metaCacheCount >= st.fileCacheCount)) {
        if (zeroInProgSince === null) zeroInProgSince = now;
        // 连续稳定 400ms 且 inProgressTaskCount === 0、metaCacheCount 追平 fileCacheCount 才判定真正索引就绪
        if (now - zeroInProgSince >= 400) {
          metaResolvedMs = st.meta?.lastResolvedAt ? (st.meta.lastResolvedAt - launchAt) : metaInitMs;
          break;
        }
      } else {
        zeroInProgSince = null;
      }
    }
    await sleep(50);
  }

  // 非侵入式记录 spawnPy 调用（观察 20s freshTimer 是否触发与耗时）
  const bootInfo = JSON.parse(await ev(`(() => {
    if (window.__r7MetaPoll) { clearInterval(window.__r7MetaPoll); window.__r7MetaPoll = null; }
    const lb = app.plugins?.plugins?.['link-brain-actions'] || null;
    window.__r7SpawnLog = [];
    if (lb) {
      if (${clearFreshTimer ? 'true' : 'false'}) {
        if (lb.freshTimer) { clearTimeout(lb.freshTimer); lb.freshTimer = null; }
      }
      if (lb.onboardTimer) { clearTimeout(lb.onboardTimer); lb.onboardTimer = null; }
      if (lb.capsTimer) { clearTimeout(lb.capsTimer); lb.capsTimer = null; }
      if (!lb.__r7WrappedSpawn && typeof lb.spawnPy === 'function') {
        lb.__r7WrappedSpawn = true;
        const orig = lb.spawnPy.bind(lb);
        lb.spawnPy = function(args, opts) {
          const rec = {
            args: Array.from(args || []),
            startFromLaunchMs: Date.now() - window.__r7LaunchAt,
            endFromLaunchMs: null,
            durationMs: null,
            code: null,
            outTail: null,
            errTail: null,
          };
          window.__r7SpawnLog.push(rec);
          const p = orig(args, opts);
          if (p && typeof p.then === 'function') {
            return p.then(res => {
              rec.endFromLaunchMs = Date.now() - window.__r7LaunchAt;
              rec.durationMs = rec.endFromLaunchMs - rec.startFromLaunchMs;
              rec.code = res?.code ?? null;
              rec.outTail = String(res?.out || '').trim().slice(-200);
              rec.errTail = String(res?.err || '').trim().slice(-200);
              return res;
            });
          }
          return p;
        };
      }
    }
    const backend = lb?.currentBackend?.() || null;
    return JSON.stringify({
      pluginsEnabled: app.plugins?.isEnabled?.() ?? null,
      loadedPlugins: Object.keys(app.plugins?.plugins || {}),
      onloadMs: lb?.onloadMs ?? null,
      archiveLayout: lb?.archiveLayout ?? null,
      archiveDir: lb?.archiveDir ?? null,
      backendMode: backend?.mode ?? null,
      backendExe: backend?.exe ?? null,
      loadedFiles: app.vault?.getAllLoadedFiles?.().length ?? -1,
      markdownFiles: app.vault?.getMarkdownFiles?.().length ?? -1,
      meta: window.__r7Meta || null,
    });
  })()`));

  return {
    launchAt,
    cdpReadyMs,
    layoutMs,
    pluginReadyMs,
    metaInitMs,
    metaResolvedMs,
    bootInfo,
    consoleErrors,
    ws,
    ev,
    metrics,
    close: async () => {
      try {
        await Promise.race([ev(`(() => { window.close(); return true; })()`), sleep(1000)]);
      } catch {}
      try { ws.close(); } catch {}
      for (let i = 0; i < 25; i++) {
        if (getOwnProcTree(cfg.userData).length === 0) break;
        await sleep(300);
      }
      killOwnObsidianProcs(cfg.userData);
      await sleep(800);
    },
  };
}

async function measureOpenCatalog(session) {
  await sleep(250);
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
    const ltBefore = (window.__perfLT || []).length;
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
    await new Promise(r => setTimeout(r, 400));
    const el = C();
    const imgs = [...(el?.querySelectorAll('.lbc-cover') || [])];
    const lts = (window.__perfLT || []).slice(ltBefore);
    return JSON.stringify({
      openDoneMs,
      firstCardMs,
      firstCoverMs,
      hasCover: !!cover,
      cardsInitial: el?.querySelectorAll('.lbc-card').length || 0,
      coversLoaded: imgs.filter(i => i.complete && i.naturalWidth > 0).length,
      coversTotal: imgs.length,
      lbPerfMarks: window.__lbPerf?.catalog?.marks || null,
      longTaskCount: lts.length,
      longTaskMaxMs: lts.reduce((m, x) => Math.max(m, x.dur), 0),
    });
  })()`);
  return JSON.parse(raw);
}

// 观察启动后 60 秒内的 CPU/内存曲线，并在 16s~28s 模拟真实用户连续慢滚浏览以检测 20s 补建目录是否卡顿
async function observeFirstMinute(cfg, session) {
  const samples = [];
  let browsePromise = null;
  let browseStarted = false;
  let prevCpuSec = null;
  let prevWallMs = null;

  while (true) {
    const elapsedMs = Date.now() - session.launchAt;
    const tSec = Math.round((elapsedMs / 1000) * 10) / 10;

    // 在 t >= 15.5s 启动 12 秒连续浏览模拟（横跨 20s freshTimer 触发点）
    if (!browseStarted && elapsedMs >= 15500) {
      browseStarted = true;
      browsePromise = session.ev(`(async () => {
        const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
        const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
        const sc = C()?.querySelector('.markdown-preview-view') || C();
        if (!sc) return JSON.stringify({ error: 'no scroll container' });
        sc.scrollTop = 0;
        const tBase = window.__r7LaunchAt;
        const ltBefore = (window.__perfLT || []).length;
        const seg = { before20s: [], during20s: [], after20s: [] };
        let prev = performance.now();
        let dir = 1;
        await new Promise(done => {
          const tick = now => {
            const dt = now - prev;
            prev = now;
            const sec = (Date.now() - tBase) / 1000;
            if (sec >= 28.5) { done(); return; }
            if (dt < 5000) {
              if (sec < 19.5) seg.before20s.push(dt);
              else if (sec <= 24.5) seg.during20s.push(dt);
              else seg.after20s.push(dt);
            }
            // 温和连续浏览滚动（约每秒 ~480px，来回 0..3500px 避免触发大批量冷填卡干扰 20s 对比）
            sc.scrollTop += dir * 8;
            if (sc.scrollTop > 3200) dir = -1;
            else if (sc.scrollTop <= 0) dir = 1;
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        });
        const lts = (window.__perfLT || []).slice(ltBefore).map(x => ({
          secFromLaunch: Math.round(((x.wallTs - tBase) / 1000) * 10) / 10,
          dur: x.dur,
        }));
        const statSeg = arr => {
          const f = arr.slice(1).sort((a, b) => a - b);
          if (!f.length) return { frames: 0, p50: null, p95: null, max: null, over50: 0, over100: 0 };
          return {
            frames: f.length,
            p50: Math.round(f[Math.floor(f.length * 0.5)] * 10) / 10,
            p95: Math.round(f[Math.min(f.length - 1, Math.ceil(f.length * 0.95) - 1)] * 10) / 10,
            max: Math.round(f[f.length - 1] * 10) / 10,
            over50: f.filter(x => x > 50).length,
            over100: f.filter(x => x > 100).length,
          };
        };
        sc.scrollTop = 0;
        return JSON.stringify({
          before20s: statSeg(seg.before20s),
          during20s: statSeg(seg.during20s),
          after20s: statSeg(seg.after20s),
          longTasksInBrowse: lts,
        });
      })()`);
    }

    const tree = summarizeTree(getOwnProcTree(cfg.userData));
    const wallNow = Date.now();
    let intervalCpuPct = null;
    if (prevCpuSec !== null && prevWallMs !== null && wallNow > prevWallMs) {
      const dCpu = Math.max(0, tree.totalCpuSec - prevCpuSec);
      const dWall = (wallNow - prevWallMs) / 1000;
      intervalCpuPct = Math.round((dCpu / dWall) * 1000) / 10; // 单核=100%，多核可>100%
    }
    prevCpuSec = tree.totalCpuSec;
    prevWallMs = wallNow;

    let mem = null;
    try { mem = await session.metrics(); } catch {}
    samples.push({
      tSec,
      ...tree,
      intervalCpuPct,
      jsHeapUsedMB: mem?.jsHeapUsedMB ?? null,
      nodes: mem?.nodes ?? null,
    });

    if (elapsedMs >= 60000) break;
    await sleep(2000);
  }

  let browse = null;
  if (browsePromise) {
    try { browse = JSON.parse(await browsePromise); } catch (e) { browse = { error: String(e) }; }
  }
  const spawnLog = JSON.parse(await session.ev(`JSON.stringify(window.__r7SpawnLog || [])`));
  const peakObWsMB = Math.max(...samples.map(s => s.obWsMB || 0));
  const peakTotalWsMB = Math.max(...samples.map(s => s.totalWsMB || 0));
  const peakIntervalCpuPct = Math.max(...samples.map(s => s.intervalCpuPct || 0));
  const endSample = samples[samples.length - 1] || null;
  return {
    sampleCount: samples.length,
    peakObWsMB,
    peakTotalWsMB,
    endObWsMB: endSample?.obWsMB ?? null,
    endJsHeapMB: endSample?.jsHeapUsedMB ?? null,
    totalCpuSec60s: endSample?.totalCpuSec ?? null,
    peakIntervalCpuPct,
    spawnLog,
    browse20s: browse,
    samples,
  };
}

// 复测「边打边搜」（与反重力 6 完全同口径：先热搜+清空，再 60ms/字 × 3 词 × 2 轮 = 6 次/会话）
async function measureTypingSearch(session, rounds = 2) {
  const raw = await session.ev(`(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const rafOrTimeout = (ms = 60) => Promise.race([new Promise(r => requestAnimationFrame(r)), sleep(ms)]);
    const frame2 = async () => { await rafOrTimeout(); await rafOrTimeout(); };
    try { window.focus(); } catch {}
    const leaf = app.workspace.activeLeaf || app.workspace.getLeaf(false);
    const C = () => leaf.view?.containerEl?.querySelector('.markdown-reading-view') || leaf.view?.containerEl;
    const input = () => C().querySelector('.lbc-search');
    const enter = q => {
      const el = input();
      if (!el) return;
      el.value = q;
      el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    };
    const p = app.plugins?.plugins?.['link-brain-actions'];
    // 预热检索索引并执行一次清空搜索（复现反重力 6 压出 renderEma 拉低导致防抖拉长的路径）
    enter('咖啡');
    const dl = performance.now() + 15000;
    while (performance.now() < dl && !p?.searchIndexCache?.index) await sleep(40);
    await frame2();
    enter('');
    await frame2();
    await sleep(250);

    const typingWords = ['悉尼海岸徒步', '电饭煲鸡肉饭', '本地大模型部'];
    const samples = [];
    for (let round = 0; round < ${rounds}; round++) {
      for (const w of typingWords) {
        const el = input();
        if (!el) break;
        el.value = '';
        el.dispatchEvent(new Event('input', { bubbles: true }));
        await sleep(250);
        let last = 0, hit = 0;
        const mo = new MutationObserver(() => {
          if (last && !hit) {
            Promise.race([new Promise(r => requestAnimationFrame(r)), sleep(25)]).then(() => { if (!hit) hit = performance.now(); });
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
        const tWait = performance.now() + 2000;
        while (!hit && performance.now() < tWait) await sleep(15);
        mo.disconnect();
        samples.push({
          round: round + 1,
          word: w,
          ms: hit ? Math.round((hit - last) * 10) / 10 : null,
          cards: C().querySelectorAll('.lbc-card').length,
        });
        await sleep(120);
      }
    }
    enter('');
    await frame2();
    return JSON.stringify(samples);
  })()`);
  return JSON.parse(raw);
}

async function ensureUnlocked(cfg, repoPath) {
  console.log('[warmup] Unlocking community plugins & building initial Obsidian IndexedDB cache...');
  const s = await launchObsidian(cfg, repoPath, { resetWorkspace: true, clearFreshTimer: true });
  const unlocked = await s.ev(`(async () => {
    const before = app.plugins.isEnabled();
    if (!before) await app.plugins.setEnable(true);
    await new Promise(r => setTimeout(r, 2000));
    return JSON.stringify({
      before,
      after: app.plugins.isEnabled(),
      loaded: Object.keys(app.plugins?.plugins || {}),
      loadedFiles: app.vault?.getAllLoadedFiles?.().length ?? -1,
      metaInitialized: app.metadataCache?.initialized ?? null,
    });
  })()`);
  console.log('[warmup] done:', unlocked, `layoutMs=${s.layoutMs} metaInitMs=${s.metaInitMs} metaResolvedMs=${s.metaResolvedMs}`);
  await sleep(1500);
  await s.close();
}

function summarizeCached(outDir) {
  const files = fs.readdirSync(outDir).filter(f => /^r7_cached_c\d+_(base|cand)\.json$/.test(f)).sort();
  const byLabel = { base: [], cand: [] };
  for (const f of files) {
    const m = f.match(/^r7_cached_c(\d+)_(base|cand)\.json$/);
    if (!m) continue;
    byLabel[m[2]].push(JSON.parse(fs.readFileSync(path.join(outDir, f), 'utf8')));
  }
  const agg = label => {
    const runs = byLabel[label];
    if (!runs.length) return null;
    const first = runs.filter(r => r.orderPos === 'first');
    const second = runs.filter(r => r.orderPos === 'second');
    return {
      runs: runs.length,
      firstCount: first.length,
      secondCount: second.length,
      freeRamBeforeMB: runs.map(r => r.ramCheck?.freeRamMB ?? null),
      belowRamCount: runs.filter(r => r.ramCheck?.belowThreshold).length,
      layoutMs: stats(runs.map(r => r.layoutMs)),
      layoutFirstMs: stats(first.map(r => r.layoutMs)),
      layoutSecondMs: stats(second.map(r => r.layoutMs)),
      onloadMs: stats(runs.map(r => r.bootInfo?.onloadMs)),
      onloadFirstMs: stats(first.map(r => r.bootInfo?.onloadMs)),
      onloadSecondMs: stats(second.map(r => r.bootInfo?.onloadMs)),
      metaInitMs: stats(runs.map(r => r.metaInitMs)),
      metaResolvedMs: stats(runs.map(r => r.metaResolvedMs)),
      firstCoverMs: stats(runs.map(r => r.openCatalog?.firstCoverMs)),
      firstCoverFirstMs: stats(first.map(r => r.openCatalog?.firstCoverMs)),
      firstCoverSecondMs: stats(second.map(r => r.openCatalog?.firstCoverMs)),
      firstCardMs: stats(runs.map(r => r.openCatalog?.firstCardMs)),
      openDoneMs: stats(runs.map(r => r.openCatalog?.openDoneMs)),
      cpuSec60s: stats(runs.map(r => r.firstMinute?.totalCpuSec60s)),
      peakIntervalCpuPct: stats(runs.map(r => r.firstMinute?.peakIntervalCpuPct)),
      peakObWsMB: stats(runs.map(r => r.firstMinute?.peakObWsMB)),
      endObWsMB: stats(runs.map(r => r.firstMinute?.endObWsMB)),
      browseBefore20sP95: stats(runs.map(r => r.firstMinute?.browse20s?.before20s?.p95)),
      browseDuring20sP95: stats(runs.map(r => r.firstMinute?.browse20s?.during20s?.p95)),
      browseDuring20sMax: stats(runs.map(r => r.firstMinute?.browse20s?.during20s?.max)),
      browseAfter20sP95: stats(runs.map(r => r.firstMinute?.browse20s?.after20s?.p95)),
      fresh20sDurationMs: stats(runs.flatMap(r => (r.firstMinute?.spawnLog || []).filter(s => s.args.includes('--if-dirty')).map(s => s.durationMs))),
      typingSearchMs: stats(runs.flatMap(r => (r.typingSearch || []).map(x => x.ms))),
      typingFirstMs: stats(first.flatMap(r => (r.typingSearch || []).map(x => x.ms))),
      typingSecondMs: stats(second.flatMap(r => (r.typingSearch || []).map(x => x.ms))),
      consoleErrorsTotal: runs.reduce((s, r) => s + (r.consoleErrors?.length || 0), 0),
    };
  };
  const summary = { updatedAt: new Date().toISOString(), base: agg('base'), cand: agg('cand') };
  fs.writeFileSync(path.join(outDir, 'r7_cached_summary.json'), JSON.stringify(summary, null, 2), 'utf8');
  return summary;
}

function summarizeNoCache(outDir) {
  const files = fs.readdirSync(outDir).filter(f => /^r7_nocache_c\d+_(base|cand)\.json$/.test(f)).sort();
  const byLabel = { base: [], cand: [] };
  for (const f of files) {
    const m = f.match(/^r7_nocache_c(\d+)_(base|cand)\.json$/);
    if (!m) continue;
    byLabel[m[2]].push(JSON.parse(fs.readFileSync(path.join(outDir, f), 'utf8')));
  }
  const agg = label => {
    const runs = byLabel[label];
    if (!runs.length) return null;
    return {
      runs: runs.length,
      freeRamBeforeMB: runs.map(r => r.ramCheck?.freeRamMB ?? null),
      layoutMs: stats(runs.map(r => r.layoutMs)),
      onloadMs: stats(runs.map(r => r.bootInfo?.onloadMs)),
      metaInitMs: stats(runs.map(r => r.metaInitMs)),
      metaResolvedMs: stats(runs.map(r => r.metaResolvedMs)),
      firstCoverMs: stats(runs.map(r => r.openCatalog?.firstCoverMs)),
      postIndexWsMB: stats(runs.map(r => r.postIndexTree?.obWsMB)),
      postIndexCpuSec: stats(runs.map(r => r.postIndexTree?.obCpuSec)),
      loadedFiles: runs.map(r => r.bootInfo?.loadedFiles),
      consoleErrorsTotal: runs.reduce((s, r) => s + (r.consoleErrors?.length || 0), 0),
    };
  };
  const summary = { updatedAt: new Date().toISOString(), base: agg('base'), cand: agg('cand') };
  fs.writeFileSync(path.join(outDir, 'r7_nocache_summary.json'), JSON.stringify(summary, null, 2), 'utf8');
  return summary;
}

function hashFiles(rootDir, filterFn) {
  const out = new Map();
  const walk = dir => {
    if (!fs.existsSync(dir)) return;
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) walk(full);
      else if (ent.isFile() && filterFn(full, ent.name)) {
        const rel = path.relative(rootDir, full).replace(/\\/g, '/');
        const buf = fs.readFileSync(full);
        out.set(rel, {
          sha: crypto.createHash('sha256').update(buf).digest('hex'),
          size: buf.length,
          mtimeMs: fs.statSync(full).mtimeMs,
        });
      }
    }
  };
  walk(rootDir);
  return out;
}

async function runCached(cfg) {
  for (let c = cfg.startCycle; c <= cfg.cycles; c++) {
    const pair = (c % 2 === 1)
      ? [['base', cfg.baseRepo], ['cand', cfg.candRepo]]
      : [['cand', cfg.candRepo], ['base', cfg.baseRepo]];
    for (let idx = 0; idx < pair.length; idx++) {
      const [label, repo] = pair[idx];
      const orderPos = idx === 0 ? 'first' : 'second';
      const ramCheck = await waitCleanAndRam(cfg);
      console.log(`\n[r7-cached] Cycle ${c}/${cfg.cycles} [${label}] (${orderPos}) freeRAM=${ramCheck.freeRamMB}MB`);
      applyVersionSnapshot(cfg, label, repo, { dirty: false });
      const s = await launchObsidian(cfg, repo, { resetWorkspace: true, clearFreshTimer: false });
      const openCatalog = await measureOpenCatalog(s);
      console.log(
        `  layout=${s.layoutMs}ms onload=${s.bootInfo.onloadMs}ms metaInit=${s.metaInitMs}ms metaRes=${s.metaResolvedMs}ms ` +
        `cover=${openCatalog.firstCoverMs}ms covers=${openCatalog.coversLoaded}/${openCatalog.coversTotal} files=${s.bootInfo.loadedFiles} backend=${s.bootInfo.backendMode}`,
      );
      const firstMinute = await observeFirstMinute(cfg, s);
      const sp20 = firstMinute.spawnLog.find(x => x.args.includes('--if-dirty'));
      console.log(
        `  60s: cpu=${firstMinute.totalCpuSec60s}s peakCpu=${firstMinute.peakIntervalCpuPct}% peakWS=${firstMinute.peakObWsMB}MB ` +
        `20sSpawn=${sp20 ? `${sp20.startFromLaunchMs}ms dur=${sp20.durationMs}ms rc=${sp20.code}` : 'none'} ` +
        `browseDuring20s p95=${firstMinute.browse20s?.during20s?.p95}ms max=${firstMinute.browse20s?.during20s?.max}ms`,
      );
      const typingSearch = await measureTypingSearch(s, 2);
      const typMed = stats(typingSearch.map(x => x.ms)).median;
      console.log(`  typingSearch (6 samples): median=${typMed}ms raw=[${typingSearch.map(x => x.ms).join(', ')}]`);
      const freeRamAfterMB = getFreeRamMB();
      const rec = {
        cycle: c,
        label,
        orderPos,
        repo,
        timestamp: new Date().toISOString(),
        ramCheck,
        freeRamAfterMB,
        cdpReadyMs: s.cdpReadyMs,
        layoutMs: s.layoutMs,
        pluginReadyMs: s.pluginReadyMs,
        metaInitMs: s.metaInitMs,
        metaResolvedMs: s.metaResolvedMs,
        bootInfo: s.bootInfo,
        openCatalog,
        firstMinute,
        typingSearch,
        consoleErrors: s.consoleErrors,
      };
      await s.close();
      fs.writeFileSync(path.join(cfg.outDir, `r7_cached_c${c}_${label}.json`), JSON.stringify(rec, null, 2), 'utf8');
      summarizeCached(cfg.outDir);
    }
  }
  console.log('\n=== CACHED SUMMARY ===');
  console.log(JSON.stringify(summarizeCached(cfg.outDir), null, 2));
}

async function runDirty20s(cfg) {
  const results = {};
  for (const [label, repo] of [['base', cfg.baseRepo], ['cand', cfg.candRepo]]) {
    const ramCheck = await waitCleanAndRam(cfg);
    console.log(`\n[r7-dirty20s] [${label}] freeRAM=${ramCheck.freeRamMB}MB (with catalog-dirty.json present)`);
    applyVersionSnapshot(cfg, label, repo, { dirty: true });
    const s = await launchObsidian(cfg, repo, { resetWorkspace: true, clearFreshTimer: false });
    const openCatalog = await measureOpenCatalog(s);
    // 观测 90 秒（脏重建 catalog 约 35–55 秒，横跨 20s 启动到 75s 结束）
    const firstMinute = await observeFirstMinute(cfg, s);
    // 再多等最多 35 秒看 20s 后台重建是否结束并记录完成时间
    let extraWait = 0;
    let spawnLog = firstMinute.spawnLog;
    while (extraWait < 40) {
      const sp = spawnLog.find(x => x.args.includes('--if-dirty'));
      if (sp && sp.endFromLaunchMs !== null) break;
      await sleep(2000);
      extraWait += 2;
      spawnLog = JSON.parse(await s.ev(`JSON.stringify(window.__r7SpawnLog || [])`));
    }
    firstMinute.spawnLog = spawnLog;
    const sp20 = spawnLog.find(x => x.args.includes('--if-dirty'));
    console.log(
      `  [${label}] dirty20s: sp=${sp20 ? `start=${sp20.startFromLaunchMs}ms dur=${sp20.durationMs}ms rc=${sp20.code}` : 'none'} ` +
      `peakCpu=${firstMinute.peakIntervalCpuPct}% browseDuring20s p95=${firstMinute.browse20s?.during20s?.p95}ms max=${firstMinute.browse20s?.during20s?.max}ms`,
    );
    results[label] = {
      label,
      repo,
      ramCheck,
      layoutMs: s.layoutMs,
      onloadMs: s.bootInfo.onloadMs,
      openCatalog,
      firstMinute,
      consoleErrors: s.consoleErrors,
    };
    await s.close();
  }
  fs.writeFileSync(path.join(cfg.outDir, 'r7_dirty20s.json'), JSON.stringify(results, null, 2), 'utf8');
  // 清理残余 dirty 标记
  const dp = path.join(cfg.vault, '._archive', 'catalog-dirty.json');
  if (fs.existsSync(dp)) fs.unlinkSync(dp);
}

async function runNoCache(cfg) {
  for (let c = cfg.startCycle; c <= cfg.cycles; c++) {
    const pair = (c % 2 === 1)
      ? [['base', cfg.baseRepo], ['cand', cfg.candRepo]]
      : [['cand', cfg.candRepo], ['base', cfg.baseRepo]];
    for (let idx = 0; idx < pair.length; idx++) {
      const [label, repo] = pair[idx];
      const orderPos = idx === 0 ? 'first' : 'second';
      const ramCheck = await waitCleanAndRam(cfg);
      // 清除 Obsidian IndexedDB 缓存，保留 obsidian.json 与插件信任（同 archive-layout CACHE_HINT 口径）
      const idb = path.join(cfg.userData, 'IndexedDB');
      if (fs.existsSync(idb)) fs.rmSync(idb, { recursive: true, force: true });
      applyVersionSnapshot(cfg, label, repo, { dirty: false });
      console.log(`\n[r7-nocache] Cycle ${c}/${cfg.cycles} [${label}] (${orderPos}) freeRAM=${ramCheck.freeRamMB}MB`);
      const s = await launchObsidian(cfg, repo, { resetWorkspace: true, clearFreshTimer: true });
      const postIndexTree = summarizeTree(getOwnProcTree(cfg.userData));
      const openCatalog = await measureOpenCatalog(s);
      const afterCatalogTree = summarizeTree(getOwnProcTree(cfg.userData));
      console.log(
        `  nocache: layout=${s.layoutMs}ms onload=${s.bootInfo.onloadMs}ms metaInit=${s.metaInitMs}ms metaRes=${s.metaResolvedMs}ms ` +
        `cover=${openCatalog.firstCoverMs}ms files=${s.bootInfo.loadedFiles} ws=${postIndexTree.obWsMB}MB cpu=${postIndexTree.obCpuSec}s`,
      );
      const rec = {
        cycle: c,
        label,
        orderPos,
        repo,
        timestamp: new Date().toISOString(),
        ramCheck,
        cdpReadyMs: s.cdpReadyMs,
        layoutMs: s.layoutMs,
        pluginReadyMs: s.pluginReadyMs,
        metaInitMs: s.metaInitMs,
        metaResolvedMs: s.metaResolvedMs,
        bootInfo: s.bootInfo,
        postIndexTree,
        openCatalog,
        afterCatalogTree,
        consoleErrors: s.consoleErrors,
      };
      await s.close();
      fs.writeFileSync(path.join(cfg.outDir, `r7_nocache_c${c}_${label}.json`), JSON.stringify(rec, null, 2), 'utf8');
      summarizeNoCache(cfg.outDir);
    }
  }
  console.log('\n=== NOCACHE SUMMARY ===');
  console.log(JSON.stringify(summarizeNoCache(cfg.outDir), null, 2));
}

async function runUpgrade(cfg) {
  console.log('\n[r7-upgrade] Step 1: Establish warm formal (bc6268d) cache...');
  const ram0 = await waitCleanAndRam(cfg);
  applyVersionSnapshot(cfg, 'base', cfg.baseRepo, { dirty: false });
  // 先清一次 IndexedDB 用 base 建一份纯正式版缓存，然后关掉再做一次正式版“平时打开”对照
  const idb = path.join(cfg.userData, 'IndexedDB');
  if (fs.existsSync(idb)) fs.rmSync(idb, { recursive: true, force: true });
  const warmBase = await launchObsidian(cfg, cfg.baseRepo, { resetWorkspace: true, clearFreshTimer: true });
  await measureOpenCatalog(warmBase);
  await sleep(2000);
  await warmBase.close();

  // 正式版已有缓存的平时打开基线
  const ramBase = await waitCleanAndRam(cfg);
  const sBase = await launchObsidian(cfg, cfg.baseRepo, { resetWorkspace: true, clearFreshTimer: true });
  const openBase = await measureOpenCatalog(sBase);
  const baseBaseline = {
    ramCheck: ramBase,
    layoutMs: sBase.layoutMs,
    onloadMs: sBase.bootInfo.onloadMs,
    metaInitMs: sBase.metaInitMs,
    metaResolvedMs: sBase.metaResolvedMs,
    openCatalog: openBase,
    loadedFiles: sBase.bootInfo.loadedFiles,
  };
  await sBase.close();
  console.log(`[r7-upgrade] Formal warm baseline: layout=${baseBaseline.layoutMs}ms metaRes=${baseBaseline.metaResolvedMs}ms cover=${openBase.firstCoverMs}ms`);

  // Step 2: 记录切版前全部可见 .md 和 ._archive/**/agent.md 哈希
  console.log('[r7-upgrade] Step 2: Hashing pre-upgrade visible .md and agent.md files...');
  const preVisible = hashFiles(path.join(cfg.vault, 'Web'), (_, name) => name.endsWith('.md'));
  const preAgents = hashFiles(path.join(cfg.vault, '._archive'), (_, name) => name === 'agent.md');
  console.log(`  preVisible=${preVisible.size}, preAgents=${preAgents.size}`);
  // 留一份样本文本，便于之后输出真实 diff
  const sampleVisRel = [...preVisible.keys()][0];
  const sampleAgentRel = [...preAgents.keys()][0];
  const sampleVisBefore = sampleVisRel ? fs.readFileSync(path.join(cfg.vault, 'Web', sampleVisRel), 'utf8') : '';
  const sampleAgentBefore = sampleAgentRel ? fs.readFileSync(path.join(cfg.vault, '._archive', sampleAgentRel), 'utf8') : '';

  // Step 3: 切换到候选版代码（不删 Obsidian IndexedDB 缓存！），运行 render --all --no-vision
  console.log('[r7-upgrade] Step 3: Switching to candidate 442f039 and running render --all --no-vision...');
  applyVersionSnapshot(cfg, 'cand', cfg.candRepo, { dirty: false });
  const dirtyBefore = fs.existsSync(path.join(cfg.vault, '._archive', 'catalog-dirty.json'));
  const ramBeforeRender = getFreeRamMB();
  const t0 = Date.now();
  const renderProc = execFileSync(cfg.python, ['-m', 'link_brain', 'render', '--all', '--no-vision'], {
    cwd: cfg.candRepo,
    env: cleanEnv(cfg, cfg.candRepo),
    encoding: 'utf8',
    maxBuffer: 50 * 1024 * 1024,
  });
  const renderElapsedS = Math.round(((Date.now() - t0) / 1000) * 100) / 100;
  const ramAfterRender = getFreeRamMB();
  const dirtyAfter = fs.existsSync(path.join(cfg.vault, '._archive', 'catalog-dirty.json'));
  console.log(`[r7-upgrade] render --all --no-vision finished in ${renderElapsedS}s (dirtyBefore=${dirtyBefore}, dirtyAfter=${dirtyAfter})`);

  // Step 4: 逐文件比对实际改动的篇数
  const postVisible = hashFiles(path.join(cfg.vault, 'Web'), (_, name) => name.endsWith('.md'));
  const postAgents = hashFiles(path.join(cfg.vault, '._archive'), (_, name) => name === 'agent.md');

  const diffMaps = (pre, post) => {
    let changed = 0, added = 0, removed = 0, mtimeTouched = 0;
    const changedList = [];
    for (const [k, v] of post.entries()) {
      const old = pre.get(k);
      if (!old) { added++; changedList.push(k); }
      else {
        if (old.sha !== v.sha) { changed++; changedList.push(k); }
        if (Math.abs(old.mtimeMs - v.mtimeMs) > 5) mtimeTouched++;
      }
    }
    for (const k of pre.keys()) if (!post.has(k)) removed++;
    return { preCount: pre.size, postCount: post.size, contentChanged: changed, added, removed, mtimeTouched, sampleChanged: changedList.slice(0, 5) };
  };
  const visDiff = diffMaps(preVisible, postVisible);
  const agentDiff = diffMaps(preAgents, postAgents);
  console.log('[r7-upgrade] visible .md diff:', JSON.stringify(visDiff));
  console.log('[r7-upgrade] agent.md diff:', JSON.stringify(agentDiff));

  // 采样一条改动的可见笔记或 agent.md 的前后差异行
  let sampleDiff = {};
  if (visDiff.sampleChanged.length && visDiff.sampleChanged[0] === sampleVisRel) {
    const afterText = fs.readFileSync(path.join(cfg.vault, 'Web', sampleVisRel), 'utf8');
    sampleDiff.visible = { file: sampleVisRel, beforeLen: sampleVisBefore.length, afterLen: afterText.length };
  }
  if (agentDiff.sampleChanged.length && agentDiff.sampleChanged[0] === sampleAgentRel) {
    const afterText = fs.readFileSync(path.join(cfg.vault, '._archive', sampleAgentRel), 'utf8');
    const bLines = sampleAgentBefore.split('\n');
    const aLines = afterText.split('\n');
    const diffs = [];
    for (let i = 0; i < Math.max(bLines.length, aLines.length) && diffs.length < 10; i++) {
      if (bLines[i] !== aLines[i]) diffs.push({ line: i + 1, before: bLines[i] ?? null, after: aLines[i] ?? null });
    }
    sampleDiff.agent = { file: sampleAgentRel, lineDiffs: diffs };
  }

  // Step 5: 换版重写后第一次打开 Obsidian（带正式版旧缓存！）
  const ram1 = await waitCleanAndRam(cfg);
  console.log(`\n[r7-upgrade] Step 5: FIRST open after upgrade render (freeRAM=${ram1.freeRamMB}MB)...`);
  const s1 = await launchObsidian(cfg, cfg.candRepo, { resetWorkspace: true, clearFreshTimer: false });
  const open1 = await measureOpenCatalog(s1);
  const min1 = await observeFirstMinute(cfg, s1);
  const firstOpen = {
    ramCheck: ram1,
    layoutMs: s1.layoutMs,
    onloadMs: s1.bootInfo.onloadMs,
    metaInitMs: s1.metaInitMs,
    metaResolvedMs: s1.metaResolvedMs,
    bootInfo: s1.bootInfo,
    openCatalog: open1,
    firstMinute: min1,
    consoleErrors: s1.consoleErrors,
  };
  await s1.close();
  console.log(`[r7-upgrade] FIRST open: layout=${firstOpen.layoutMs}ms onload=${firstOpen.onloadMs}ms metaRes=${firstOpen.metaResolvedMs}ms cover=${open1.firstCoverMs}ms cpu60s=${min1.totalCpuSec60s}s`);

  // Step 6: 换版后第二次打开 Obsidian（同一缓存目录）
  const ram2 = await waitCleanAndRam(cfg);
  console.log(`\n[r7-upgrade] Step 6: SECOND open after upgrade render (freeRAM=${ram2.freeRamMB}MB)...`);
  const s2 = await launchObsidian(cfg, cfg.candRepo, { resetWorkspace: true, clearFreshTimer: false });
  const open2 = await measureOpenCatalog(s2);
  const min2 = await observeFirstMinute(cfg, s2);
  const secondOpen = {
    ramCheck: ram2,
    layoutMs: s2.layoutMs,
    onloadMs: s2.bootInfo.onloadMs,
    metaInitMs: s2.metaInitMs,
    metaResolvedMs: s2.metaResolvedMs,
    bootInfo: s2.bootInfo,
    openCatalog: open2,
    firstMinute: min2,
    consoleErrors: s2.consoleErrors,
  };
  await s2.close();
  console.log(`[r7-upgrade] SECOND open: layout=${secondOpen.layoutMs}ms onload=${secondOpen.onloadMs}ms metaRes=${secondOpen.metaResolvedMs}ms cover=${open2.firstCoverMs}ms cpu60s=${min2.totalCpuSec60s}s`);

  const report = {
    timestamp: new Date().toISOString(),
    baseBaseline,
    renderAll: {
      elapsedS: renderElapsedS,
      ramBeforeMB: ramBeforeRender,
      ramAfterMB: ramAfterRender,
      dirtyBefore,
      dirtyAfter,
      stdoutLines: renderProc.split(/\r?\n/).filter(Boolean).length,
      stdoutTail: renderProc.split(/\r?\n/).filter(Boolean).slice(-6),
      visibleMdDiff: visDiff,
      agentMdDiff: agentDiff,
      sampleDiff,
    },
    firstOpen,
    secondOpen,
  };
  fs.writeFileSync(path.join(cfg.outDir, 'r7_upgrade_transition.json'), JSON.stringify(report, null, 2), 'utf8');
  console.log('\n=== UPGRADE TRANSITION COMPLETE ===');
}

async function main() {
  const cfg = parseArgs(process.argv.slice(2));
  fs.mkdirSync(cfg.outDir, { recursive: true });
  if (cfg.mode === 'prepare') {
    prepareSnapshots(cfg);
    await ensureUnlocked(cfg, cfg.baseRepo);
  } else if (cfg.mode === 'warmup') {
    await ensureUnlocked(cfg, cfg.baseRepo);
  } else if (cfg.mode === 'cached') {
    await runCached(cfg);
  } else if (cfg.mode === 'dirty20s') {
    await runDirty20s(cfg);
  } else if (cfg.mode === 'nocache') {
    await runNoCache(cfg);
  } else if (cfg.mode === 'upgrade') {
    await runUpgrade(cfg);
  } else {
    console.error(`Unknown mode: ${cfg.mode}`);
    process.exit(1);
  }
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
