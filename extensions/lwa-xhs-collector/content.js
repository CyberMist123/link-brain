// 小红书页面里的三处小入口，全部被动：不滚动、不点页面上的东西、不发任何网络请求，只读已经在页面上的链接和文字。
//   ① 笔记详情（弹窗 / 详情页）：图片 / 视频区右上角一个圆形 ↓（在页码「1/3」下面，不压它）
//   ② 瀑布流卡片：鼠标停在卡片上时封面右上角轻现 ↓（视频卡让开右上角的播放标；平时完全不显示；整页只有一个按钮，跟着鼠标挪）
//   ③ 个人主页「收藏」页签：页签栏右边「记录收藏」——点了以后你自己往下滑，看到的都记下来，再点一下一起推给本机
// 推给本机 = 交给 background.js → Native Messaging → 本机队列。抓取在本机用另一个号慢慢做，和这个浏览器无关。
(function () {
  'use strict';
  const X = globalThis.LWAXhs;
  if (!X || window.__lwaXcLoaded) return;
  window.__lwaXcLoaded = true;

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const PATHS = { down: 'M12 4.5v11M7 11l5 5 5-5M5.5 19.5h13', check: 'M5.5 12.5l4.2 4.2L18.5 8' };
  const known = new Map();      // note_id → 'lib' | 'queued' | 'failed'
  const toCheck = new Set();
  const asked = new Set();      // 问过本机的（不在库也不在队列的不进 known，靠它别反复问）
  let checkTimer = 0;
  let lastCard = null;          // 最近点开的那张卡片（详情地址栏里没口令时拿它补）

  // ------------------------------------------------------------------ 本机
  function native(payload) {
    return new Promise(resolve => {
      try {
        chrome.runtime.sendMessage({ type: 'lwa-native', payload: payload }, resp => {
          void chrome.runtime.lastError;
          resolve(resp || { ok: false, error: '本机入口没连上' });
        });
      } catch (e) { resolve({ ok: false, error: String(e && e.message || e) }); }
    });
  }

  function noteCheck(ids) {
    for (const id of ids) if (id && !known.has(id) && !asked.has(id)) { asked.add(id); toCheck.add(id); }
    if (!toCheck.size || checkTimer) return;
    checkTimer = setTimeout(async () => {
      checkTimer = 0;
      const batch = Array.from(toCheck).slice(0, 200);
      batch.forEach(id => toCheck.delete(id));
      const r = await native({ action: 'check', note_ids: batch });
      if (r && r.ok) {
        (r.in_library || []).forEach(id => known.set(id, 'lib'));
        (r.queued || []).forEach(id => known.set(id, 'queued'));
        (r.failed || []).forEach(id => known.set(id, 'failed'));
        refreshMarks();
      }
      if (toCheck.size) noteCheck([]);
    }, 600);
  }

  // ------------------------------------------------------------------ 图标按钮
  function svg(kind, size) {
    const s = document.createElementNS(SVG_NS, 'svg');
    s.setAttribute('viewBox', '0 0 24 24');
    s.setAttribute('width', String(size));
    s.setAttribute('height', String(size));
    s.setAttribute('fill', 'none');
    s.setAttribute('stroke', 'currentColor');
    s.setAttribute('stroke-width', '1.8');
    s.setAttribute('stroke-linecap', 'round');
    s.setAttribute('stroke-linejoin', 'round');
    s.setAttribute('aria-hidden', 'true');
    const p = document.createElementNS(SVG_NS, 'path');
    p.setAttribute('d', PATHS[kind]);
    s.appendChild(p);
    return s;
  }

  function setState(btn, state, tip) {
    if (btn.dataset.state === state && btn.title === (tip || '')) return;
    btn.dataset.state = state;
    btn.replaceChildren(svg(state === 'done' ? 'check' : 'down', Number(btn.dataset.size) || 20));
    btn.title = tip || '';
    btn.setAttribute('aria-label', tip || '记下这篇');
  }

  function markFor(id) {
    const k = known.get(id);
    if (k === 'lib') return ['done', '已在库'];
    if (k === 'queued') return ['done', '已入队'];
    if (k === 'failed') return ['err', '上次抓取失败'];
    return ['idle', ''];
  }

  function iconButton(cls, size) {
    const b = document.createElement('span');
    b.className = 'lwa-xc-btn ' + cls;
    b.setAttribute('role', 'button');
    b.dataset.size = String(size);
    setState(b, 'idle', '');
    for (const t of ['pointerdown', 'mousedown', 'mouseup']) b.addEventListener(t, ev => ev.stopPropagation());
    return b;
  }

  async function push(btn, entry, source) {
    if (!entry) { setState(btn, 'err', '没认出这篇的链接'); return; }
    if (btn.dataset.state === 'busy') return;
    setState(btn, 'busy', '');
    const r = await native({ action: 'enqueue', source: source, items: [Object.assign({}, entry, { source: source })] });
    const ids = (r && r.ids) || {};
    if (r && r.ok && (ids.in_library || []).includes(entry.note_id)) {
      known.set(entry.note_id, 'lib');
      setState(btn, 'done', '已在库');
    } else if (r && r.ok && (r.failed_duplicates || []).includes(entry.note_id)) {
      known.set(entry.note_id, 'failed');
      setState(btn, 'err', '上次抓取失败，本次未重新入队');
    } else if (r && r.ok && ['added', 'refreshed', 'duplicate'].some(k => (ids[k] || []).includes(entry.note_id))) {
      known.set(entry.note_id, 'queued');
      setState(btn, 'done', '已入队');
    } else {
      const why = r && r.ok ? (((ids.invalid || [])[0] || {}).reason || '没收下') : ((r && r.error) || '本机入口没连上');
      setState(btn, 'err', why);
    }
  }

  // ------------------------------------------------------------------ ① 笔记详情
  const DETAIL_SEL = '#noteContainer, .note-container';
  const MEDIA_SEL = '.media-container';   // 详情左边的图片 / 视频区（1217 rednote 实测；xiaohongshu 同一套前端）

  function detailEntry(root) {
    let e = X.fromLocation(location.href, 'chrome-detail');
    if (!e && lastCard) e = Object.assign({}, lastCard);
    if (e && !e.has_token && lastCard && lastCard.note_id === e.note_id && lastCard.has_token) {
      e.url = lastCard.url;
      e.has_token = true;
    }
    if (!e) return null;
    const t = root.querySelector('#detail-title, .note-content .title');
    const a = root.querySelector('.author-wrapper .username, .author-container .username, .info .username, .author .name');
    e.title = X.clean(t && t.textContent) || e.title || '';
    e.author = X.clean(a && a.textContent) || e.author || '';
    return e;
  }

  function placeDetailButton(root) {
    const btn = iconButton('lwa-xc-detail', 20);
    const media = root.querySelector(MEDIA_SEL) || root;
    if (getComputedStyle(media).position === 'static') media.style.position = 'relative';
    media.appendChild(btn);
    btn.addEventListener('click', ev => {
      ev.preventDefault();
      ev.stopPropagation();
      push(btn, detailEntry(root), 'chrome-detail');
    });
    return btn;
  }

  function syncDetail() {
    const root = document.querySelector(DETAIL_SEL);
    if (!root) return;
    let btn = root.querySelector('.lwa-xc-detail');
    const media = root.querySelector(MEDIA_SEL);
    if (btn && media && btn.parentNode !== media) { btn.remove(); btn = null; }   // 图片区晚到：挪过去
    if (!btn) btn = placeDetailButton(root);
    const e = X.fromLocation(location.href) || lastCard;
    const id = e ? e.note_id : '';
    if (btn.dataset.nid !== id) {      // 弹窗里换了一篇：状态跟着换
      btn.dataset.nid = id;
      btn.dataset.state = '';
      noteCheck([id]);
    }
    if (btn.dataset.state !== 'busy' && btn.dataset.state !== 'err') setState(btn, ...markFor(id));
  }

  // ------------------------------------------------------------------ ② 瀑布流卡片（一个按钮跟着鼠标挪）
  let cardBtn = null;
  let cardHost = null;

  function hoverCard(card) {
    if (!cardBtn) {
      cardBtn = iconButton('lwa-xc-card', 16);
      cardBtn.addEventListener('click', ev => {
        ev.preventDefault();
        ev.stopPropagation();
        push(cardBtn, cardHost && X.fromCard(cardHost, location.href, 'chrome-card'), 'chrome-card');
      });
    }
    if (cardHost === card && cardBtn.isConnected && card.contains(cardBtn)) return;
    const e = X.fromCard(card, location.href);
    if (!e) return;
    cardHost = card;
    const cover = card.querySelector('.xhs-note-cover-wrapper, a.cover') || card;   // 封面右上角，不是整张卡片的
    if (getComputedStyle(cover).position === 'static') cover.style.position = 'relative';
    cardBtn.classList.toggle('lwa-xc-video', !!card.querySelector('.play-icon'));
    cover.appendChild(cardBtn);
    cardBtn.dataset.nid = e.note_id;
    setState(cardBtn, ...markFor(e.note_id));
    noteCheck([e.note_id]);
  }

  // ------------------------------------------------------------------ ③ 收藏页签：记录收藏
  const fav = { on: false, map: new Map(), btn: null, busy: false, lastState: 0 };

  function tabBar() {
    const items = Array.from(document.querySelectorAll('.reds-tab-item, .tab-content-item, [class*="tab-item"]'))
      .filter(el => /^(笔记|收藏|点赞)/.test(X.clean(el.textContent)));
    if (items.length < 2) return null;
    const active = items.find(el => /\b(active|selected)\b/.test(el.className && String(el.className.baseVal || el.className)));
    return { list: items[0].parentElement, active: active ? X.clean(active.textContent) : '' };
  }

  // 只在文字真变了才写（写一次 DOM 就会触发一次 MutationObserver，不比较会自己转圈）
  function put(el, text) { if (el && el.textContent !== text) el.textContent = text; }

  function favLabel() {
    const b = fav.btn;
    if (!b || fav.busy) return;
    const state = fav.on ? 'rec' : 'idle';
    if (b.dataset.state !== state) b.dataset.state = state;
    put(b.querySelector('.lwa-xc-rec'), fav.on ? '记录中 · ' + fav.map.size + ' 篇' : '记录收藏');
    put(b.querySelector('.lwa-xc-fin'), '完成并同步 · ' + fav.map.size);
  }

  function flash(text) {
    const b = fav.btn;
    if (!b) { fav.busy = false; return; }
    b.dataset.state = 'msg';
    put(b.querySelector('.lwa-xc-rec'), text);
    setTimeout(() => { fav.busy = false; if (fav.btn) favLabel(); }, 4000);
  }

  async function finishFav() {
    const items = Array.from(fav.map.values());
    if (!items.length) { fav.on = false; favLabel(); return; }
    fav.busy = true;
    fav.btn.dataset.state = 'msg';
    put(fav.btn.querySelector('.lwa-xc-rec'), '同步中…');
    let queued = 0, lib = 0, bad = 0, unchanged = 0, failed = '';
    for (let i = 0; i < items.length; i += 200) {
      const r = await native({ action: 'enqueue', source: 'chrome-fav', items: items.slice(i, i + 200) });
      if (!r || !r.ok) { failed = (r && r.error) || '本机入口没连上'; break; }
      const previousFailures = r.failed_duplicates || [];
      unchanged += previousFailures.length;
      queued += (r.added || 0) + (r.refreshed || 0) + (r.duplicate || 0) - previousFailures.length;
      lib += r.in_library || 0;
      bad += r.invalid || 0;
      ((r.ids || {}).in_library || []).forEach(id => known.set(id, 'lib'));
      ['added', 'refreshed', 'duplicate'].forEach(k => ((r.ids || {})[k] || []).forEach(id => known.set(id, 'queued')));
      previousFailures.forEach(id => known.set(id, 'failed'));
    }
    if (failed) {
      if (fav.btn) fav.btn.title = failed;
      flash('没连上本机，稍后再点');
      return;
    }
    fav.on = false;
    fav.map.clear();
    if (fav.btn) fav.btn.title = '';
    flash('已入队 ' + queued + ' 篇（跳过已存 ' + lib + ' 篇）' + (unchanged ? '，' + unchanged + ' 篇上次失败，未重新入队' : '') + (bad ? '，' + bad + ' 篇没取到链接' : ''));
  }

  function placeFavButton(bar) {
    const b = document.createElement('span');
    b.className = 'lwa-xc-fav';
    b.setAttribute('role', 'button');
    const rec = document.createElement('span');
    rec.className = 'lwa-xc-rec';
    const fin = document.createElement('span');
    fin.className = 'lwa-xc-fin';
    b.append(rec, fin);
    for (const t of ['pointerdown', 'mousedown', 'mouseup']) b.addEventListener(t, ev => ev.stopPropagation());
    b.addEventListener('click', ev => {
      ev.preventDefault();
      ev.stopPropagation();
      if (fav.busy) return;
      if (fav.on) { finishFav(); return; }
      fav.on = true;
      collect();
      favLabel();
    });
    if (bar && bar.list) bar.list.appendChild(b);
    else { b.classList.add('lwa-xc-capsule'); document.body.appendChild(b); }
    fav.btn = b;
    favLabel();
  }

  function syncFav() {
    const bar = tabBar();
    const onFav = X.isFavTab(location.href, bar ? bar.active : '');
    if (!onFav) {   // 离开收藏页签：按钮收起（记下的还留着，回来接着记）
      if (fav.btn) { fav.btn.remove(); fav.btn = null; }
      return;
    }
    if (!fav.btn || !fav.btn.isConnected) placeFavButton(bar);
    if (fav.on) collect();
  }

  // 被动收集：页面上现有的收藏卡片 + 页面已收到的收藏数据（page_state.js 抄回来）。按 note_id 去重
  function collect() {
    for (const card of document.querySelectorAll(X.CARD_SEL)) X.merge(fav.map, X.fromCard(card, location.href, 'chrome-fav'));
    const now = Date.now();
    if (now - fav.lastState > 1500) {
      fav.lastState = now;
      window.postMessage({ tag: 'lwa-xc', type: 'state-req', nonce: String(now) }, location.origin);
    }
    favLabel();
  }

  window.addEventListener('message', ev => {
    const d = ev.data;
    if (ev.source !== window || !d || d.tag !== 'lwa-xc' || d.type !== 'state-res' || !fav.on) return;
    for (const n of (d.notes || [])) X.merge(fav.map, X.fromState(n, 'chrome-fav'));
    favLabel();
  });

  // ------------------------------------------------------------------ 总调度（DOM 变了 / 滚了就看一眼，节流）
  function refreshMarks() {
    if (cardBtn && cardBtn.dataset.nid && cardBtn.dataset.state !== 'busy') setState(cardBtn, ...markFor(cardBtn.dataset.nid));
    syncDetail();
  }

  function visibleIds() {
    const ids = [];
    for (const card of document.querySelectorAll(X.CARD_SEL)) {
      const e = X.fromCard(card, location.href);
      if (e && !known.has(e.note_id) && !asked.has(e.note_id)) ids.push(e.note_id);
      if (ids.length >= 200) break;
    }
    return ids;
  }

  let tickTimer = 0;
  function tick() {
    tickTimer = 0;
    try {
      syncDetail();
      syncFav();
      noteCheck(visibleIds());
    } catch (e) { /* 页面结构变了：这一轮什么都不做，别影响页面 */ }
  }
  function soon() { if (!tickTimer) tickTimer = setTimeout(tick, 300); }

  new MutationObserver(soon).observe(document.documentElement, { childList: true, subtree: true });
  window.addEventListener('scroll', soon, { passive: true, capture: true });
  window.addEventListener('popstate', soon);
  document.addEventListener('mouseover', ev => {
    const card = X.findCard(ev.target);
    if (card) hoverCard(card);
  }, { passive: true });
  document.addEventListener('click', ev => {
    const card = X.findCard(ev.target);
    if (card && !(ev.target.closest && ev.target.closest('.lwa-xc-btn'))) lastCard = X.fromCard(card, location.href, 'chrome-detail');
  }, { capture: true, passive: true });
  tick();
})();
