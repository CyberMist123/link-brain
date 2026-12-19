// 1212 S6 入口减法（astra-design §3.2 / §8.3）：插件的这些动作都不能暗中联网 / 碰号——
//   ① 打开 Obsidian（含新库首次、老库、旧 data.json 里 setup.syncAfterRun=true），时间推进到 90 秒以后：
//      不拉起补评论、不同步收藏、不跑「一键装好」、不读专辑（20 秒的本地目录补建 catalog --if-dirty 照旧）；
//   ② 问题面板「扫码登录」、账号卡「登录」成功：只提示，不 syncNow / runAll；
//   ③ 改楼数：只存配置，不当场补评论；
//   ④ 立即同步：只跑 sync-favorites，结束不附送全库补评论；
//   ⑤ 设置页「现在补」：带 --budget-min（后端把不带预算的 --detach 当旧插件的隐式拉起拒掉）。
// main.js 是构建产物、合并后才统一重建，所以这里直接用 tools/build_plugin.cjs 在内存里打包 main.src.js 来测（不写 main.js）。
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { makeDom, makeWorkspace, ROOT } = require('./_fakedom.cjs');
const { makeObsidian } = require('./_fakeobsidian.cjs');

const ACCOUNT_ARGS = ['comments', 'sync-favorites', 'albums', 'run', 'login'];
const touchesAccount = args => {
  const a = args.slice(args.indexOf('link_brain') + 1);
  if (a[0] === 'comments') return !a.includes('--fill-status');
  if (a[0] === 'setup') return a[1] === 'run';
  return ACCOUNT_ARGS.includes(a[0]);
};

async function loadPluginFromSource(dom, obs, timers) {
  let esbuildOk = true;
  try { require.resolve('esbuild'); } catch { esbuildOk = false; }
  if (!esbuildOk) return null;
  const code = await require(path.join(ROOT, 'tools', 'build_plugin.cjs')).build();
  const fakeSetTimeout = (fn, ms = 0, ...a) => { const t = { fn: () => fn(...a), ms: Number(ms) || 0, at: timers.now + (Number(ms) || 0), unref() {}, ref() {} }; timers.list.push(t); return t; };
  const fakeClear = t => { const i = timers.list.indexOf(t); if (i >= 0) timers.list.splice(i, 1); };
  const ctx = {
    module: { exports: {} }, process, setTimeout: fakeSetTimeout, clearTimeout: fakeClear, setInterval: () => ({ unref() {} }), clearInterval() {},
    console, Buffer, URL, document: dom.document, window: { confirm: () => false },
    MutationObserver: class { observe() {} disconnect() {} takeRecords() { return []; } },
    require: n => {
      if (n === 'obsidian') return obs;
      if (n === 'electron' || n === '@electron/remote') return { shell: { openPath: async () => '', openExternal: async () => {}, showItemInFolder() {} }, webUtils: {} };
      if (n === 'child_process') return { spawn() { throw new Error('测试里不许起进程'); }, execFile() { throw new Error('测试里不许起进程'); } };
      return require(n);
    },
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx, { filename: 'main.bundle.js' });
  return ctx.module.exports;
}

// 推进假时钟：依次执行到点的定时器（定时器里再排的也算），直到 untilMs
async function advance(timers, untilMs) {
  for (let guard = 0; guard < 500; guard++) {
    timers.list.sort((a, b) => a.at - b.at);
    const t = timers.list[0];
    if (!t || t.at > untilMs) break;
    timers.list.shift();
    timers.now = t.at;
    try { await t.fn(); } catch (e) { /* 启动检查里别的东西出错不影响这条要证的事 */ }
    for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));
  }
  timers.now = untilMs;
}

async function bootOnce(Plugin, timers, data, { fresh = false } = {}) {
  const vaultDir = fs.mkdtempSync(path.join(os.tmpdir(), 'lb-s6-'));
  fs.mkdirSync(path.join(vaultDir, '_archive'), { recursive: true });
  if (!fresh) fs.writeFileSync(path.join(vaultDir, '_archive', 'catalog-data.json'), '{"items":[]}');
  const layoutCbs = [];
  const ws = makeWorkspace();
  ws.onLayoutReady = cb => layoutCbs.push(cb);
  const app = {
    workspace: ws,
    vault: {
      configDir: '.obsidian',
      adapter: {
        getBasePath: () => vaultDir,
        exists: async p => fs.existsSync(path.join(vaultDir, p)),
        list: async () => ({ files: [], folders: [] }),
        read: async p => fs.readFileSync(path.join(vaultDir, p), 'utf8'),
        write: async () => {},
      },
      getAbstractFileByPath: () => null,
      getMarkdownFiles: () => [],
      on: () => ({}),
    },
    metadataCache: { getFileCache: () => null, on: () => ({}) },
    plugins: { manifests: {}, enabledPlugins: new Set(), plugins: {} },
  };
  const p = new Plugin(app, { id: 'link-brain-actions', dir: '.obsidian/plugins/link-brain-actions', version: '0.4.2' });
  p.registerMarkdownCodeBlockProcessor = () => {};
  p.registerMarkdownPostProcessor = () => {};
  p.loadData = async () => JSON.parse(JSON.stringify(data));
  const saved = [];
  p.saveData = async d => { saved.push(JSON.parse(JSON.stringify(d))); };
  const calls = [];
  p.spawnPy = async (args, o = {}) => { calls.push(Array.from(args)); return { code: 0, json: { ok: true, ready: 3, cooling: 2, running: false }, out: '', err: '' }; };
  p.currentBackend = () => ({ mode: 'repo', exe: 'py', command: 'py' });
  await p.onload();
  for (const cb of layoutCbs) { try { await cb(); } catch {} }
  await advance(timers, timers.now + 5 * 60 * 1000);   // 推进 5 分钟（远超 90 秒）
  p.unloading = true;
  try { p.onunload(); } catch {}
  fs.rmSync(vaultDir, { recursive: true, force: true });
  return { p, calls, saved };
}

(async () => {
  const dom = makeDom();
  const notices = [];
  const obs = makeObsidian(dom.document, { notices });
  const timers = { now: 0, list: [] };
  const Plugin = await loadPluginFromSource(dom, obs, timers);
  if (!Plugin) { console.log('SKIP s6 entry (1212): 没有 esbuild（设 NODE_PATH 指到主仓 node_modules）'); return; }

  // —— ① 启动：老库 / 旧 syncAfterRun 存量 / autoAfterLogin 存量 / 新库首次 ——
  const cases = [
    ['老库，记过 firstRunAt', { setup: { firstRunAt: '2026-11-01T00:00:00Z', selected: ['core', 'reader', 'ocr'] }, onboarding: { guideDone: true, done: true }, sync: { commentFloors: 50 } }, false],
    ['旧 data.json：setup.syncAfterRun=true + autoAfterLogin=true', { setup: { firstRunAt: '2026-11-01T00:00:00Z', syncAfterRun: true, selected: ['core'] }, onboarding: { guideDone: true, done: true }, sync: { autoAfterLogin: true } }, false],
    ['新库首次打开', {}, true],
  ];
  for (const [name, data, fresh] of cases) {
    const { calls, saved } = await bootOnce(Plugin, timers, data, { fresh });
    const bad = calls.filter(touchesAccount);
    assert.deepEqual(bad, [], `${name}：启动后 5 分钟内不许有碰号的命令：${JSON.stringify(bad)}`);
    assert.ok(!calls.some(a => a.includes('--detach')), `${name}：不拉起后台补评论`);
    if (data.setup && data.setup.syncAfterRun) {
      const last = saved.at(-1);
      assert.ok(last && last.setup && last.setup.syncAfterRun === undefined, '旧「跑完接着同步」存量被清掉，不消费成一次同步');
    }
  }

  // —— ② 扫码成功：问题面板 / 账号卡都不自动同步 ——
  {
    const p = new Plugin({ workspace: makeWorkspace(), vault: { configDir: '.obsidian', adapter: { getBasePath: () => os.tmpdir() } } }, { id: 'link-brain-actions', dir: '.obsidian/plugins/link-brain-actions' });
    p.settings = { sync: { autoAfterLogin: true }, setup: {} };
    p.readSyncStatus = async () => ({});   // 从没同步过：以前 autoAfterLogin 会「一口气跑完」
    const did = [];
    p.syncNow = async () => did.push('sync');
    p.homeUI = () => ({ runAll: async () => did.push('runAll'), resumedRunning: () => false });
    p.loginAccount = async () => ({ state: 'ready' });
    p.openAccountStatus = () => did.push('panel');
    const told = [];
    p.notify = (m, o = {}) => told.push({ m, o });
    await p.fixFromCatalog('login');
    await p.afterLogin({ id: 'xhs', afterLoginNotice: '登好了' });
    assert.deepEqual(did, [], '扫码成功不自动 syncNow / runAll');
    const hint = told.find(t => t.o.actions && t.o.actions[0].label === '立即同步');
    assert.ok(hint, '给「立即同步」按钮，由她点');
    await hint.o.actions[0].run();
    assert.deepEqual(did, ['sync'], '点了按钮才同步');
  }

  // —— ③④⑤：调楼数只存配置；立即同步不附送补评论；「现在补」带预算 ——
  {
    const p = new Plugin({ workspace: makeWorkspace(), vault: { configDir: '.obsidian', adapter: { getBasePath: () => os.tmpdir() } } }, { id: 'link-brain-actions', dir: '.obsidian/plugins/link-brain-actions' });
    const calls = [];
    p.runPy = async args => { calls.push(Array.from(args)); return { code: 0, json: { ok: true, ready: 2, cooling: 0, running: false, started: true } }; };
    p.run = async args => { calls.push(Array.from(args)); return { code: 0, json: { ok: true } }; };
    p.running = null;
    p.confirmPreviousRelease = async () => null;
    p.homeUI = () => ({ resumedRunning: () => false });
    await p.syncNow();
    for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));
    assert.deepEqual(calls.map(a => a[2]), ['sync-favorites'], '立即同步只同步，不附送补评论');
    calls.length = 0;
    const r = await p.ensureCommentFill('settings');
    assert.ok(r && r.started);
    const fill = calls.find(a => a.includes('--fill-pending'));
    assert.ok(fill && fill.includes('--detach') && Number(fill[fill.indexOf('--budget-min') + 1]) > 0, '「现在补」带 --budget-min：' + JSON.stringify(fill));
    // 改楼数：设置页那一格（LinkBrainSettingTab.fieldCommentFloors）
    calls.length = 0;
    p.settings = { sync: { commentFloors: 10 } };
    p.saveSettings = async () => {};
    p.ensureCommentFill = async () => { calls.push(['ensureCommentFill']); return null; };
    const Tab = Plugin.LinkBrainSettingTab;
    assert.ok(Tab && Tab.prototype.fieldCommentFloors, '设置页那一格还在');
    const box = dom.document.createElement('div');
    const fakeTab = { plugin: p, help() {} };
    Tab.prototype.fieldCommentFloors.call(fakeTab, box);
    const sel = box.querySelector('select');
    sel.value = '50';
    sel.fire('change', { type: 'change' });
    for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));
    assert.equal(p.settings.sync.commentFloors, 50, '楼数存上');
    assert.deepEqual(calls, [], '改楼数不当场补评论');
  }

  console.log('PASS s6 entry (1212): startup (old library / legacy syncAfterRun+autoAfterLogin / fresh library) runs nothing that touches the account for 5 minutes and drops the legacy flag; scan login (problems panel + account card) only hints with 立即同步; floors change only saves; 立即同步 no longer chains comment fill; 现在补 always sends --budget-min');
})().catch(e => { console.error(e); process.exit(1); });
