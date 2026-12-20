// 启动基准的纯函数（issue 2）：CPU profile 按脚本归类、长任务里找「安静下来」的时刻、数字汇总。
// 不碰进程、不碰磁盘，node 单测 tests/test_perf_startup_lib.cjs 直接量它；tests/perf/bench_startup_obsidian.mjs 用它出报告。

export function stats(arr) {
  const nums = (arr || []).filter(x => typeof x === 'number' && Number.isFinite(x)).sort((a, b) => a - b);
  if (!nums.length) return { n: 0, min: null, median: null, max: null, mean: null };
  const mid = Math.floor(nums.length / 2);
  const r1 = x => Math.round(x * 10) / 10;
  return { n: nums.length, min: r1(nums[0]), median: r1(nums.length % 2 ? nums[mid] : (nums[mid - 1] + nums[mid]) / 2), max: r1(nums[nums.length - 1]), mean: r1(nums.reduce((s, x) => s + x, 0) / nums.length) };
}

// 一个调用帧算谁的：Obsidian 给插件脚本的名字是 plugin:<id>；LWA 页面脚本由 page-host 编译，名字是 lb-page/<脚本>（lb-page-core 末尾的 sourceURL）。
export function ownerOf(callFrame) {
  const url = String((callFrame && callFrame.url) || '');
  const fn = String((callFrame && callFrame.functionName) || '');
  if (!url) {
    if (fn === '(idle)') return 'idle';
    if (fn === '(program)') return 'program';
    if (fn === '(garbage collector)') return 'gc';
    if (fn === '(root)') return 'root';
    return '';   // 内建函数（JSON.parse、数组方法…）：记到调用它的那个脚本头上，见 summarizeCpuProfile
  }
  if (url.startsWith('plugin:link-brain-actions')) return 'lwa-plugin';
  const page = /(?:^|\/)lb-page\/([A-Za-z0-9_.-]+)/.exec(url);
  if (page) return 'lwa-page:' + page[1];
  if (url.startsWith('plugin:')) return 'other-plugin:' + url.slice('plugin:'.length).split(/[/?#]/)[0];
  if (/^app:\/\/obsidian\.md\//.test(url) || /(?:^|\/)app\.js(?:$|[?#])/.test(url)) return 'obsidian';
  if (url.startsWith('node:') || url.startsWith('electron/') || url.startsWith('internal/')) return 'node-electron';
  return 'other';
}

// CDP Profiler.stop 的 profile → {totalMs, byOwner: {owner: ms}, top: {owner: [{fn, ms}]}}。
// 自身时间按采样间隔（timeDeltas，微秒）记到采样落在的节点上；没有脚本名的内建函数记到最近一个有脚本名的祖先头上
//（JSON.parse 花的时间算调用它的那个脚本的）。window = [fromUs, toUs]（相对 profile.startTime）只算这一段，不给就算全部。
export function summarizeCpuProfile(profile, { window = null, topN = 12 } = {}) {
  const nodes = (profile && profile.nodes) || [];
  const byId = new Map(nodes.map(n => [n.id, n]));
  const parent = new Map();
  for (const n of nodes) for (const c of n.children || []) parent.set(c, n.id);
  const ownerCache = new Map();
  const ownerFor = id => {
    if (ownerCache.has(id)) return ownerCache.get(id);
    let cur = id, owner = '';
    for (let i = 0; i < 10000 && cur != null; i++) {
      const n = byId.get(cur);
      if (!n) break;
      owner = ownerOf(n.callFrame);
      if (owner && owner !== 'root') break;
      owner = '';
      cur = parent.get(cur);
    }
    owner = owner || 'native';
    ownerCache.set(id, owner);
    return owner;
  };
  const samples = (profile && profile.samples) || [];
  const deltas = (profile && profile.timeDeltas) || [];
  const byOwner = {}, byFn = {};
  let at = 0, total = 0;
  for (let i = 0; i < samples.length; i++) {
    const d = Number(deltas[i]) || 0;
    at += d;
    if (window && (at < window[0] || at > window[1])) continue;
    const id = samples[i];
    const owner = ownerFor(id);
    byOwner[owner] = (byOwner[owner] || 0) + d;
    total += d;
    if (owner.startsWith('lwa-')) {
      const n = byId.get(id);
      const cf = (n && n.callFrame) || {};
      const key = (cf.functionName || '(匿名)') + (cf.url ? '' : ' [内建]') + (cf.lineNumber >= 0 && cf.url ? ':' + (cf.lineNumber + 1) : '');
      (byFn[owner] = byFn[owner] || {})[key] = ((byFn[owner] || {})[key] || 0) + d;
    }
  }
  const ms = us => Math.round(us / 100) / 10;
  const top = {};
  for (const [owner, fns] of Object.entries(byFn)) {
    top[owner] = Object.entries(fns).sort((a, b) => b[1] - a[1]).slice(0, topN).map(([fn, us]) => ({ fn, ms: ms(us) }));
  }
  const lwaUs = Object.entries(byOwner).filter(([k]) => k.startsWith('lwa-')).reduce((s, [, v]) => s + v, 0);
  const busyUs = Object.entries(byOwner).filter(([k]) => k !== 'idle').reduce((s, [, v]) => s + v, 0);
  return {
    totalMs: ms(total), busyMs: ms(busyUs), lwaMs: ms(lwaUs),
    byOwner: Object.fromEntries(Object.entries(byOwner).sort((a, b) => b[1] - a[1]).map(([k, v]) => [k, ms(v)])),
    top,
  };
}

// 长任务列表（[{start, dur}]，毫秒，页面时钟）里，from 之后第一个「连续 quietMs 没有长任务」的时刻；now = 观察到的最后时刻。
// 返回那段安静开始的时刻（= 最后一个挡路的长任务结束时），一直没安静下来返回 null。
export function quietAfter(longTasks, from, quietMs, now) {
  const tasks = (longTasks || []).filter(t => t && t.start + t.dur > from).sort((a, b) => a.start - b.start);
  let cursor = from;
  for (const t of tasks) {
    if (t.start - cursor >= quietMs) return Math.round(cursor);
    cursor = Math.max(cursor, t.start + t.dur);
  }
  return now - cursor >= quietMs ? Math.round(cursor) : null;
}

// 两组数（有插件 / 没插件）各自的中位数和差（有 − 没）
export function delta(on, off) {
  const a = stats(on), b = stats(off);
  return { on: a, off: b, medianDelta: a.median == null || b.median == null ? null : Math.round((a.median - b.median) * 10) / 10 };
}
