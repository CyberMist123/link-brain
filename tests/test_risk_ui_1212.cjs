// 1212（用户截图 12-11 23:40）：熔断 18:48 已解（risk/clear 200）、18:49 单篇都抓回来了，「账号与同步」弹窗 5 小时后还挂着
// 「风控暂停中…去验证」，同步栏写「上次 今天 18:44 在读收藏时判到验证（暂停中，处理见问题入口）」。断言：
//   ① 账号行盯着 sync-status.json / problems-summary.json：同步状态从「被拦」变好、比缓存新 → 缓存作废、浅查一次、改画已登录；
//   ② 账号行缓存里是「要验证」、之后同步状态已经不是被拦：打开就作废（以前要等 10 分钟）；
//   ③ 同步栏：上次几点用真出事的时刻、在哪一步按后端说的（不知道就不说）；老后端没有 where 字段照旧说法；
//      1212 减法：「收藏列表保护性歇到几点」（从用号日志推算的 collect_pause）已删，限制还在只指去账号卡（按 restrictions 照实说）；
//   ④ resultMessage 认后端给的 notice_kind（收藏页签歇着的「立即同步」是 warn，不是「同步收藏完成」）。
'use strict';
const assert = require('node:assert/strict');
const fs = require('fs'), path = require('path'), vm = require('vm');
const { ROOT, makeDom, makeWorkspace } = require('./_fakedom.cjs');
const { makeObsidian } = require('./_fakeobsidian.cjs');

const PLUGIN_DIR = 'obsidian-plugins/link-brain-actions';
const tick = (ms = 0) => new Promise(r => setTimeout(r, ms));

function load() {
  const dom = makeDom();
  const El = dom.document.createElement('div').constructor;
  El.prototype.hide = El.prototype.hide || function () { this.hidden = true; };
  El.prototype.show = El.prototype.show || function () { this.hidden = false; };
  const notices = [];
  const obs = makeObsidian(dom.document, { notices });
  const context = { module: { exports: {} }, process, setTimeout, clearTimeout, console, window: { confirm: () => false },
    require: n => n === 'obsidian' ? { ...obs, Notice: class { constructor(m) { notices.push(m); } } }
      : n === 'child_process' ? { spawn() { throw new Error('测试里不许 spawn 真进程'); } } : require(n) };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(ROOT, PLUGIN_DIR, 'main.js'), 'utf8'), context);
  return { dom, Plugin: context.module.exports, notices };
}

function textTests(Plugin) {
  const now = Date.now();
  const at = new Date(now - 5 * 60000).toISOString();
  // ③ 在哪一步：后端说了才说；老后端（没有 where 字段）照旧
  assert.match(Plugin.lastRiskNote({ last_risk: { at, where: '读收藏时', code: 'TRANSIENT.NIGHT_CAPTCHA', open: true } }, now),
    /^⚠ 上次 今天 \d\d:\d\d 在读收藏时判到验证（限制仍在，见账号卡）$/);
  assert.match(Plugin.lastRiskNote({ last_risk: { at, where: '', open: false } }, now), /^⚠ 上次 今天 \d\d:\d\d 判到验证$/);
  assert.match(Plugin.lastRiskNote({ last_risk: { at, open: true } }, now), /在读收藏时判到验证/);
  // 1212 减法：collect_pause 不再是控制源，同步栏不再说「收藏列表保护性歇到…」
  const until = new Date(now + 3 * 3600000).toISOString();
  const sum = { last_risk: { at, where: '读收藏时', open: true }, collect_pause: { until, why: 'x' } };
  assert.ok(!Plugin.lastRiskNote(sum, now).includes('歇到'), Plugin.lastRiskNote(sum, now));
  const src = fs.readFileSync(path.join(ROOT, PLUGIN_DIR, 'main.js'), 'utf8');
  assert.ok(!src.includes('收藏列表保护性歇到'), '从日志推算的收藏歇着说法已删');
}

async function accountRowTests(dom, Plugin) {
  const p = new Plugin();
  const files = {};
  const ws = makeWorkspace();
  p.app = { vault: { adapter: { getBasePath: () => ROOT, read: async f => { if (!(f in files)) throw new Error('ENOENT'); return files[f]; } } }, workspace: ws };
  p.manifest = { id: 'link-brain-actions', version: '0.4.2', dir: PLUGIN_DIR };
  p.lbPath = x => x;
  p.settings = { sync: {} };
  const calls = [];
  p.spawnPy = async (args, opts) => {
    calls.push({ args: args.slice(2), timeoutMs: opts && opts.timeoutMs });
    return { code: 0, json: { state: 'ready', message: '已登录：合成号', account: '合成号' }, out: '', err: '', all: '', timedOut: false };
  };
  const plat = { id: 'xhs', name: '小红书', status: (pl, deep) => pl.accountStatus({ deep }) };
  const held = { state: 'captcha', code: 'CAPTCHA_REQUIRED', message: '小红书弹了验证', next_step: '风控暂停中：点击「打开验证」…', action: 'verify' };

  // ① 弹窗开着：熔断解了（同步状态记「已重新登录」，比缓存新）→ 账号行自己改过来
  files['_archive/sync-status.json'] = JSON.stringify({ state: 'blocked', code: 'CAPTCHA_REQUIRED', updated_at: new Date(Date.now() - 60000).toISOString() });
  p.accountCache = { row: held, at: Date.now(), deep: false };
  const box = dom.document.body.createDiv();
  p.renderAccountRow(box, plat);
  await tick(5);
  assert.ok(box.textContent.includes('去验证') || box.textContent.includes('打开验证'), box.textContent);
  assert.equal(calls.length, 0, '缓存新：先不起进程');
  files['_archive/sync-status.json'] = JSON.stringify({ state: 'ready', message: '已重新登录，下次同步照常进行', updated_at: new Date(Date.now() + 1000).toISOString() });
  ws.trigger('link-brain:data-changed', '_archive/sync-status.json', {});
  await tick(1700);
  assert.equal(calls.length, 1, '同步状态变好了：缓存作废、浅查一次');
  assert.ok(calls[0].args.includes('--shallow'), '只浅查（/login/session），不开浏览器');
  assert.ok(box.textContent.includes('已登录') && !box.textContent.includes('打开验证'), box.textContent);

  // ② 重新打开弹窗：缓存是「要验证」、同步状态已经不是被拦且更新 → 直接作废重查（不等 10 分钟）
  p.accountCache = { row: held, at: Date.now() - 60000, deep: false };
  files['_archive/sync-status.json'] = JSON.stringify({ state: 'failed', message: '已手动停止', updated_at: new Date().toISOString() });
  const box2 = dom.document.body.createDiv();
  p.renderAccountRow(box2, plat);
  await tick(5);
  assert.equal(calls.length, 2);
  assert.ok(box2.textContent.includes('已登录'), box2.textContent);

  // 已登录的缓存不因同步状态变化作废（不多起进程）
  const box3 = dom.document.body.createDiv();
  p.renderAccountRow(box3, plat);
  await tick(5);
  ws.trigger('link-brain:data-changed', '_archive/problems-summary.json', {});
  await tick(1700);
  assert.equal(calls.length, 2, '登着的缓存没过期：数据变了也 0 次进程');

  // 弹窗关了（行不在页面上）：注销监听，不再查
  box.remove(); box2.remove(); box3.remove();
  p.accountCache = { row: held, at: Date.now() - 60000, deep: false };
  ws.trigger('link-brain:data-changed', '_archive/sync-status.json', {});
  await tick(1700);
  assert.equal(calls.length, 2, '行已经不在页面上：不再查');
}

function resultMessageTest(Plugin) {
  const src = fs.readFileSync(path.join(ROOT, PLUGIN_DIR, 'main.src.js'), 'utf8');
  assert.ok(/\['ok', 'warn', 'error'\]\.includes\(json\.notice_kind\)/.test(src), 'resultMessage 认 notice_kind');
}

(async () => {
  const { dom, Plugin } = load();
  textTests(Plugin);
  await accountRowTests(dom, Plugin);
  resultMessageTest(Plugin);
  console.log('PASS risk UI 1212: account row re-checks (shallow) when the hold clears while open; held cache invalidated on reopen; last risk uses incident time / where; collect_pause no longer a control/display source');
})().catch(e => { console.error(e); process.exitCode = 1; });
