// 1212 第三轮审计修复（插件侧）。断言：
//   P0-1 停止入口先取消：碰号的互斥任务（同步收藏 / 专辑 / 补评论 / 补附件 / 懒人安装用号那几步）手动停止、spawnPy 超时，
//        都先按本任务编号跑 login --stop-task <编号> --wait-ms 15000（1212 S7 起不再发宽范围 --cancel-active）再杀 Python；只有回执 released === true 才说「已停止」，
//        否则照实说「未确认安全释放」；换号登录遇到没确认释放就不开扫码窗口。不碰号的任务（识图 / 目录）不发取消。
//   P1-7 账号卡 ⋯「我确认账号没事，解除全局暂停」只解除全局：--scope global。
//   P1-8 / CC P1-18 问题面板：历史「未登录」行在此刻明确已登录时不给主按钮「扫码登录」，改给「刷新状态」「标记已解决」
//        （problems resolve --step login --code …）；此刻未登录 / 状态未知照旧给扫码。
// 不起真进程：child_process 是假的，killTree / confirm 是替身。
'use strict';
const fs = require('fs'), path = require('path'), vm = require('vm'), assert = require('node:assert/strict');
const { EventEmitter } = require('events');
const { ROOT, makeDom, makeWorkspace } = require('./_fakedom.cjs');

const PLUGIN_DIR = 'obsidian-plugins/link-brain-actions';
const tick = (ms = 0) => new Promise(r => setTimeout(r, ms));

const events = [];          // 按发生顺序：'spawn:<sub>' / 'cancel' / 'kill'
const children = [];
let cancelReply = { ok: true, released: true, cancelled: ['op-1'], message: '后台用号操作已安全停下' };
function fakeSpawn(exe, args, opts) {
  const c = new EventEmitter();
  c.pid = 5000 + children.length;
  c.stdout = new EventEmitter(); c.stderr = new EventEmitter();
  c.stdin = new EventEmitter(); c.stdin.write = () => {}; c.stdin.end = () => {};
  c.kill = () => setTimeout(() => c.emit('close', null), 0);
  c.args = Array.from(args); c.env = (opts && opts.env) || {};
  children.push(c);
  if (c.args.includes('--stop-task') || c.args.includes('--cancel-active') || c.args.includes('--cancel-background')) {
    events.push('cancel');
    setTimeout(() => { c.stdout.emit('data', Buffer.from(JSON.stringify(cancelReply) + '\n')); c.emit('close', cancelReply.released === true ? 0 : 1); }, 0);
  } else if (c.args.includes('synclog') && c.args.includes('stop')) {   // 只有「记下手动停止」秒回；synclog retry 是会跑很久的碰号任务
    setTimeout(() => { c.stdout.emit('data', Buffer.from('{"ok":true}\n')); c.emit('close', 0); }, 0);
  } else {
    events.push('spawn:' + c.args.filter(a => !a.startsWith('-') && a !== 'link_brain')[0]);
  }
  return c;
}
const notices = [];
const context = { module: { exports: {} }, process, setTimeout, clearTimeout, Buffer, console,
  require: n => n === 'obsidian' ? { Plugin: class {}, PluginSettingTab: class {}, Modal: class {}, Menu: class {}, Notice: class { constructor(m) { notices.push(m); } } }
    : n === 'child_process' ? { spawn: fakeSpawn } : require(n) };
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(ROOT, PLUGIN_DIR, 'main.js'), 'utf8'), context);
const Plugin = context.module.exports;

function makePlugin() {
  const p = new Plugin(); p.repoRoot = 'D:/repo';
  p.app = { vault: { adapter: { stat: async () => null, append: async () => {}, exists: async () => false, read: async () => '', write: async () => {} } }, workspace: { trigger() {} } };
  p.lbPath = x => x;
  p.notify = m => notices.push(String(m));
  p.confirm = async () => true;
  p.stopGraceMs = 5;   // 1212 S7：停止请求后等它自己收尾的余量（真机 10 秒）
  p.killTree = async pid => { events.push('kill'); const c = children.find(x => x.pid === pid); if (c) setTimeout(() => c.emit('close', null), 0); };
  return p;
}

function classifyTests() {
  const t = Plugin.touchesAccount;
  assert.equal(t(['-m', 'link_brain', 'sync-favorites', '--limit', '0', '--extract']), true);
  assert.equal(t(['-m', 'link_brain', 'albums', 'sync']), true);
  assert.equal(t(['-m', 'link_brain', 'comments', 'xhs-1', '--progress']), true);
  assert.equal(t(['-m', 'link_brain', 'comments', '--fill-status']), false);
  assert.equal(t(['-m', 'link_brain', 'attachments', '--all']), true);
  assert.equal(t(['-m', 'link_brain', 'attachments', '--recheck', '--guest-only']), false);
  assert.equal(t(['-m', 'link_brain', 'synclog', 'retry', '--run', 'r1']), true);
  assert.equal(t(['-m', 'link_brain', 'synclog', 'stop', '--by-user']), false);
  assert.equal(t(['-m', 'link_brain', 'catch', 'https://www.xiaohongshu.com/explore/abc']), true);
  assert.equal(t(['-m', 'link_brain', 'catch', 'https://www.bilibili.com/video/BV1']), false);
  assert.equal(t(['-m', 'link_brain', 'vision', '--refine-mark', 'x', '--now']), false);
  assert.equal(t(['-m', 'link_brain', 'catalog']), false);
  assert.equal(t(['-m', 'link_brain', 'setup', 'run'], { setupStage: 'sync' }), true);
  assert.equal(t(['-m', 'link_brain', 'setup', 'run'], { setupStage: 'comments' }), true);
  assert.equal(t(['-m', 'link_brain', 'setup', 'run'], { setupStage: 'install' }), true);
  assert.equal(t(['problems', 'repair']), true);
  assert.equal(t(['problems', 'repair', '--no-account']), false);
  assert.equal(Plugin.cancelReleaseText({ released: true }), '');
  assert.match(Plugin.cancelReleaseText({ released: null, unsupported: true }), /旧版/);
  assert.match(Plugin.cancelReleaseText(null), /回执/);
}

async function stopTests() {
  // ① 手动停止同步收藏，读取组件回 released=true：先取消、再杀，提示「已停止」
  events.length = 0; notices.length = 0;
  cancelReply = { ok: true, released: true, cancelled: ['op-1'], message: '后台用号操作已安全停下' };
  let p = makePlugin();
  let pending = p.spawnPy(['-m', 'link_brain', 'sync-favorites', '--limit', '0'], { exclusive: true, label: '同步收藏' });
  assert.equal(p.running, '同步收藏');
  assert.equal(await p.stopRunning(), true);
  await pending;
  assert.deepEqual(events, ['spawn:sync-favorites', 'cancel', 'kill'], '先取消、再杀：' + events.join(','));
  const syncTask = children.find(c => c.args.includes('sync-favorites')).env?.LINK_BRAIN_TASK_ID;
  const cancelArgs = children.find(c => c.args.includes('--stop-task')).args;
  assert.deepEqual(cancelArgs.slice(2), ['login', '--stop-task', syncTask, '--wait-ms', '15000']);
  assert.ok(!children.some(c => c.args.includes('--cancel-active') || c.args.includes('--cancel-background')), '不发宽范围取消');
  assert.ok(notices.some(m => m.includes('已停止「同步收藏」')), notices.join('\n'));
  assert.equal(p.running, null);

  // ② 回执没确认释放（released=false / 超时 / 旧版）：照样停 Python，但不说「已停止」，照实说未确认安全释放
  for (const reply of [{ ok: false, released: false, error: 'timeout', message: '取消没等到安全收尾' },
    { ok: true, released: null, unsupported: true, message: '读取组件不认取消（旧版）' }]) {
    events.length = 0; notices.length = 0;
    cancelReply = reply;
    p = makePlugin();
    pending = p.spawnPy(['-m', 'link_brain', 'albums', 'sync'], { exclusive: true, label: '读专辑' });
    assert.equal(await p.stopRunning(), true);
    await pending;
    assert.deepEqual(events, ['spawn:albums', 'cancel', 'kill']);
    assert.ok(!notices.some(m => m.includes('已停止')), '没确认释放就不说已停止：' + notices.join('\n'));
    assert.ok(notices.some(m => m.includes('未确认安全释放')), notices.join('\n'));
  }

  // ③ 不碰号的任务（识图）：不发取消，直接停，说「已停止」
  events.length = 0; notices.length = 0;
  p = makePlugin();
  pending = p.spawnPy(['-m', 'link_brain', 'vision', '--refine-mark', 'x', '--now'], { exclusive: true, label: '精细识别' });
  await p.stopRunning(); await pending;
  assert.deepEqual(events, ['spawn:vision', 'kill']);
  assert.ok(notices.some(m => m.includes('已停止「精细识别」')));

  // ④ 换号登录打断同步：没确认释放 → 不开扫码窗口（不起 login 进程），如实报错
  events.length = 0; notices.length = 0;
  cancelReply = { ok: false, released: false, error: 'DISCONNECTED' };
  p = makePlugin();
  pending = p.spawnPy(['-m', 'link_brain', 'sync-favorites'], { exclusive: true, label: '同步收藏' });
  await assert.rejects(p.loginAccount(), /未确认安全释放账号/);
  await pending;
  assert.ok(!children.some(c => c.args.includes('login') && !c.args.includes('--stop-task')), '没开扫码');
  // Phase 3D P1-1：即便过了 10 分钟（at 回拨 600s），只要后端回执仍是 released=false，绝不按时间盲放！
  p.lastStop.at = Date.now() - 600000;
  await assert.rejects(p.loginAccount(), /未确认安全释放账号/);
  p.homeUI = () => ({});
  notices.length = 0;
  await p.syncNow();
  assert.ok(notices.some(m => m.includes('未确认安全释放账号')), '过了 10 分钟仍未确认释放时立即同步同样阻断：' + notices.join('\n'));
  // 后端确认释放（released=true）后自动放行
  cancelReply = { ok: true, released: true, cancelled: [] };
  assert.equal(await p.confirmPreviousRelease(), '');
  assert.equal(p.lastStop, null);

  // ⑤ spawnPy 超时（碰号的互斥任务）：先取消、再杀；结果带 released
  events.length = 0; notices.length = 0;
  cancelReply = { ok: true, released: true, cancelled: [] };
  p = makePlugin();
  let r = await p.spawnPy(['-m', 'link_brain', 'synclog', 'retry', '--run', 'r1'], { exclusive: true, label: '重试同步失败项', timeoutMs: 30 });
  assert.equal(r.timedOut, true);
  assert.equal(r.released, true);
  assert.deepEqual(events.filter(e => e !== 'spawn:synclog'), ['cancel', 'kill']);
  // 没确认释放：结果 released=false，并提示未确认
  events.length = 0; notices.length = 0;
  cancelReply = { ok: false, released: false, error: 'timeout' };
  r = await p.spawnPy(['-m', 'link_brain', 'sync-favorites'], { exclusive: true, label: '同步收藏', timeoutMs: 30 });
  assert.equal(r.timedOut, true);
  assert.equal(r.released, false);
  assert.deepEqual(events, ['spawn:sync-favorites', 'cancel', 'kill']);
  assert.ok(notices.some(m => m.includes('超时停下了') && m.includes('未确认安全释放')), notices.join('\n'));
  // 不碰号的互斥任务超时：不取消
  events.length = 0;
  r = await p.spawnPy(['-m', 'link_brain', 'catalog'], { exclusive: true, label: '重建目录', timeoutMs: 30 });
  assert.deepEqual(events, ['spawn:catalog', 'kill']);
  assert.equal(r.released, undefined);
}

async function problemsTests() {
  const dom = makeDom(), say = [];
  class Modal {
    constructor(app) { this.app = app; this.modalEl = dom.document.body.createEl('div', { cls: 'modal' }); this.contentEl = this.modalEl.createEl('div', { cls: 'modal-content' }); }
    open() { this.opened = Promise.resolve(this.onOpen && this.onOpen()); }
    close() { this.onClose && this.onClose(); this.modalEl.remove(); }
  }
  const obsidian = { Modal, Notice: class { constructor(m) { say.push(m); } } };
  const factory = require(path.join(ROOT, PLUGIN_DIR, 'problems-ui.js'));
  const loginRow = { ts: '2026-12-10T04:01:00+08:00', key: 'login||NOT_LOGGED_IN', category: 'account', step: 'login', code: 'NEEDS_HUMAN.NOT_LOGGED_IN',
    action: 'needs_human', label: '掉登录', hover: '登录已失效', group: 'needs_you', count: 1 };
  let rows = [loginRow];
  const calls = [], fixes = [];
  let auth = 'logged_in', refreshes = 0;
  const plugin = {
    app: { workspace: makeWorkspace(), vault: { adapter: { read: async () => '{"items":[]}' } } },
    manifest: { id: 'link-brain-actions', version: '0.4.2' },
    lbPath: x => x,
    async runPy(args) {
      calls.push(args.slice(2));
      if (args[3] === 'list') return { code: 0, json: { ok: true, summary: {}, problems: rows } };
      if (args[3] === 'resolve') { rows = []; return { code: 0, json: { ok: true, message: '已解决 1 条', resolved: 1 } }; }
      return { code: 0, json: { ok: true } };
    },
    async fixFromCatalog(kind) { fixes.push(kind); },
    openAccountStatus() {},
    currentAuthState() { return auth; },
    async refreshAuthState() { refreshes++; return auth; },
  };
  const ui = factory(obsidian, plugin);
  const btnTexts = el => [...el.querySelectorAll('.lb-problem-fix')].map(b => b.textContent);

  // 此刻明确已登录：没有「扫码登录」，有「刷新状态」「标记已解决」（不是主按钮）
  const fx = ui._internals.fixesFor(loginRow, 'logged_in').map(x => x[0]);
  assert.deepEqual(fx, ['刷新状态', '标记已解决']);
  assert.deepEqual(ui._internals.fixesFor(loginRow, 'logged_out').map(x => x[0]), ['扫码登录']);
  assert.deepEqual(ui._internals.fixesFor(loginRow, 'unknown').map(x => x[0]), ['扫码登录'], '状态未知不猜已登录');
  // 登错号不是掉登录：已登录照旧给扫码（换号）
  assert.deepEqual(ui._internals.fixesFor({ ...loginRow, code: 'NEEDS_HUMAN.WRONG_ACCOUNT' }, 'logged_in').map(x => x[0]), ['扫码登录']);

  const m = ui.open(); await m.opened; await tick(5);
  const el = m.contentEl;
  assert.deepEqual(btnTexts(el), ['刷新状态', '标记已解决'], el.textContent);
  assert.ok(![...el.querySelectorAll('.lb-problem-fix')].some(b => b.hasClass('mod-cta')), '历史记录的按钮不是主按钮');
  assert.ok(el.textContent.includes('这条是之前的记录'), el.textContent);
  assert.ok(refreshes >= 1, '有历史未登录行：打开时核一次此刻登录事实');
  // 「标记已解决」= problems resolve --step login --code NEEDS_HUMAN.NOT_LOGGED_IN，然后这一行标已修好
  const markBtn = [...el.querySelectorAll('.lb-problem-fix')].find(b => b.textContent === '标记已解决');
  await markBtn.onclick(); await tick(5);
  assert.deepEqual(calls.find(c => c[1] === 'resolve'), ['problems', 'resolve', '--step', 'login', '--code', 'NEEDS_HUMAN.NOT_LOGGED_IN']);
  assert.ok(say.some(s => String(s).includes('已解决 1 条')));
  assert.ok(el.textContent.includes('已修好'), el.textContent);
  m.close();

  // 此刻未登录：照旧给主按钮「扫码登录」
  rows = [loginRow]; auth = 'logged_out';
  const m2 = ui.open(); await m2.opened; await tick(5);
  assert.deepEqual(btnTexts(m2.contentEl), ['扫码登录']);
  m2.close();

  // 打开时缓存说状态未知、浅查回来是已登录：整体重画成「刷新状态 / 标记已解决」
  rows = [loginRow]; auth = 'unknown';
  plugin.refreshAuthState = async () => { refreshes++; auth = 'logged_in'; return auth; };
  const m3 = ui.open(); await m3.opened; await tick(10);
  assert.deepEqual(btnTexts(m3.contentEl), ['刷新状态', '标记已解决'], m3.contentEl.textContent);
  m3.close();
}

(async () => {
  classifyTests();
  await stopTests();
  await problemsTests();
  console.log('PASS phase3b UI 1212: account tasks cancel-background before kill (manual stop + spawnPy timeout), only released===true says 已停止, login refuses after unconfirmed release; problems panel stale NOT_LOGGED_IN rows offer 刷新状态 / 标记已解决 when logged in');
})().catch(e => { console.error(e); process.exit(1); });
