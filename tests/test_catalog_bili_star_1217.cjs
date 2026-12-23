// 1217 作者「b站这里修一下 和小红书一样，可以选中和收藏 取消收藏」：
// B 站卡片平时也有勾选圈和收藏星（不再藏）；多 P 折叠成一张卡时，收藏 / 取消收藏落到每一 P 上（只写 P1 的话，P2 收着时取消不掉）。
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { tick, item, openCatalog, ev, DATA, catalogData, deferred, code, asset } = require('./_fake_l1.cjs');
const { makeDom, makeApp, dataviewBlock } = require('./_fakedom.cjs');

(async () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'link_brain', 'assets', 'catalog-view.js'), 'utf8');
  assert.ok(!/\.lbc-card\.is-bili\s*:is\(\.lbc-check,\.lbc-star\)\{display:none/.test(src), 'B 站卡片不该再藏勾选圈 / 收藏星');

  const items = [
    item('bili-BV1aa411', '一个视频 · P1 开头', { platform: 'bilibili' }),
    item('bili-BV1aa411_p2', '一个视频 · P2 后面', { platform: 'bilibili', starred: true }),
    item('xhs-a', '一篇小红书'),
  ];
  const calls = [];
  const plugin = { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {},
    async starNotes(ids, on) { calls.push([ids, on]); return { ok: true, results: ids.map(id => ({ item_id: id, status: 'ok', starred: on })), catalog_patched: false }; } };
  const P = await openCatalog({ items, plugin });
  const card = P.card('bili-BV1aa411');
  assert.ok(card, '多 P 折成一张卡（用 P1 的 id）');
  assert.ok(card.querySelector('.lbc-check') && card.querySelector('.lbc-star'), 'B 站卡片有勾选圈和收藏星');
  // 同日几轮定稿：B 站卡片 = H2 点线圈 + 点亮白片镂空（小红书卡片照旧圆圈 + 星）
  // （假 DOM 不解析 SVG 内部，这里认按钮的 class + 源码里两枚图标的形状）
  assert.ok(card.querySelector('.lbc-check.lbc-bili-btn') && card.querySelector('.lbc-star.lbc-bili-btn'), 'B 站卡片换成专用按钮');
  assert.ok(/putSvg\(check, bili \? BILI_CHECK_SVG/.test(src) && /putSvg\(star, bili \? BILI_STAR_SVG/.test(src), 'B 站专用图形');
  assert.ok(/\.ring\{stroke-width:1\.5;stroke-dasharray:0 2\.93/.test(src), '到角上 = 点线圈');
  assert.ok(/\.lbc-check\.lbc-bili-btn \.plate::before\{-webkit-mask:url/.test(src), '点亮 = 白片镂空');
  assert.ok(/const BILI_STAR_SVG = '<svg viewBox="0 0 26 42"[^']*class="rko"/.test(src), '收藏 = 丝带，收藏后白片镂空（A）');
  assert.ok(!/#d9412b/.test(src), '丝带不再用朱砂红');
  assert.ok(/is-selected \.lbc-cover,[^{]*\{outline:0;box-shadow:0 0 0 1\.5px/.test(src), '选中黑边 1.5px');
  assert.ok(!P.card('xhs-a').querySelector('.lbc-bili-btn'), '小红书卡片不换');
  assert.ok(/\[data-hot=star\][^{]*\.lbc-star/.test(src) && /\[data-hot=check\][^{]*\.lbc-check/.test(src), '移到哪个角出哪个（data-hot）');
  const star = () => card.querySelector('.lbc-star');
  assert.ok(star().classList.contains('is-on'), 'P2 收着 → 这张卡显示已收藏');

  // 取消收藏：两 P 都写
  star().onclick(ev()); await tick(5);
  assert.deepEqual(calls[0], [['bili-BV1aa411', 'bili-BV1aa411_p2'], false]);
  assert.ok(!star().classList.contains('is-on'), '取消后不亮');

  // 再收藏：两 P 都写
  star().onclick(ev()); await tick(5);
  assert.deepEqual(calls[1], [['bili-BV1aa411', 'bili-BV1aa411_p2'], true]);
  assert.ok(star().classList.contains('is-on'));

  // 某一 P 没写上 → 照各 P 的真实结果显示（这里 P2 本来收着、没写上 → 仍收着 → 卡仍亮）+ 报错
  plugin.starNotes = async (ids, on) => { calls.push([ids, on]); return { ok: false, results: ids.map(id => ({ item_id: id, status: id.endsWith('_p2') ? 'failed' : 'ok', starred: id.endsWith('_p2') ? !on : on, error: id.endsWith('_p2') ? '文件被占用' : '' })) }; };
  star().onclick(ev()); await tick(5);
  assert.ok(star().classList.contains('is-on'), '有一 P 失败 → 回滚成已收藏');
  assert.ok(P.A.notices.at(-1).includes('文件被占用'), P.A.notices.at(-1));
  assert.ok(!card.querySelector('.lbc-startoast'), 'B 站卡片不冒「已收藏 / 已取消收藏」');

  // 1217 实机「退出多选怎么还留了个这个」：选中按钮拿着焦点时退出多选 → 焦点拿走（不然 :focus-visible 让它和聚焦描边一直留着）
  {
    const ck = card.querySelector('.lbc-check');
    ck.focus?.();
    ck.onclick({ detail: 0, preventDefault() {}, stopPropagation() {} }); await tick(0);   // 键盘（detail 0）选中：焦点留着
    assert.strictEqual(card.ownerDocument.activeElement, ck, '键盘选中后焦点还在按钮上');
    P.$('.lbc-clrsel').onclick(); await tick(0);
    assert.notStrictEqual(card.ownerDocument.activeElement, ck, '退出多选后焦点不在卡片按钮上');
    ck.focus?.();
    ck.onclick({ detail: 1, preventDefault() {}, stopPropagation() {} }); await tick(0);   // 鼠标点：点完不留焦点
    assert.notStrictEqual(card.ownerDocument.activeElement, ck, '鼠标点选中后不留焦点');
    P.$('.lbc-clrsel').onclick(); await tick(0);
  }
  // 勾选圈：点了进多选
  card.querySelector('.lbc-check').onclick(ev()); await tick(0);
  assert.ok(card.classList.contains('is-selected'), 'B 站卡片能勾选');

  card.querySelector('.lbc-check').onclick(ev()); await tick(0);   // 退出多选（多选时不起预览）

  // 同日「预览时的半屏弹幕也放上」：悬停 0.4 秒起预览视频时，挂插件弹幕模块（itemId = 这张卡）；移开就拆
  {
    const attached = []; let destroyed = 0;
    plugin.mediaNav = { danmakuLib: () => ({ attach(o) { attached.push(o); return Promise.resolve({ destroy() { destroyed++; } }); } }) };
    const vcard = P.card('bili-BV1aa411');
    vcard._lbItem.video = '_archive/bilibili/BV1aa411/raw/v0001/assets/video.mp4';
    const proto = Object.getPrototypeOf(vcard);   // 假 DOM 的元素没有媒体方法：给 <video> 补上
    for (const k of ['play', 'pause', 'load']) if (typeof proto[k] !== 'function') proto[k] = function () { return k === 'play' ? Promise.resolve() : undefined; };
    vcard.fire('mouseenter', {});
    await tick(450);
    assert.equal(attached.length, 1, '预览起来时挂弹幕');
    assert.equal(attached[0].itemId, 'bili-BV1aa411');
    assert.ok(attached[0].video && attached[0].media && attached[0].plugin === plugin);
    assert.equal(attached[0].preview, true, '卡片预览用弹幕的预览模式（半屏、小字）');
    vcard.fire('mouseleave', {}); await tick(5);
    assert.equal(destroyed, 1, '移开就拆弹幕');
    // GPT 全天审 #4：卡片被直接摘掉（刷新 / 筛选 / 重排，不一定有 mouseleave）
    const parent = vcard.parentNode, next = vcard.nextSibling;
    vcard.fire('mouseenter', {}); vcard.remove(); await tick(450);
    assert.equal(attached.length, 1, '等预览的 0.4 秒里卡片被摘掉：不开预览、不挂弹幕');
    parent.insertBefore(vcard, next);
    vcard.fire('mouseleave', {}); vcard.fire('mouseenter', {}); await tick(450);
    assert.equal(attached.length, 2, '挂回来再悬停：照常预览');
    const video = vcard.querySelector('video');
    assert.ok(video, '预览视频在');
    vcard.remove(); video.fire('timeupdate', {}); await tick(5);
    assert.equal(destroyed, 2, '播着播着卡片被摘掉：下一次 timeupdate 就停视频、拆弹幕');
    assert.ok(!vcard.querySelector('video'), '视频元素拆掉了');
    parent.insertBefore(vcard, next);
    // GPT 全天复审 #3：视频停着不发 timeupdate 时卡片被摘掉 → 看门狗（0.5 秒一查）也会停
    vcard.fire('mouseleave', {}); vcard.fire('mouseenter', {}); await tick(450);
    assert.equal(attached.length, 3);
    vcard.remove(); await tick(600);
    assert.equal(destroyed, 3, '不靠 timeupdate：看门狗发现卡片不在了就拆');
    parent.insertBefore(vcard, next);
  }

  // GPT 全天审 #1 #2 #3：多 P 收藏以各 P 真实结果为准；笔记页单独改某一 P 不把整张卡弄错
  {
    const items2 = [
      item('bili-BV2bb', '另一个 · P1', { platform: 'bilibili' }),
      item('bili-BV2bb_p2', '另一个 · P2', { platform: 'bilibili' }),
    ];
    const plugin2 = { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {},
      async starNotes(ids, on) { return { ok: false, results: ids.map(id => ({ item_id: id, status: id.endsWith('_p2') ? 'failed' : 'ok', starred: id.endsWith('_p2') ? false : on, error: id.endsWith('_p2') ? '文件被占用' : '' })) }; } };
    const Q = await openCatalog({ items: items2, plugin: plugin2 });
    const c2 = Q.card('bili-BV2bb'), st2 = () => c2.querySelector('.lbc-star');
    assert.ok(!st2().classList.contains('is-on'));
    st2().onclick(ev()); await tick(5);
    assert.ok(st2().classList.contains('is-on'), '#2：P1 写上了、P2 没写上 → 实际有一 P 收着 → 卡亮（不假装整卡回滚）');
    assert.ok(Q.A.notices.at(-1).includes('文件被占用'), '照样报错');
    // P1 收着、P2 没收：笔记页单独把 P2 设成收藏再取消 → 卡一直亮（P1 还收着）
    Q.app.workspace.trigger('link-brain:star', 'bili-BV2bb_p2', true); await tick(0);
    assert.ok(st2().classList.contains('is-on'));
    Q.app.workspace.trigger('link-brain:star', 'bili-BV2bb_p2', false); await tick(0);
    assert.ok(st2().classList.contains('is-on'), '#3：单独取消 P2，P1 还收着 → 卡不熄');
    Q.app.workspace.trigger('link-brain:star', 'bili-BV2bb', false); await tick(0);
    assert.ok(!st2().classList.contains('is-on'), '两 P 都没收 → 熄');
  }

  // GPT 全天审 #6：预览只占上半屏——高级弹幕（自带坐标）预览里不放；笔记页照常
  {
    const dmSrc = fs.readFileSync(path.join(__dirname, '..', 'obsidian-plugins', 'link-brain-actions', 'danmaku.js'), 'utf8');
    assert.ok(/engine\.setItems\(\(preview \? orig\.filter\(d => d && d\.mode !== 'adv'\) : orig\)\.concat\(mine\)\)/.test(dmSrc), '预览过滤高级弹幕');
  }
  // GPT 全天复审 #1：普通卡的对象可能被别的页改过（共用缓存）→ 收到事件照样重画
  {
    const xc = P.card('xhs-a'), xs = () => xc.querySelector('.lbc-star');
    xc._lbItem.starred = true;   // 别的页已经把共用对象改成收藏了
    P.app.workspace.trigger('link-brain:star', 'xhs-a', true); await tick(0);
    assert.ok(xs().classList.contains('is-on'), '对象已是新值也重画');
    // GPT 全天复审 #2：列表 / 最近导入里同一篇的行内 ★ 跟着换
    const D = xc.ownerDocument; const tr = D.createElement('tr'); tr.className = 'lbc-lrow'; tr.dataset.id = 'xhs-a';
    const td = D.createElement('td'); td.className = 'lbc-lt-title'; td.textContent = '一篇小红书'; tr.append(td);
    xc.closest('.lbc-wrap').append(tr);
    P.app.workspace.trigger('link-brain:star', 'xhs-a', false); await tick(0);
    assert.ok(!td.querySelector('.lbc-lt-star'), '取消收藏：行内没 ★');
    P.app.workspace.trigger('link-brain:star', 'xhs-a', true); await tick(0);
    assert.ok(td.querySelector('.lbc-lt-star'), '收藏：行内出 ★');
    tr.remove();
  }
  // GPT 全天三审 #1：目录页和已收藏页共用插件缓存（同一份对象）——目录页提交收藏时另一页收到事件重画，按钮不能一直灰着
  {
    const items3 = [item('xhs-s1', '共用一篇', { starred: true }), item('xhs-s2', '另一篇')];
    const plugin3 = { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {} };
    const A3 = await openCatalog({ items: items3, plugin: plugin3 });
    const B3 = await openCatalog({ items: items3, plugin: plugin3, starred: true, keepState: true, made: A3, dom: A3.dom });
    const ca = A3.card('xhs-s1'), cb = B3.card('xhs-s1');
    assert.ok(ca && cb && ca !== cb && ca._lbItem === cb._lbItem, '两页两张卡、底下同一个对象');
    plugin3.starNotes = async (ids, on) => {   // 和真插件一样：写成功的每篇先发事件，再回结果
      for (const id of ids) A3.app.workspace.trigger('link-brain:star', id, on);
      await tick(0);
      return { ok: true, results: ids.map(id => ({ item_id: id, status: 'ok', starred: on })), catalog_patched: false };
    };
    ca.querySelector('.lbc-star').onclick(ev()); await tick(5);
    for (const [name, c] of [['目录页', ca], ['已收藏页', cb]]) {
      const st = c.querySelector('.lbc-star');
      assert.equal(st.disabled, false, name + '：按钮没被一直灰着');
      assert.ok(!c.classList.contains('is-starring'), name + '：没有一直在「提交中」');
      assert.ok(!st.classList.contains('is-on'), name + '：显示已取消收藏');
    }
  }
  // GPT 全天三审 #2：刷新后卡片上挂的可能还是上一版对象——事件给的是当前那份，行内 ★ 按当前那份
  {
    const xc = P.card('xhs-a');
    const D = xc.ownerDocument; const tr = D.createElement('tr'); tr.className = 'lbc-lrow'; tr.dataset.id = 'xhs-a';
    const td = D.createElement('td'); td.className = 'lbc-lt-title'; tr.append(td); xc.closest('.lbc-wrap').append(tr);
    P.app.workspace.trigger('link-brain:star', 'xhs-a', true); await tick(0);
    assert.ok(td.querySelector('.lbc-lt-star'));
    xc._lbItem = { ...xc._lbItem, starred: true };   // 卡片上挂的是旧的一份（刷新前的）
    P.app.workspace.trigger('link-brain:star', 'xhs-a', false); await tick(0);
    assert.ok(!td.querySelector('.lbc-lt-star'), '按当前那份：行内 ★ 去掉');
    tr.remove();
  }
  // GPT 全天四审 #1：多 P 收藏提交还没回来时目录刷新了（换了新对象）→ 回来后卡片挂的是新对象、星标和多选栏一致
  {
    const items5 = [item('bili-BV5cc', '视频 · P1 开头', { platform: 'bilibili' }), item('bili-BV5cc_p2', '视频 · P2 后面', { platform: 'bilibili' })];
    let pend = null;
    const plugin5 = { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {}, starNotes(ids, on) { pend = deferred(); pend.ids = ids; pend.on = on; return pend.p; } };
    const Q = await openCatalog({ items: items5, plugin: plugin5 });
    const c5 = () => Q.card('bili-BV5cc');
    c5().querySelector('.lbc-star').onclick(ev()); await tick(0);
    assert.ok(pend, '提交挂着');
    const d = catalogData(items5.map(x => ({ ...x, title: x.title.replace('视频', 'updated') })));
    Q.V.set(DATA, JSON.stringify(d)); await Q.A.rerun(); await tick(5);   // 目录刷新：换了一份新对象
    assert.ok(c5()._lbItem.title.startsWith('updated'), '刷新后卡片挂的是新对象');
    pend.resolve({ ok: true, results: pend.ids.map(id => ({ item_id: id, status: 'ok', starred: pend.on })), catalog_patched: false }); await tick(5);
    const card = c5();
    assert.ok(card._lbItem.title.startsWith('updated'), '提交回来后：卡片没被挂回旧对象');
    assert.ok(card._lbItem.starred && card.querySelector('.lbc-star').classList.contains('is-on'), '新对象记着已收藏');
    card.querySelector('.lbc-check').onclick(ev()); await tick(0);
    assert.equal(Q.$('.lbc-starsel').textContent, '取消收藏选中', '多选栏和星标一致（以前会要求「收藏选中」）');
    Q.$('.lbc-clrsel').onclick(); await tick(0);
  }
  // GPT 全天四审 #2：页面加载到一半就被关（已真拆）→ 之后再登记的清理当场执行，不留在 Esc 名单里
  {
    const dom6 = makeDom();
    const { app: app6 } = makeApp({ files: { [DATA]: JSON.stringify(catalogData([])) }, plugin: { settings: {} } });
    globalThis.__ran = 0;
    const B6 = dataviewBlock({ dom: dom6, app: app6, code: asset('lb-page-lib.js') + "\nconst LB = lbPageLib(dv, app, 'x6');\ndv.component.unload();\nLB.onUnload(() => { globalThis.__ran++; });\n" });
    await B6.run();
    assert.equal(globalThis.__ran, 1, '已经拆了：再登记的清理当场做');
  }
  // GPT 全天四审「Esc 专项」：两份目录同时活着（同一 app、同一文档、两个块），关掉第二份后第一份 Esc 照样退出多选
  {
    const items7 = [item('xhs-e1', '一篇'), item('xhs-e2', '两篇')];
    const dom7 = makeDom();
    const { app: app7 } = makeApp({ files: { [DATA]: JSON.stringify(catalogData(items7)), '_archive/sync-status.json': '{}' }, plugin: { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {} } });
    const src = code({ starred: false });
    const A7 = dataviewBlock({ dom: dom7, app: app7, code: src });
    await A7.run();
    const B7 = dataviewBlock({ dom: dom7, app: app7, code: src });
    await B7.run(); await tick(5);
    const cardA = A7.section.querySelectorAll('.lbc-card').find(c => c._lbItem.id === 'xhs-e1');
    const cardB = B7.section.querySelectorAll('.lbc-card').find(c => c._lbItem.id === 'xhs-e1');
    assert.ok(cardA && cardB && cardA !== cardB && cardA.isConnected && cardB.isConnected, '两份同时活着');
    B7.detach(); await tick(0);
    A7.activate();
    cardA.querySelector('.lbc-check').onclick(ev()); await tick(0);
    assert.ok(cardA.classList.contains('is-selected'));
    for (const fn of [...(dom7.document.listeners.keydown || [])]) fn({ key: 'Escape', target: dom7.document.body, preventDefault() {}, stopPropagation() {} });
    await tick(0);
    assert.ok(!cardA.classList.contains('is-selected'), '关掉另一份后，这份的 Esc 照样退出多选');
  }
  // GPT 全天五审 #1 #2：目录加载到一半（在读 index-data.json）就被关、脚本恢复后跑完——
  // 不留文档级监听；另一份还开着的同角色目录，快捷键监听不被摘掉
  {
    const items8 = [item('xhs-l1', '一篇'), item('xhs-l2', '两篇')];
    const dom8 = makeDom();
    const made8 = makeApp({ files: { [DATA]: JSON.stringify(catalogData(items8)), '_archive/sync-status.json': '{}', '_archive/index-data.json': '{}' }, plugin: { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {} } });
    const app8 = made8.app;
    const src = code({ starred: false });
    delete globalThis.__lbListeners;
    const A8 = dataviewBlock({ dom: dom8, app: app8, code: src });
    await A8.run(); await tick(5);
    const doc = dom8.document;
    const count = () => Object.fromEntries(Object.entries(doc.listeners || {}).map(([k, v]) => [k, (v || []).length]));
    const regKeys = () => Object.keys(globalThis.__lbListeners || {}).filter(k => k.startsWith('catalog:')).sort();
    const before = count(), keysBefore = regKeys();
    assert.ok(keysBefore.length > 0, '目录 A 登记了快捷键监听');
    // 目录 B：读 index-data.json 时挂住 → 关掉 B → 放行
    const read = app8.vault.adapter.read.bind(app8.vault.adapter);
    let go, once = true; const gate = new Promise(r => { go = r; });
    app8.vault.adapter.read = async f => { const r = await read(f); if (once && /index-data\.json$/.test(f)) { once = false; await gate; } return r; };
    const B8 = dataviewBlock({ dom: dom8, app: app8, code: src });
    const pB = B8.run();
    for (let i = 0; i < 20 && once; i++) await tick(1);
    assert.ok(!once, 'B 卡在读 index-data.json');
    B8.detach();
    go(); await pB; await tick(10);
    app8.vault.adapter.read = read;
    assert.deepStrictEqual(regKeys(), keysBefore, '#2：A 的快捷键监听都还在（没被已关掉的 B 摘掉）');
    for (const [k, n] of Object.entries(count())) assert.ok(n <= (before[k] || 0), `#1：${k} 监听没有因为 B 多出来（${before[k] || 0} → ${n}）`);
  }
  // GPT 全天五审 #3：提交期间刷新出了新的一 P（P3）→ 提交的 P1、P2 都成功，不能报「后台没回这一篇的结果」
  {
    const items9 = [item('bili-BV9dd', '视频 · P1', { platform: 'bilibili' }), item('bili-BV9dd_p2', '视频 · P2', { platform: 'bilibili' })];
    let pend = null;
    const plugin9 = { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {}, starNotes(ids, on) { pend = deferred(); pend.ids = ids; pend.on = on; return pend.p; } };
    const Q = await openCatalog({ items: items9, plugin: plugin9 });
    Q.card('bili-BV9dd').querySelector('.lbc-star').onclick(ev()); await tick(0);
    assert.deepStrictEqual([...pend.ids], ['bili-BV9dd', 'bili-BV9dd_p2']);
    const d = catalogData(items9.concat([item('bili-BV9dd_p3', '视频 · P3', { platform: 'bilibili' })]));
    Q.V.set(DATA, JSON.stringify(d)); await Q.A.rerun(); await tick(5);
    const n0 = Q.A.notices.length;
    pend.resolve({ ok: true, results: pend.ids.map(id => ({ item_id: id, status: 'ok', starred: pend.on })), catalog_patched: false }); await tick(5);
    assert.ok(!Q.A.notices.slice(n0).some(m => /没保存上|后台没回/.test(String(m))), '不误报失败：' + JSON.stringify(Q.A.notices.slice(n0)));
    assert.ok(Q.card('bili-BV9dd').querySelector('.lbc-star').classList.contains('is-on'), '卡片亮（P1、P2 收着）');
  }
  // 1221 作者：多 P 的卡删整组；有一 P 没删掉，卡留着并说原因
  {
    const its = [item('bili-BV7ee', '视频 · P1', { platform: 'bilibili' }), item('bili-BV7ee_p2', '视频 · P2', { platform: 'bilibili' }),
      item('bili-BV8ff', '另一个 · P1', { platform: 'bilibili' }), item('bili-BV8ff_p2', '另一个 · P2', { platform: 'bilibili' })];
    const asked = [];
    const pl = { settings: { hiddenCats: [] }, openLibraryPage() {}, openAttachments() {},
      async deleteItems(ids) { asked.push(ids); return { results: ids.map(id => ({ item_id: id, status: id === 'bili-BV8ff_p2' ? 'failed' : 'deleted', error: id === 'bili-BV8ff_p2' ? '文件被占用' : '' })) }; } };
    const D = await openCatalog({ items: its, plugin: pl });
    // 勾选着删（P2 占用失败）：卡上的选中样子要和实际一致
    {
      const its2 = its.map(x => ({ ...x }));
      const pl2 = { ...pl, deleteItems: async ids => ({ results: ids.map(id => ({ item_id: id, status: id === 'bili-BV8ff_p2' ? 'failed' : 'deleted', error: id === 'bili-BV8ff_p2' ? '文件被占用' : '' })) }) };
      const S = await openCatalog({ items: its2, plugin: pl2 });
      S.card('bili-BV8ff').querySelector('.lbc-check').onclick(ev()); await tick(5);
      assert.ok(S.card('bili-BV8ff').classList.contains('is-selected'));
      S.card('bili-BV8ff').oncontextmenu(ev()); await tick(5); S.menuItems().find(b => /^删除/.test(b.textContent)).onclick(ev()); await tick(5);
      const c = S.card('bili-BV8ff');
      assert.ok(c && !c.classList.contains('is-selected') && c.querySelector('.lbc-check').getAttribute('aria-pressed') !== 'true', '看起来也没选中');
    }
    for (const id of ['bili-BV7ee', 'bili-BV8ff']) { D.card(id).oncontextmenu(ev()); await tick(5); D.menuItems().find(b => /^删除（移到回收站）/.test(b.textContent)).onclick(ev()); await tick(5); }
    assert.deepEqual(asked, [['bili-BV7ee', 'bili-BV7ee_p2'], ['bili-BV8ff', 'bili-BV8ff_p2']], '删的是整组');
    assert.ok(!D.card('bili-BV7ee'), '整组删掉：卡没了');
    assert.ok(D.card('bili-BV8ff'), '有一 P 没删掉：卡留着');
    assert.ok(D.A.notices.some(m => /文件被占用/.test(String(m))), '说清原因');
    assert.ok(!D.card('bili-BV8ff').classList.contains('is-selected'), '删了一半的卡不留选中');
    // 解除占用后再删：已经删掉的那一 P 回 missing，也算删完
    pl.deleteItems = async ids => { asked.push(ids); return { results: ids.map(id => ({ item_id: id, status: id === 'bili-BV8ff' ? 'missing' : 'deleted' })) }; };
    const n0 = D.A.notices.length;
    D.card('bili-BV8ff').oncontextmenu(ev()); await tick(5); D.menuItems().find(b => /^删除（移到回收站）/.test(b.textContent)).onclick(ev()); await tick(5);
    assert.ok(!D.card('bili-BV8ff'), '重试删完：卡没了');
    assert.ok(!D.A.notices.slice(n0).some(m => /没删掉/.test(String(m))), '不误报');
  }
  console.log('PASS 1217: bili cards show check + star; folded multi-P star/unstar writes every part, rolls back on any part failing');
})().catch(e => { console.error(e); process.exit(1); });
