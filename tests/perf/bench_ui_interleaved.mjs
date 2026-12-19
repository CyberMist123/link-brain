// 真实 Obsidian 界面性能交替对比调度脚本（正式版 base -> 新候选版 cand 交替多轮）
// 用法：
//   node tests/perf/bench_ui_interleaved.mjs \
//     --obsidian <Obsidian.exe> \
//     --base-repo <bc6268d_worktree> \
//     --cand-repo <a3ffe0d_worktree> \
//     --vault <synth_vault> \
//     --user-data <user_data_dir> \
//     --lb-home <isolated_lb_home> \
//     --python <venv_python> \
//     --out-dir <raw_json_dir> \
//     [--cycles 5] [--start-cycle 1] [--port 9341] [--skip-init-warmup]

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BUILD_VAULT = path.join(__dirname, 'build_large_vault.py');
const BENCH_UI = path.join(__dirname, 'bench_catalog_obsidian.mjs');

function parseArgs(argv) {
  const out = {
    obsidian: '',
    baseRepo: '',
    candRepo: '',
    vault: '',
    userData: '',
    lbHome: '',
    python: 'python',
    outDir: '',
    cycles: 5,
    startCycle: 1,
    port: 9341,
    skipInitWarmup: false,
    filterRounds: 2,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], v = argv[i + 1];
    if (a === '--obsidian') { out.obsidian = v; i++; }
    else if (a === '--base-repo') { out.baseRepo = v; i++; }
    else if (a === '--cand-repo') { out.candRepo = v; i++; }
    else if (a === '--vault') { out.vault = v; i++; }
    else if (a === '--user-data') { out.userData = v; i++; }
    else if (a === '--lb-home') { out.lbHome = v; i++; }
    else if (a === '--python') { out.python = v; i++; }
    else if (a === '--out-dir') { out.outDir = v; i++; }
    else if (a === '--cycles') { out.cycles = Number(v); i++; }
    else if (a === '--start-cycle') { out.startCycle = Number(v); i++; }
    else if (a === '--port') { out.port = Number(v); i++; }
    else if (a === '--filter-rounds') { out.filterRounds = Number(v); i++; }
    else if (a === '--skip-init-warmup') { out.skipInitWarmup = true; }
  }
  if (!out.obsidian || !out.baseRepo || !out.candRepo || !out.vault || !out.userData || !out.lbHome || !out.outDir) {
    console.error('Missing required args');
    process.exit(1);
  }
  return out;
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

function switchRepo(cfg, repoPath) {
  const out = execFileSync(
    cfg.python,
    [BUILD_VAULT, '--switch-repo', repoPath, '--out', cfg.vault, '--python', cfg.python, '--lb-home', cfg.lbHome],
    { encoding: 'utf8', maxBuffer: 10 * 1024 * 1024 },
  );
  return JSON.parse(out.trim().slice(out.indexOf('{')));
}

function summarize(outDir) {
  const files = fs.readdirSync(outDir).filter(f => /^ui_c\d+_(base|cand)\.json$/.test(f)).sort();
  const byLabel = { base: [], cand: [] };
  for (const f of files) {
    const m = f.match(/^ui_c(\d+)_(base|cand)\.json$/);
    if (!m) continue;
    const obj = JSON.parse(fs.readFileSync(path.join(outDir, f), 'utf8'));
    byLabel[m[2]].push({ cycle: Number(m[1]), file: f, data: obj });
  }

  const agg = label => {
    const runs = byLabel[label].map(x => x.data);
    if (!runs.length) return null;
    const filterKeys = Object.keys(runs[0].filters?.byAction || {});
    const filtersPaint = {};
    const filtersSync = {};
    for (const k of filterKeys) {
      filtersPaint[k] = stats(runs.flatMap(r => (r.filters?.byAction?.[k] || []).map(x => x.paintMs)));
      filtersSync[k] = stats(runs.flatMap(r => (r.filters?.byAction?.[k] || []).map(x => x.syncMs)));
    }
    const queryKeys = Object.keys(runs[0].search?.warmByQuery || {});
    const searchWarmPaint = {};
    for (const k of queryKeys) {
      searchWarmPaint[k] = stats(runs.flatMap(r => (r.search?.warmByQuery?.[k] || []).map(x => x.paintMs)));
    }
    return {
      cyclesCompleted: runs.length,
      freeRamStartMB: runs.map(r => r.freeRamMB?.start ?? null),
      freeRamEndMB: runs.map(r => r.freeRamMB?.end ?? null),
      consoleErrorsTotal: runs.reduce((s, r) => s + (r.consoleErrors?.length || 0), 0),
      switchCatalogS: stats(runs.map(r => r.switchCatalogS)),
      coldLayoutMs: stats(runs.flatMap(r => r.coldStarts.map(x => x.layoutMs))),
      pluginOnloadMs: stats(runs.flatMap(r => r.coldStarts.map(x => x.onloadMs))),
      coldOpenToCoverMs: stats(runs.flatMap(r => r.coldStarts.map(x => x.firstCoverMs))),
      reopenParkedMs: stats(runs.flatMap(r => r.reopen.parkedRuns.map(x => x.ms))),
      reopenFreshCacheMs: stats(runs.flatMap(r => r.reopen.freshCacheRuns.map(x => x.ms))),
      scrollTotalMs: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.totalMs))),
      scrollP95FrameMs: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.p95FrameMs))),
      scrollMaxFrameMs: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.maxFrameMs))),
      scrollOver50Pct: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.over50Pct))),
      scrollBlankCovers: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.blankAfter300ms))),
      scrollHeapDeltaMB: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.heapDeltaMB))),
      scrollOsWsAfterMB: stats(runs.flatMap(r => r.scrollToBottom.map(x => x.osTotalWsAfterMB))),
      filtersPaint,
      filtersSync,
      searchColdFirstPaintMs: stats(runs.map(r => r.search.coldSearch.coldFirstPaintMs)),
      searchColdIndexReadyMs: stats(runs.map(r => r.search.coldSearch.coldIndexReadyMs)),
      searchWarmPaint,
      typingSearchMs: stats(runs.flatMap(r => r.search.typingSamples.map(x => x.ms))),
      openNoteMs: stats(runs.flatMap(r => r.openNoteAndReturn.map(x => x.openNoteMs))),
      returnToCatalogMs: stats(runs.flatMap(r => r.openNoteAndReturn.map(x => x.returnMs))),
      returnKeepAllOk: runs.flatMap(r => r.openNoteAndReturn).every(x => x.searchKept && x.sameDom && Math.abs(x.scrollDeltaPx) <= 2),
      refreshDataChangedAllMs: stats(runs.flatMap(r => r.consecutiveRefreshes.dataChanged.series.map(x => x.ms))),
      refreshDataChangedRunMedianMs: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.latencyStats.median)),
      refreshDataChangedFirst5Ms: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.first5MedianMs)),
      refreshDataChangedLast5Ms: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.last5MedianMs)),
      refreshDataChangedPostGcHeapMB: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.postGc.mem.jsHeapUsedMB)),
      refreshDataChangedPostGcHeapDeltaMB: stats(runs.map(r => Math.round((r.consecutiveRefreshes.dataChanged.postGc.mem.jsHeapUsedMB - r.consecutiveRefreshes.dataChanged.baseline.mem.jsHeapUsedMB) * 100) / 100)),
      refreshDataChangedPostGcNodes: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.postGc.mem.nodes)),
      refreshDataChangedPostGcNodesDelta: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.postGc.mem.nodes - r.consecutiveRefreshes.dataChanged.baseline.mem.nodes)),
      refreshDataChangedPeakNodesDelta: stats(runs.map(r => Math.max(...r.consecutiveRefreshes.dataChanged.series.map(s => s.nodes)) - r.consecutiveRefreshes.dataChanged.baseline.mem.nodes)),
      refreshDataChangedPostGcOsWsMB: stats(runs.map(r => r.consecutiveRefreshes.dataChanged.postGc.os.totalWsMB)),
      refreshSameVerAllMs: stats(runs.flatMap(r => r.consecutiveRefreshes.sameVersion.series.map(x => x.ms))),
      refreshSameVerRunMedianMs: stats(runs.map(r => r.consecutiveRefreshes.sameVersion.latencyStats.median)),
      refreshSameVerPostGcHeapMB: stats(runs.map(r => r.consecutiveRefreshes.sameVersion.postGc.mem.jsHeapUsedMB)),
      refreshSameVerPostGcListenersDelta: stats(runs.map(r => r.consecutiveRefreshes.sameVersion.postGc.mem.listeners - r.consecutiveRefreshes.sameVersion.baseline.mem.listeners)),
    };
  };

  const summary = {
    updatedAt: new Date().toISOString(),
    base: agg('base'),
    cand: agg('cand'),
  };
  fs.writeFileSync(path.join(outDir, 'ui_summary.json'), JSON.stringify(summary, null, 2), 'utf8');
  return summary;
}

function main() {
  const cfg = parseArgs(process.argv.slice(2));
  fs.mkdirSync(cfg.outDir, { recursive: true });

  if (!cfg.skipInitWarmup && cfg.startCycle === 1) {
    console.log(`[ui-ab] Initial warmup on base repo (freeRAM=${Math.round(os.freemem() / 1048576)}MB)...`);
    switchRepo(cfg, cfg.baseRepo);
    execFileSync(
      process.execPath,
      [
        BENCH_UI,
        '--obsidian', cfg.obsidian,
        '--vault', cfg.vault,
        '--user-data', cfg.userData,
        '--lb-home', cfg.lbHome,
        '--out', path.join(cfg.outDir, '_warmup.json'),
        '--label', 'warmup',
        '--port', String(cfg.port),
        '--warmup-only',
      ],
      { stdio: 'inherit' },
    );
  }

  for (let c = cfg.startCycle; c <= cfg.cycles; c++) {
    for (const [label, repo] of [['base', cfg.baseRepo], ['cand', cfg.candRepo]]) {
      const freeBefore = Math.round(os.freemem() / 1048576);
      console.log(`\n[ui-ab] === Cycle ${c}/${cfg.cycles} [${label}] switching repo (freeRAM=${freeBefore}MB) ===`);
      const sw = switchRepo(cfg, repo);
      console.log(`[ui-ab] Switched to ${label}: catalog_build_s=${sw.catalog_build_s}s`);
      const outFile = path.join(cfg.outDir, `ui_c${c}_${label}.json`);
      execFileSync(
        process.execPath,
        [
          BENCH_UI,
          '--obsidian', cfg.obsidian,
          '--vault', cfg.vault,
          '--user-data', cfg.userData,
          '--lb-home', cfg.lbHome,
          '--out', outFile,
          '--label', `c${c}_${label}`,
          '--port', String(cfg.port),
          '--cold-runs', '1',
          '--reopen-parked', '2',
          '--reopen-fresh', '1',
          '--scroll-runs', '1',
          '--filter-rounds', String(cfg.filterRounds),
          '--search-rounds', '2',
          '--typing-rounds', '2',
          '--note-runs', '2',
          '--refresh-runs', '25',
          '--skip-warmup',
        ],
        { stdio: 'inherit' },
      );
      const doc = JSON.parse(fs.readFileSync(outFile, 'utf8'));
      doc.switchCatalogS = sw.catalog_build_s;
      doc.cycle = c;
      doc.versionLabel = label;
      doc.repo = repo;
      fs.writeFileSync(outFile, JSON.stringify(doc, null, 2), 'utf8');
      summarize(cfg.outDir);
    }
  }
  console.log(`\n[ui-ab] ALL ${cfg.cycles} CYCLES COMPLETE -> ${path.join(cfg.outDir, 'ui_summary.json')}`);
}

main();
