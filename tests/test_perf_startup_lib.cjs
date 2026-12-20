// issue 2：启动基准的纯函数（tests/perf/_startup_lib.mjs）——真实 Obsidian 的那份脚本这里跑不了，至少把「怎么归类、怎么算」锁住：
// CPU profile 按脚本归类（插件 main.js / 页面脚本 / Obsidian / 别的插件 / 内建函数记到调用它的脚本头上）、
// 长任务里找「安静下来」的时刻、有插件 − 没插件的中位数差。
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

(async () => {
  const lib = await import(pathToFileURL(path.join(__dirname, 'perf', '_startup_lib.mjs')).href);
  const { ownerOf, summarizeCpuProfile, quietAfter, stats, delta } = lib;

  // 归类
  assert.equal(ownerOf({ url: 'plugin:link-brain-actions', functionName: 'onload' }), 'lwa-plugin');
  assert.equal(ownerOf({ url: 'plugin:link-brain-actions:1234', functionName: '' }), 'lwa-plugin');
  assert.equal(ownerOf({ url: 'lb-page/catalog-page.js', functionName: 'buildCard' }), 'lwa-page:catalog-page.js');
  assert.equal(ownerOf({ url: 'app://obsidian.md/lb-page/annotate-view.js', functionName: '' }), 'lwa-page:annotate-view.js', '带前缀的页面脚本名也认');
  assert.equal(ownerOf({ url: 'plugin:dataview', functionName: 'x' }), 'other-plugin:dataview');
  assert.equal(ownerOf({ url: 'app://obsidian.md/app.js', functionName: 'x' }), 'obsidian');
  assert.equal(ownerOf({ url: '', functionName: '(idle)' }), 'idle');
  assert.equal(ownerOf({ url: '', functionName: '(garbage collector)' }), 'gc');
  assert.equal(ownerOf({ url: '', functionName: 'parse' }), '', '内建函数自己不归类（交给祖先）');

  // 合成一份 profile：root → app.js → 插件 onload → JSON.parse（内建）；root → 页面脚本；root → idle
  const profile = {
    startTime: 0, endTime: 100000,
    nodes: [
      { id: 1, callFrame: { functionName: '(root)', url: '' }, children: [2, 6, 7, 8] },
      { id: 2, callFrame: { functionName: 'init', url: 'app://obsidian.md/app.js', lineNumber: 10 }, children: [3] },
      { id: 3, callFrame: { functionName: 'onload', url: 'plugin:link-brain-actions', lineNumber: 1016 }, children: [4, 5] },
      { id: 4, callFrame: { functionName: 'parse', url: '' }, children: [] },
      { id: 5, callFrame: { functionName: 'attach', url: 'plugin:link-brain-actions', lineNumber: 1090 }, children: [] },
      { id: 6, callFrame: { functionName: 'buildCard', url: 'lb-page/catalog-page.js', lineNumber: 3711 }, children: [] },
      { id: 7, callFrame: { functionName: '(idle)', url: '' }, children: [] },
      { id: 8, callFrame: { functionName: '(garbage collector)', url: '' }, children: [] },
    ],
    //        obsidian  onload  parse   attach  page    idle    gc      page
    samples:    [2,      3,      4,      5,      6,      7,      8,      6],
    timeDeltas: [10000,  5000,   20000,  3000,   30000,  25000,  2000,   5000],
  };
  const s = summarizeCpuProfile(profile);
  assert.equal(s.totalMs, 100);
  assert.equal(s.byOwner.obsidian, 10);
  assert.equal(s.byOwner['lwa-plugin'], 28, '插件 = onload 5 + 它调的 JSON.parse 20 + attach 3');
  assert.equal(s.byOwner['lwa-page:catalog-page.js'], 35);
  assert.equal(s.byOwner.idle, 25);
  assert.equal(s.byOwner.gc, 2);
  assert.equal(s.lwaMs, 63, 'LWA 合计 = 插件 + 页面脚本');
  assert.equal(s.busyMs, 75, '忙的时间不含 idle');
  assert.equal(s.top['lwa-plugin'][0].fn, 'parse [内建]', '插件里最费时间的排第一，内建函数标出来');
  assert.equal(s.top['lwa-plugin'][0].ms, 20);
  assert.equal(s.top['lwa-page:catalog-page.js'][0].fn, 'buildCard:3712', '带行号（从 1 起）');
  // 只算一段时间窗（微秒，相对开始）：前 40 毫秒 = obsidian 10 + onload 5 + parse 20 + attach 3
  const w = summarizeCpuProfile(profile, { window: [0, 40000] });
  assert.equal(w.totalMs, 38);
  assert.equal(w.byOwner['lwa-plugin'], 28);
  assert.equal(w.byOwner['lwa-page:catalog-page.js'], undefined);
  // 空 profile 不炸
  assert.deepEqual(summarizeCpuProfile(null).byOwner, {});

  // 安静下来：布局就绪在 1000；之后有两段长任务，quiet = 500ms
  const lt = [{ start: 900, dur: 300 }, { start: 1400, dur: 200 }, { start: 2600, dur: 80 }];
  assert.equal(quietAfter(lt, 1000, 500, 5000), 1600, '第二段结束（1600）之后连续 500ms 没有长任务');
  assert.equal(quietAfter(lt, 1000, 1500, 5000), 2680, '要 1.5 秒安静：得等最后一段结束');
  assert.equal(quietAfter(lt, 1000, 1500, 3000), null, '观察得还不够久：不算安静');
  assert.equal(quietAfter([], 1000, 500, 1600), 1000, '没有长任务：布局就绪那一刻就算');
  assert.equal(quietAfter([], 1000, 500, 1200), null);
  assert.equal(quietAfter([{ start: 200, dur: 100 }], 1000, 500, 2000), 1000, '布局就绪之前的长任务不算');

  // 汇总
  assert.deepEqual(stats([3, 1, 2]), { n: 3, min: 1, median: 2, max: 3, mean: 2 });
  assert.equal(stats([1, 2, 3, 4]).median, 2.5);
  assert.equal(stats([null, undefined, NaN]).median, null);
  const d = delta([4700, 4650, 4800], [4200, 4300, 4250]);
  assert.equal(d.medianDelta, 450, '有插件 − 没插件');
  assert.equal(delta([], [1]).medianDelta, null);

  console.log('PASS perf startup lib (issue 2): CPU profile split by script owner (plugin / page scripts / obsidian / other plugins, natives charged to the calling script), time window, quiet-after-layout from long tasks, on/off median delta');
})().catch(e => { console.error(e); process.exit(1); });
