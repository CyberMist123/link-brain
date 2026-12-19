// 1212 集成验收：Astra 终审第六节反例 5 的插件半边（B5）——问题面板「当场修复」外层超时，
// 必须按原任务编号走停止协议（login --stop-task <编号>），不能直接清树。
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');
const { ROOT } = require('./_fakedom.cjs');

const children = [];
const events = [];

function fakeSpawn(exe, args, opts) {
  const c = new EventEmitter();
  c.pid = 9000 + children.length;
  c.stdout = new EventEmitter(); c.stderr = new EventEmitter();
  c.stdin = new EventEmitter(); c.stdin.write = () => {}; c.stdin.end = () => {};
  c.kill = () => setTimeout(() => c.emit('close', null), 0);
  c.unref = () => {};
  c.args = Array.from(args); c.env = (opts && opts.env) || {};
  children.push(c);
  const i = c.args.indexOf('--stop-task');
  if (i >= 0) {
    events.push('stop:' + c.args[i + 1]);
    setTimeout(() => {
      c.stdout.emit('data', Buffer.from(JSON.stringify({ task_id: c.args[i + 1], operation_ids: ['op-r'], released: false, ok: false,
        message: '停止请求已发出，账号释放未确认' }) + '\n'));
      c.emit('close', 1);
    }, 0);
  } else if (c.args.includes('--cancel-active')) {
    events.push('broad-cancel');
    setTimeout(() => { c.stdout.emit('data', Buffer.from('{"released":true}\n')); c.emit('close', 0); }, 0);
  } else {
    events.push('spawn:' + c.args.slice(2).join(' '));   // 修复卡住：一直不返回
  }
  return c;
}

async function loadPlugin() {
  try { require.resolve('esbuild'); } catch { return null; }
  const code = await require(path.join(ROOT, 'tools', 'build_plugin.cjs')).build();
  const ctx = {
    module: { exports: {} }, process, setTimeout, clearTimeout, setInterval: () => ({ unref() {} }), clearInterval() {}, Buffer, console, URL,
    require: n => n === 'obsidian' ? { Plugin: class {}, PluginSettingTab: class {}, Modal: class {}, Menu: class {}, Notice: class {} }
      : n === 'child_process' ? { spawn: fakeSpawn } : (n === 'electron' || n === '@electron/remote') ? { shell: {} } : require(n),
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx, { filename: 'main.bundle.js' });
  return ctx.module.exports;
}

async function repairOuterTimeout(Plugin) {
  const p = new Plugin(); p.repoRoot = 'D:/repo';
  p.app = { vault: { adapter: { stat: async () => null, append: async () => {}, exists: async () => false, read: async () => '', write: async () => {} } }, workspace: { trigger() {} } };
  p.lbPath = x => x; p.notify = () => {}; p.confirm = async () => true; p.stopGraceMs = 5;
  p.killTree = async pid => { events.push('kill'); const c = children.find(x => x.pid === pid); if (c) setTimeout(() => c.emit('close', null), 0); };
  // 问题面板 / 设置页「当场修复」的真实调用形状（problems-ui.js:224–229、settings-v6.js:1711）：runPy + 外层 timeoutMs
  let err = null;
  try { await p.runPy(['-m', 'link_brain', 'problems', 'repair', '--key', 'sync.favorites||X'], { label: '当场修复', timeoutMs: 20 }); }
  catch (e) { err = e; }
  const repair = children.find(c => c.args.includes('repair'));
  const task = repair.env.LINK_BRAIN_TASK_ID;
  assert.ok(err && err.timedOut, '外层超时');
  assert.ok(!events.includes('broad-cancel'), '不许宽范围取消');
  assert.ok(events.includes('stop:' + task), `外层超时没按原任务编号请求停止：${events.join(',')}`);
  assert.ok(events.indexOf('stop:' + task) < events.indexOf('kill') || !events.includes('kill'), '先停止协议，再清树');
  const r = err.result || {};
  assert.equal(r.released, false, '回传释放事实（未确认）');
}

(async () => {
  const Plugin = await loadPlugin();
  if (!Plugin) { console.log('SKIP 没有 esbuild（插件源码打包要它）'); process.exit(77); }
  let failure = null;
  try { await repairOuterTimeout(Plugin); } catch (e) { failure = e; }
  if (failure) { console.error(failure); process.exit(1); }
  console.log('ok test_derot_j_counterexamples_1212');
})().catch(e => { console.error(e); process.exit(1); });
