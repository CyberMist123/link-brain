// 1212 减法重构（docs/XHS-ACCOUNT-CONTRACT.md）：账号卡四维诚实展示。断言：
//   ① 只有收藏页签限制：状态字「已登录」，另一行「收藏同步暂缓（待过滑块）· 单篇导入与本地浏览正常」，主按钮「去验证」，无「未登录 / 扫码」；
//   ② BUSY / 超时 / 服务离线 / 冷启动没证据 / 插件这头没问成：一律「状态未知」，绝无「未登录」，主按钮「重试 / 检查」，不给登录按钮；
//   ③ 只有真实掉登录证据（auth_state=logged_out / code=NOT_LOGGED_IN）才给登录按钮、说「未登录」；ACCOUNT_RISK 不是掉登录；
//   ④ 验证窗口回 fav_tab_not_verified / no_captcha_seen：照实说「窗口内未完成收藏页签验证，收藏限制仍保持」，不引去一键恢复；
//   ⑤ 评论冷却 / 全局限制分范围说；运行诊断带读取组件 revision / dirty / contract 和 Python 解释器、加载路径；
//   ⑥ 同步栏任务进度：发现 / 正文入库 / 媒体待补 / 待保全，各自如实。
// 不起真进程：spawnPy 是替身；child_process 一碰就炸。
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
    navigator: { clipboard: { writeText: async () => {} } },
    require: n => n === 'obsidian' ? { ...obs, Notice: class { constructor(m) { notices.push(m); } } }
      : n === 'child_process' ? { spawn() { throw new Error('测试里不许 spawn 真进程'); } } : require(n) };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(ROOT, PLUGIN_DIR, 'main.js'), 'utf8'), context);
  return { dom, obs, Plugin: context.module.exports, notices };
}

function pureTests(P) {
  const now = new Date(2026, 11, 23, 12, 0).getTime();
  const until = new Date(now + 3 * 3600000).toISOString();
  // ⑤ 分范围说
  assert.deepEqual([...P.restrictionLines({ restrictions: [{ scope: 'favorites', code: 'CAPTCHA_REQUIRED' }] }, now)],
    ['收藏同步暂缓（待过滑块）· 单篇导入与本地浏览正常']);
  const c = P.restrictionLines({ restrictions: [{ scope: 'comments', code: 'SUB_COMMENTS_COOLDOWN', until }] }, now)[0];
  assert.match(c, /^评论展开冷却中（到 今天 \d\d:\d\d）· 正文与首屏评论照常$/);
  const late = new Date(2026, 11, 23, 23, 30).getTime();
  const next = new Date(late + 3 * 3600000).toISOString();
  assert.equal(P.restrictionLines({ restrictions: [{ scope: 'comments', code: 'SUB_COMMENTS_COOLDOWN', until: next }] }, late)[0],
    '评论展开冷却中（到 12/24 02:30）· 正文与首屏评论照常');
  assert.match(P.restrictionLines({ restrictions: [{ scope: 'global', code: 'ACCOUNT_RISK' }] }, now)[0], /^账号全局受限：被跳到登录 \/ 安全页（风控）/);
  assert.match(P.restrictionLines({ restrictions: [{ scope: 'global', code: 'CAPTCHA_REQUIRED' }] }, now)[0], /^账号全局受限：小红书要求验证/);
  assert.match(P.restrictionLines({ restrictions: [{ scope: 'global', code: 'NOT_LOGGED_IN' }] }, now)[0], /登录已失效/);
  // 同一范围同一说法只说一次（评论冷却 + 撞过风控后楼中楼歇一阵）
  assert.equal(P.restrictionLines({ restrictions: [{ scope: 'comments', code: 'SUB_COMMENTS_COOLDOWN' }, { scope: 'comments', code: 'SUB_PAUSE_AFTER_RISK' }] }, now).length, 1);
  // 老后端：risk_hold 当全局，sub_comments_until 当评论冷却
  assert.equal(P.restrictionLines({ risk_hold: { code: 'CAPTCHA_REQUIRED' }, sub_comments_until: until }, now).length, 2);
  assert.equal(P.restrictionLines({ state: 'ready' }, now).length, 0);
  // ④ 验证窗口结论
  assert.equal(P.verifyResultText({ verify_result: 'fav_tab_not_verified' }), '窗口内未完成收藏页签验证，收藏限制仍保持');
  assert.equal(P.verifyResultText({ verify_result: 'no_captcha_seen', restrictions: [{ scope: 'favorites', code: 'CAPTCHA_REQUIRED' }] }), '窗口内未完成收藏页签验证，收藏限制仍保持');
  assert.equal(P.verifyResultText({ verify_result: 'no_captcha_seen', restrictions: [{ scope: 'global', code: 'CAPTCHA_REQUIRED' }] }), '窗口里没出现验证，限制仍保持');
  assert.equal(P.verifyResultText({ verify_result: 'cleared' }), '');
  // ⑤ 运行诊断指纹
  const d = P.diagnosticsText({ build_info: { executable: 'X:/bin/link-brain-reader.exe', revision: 'abc1234', dirty: false, contract_version: 2 },
    runtime_info: { python_executable: 'X:/py/python.exe', link_brain_file: 'X:/repo/link_brain/__init__.py', version: '0.2.5' } });
  assert.match(d, /revision abc1234/); assert.match(d, /contract 2/); assert.ok(!d.includes('dirty'), d);
  assert.match(d, /Python：X:\/py\/python\.exe · link_brain X:\/repo\/link_brain\/__init__\.py/);
  assert.match(P.diagnosticsText({ build_info: { revision: 'abc', dirty: true, contract_version: 2 } }), /（dirty）/);
  assert.match(P.diagnosticsText({}), /没有构建信息/);
  // ⑥ 任务进度：各自如实；0 篇待补 / 待保全不说
  const line = P.syncTaskProgressLine({ last_discovered_at: new Date(now - 60000).toISOString(), discovered_count: 50,
    last_ingested_at: new Date(now - 30000).toISOString(), body_saved_count: 8, media_incomplete_count: 2, pending_preserve_count: 42 }, now);
  assert.match(line, /^上次发现 今天 \d\d:\d\d · 发现 50 篇 · 上次入库 今天 \d\d:\d\d · 正文入库 8 篇 · 媒体待补 2 篇 · 待保全 42 篇$/);
  assert.equal(P.syncTaskProgressLine({ discovered_count: 0, body_saved_count: 0, media_incomplete_count: 0, pending_preserve_count: 0 }, now),
    '发现 0 篇 · 正文入库 0 篇');
  assert.equal(P.syncTaskProgressLine({ progress: { pending_preserve_count: 3 } }, now), '待保全 3 篇', '也认 progress 子对象');
  assert.equal(P.syncTaskProgressLine(null), '');
}

async function rowTests(dom, obs, Plugin, notices) {
  const p = new Plugin();
  p.app = { vault: { adapter: { getBasePath: () => ROOT, read: async () => { throw new Error('ENOENT'); } } }, workspace: makeWorkspace() };
  p.manifest = { id: 'link-brain-actions', version: '0.4.2', dir: PLUGIN_DIR };
  p.lbPath = x => x;
  p.settings = { sync: {} };
  p.xhsSyncing = () => false;
  let reply = null;
  const calls = [];
  p.accountStatus = async ({ deep }) => { calls.push(deep); if (reply instanceof Error) throw reply; return reply; };
  const plat = { id: 'xhs', name: '小红书', status: (pl, deep) => pl.accountStatus({ deep }), verify: pl => pl.openVerify() };
  const render = async r => {
    reply = r; p.accountCache = null;
    const box = dom.document.body.createDiv();
    p.renderAccountRow(box, plat);
    await tick(10);
    return box;
  };
  const shownButtons = box => [...box.querySelectorAll('button')].filter(b => b.isShown()).map(b => b.textContent);
  const stateText = box => box.querySelector('.lb-acct-state').textContent;

  // ① 只有收藏页签限制
  let box = await render({ state: 'ready', code: '', auth_state: 'logged_in', account: '合成号', message: '已登录：合成号',
    restrictions: [{ scope: 'favorites', code: 'CAPTCHA_REQUIRED', since: new Date().toISOString(), want_tab: 'fav' }] });
  assert.match(stateText(box), /已登录/);
  assert.ok(box.textContent.includes('收藏同步暂缓（待过滑块）· 单篇导入与本地浏览正常'), box.textContent);
  assert.ok(!/未登录|扫码/.test(box.textContent), box.textContent);
  assert.deepEqual(shownButtons(box), ['去验证']);

  // ② 查不清：BUSY / 超时 / 离线 / 冷启动没证据（新后端 auth_state=unknown）/ 插件没问成（异常）
  const unknowns = [
    { state: 'unknown', code: 'BUSY', auth_state: 'unknown', message: '读取服务正忙', next_step: '正在抓别的笔记，做完自然恢复；不是掉登录，不用扫码。' },
    { state: 'unknown', code: 'TIMEOUT', message: '读取服务响应超时', next_step: '机器负载高时会发生：稍后点击「重试」。' },
    { state: 'disconnected', code: 'DISCONNECTED', message: '读取服务没有运行', next_step: '点击「重试」会自动启动' },
    { state: 'idle', code: '', auth_state: 'unknown', message: '还没确认', next_step: '读取服务没在运行；点「检查」会启动它并确认登录' },
    // 老后端把 ACCOUNT_RISK 熔断画成 expired + 「扫码」：没有掉登录证据就不许说未登录 / 扫码
    { state: 'expired', code: 'RISK_HOLD', risk_hold: { code: 'ACCOUNT_RISK' }, message: '风控暂停中', next_step: '先在手机 App 确认，再扫码登录' },
    new Error('超过 20 秒没有结果'),
  ];
  for (const r of unknowns) {
    box = await render(r);
    const tag = r instanceof Error ? r.message : JSON.stringify(r);
    assert.match(stateText(box), /状态未知/, tag + ' → ' + box.textContent);
    assert.ok(!box.textContent.includes('未登录'), '绝无「未登录」：' + tag + ' → ' + box.textContent);
    assert.ok(!shownButtons(box).some(t => /登录/.test(t)), '没有掉登录证据不给登录按钮：' + tag);
  }
  // 老后端 ACCOUNT_RISK 熔断：不是掉登录，给「去验证」，而且不说扫码
  box = await render(unknowns[4]);
  assert.deepEqual(shownButtons(box), ['去验证']);
  assert.ok(!box.textContent.includes('扫码'), box.textContent);
  box = await render(unknowns[0]);
  assert.deepEqual(shownButtons(box), ['重试']);
  assert.ok(box.textContent.includes('不是掉登录，不用扫码'), '否定说法照留：' + box.textContent);
  box = await render(unknowns[3]);
  assert.deepEqual(shownButtons(box), ['检查']);

  // ③ 真掉登录：说未登录、给登录按钮
  box = await render({ state: 'expired', code: 'NOT_LOGGED_IN', auth_state: 'logged_out', account: '合成号', message: '登录已失效', next_step: '点击「扫码登录」' });
  assert.match(stateText(box), /未登录/);
  assert.deepEqual(shownButtons(box), ['重新登录']);
  box = await render({ state: 'not_logged_in', code: 'NOT_LOGGED_IN', message: '未登录', next_step: '点「登录」，用收藏所在的账号扫码。' });
  assert.deepEqual(shownButtons(box), ['登录'], '这台电脑从没登录过（老后端只有 code）');
  // ACCOUNT_RISK 全局限制 + 登录在：已登录 + 账号全局受限 + 去验证；不给登录
  box = await render({ state: 'captcha', code: 'RISK_HOLD', auth_state: 'logged_in', restrictions: [{ scope: 'global', code: 'ACCOUNT_RISK' }], message: '风控暂停中', next_step: '' });
  assert.match(stateText(box), /已登录/);
  assert.ok(box.textContent.includes('账号全局受限：被跳到登录 / 安全页（风控）'), box.textContent);
  assert.deepEqual(shownButtons(box), ['去验证']);
  // 评论冷却：已登录，评论冷却一行，没有按钮（不用处理）
  box = await render({ state: 'ready', auth_state: 'logged_in', restrictions: [{ scope: 'comments', code: 'SUB_COMMENTS_COOLDOWN', until: new Date(Date.now() + 3600000).toISOString() }] });
  assert.ok(box.textContent.includes('评论展开冷却中'), box.textContent);
  assert.deepEqual(shownButtons(box), []);

  // ④ 点「去验证」→ 窗口回 fav_tab_not_verified：照实说收藏限制仍保持，不引去一键恢复
  const favHeld = { state: 'ready', auth_state: 'logged_in', restrictions: [{ scope: 'favorites', code: 'CAPTCHA_REQUIRED' }] };
  box = await render(favHeld);
  p.runJSON = async args => { calls.push(args.join(' ')); return { ...favHeld, verify_result: 'fav_tab_not_verified', message: '验证窗口已关', next_step: '' }; };
  [...box.querySelectorAll('button')].find(b => b.textContent === '去验证').click();
  await tick(20);
  assert.ok(box.textContent.includes('窗口内未完成收藏页签验证，收藏限制仍保持'), box.textContent);
  assert.ok(!/没看到验证|一键|恢复/.test(box.textContent), box.textContent);
  assert.ok(notices.some(n => String(n).startsWith('窗口内未完成收藏页签验证，收藏限制仍保持')), notices.join('\n'));
  assert.ok(!notices.some(n => /没看到验证，恢复/.test(String(n))));

  // ⑤ ⋯ → 复制运行诊断
  box = await render({ state: 'ready', auth_state: 'logged_in', build_info: { executable: 'X:/r.exe', revision: 'deadbee', dirty: false, contract_version: 2 },
    runtime_info: { python_executable: 'X:/py.exe', link_brain_file: 'X:/lb/__init__.py' } });
  box.querySelector('.extra-setting-button').dispatchEvent({ type: 'click' });
  const item = obs.Menu.open.items.find(i => i.title === '复制运行诊断');
  assert.ok(item, obs.Menu.open.items.map(i => i.title).join(','));
  item.dom.dispatchEvent({ type: 'click', button: 0 });
  await tick(5);
  assert.ok(notices.some(n => /revision deadbee/.test(String(n)) && /X:\/py\.exe/.test(String(n))), notices.at(-1));
}

(async () => {
  const { dom, obs, Plugin, notices } = load();
  pureTests(Plugin);
  await rowTests(dom, obs, Plugin, notices);
  console.log('PASS account facts 1212: login only from auth_state (已登录 / 未登录 / 状态未知); favorites-only restriction stays 已登录 + 收藏暂缓; BUSY/timeout/offline/cold start → 状态未知 never 未登录; login button only on real logout; fav_tab_not_verified told honestly, no one-click restore; diagnostics fingerprint; task progress fields');
})().catch(e => { console.error(e); process.exitCode = 1; });
