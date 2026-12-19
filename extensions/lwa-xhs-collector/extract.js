// 链接 / 笔记 id / 卡片信息的提取（纯函数，不发请求、不碰页面状态）。content.js 用它；node 测试也直接 require 它。
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.LWAXhs = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const ORIGIN = 'https://www.xiaohongshu.com';
  const HOSTS = ['xiaohongshu.com', 'rednote.com'];
  // 和本机读取侧同一个形状（/explore、/discovery/item、/user/profile/<作者>/<笔记>），外加搜索页的 /search_result/<笔记>
  const NOTE_PATH_RE = /\/user\/profile\/[0-9a-fA-F]{16,32}\/([0-9a-fA-F]{16,32})|\/(?:explore|discovery\/item|item|search_result)\/([0-9a-fA-F]{16,32})/;
  const PROFILE_RE = /^\/user\/profile\/[0-9a-fA-F]{16,32}\/?$/;
  const CARD_SEL = 'section.note-item, div.note-item';
  const TITLE_SEL = '.footer .title, a.title, .title';
  const AUTHOR_SEL = '.author-wrapper .name, .author .name, .card-bottom-wrapper .name, .author-wrapper .author, .name';

  function toUrl(href, base) {
    try { return new URL(String(href || ''), base || ORIGIN); } catch (e) { return null; }
  }

  function isXhsHost(u) {
    const h = (u && u.hostname || '').toLowerCase();
    return HOSTS.some(x => h === x || h.endsWith('.' + x));
  }

  function noteIdFromUrl(href, base) {
    const u = toUrl(href, base);
    if (!u || !isXhsHost(u)) return '';
    const m = NOTE_PATH_RE.exec(u.pathname);
    return m ? (m[1] || m[2]).toLowerCase() : '';
  }

  function hasToken(href, base) {
    const u = toUrl(href, base);
    return !!(u && u.searchParams.get('xsec_token'));
  }

  // 完整链接：查询参数原样保留（xsec_token / xsec_source 一个不动）。只有搜索页的 /search_result/<id> 读取侧不认，换成 /explore/<id>
  function noteUrl(href, base) {
    const u = toUrl(href, base);
    if (!u || !isXhsHost(u)) return '';
    const id = noteIdFromUrl(u.href);
    if (!id) return '';
    if (/^\/search_result\//.test(u.pathname)) return u.origin + '/explore/' + id + u.search;
    return u.origin + u.pathname + u.search;
  }

  function clean(text, max) {
    return String(text || '').replace(/\s+/g, ' ').trim().slice(0, max || 200);
  }

  function textOf(el) { return el ? clean(el.textContent) : ''; }

  function entry(id, url, title, author, source) {
    return { note_id: id, url: url, title: clean(title), author: clean(author), source: source || '', has_token: hasToken(url) };
  }

  function fromLocation(href, source) {
    const id = noteIdFromUrl(href);
    return id ? entry(id, noteUrl(href), '', '', source) : null;
  }

  function findCard(el) {
    return el && typeof el.closest === 'function' ? el.closest(CARD_SEL) : null;
  }

  // 一张瀑布流卡片 → 条目。卡片里常有两条链接：隐藏的 /explore/<id>（没口令）和封面那条（带 xsec_token）——要带口令的
  function fromCard(card, base, source) {
    if (!card || typeof card.querySelectorAll !== 'function') return null;
    let best = null;
    for (const a of Array.from(card.querySelectorAll('a[href]'))) {
      const href = a.getAttribute('href');
      const id = noteIdFromUrl(href, base);
      if (!id) continue;
      const tok = hasToken(href, base);
      if (!best || (tok && !best.tok)) best = { id: id, href: href, tok: tok };
    }
    if (!best) return null;
    return entry(best.id, noteUrl(best.href, base), textOf(card.querySelector(TITLE_SEL)),
      textOf(card.querySelector(AUTHOR_SEL)), source);
  }

  // 个人主页的「收藏」页签：页签栏上选中的那个优先（点页签时地址栏不一定跟着变），其次看地址里的 tab=fav
  function isFavTab(href, activeTabText) {
    const u = toUrl(href);
    if (!u || !isXhsHost(u) || !PROFILE_RE.test(u.pathname)) return false;
    const active = clean(activeTabText);
    if (active) return /^收藏/.test(active);
    const tab = u.searchParams.get('tab');
    return tab === 'fav' || tab === 'collect';
  }

  // 页面自己已收到的数据（window.__INITIAL_STATE__ 里的笔记卡片）→ 条目。Vue 的 ref 包了一层就剥掉
  function unwrap(v) {
    for (let i = 0; i < 3 && v && typeof v === 'object' && !Array.isArray(v); i++) {
      if ('_rawValue' in v) v = v._rawValue;
      else if ('_value' in v) v = v._value;
      else if ('value' in v && Object.keys(v).length <= 4) v = v.value;
      else break;
    }
    return v;
  }

  function tokenParam(t) { return String(t).replace(/[^A-Za-z0-9_\-=+/.~]/g, encodeURIComponent); }

  function fromState(n, source) {
    n = unwrap(n);
    if (!n || typeof n !== 'object') return null;
    const card = unwrap(n.noteCard) || n;
    const id = String(card.noteId || n.noteId || n.id || '').toLowerCase();
    if (!/^[0-9a-f]{16,32}$/.test(id)) return null;
    const token = card.xsecToken || n.xsecToken || '';
    if (!token) return null;
    const user = unwrap(card.user) || {};
    const url = ORIGIN + '/explore/' + id + '?xsec_token=' + tokenParam(token) + '&xsec_source=pc_collect';
    return entry(id, url, card.displayTitle || card.title || '', user.nickname || user.nickName || '', source);
  }

  // 去重合并：同一篇只留一条，带口令的压过没口令的，标题 / 作者缺的补上
  function merge(map, e) {
    if (!e || !e.note_id) return false;
    const old = map.get(e.note_id);
    if (!old) { map.set(e.note_id, e); return true; }
    if (e.has_token && !old.has_token) { old.url = e.url; old.has_token = true; }
    if (!old.title && e.title) old.title = e.title;
    if (!old.author && e.author) old.author = e.author;
    return false;
  }

  return { ORIGIN, CARD_SEL, noteIdFromUrl, hasToken, noteUrl, fromLocation, fromCard, findCard, isFavTab,
    fromState, unwrap, merge, clean };
});
