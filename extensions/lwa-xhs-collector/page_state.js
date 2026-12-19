// 跑在页面自己的环境里（manifest 里 world: MAIN），只做一件事：被问到时，把页面**已经收到**的收藏列表数据
// （window.__INITIAL_STATE__.user.notes 里「收藏」那一栏）抄几个字段回给扩展。只读：不改页面、不发请求、不挂钩子。
(function () {
  'use strict';
  const TAG = 'lwa-xc';

  function unwrap(v) {
    for (let i = 0; i < 3 && v && typeof v === 'object' && !Array.isArray(v); i++) {
      if ('_rawValue' in v) v = v._rawValue;
      else if ('_value' in v) v = v._value;
      else break;
    }
    return v;
  }

  function favNotes() {
    const user = unwrap((window.__INITIAL_STATE__ || {}).user) || {};
    const tabs = unwrap(user.notes);
    const list = Array.isArray(tabs) ? unwrap(tabs[1]) : null;   // 个人主页三栏：笔记 / 收藏 / 点赞
    if (!Array.isArray(list)) return [];
    const out = [];
    for (const raw of list.slice(0, 2000)) {
      const n = unwrap(raw) || {};
      const card = unwrap(n.noteCard) || n;
      const u = unwrap(card.user) || {};
      out.push({ noteId: card.noteId || n.noteId || n.id || '', xsecToken: card.xsecToken || n.xsecToken || '',
        displayTitle: card.displayTitle || '', user: { nickname: u.nickname || u.nickName || '' } });
    }
    return out;
  }

  window.addEventListener('message', ev => {
    const d = ev.data;
    if (ev.source !== window || !d || d.tag !== TAG || d.type !== 'state-req') return;
    let notes = [];
    try { notes = favNotes(); } catch (e) { notes = []; }
    window.postMessage({ tag: TAG, type: 'state-res', nonce: d.nonce, notes: notes }, window.location.origin);
  });
})();
