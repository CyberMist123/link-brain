// 1212 S7（astra-design §3.2「能看见和停止」、§6.4 账号旧红标；integration-acceptance J2）：
//   ① 插件每次起 Python 都带全新的 32 位任务编号（LINK_BRAIN_TASK_ID），不带作用域；
//   ② 停止 / 超时只按本任务编号请求停止（login --stop-task <编号>），绝不再发宽范围的 --cancel-active / --cancel-background；
//      它自己在余量内收尾就不清树，等不到才清树；没确认释放如实说、后续再问也只问同一个编号；
//   ③「现在补」拉起的后台补评论记下它自己的编号，「停止」按那个编号停；
//   ④ 问题面板：此刻明确没有这条限制的历史验证记录不给主按钮「打开验证」，查不清照旧给。
// main.js 是构建产物：这里用 tools/build_plugin.cjs 在内存里打包 main.src.js 来测（不写 main.js）。
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');
const { ROOT, makeDom, makeWorkspace } = require('./_fakedom.cjs');

const HEX32 = /^[0-9a-f]{32}$/;
const children = [];
const events = [];
let stopReply = { task_id: '', operation_ids: ['op-1'], released: true, ok: true, message: '已请求停止，等待任务收尾' };
let closeOnStop = false;
const notices = [];

function fakeSpawn(exe, args, opts) {
  const c = new EventEmitter();
  c.pid = 7000 + children.length;
  c.stdout = new EventEmitter(); c.stderr = new EventEmitter();
  c.stdin = new EventEmitter(); c.stdin.write = () => {}; c.stdin.end = () => {};
  c.kill = () => setTimeout(() => c.emit('close', null), 0);
  c.unref = () => {};
  c.args = Array.from(args); c.env = (opts && opts.env) || {};
  children.push(c);
  const i = c.args.indexOf('--stop-task');
  if (i >= 0) {
    const task = c.args[i + 1];
    events.push('stop:' + task);
    const target = children.find(x => x.env.LINK_BRAIN_TASK_ID === task && x !== c);
    setTimeout(() => {
      c.stdout.emit('data', Buffer.from(JSON.stringify({ ...stopReply, task_id: task }) + '\n'));
      c.emit('close', stopReply.released === true ? 0 : 1);
      if (closeOnStop && target) setTimeout(() => target.emit('close', 1), 0);
    }, 0);
  } else if (c.args.includes('--cancel-active') || c.args.includes('--cancel-background')) {
    events.push('broad-cancel');
    setTimeout(() => { c.stdout.emit('data', Buffer.from('{"released":true}\n')); c.emit('close', 0); }, 0);
  } else if (c.args.includes('--detach')) {
    events.push('spawn:detach');
    setTimeout(() => { c.stdout.emit('data', Buffer.from(JSON.stringify({ ok: true, started: true, pid: 4321, task_id: 'c'.repeat(32), message: '后台开始补评论' }) + '\n')); c.emit('close', 0); }, 0);
  } else if (c.args.includes('synclog') && c.args.includes('stop')) {   // 「记下手动停止」秒回
    setTimeout(() => { c.stdout.emit('data', Buffer.from('{"ok":true}\n')); c.emit('close', 0); }, 0);
  } else if (c.args.includes('--fill-status')) {
    setTimeout(() => { c.stdout.emit('data', Buffer.from(JSON.stringify({ ok: true, ready: 2, media: 0, running: false }) + '\n')); c.emit('close', 0); }, 0);
  } else {
    events.push('spawn:' + c.args.filter(a => !a.startsWith('-') && a !== 'link_brain')[0]);
  }
  return c;
}

async function loadPlugin() {
  try { require.resolve('esbuild'); } catch { return null; }
  const code = await require(path.join(ROOT, 'tools', 'build_plugin.cjs')).build();
  const ctx = {
    module: { exports: {} }, process, setTimeout, clearTimeout, setInterval: () => ({ unref() {} }), clearInterval() {}, Buffer, console, URL,
    require: n => n === 'obsidian' ? { Plugin: class {}, PluginSettingTab: class {}, Modal: class {}, Menu: class {}, Notice: class { constructor(m) { notices.push(m); } } }
      : n === 'child_process' ? { spawn: fakeSpawn } : (n === 'electron' || n === '@electron/remote') ? { shell: {} } : require(n),
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx, { filename: 'main.bundle.js' });
  return ctx.module.exports;
}

function makePlugin(Plugin) {
  const p = new Plugin(); p.repoRoot = 'D:/repo';
  p.app = { vault: { adapter: { stat: async () => null, append: async () => {}, exists: async () => false, read: async () => '', write: async () => {} } }, workspace: { trigger() {} } };
  p.lbPath = x => x;
  p.notify = m => notices.push(String(m));
  p.confirm = async () => true;
  p.stopGraceMs = 5;
  p.killTree = async pid => { events.push('kill'); const c = children.find(x => x.pid === pid); if (c) setTimeout(() => c.emit('close', null), 0); };
  return p;
}

async function taskIdTests(Plugin) {
  const p = makePlugin(Plugin);
  process.env.LINK_BRAIN_TASK_SCOPE = 'leaked/';
  const a = p.spawnPy(['-m', 'link_brain', 'catalog']);
  const b = p.spawnPy(['-m', 'link_brain', 'catalog']);
  const [ca, cb] = children.slice(-2);
  delete process.env.LINK_BRAIN_TASK_SCOPE;
  assert.match(ca.env.LINK_BRAIN_TASK_ID, HEX32);
  assert.notEqual(ca.env.LINK_BRAIN_TASK_ID, cb.env.LINK_BRAIN_TASK_ID, '每次全新编号');
  assert.equal(ca.env.LINK_BRAIN_TASK_SCOPE, undefined, '顶层不设作用域');
  ca.emit('close', 0); cb.emit('close', 0);
  assert.equal((await a).taskId, ca.env.LINK_BRAIN_TASK_ID);
  await b;
}

async function stopTests(Plugin) {
  // ① 手动停止同步收藏：按它自己的编号请求停止，没有宽范围取消；它没自己收尾 → 余量过后清树
  events.length = 0; notices.length = 0; closeOnStop = false;
  stopReply = { operation_ids: ['op-1'], released: true, ok: true };
  let p = makePlugin(Plugin);
  let pending = p.spawnPy(['-m', 'link_brain', 'sync-favorites', '--limit', '0'], { exclusive: true, label: '同步收藏' });
  const task = children[children.length - 1].env.LINK_BRAIN_TASK_ID;
  assert.equal(p.runningTask, task);
  assert.equal(await p.stopRunning(), true);
  await pending;
  assert.deepEqual(events, ['spawn:sync-favorites', 'stop:' + task, 'kill'], events.join(','));
  const stopArgs = children.find(c => c.args.includes('--stop-task')).args;
  assert.deepEqual(stopArgs.slice(2), ['login', '--stop-task', task, '--wait-ms', '15000']);
  assert.ok(notices.some(m => m.includes('已停止「同步收藏」')), notices.join('\n'));

  // ② 停止请求后它自己收尾（已返回的正文落盘后退出）：不清树
  events.length = 0; closeOnStop = true;
  p = makePlugin(Plugin);
  pending = p.spawnPy(['-m', 'link_brain', 'albums', 'sync'], { exclusive: true, label: '读专辑' });
  await p.stopRunning(); await pending;
  assert.deepEqual(events.map(e => e.split(':')[0]), ['spawn', 'stop'], '自己收尾了就不清树：' + events.join(','));

  // ③ 没确认释放：照实说；之后只拿同一个编号再问（--wait-ms 0），不发宽范围取消
  events.length = 0; notices.length = 0; closeOnStop = false;
  stopReply = { operation_ids: ['op-1'], released: false, ok: false, code: 'ACCOUNT_BUSY', message: '停止请求已发出，账号释放未确认' };
  p = makePlugin(Plugin);
  pending = p.spawnPy(['-m', 'link_brain', 'sync-favorites'], { exclusive: true, label: '同步收藏' });
  const t3 = children[children.length - 1].env.LINK_BRAIN_TASK_ID;
  await p.stopRunning(); await pending;
  assert.ok(notices.some(m => m.includes('未确认安全释放')), notices.join('\n'));
  assert.ok((await p.confirmPreviousRelease()).length > 0, '仍未确认：继续阻断');
  const again = children[children.length - 1].args;
  assert.deepEqual(again.slice(2), ['login', '--stop-task', t3, '--wait-ms', '0']);
  stopReply = { operation_ids: [], released: true, ok: true };
  assert.equal(await p.confirmPreviousRelease(), '');
  assert.equal(p.lastStop, null);

  // ④ 碰号任务超时：也只按编号停
  events.length = 0; stopReply = { operation_ids: [], released: true, ok: true };
  p = makePlugin(Plugin);
  const r = await p.spawnPy(['-m', 'link_brain', 'synclog', 'retry', '--run', 'r1'], { exclusive: true, label: '重试同步失败项', timeoutMs: 20 });
  assert.equal(r.timedOut, true); assert.equal(r.released, true);
  assert.deepEqual(events.map(e => e.split(':')[0]), ['spawn', 'stop', 'kill']);

  // ⑤ 不碰号的任务：不发停止请求，直接清树
  events.length = 0;
  p = makePlugin(Plugin);
  pending = p.spawnPy(['-m', 'link_brain', 'vision', '--refine-mark', 'x', '--now'], { exclusive: true, label: '精细识别' });
  await p.stopRunning(); await pending;
  assert.deepEqual(events, ['spawn:vision', 'kill']);
  assert.ok(!events.includes('broad-cancel'));
}

async function commentFillTests(Plugin) {
  events.length = 0; notices.length = 0;
  stopReply = { operation_ids: ['op-9'], released: true, ok: true };
  const p = makePlugin(Plugin);
  const j = await p.ensureCommentFill('settings');
  assert.equal(j.started, true);
  assert.equal(p.commentFillTask.task, 'c'.repeat(32), '记下后台那一趟自己的编号');
  const r = await p.stopCommentFill();
  assert.equal(r.ok, true);
  assert.ok(events.includes('stop:' + 'c'.repeat(32)), events.join(','));
  assert.ok(!events.includes('broad-cancel'));
  // 重载插件后：从状态文件里的 task_id 停
  const p2 = makePlugin(Plugin);
  events.length = 0;
  await p2.stopCommentFill({ state: 'running', pid: 4321, task_id: 'd'.repeat(32) });
  assert.deepEqual(events, ['stop:' + 'd'.repeat(32)]);
  // 旧版拉起的（没有编号）：如实说停不了，不乱杀
  const p3 = makePlugin(Plugin);
  events.length = 0;
  const old = await p3.stopCommentFill({ state: 'running', pid: 4321 });
  assert.equal(old.ok, false); assert.deepEqual(events, []);
}

function problemsPanelTests() {
  const dom = makeDom();
  class Modal { constructor() { this.modalEl = dom.document.body.createEl('div'); this.contentEl = this.modalEl.createEl('div'); } open() {} close() {} }
  const ui = require(path.join(ROOT, 'obsidian-plugins', 'link-brain-actions', 'problems-ui.js'))({ Modal, Notice: class {} }, {
    app: { workspace: makeWorkspace(), vault: { adapter: { read: async () => '{}' } } }, manifest: { id: 'x', version: '0' }, lbPath: x => x,
    runPy: async () => ({ code: 0, json: { ok: true } }), fixFromCatalog() {}, openAccountStatus() {}, currentAuthState: () => 'logged_in',
  });
  const row = { key: 'login||CAPTCHA_REQUIRED', step: 'login', code: 'NEEDS_HUMAN.CAPTCHA_REQUIRED', group: 'needs_you', category: 'account' };
  const names = r => ui._internals.fixesFor(r, 'logged_in').map(x => x[0]);
  assert.ok(names({ ...row, live_restriction: 'held' }).includes('打开验证'));
  assert.ok(names({ ...row, live_restriction: 'unknown' }).includes('打开验证'), '查不清不假装解除');
  assert.ok(names(row).includes('打开验证'), '旧后端没给这个字段：照旧');
  const clear = names({ ...row, live_restriction: 'clear' });
  assert.ok(!clear.includes('打开验证'), '此刻没有这条限制：不诱导去验证');
  assert.deepEqual(clear, ['标记已解决']);
}

(async () => {
  problemsPanelTests();
  const Plugin = await loadPlugin();
  if (!Plugin) { console.log('SKIP 没有 esbuild（插件源码打包要它）'); return; }
  await taskIdTests(Plugin);
  await stopTests(Plugin);
  await commentFillTests(Plugin);
  console.log('ok test_derot_s7_1212');
})().catch(e => { console.error(e); process.exit(1); });
