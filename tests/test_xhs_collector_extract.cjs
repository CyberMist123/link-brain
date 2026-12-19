// Chrome 扩展 extensions/lwa-xhs-collector 的提取逻辑：笔记 id / xsec_token / 卡片 / 收藏页签 / 页面已收到的数据 / 去重。
// 纯函数，node 里直接 require；卡片用 tests/_fakedom.cjs 搭（不起浏览器、不联网）。另外：扩展里每个 js 过 node --check，
// 并核对扩展脚本里没有任何发请求 / 自动滚动 / 读 Cookie 的写法（护住第二个号的红线）。
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');
const { makeDom } = require('./_fakedom.cjs');

const EXT = path.join(__dirname, '..', 'extensions', 'lwa-xhs-collector');
const X = require(path.join(EXT, 'extract.js'));
const NID = '6650aaaabbbbccccddddeeee';
const UID = '5a0bbbbccccddddeeeeffff0';
const TOKEN = 'ABx-y_z1%3D';

let n = 0;
function t(name, fn) { fn(); n++; }

t('笔记 id：explore / discovery / 作者主页 / 搜索页都认，别的不认', () => {
  assert.strictEqual(X.noteIdFromUrl(`https://www.xiaohongshu.com/explore/${NID}?xsec_token=${TOKEN}`), NID);
  assert.strictEqual(X.noteIdFromUrl(`/discovery/item/${NID.toUpperCase()}`), NID);
  assert.strictEqual(X.noteIdFromUrl(`/user/profile/${UID}/${NID}?xsec_token=${TOKEN}`), NID, '作者 id 不能当成笔记 id');
  assert.strictEqual(X.noteIdFromUrl(`/search_result/${NID}?xsec_token=${TOKEN}`), NID);
  assert.strictEqual(X.noteIdFromUrl(`/user/profile/${UID}`), '');
  assert.strictEqual(X.noteIdFromUrl(`https://evil.example.com/explore/${NID}`), '', '别的网站不认');
});

t('完整链接：xsec_token / xsec_source 等参数原样保留；搜索页换成 /explore', () => {
  const href = `/user/profile/${UID}/${NID}?xsec_token=${TOKEN}&xsec_source=pc_collect&extra=1`;
  assert.strictEqual(X.noteUrl(href), `https://www.xiaohongshu.com${href}`);
  assert.strictEqual(X.noteUrl(`/search_result/${NID}?xsec_token=${TOKEN}&xsec_source=`),
    `https://www.xiaohongshu.com/explore/${NID}?xsec_token=${TOKEN}&xsec_source=`);
  assert.ok(X.hasToken(href));
  assert.ok(!X.hasToken(`/explore/${NID}`));
  const loc = X.fromLocation(`https://www.xiaohongshu.com/explore/${NID}?xsec_token=${TOKEN}&xsec_source=pc_feed`, 'chrome-detail');
  assert.deepStrictEqual([loc.note_id, loc.has_token, loc.source], [NID, true, 'chrome-detail']);
  assert.ok(loc.url.includes(`xsec_token=${TOKEN}`) && loc.url.includes('xsec_source=pc_feed'));
  assert.strictEqual(X.fromLocation('https://www.xiaohongshu.com/explore'), null);
});

function card(document, hrefs, title, author) {
  const sec = document.createElement('section');
  sec.className = 'note-item';
  for (const h of hrefs) {
    const a = document.createElement('a');
    a.setAttribute('href', h);
    sec.append(a);
  }
  const footer = document.createElement('div');
  footer.className = 'footer';
  const tt = document.createElement('a');
  tt.className = 'title';
  tt.append(document.createTextNode(title));
  const aw = document.createElement('div');
  aw.className = 'author-wrapper';
  const name = document.createElement('span');
  name.className = 'name';
  name.append(document.createTextNode(author));
  aw.append(name);
  footer.append(tt, aw);
  sec.append(footer);
  document.documentElement.append(sec);
  return sec;
}

t('卡片：两条链接里挑带口令的那条；标题 / 作者从卡片底部读；子元素能找回卡片', () => {
  const { document } = makeDom();
  const sec = card(document, [`/explore/${NID}`, `/user/profile/${UID}/${NID}?xsec_token=${TOKEN}&xsec_source=pc_collect`],
    '  一篇  笔记 ', '作者A');
  const e = X.fromCard(sec, 'https://www.xiaohongshu.com/user/profile/' + UID, 'chrome-fav');
  assert.strictEqual(e.note_id, NID);
  assert.ok(e.has_token && e.url.endsWith(`?xsec_token=${TOKEN}&xsec_source=pc_collect`));
  assert.strictEqual(e.title, '一篇 笔记');
  assert.strictEqual(e.author, '作者A');
  assert.strictEqual(X.findCard(sec.querySelector('.name')), sec);
  const bare = card(document, ['/explore/ffffaaaabbbbccccddddeeee'], 't', 'a');
  assert.strictEqual(X.fromCard(bare).has_token, false, '只有裸链接：如实标没口令');
  assert.strictEqual(X.fromCard(card(document, ['/user/profile/' + UID], 't', 'a')), null);
});

t('收藏页签：页签栏选中项优先，其次地址里的 tab=fav；不是个人主页一律不算', () => {
  const home = `https://www.xiaohongshu.com/user/profile/${UID}`;
  assert.ok(X.isFavTab(home + '?tab=fav&subTab=note', ''));
  assert.ok(X.isFavTab(home, '收藏'));
  assert.ok(!X.isFavTab(home + '?tab=fav', '笔记'), '页签栏说是「笔记」就不是');
  assert.ok(!X.isFavTab(home, ''));
  assert.ok(!X.isFavTab('https://www.xiaohongshu.com/explore?tab=fav', '收藏'));
  assert.ok(!X.isFavTab(`https://www.xiaohongshu.com/search_result?keyword=x`, '收藏'));
});

t('页面已收到的数据：剥掉 Vue ref，没口令 / id 不对的不要', () => {
  const e = X.fromState({ _rawValue: { id: 'x', noteCard: { noteId: NID, xsecToken: 'ABq/+=', displayTitle: '标题', user: { nickname: '某人' } } } }, 'chrome-fav');
  assert.strictEqual(e.note_id, NID);
  assert.strictEqual(e.url, `https://www.xiaohongshu.com/explore/${NID}?xsec_token=ABq/+=&xsec_source=pc_collect`);
  assert.deepStrictEqual([e.title, e.author, e.has_token], ['标题', '某人', true]);
  assert.strictEqual(X.fromState({ noteCard: { noteId: NID } }), null);
  assert.strictEqual(X.fromState({ noteCard: { noteId: 'not-hex', xsecToken: 'a' } }), null);
});

t('去重：同一篇只留一条，带口令的压过没口令的，缺的标题补上', () => {
  const m = new Map();
  assert.ok(X.merge(m, { note_id: NID, url: 'u0', title: '', author: '', has_token: false }));
  assert.ok(!X.merge(m, { note_id: NID, url: 'u1', title: 'T', author: 'A', has_token: true }));
  assert.ok(!X.merge(m, { note_id: NID, url: 'u2', title: 'T2', author: '', has_token: true }));
  assert.strictEqual(m.size, 1);
  assert.deepStrictEqual(m.get(NID), { note_id: NID, url: 'u1', title: 'T', author: 'A', has_token: true });
  assert.ok(!X.merge(m, null));
});

t('扩展脚本：node --check 全过；没有发请求 / 自动滚动 / 读 Cookie 的写法', () => {
  const files = fs.readdirSync(EXT).filter(f => f.endsWith('.js'));
  assert.deepStrictEqual(files.sort(), ['background.js', 'content.js', 'extract.js', 'page_state.js']);
  const banned = /\bfetch\s*\(|XMLHttpRequest|sendBeacon|WebSocket|EventSource|\.scrollTo\s*\(|\.scrollBy\s*\(|scrollIntoView|scrollTop\s*=|document\.cookie|chrome\.cookies|\.click\s*\(\)/;
  for (const f of files) {
    const res = spawnSync(process.execPath, ['--check', path.join(EXT, f)], { encoding: 'utf8' });
    assert.strictEqual(res.status, 0, `${f} 语法错：${res.stderr}`);
    const code = fs.readFileSync(path.join(EXT, f), 'utf8').split('\n').filter(l => !/^\s*\/\//.test(l)).join('\n');
    assert.ok(!banned.test(code), `${f} 里有不该有的写法：${(code.match(banned) || [])[0]}`);
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(EXT, 'manifest.json'), 'utf8'));
  assert.strictEqual(manifest.manifest_version, 3);
  assert.deepStrictEqual(manifest.permissions, ['nativeMessaging'], '只要本机入口这一项权限');
  assert.ok(!manifest.host_permissions, '不要额外的网站权限');
});

// 1217 实机：她的网页版地址是 rednote.com，扩展只认 www.xiaohongshu.com，Chrome 提示「无法读取或更改网站数据」、按钮全没挂上
t('rednote.com：两组内容脚本都挂在 xiaohongshu 和 rednote 上；链接保留原域名', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(EXT, 'manifest.json'), 'utf8'));
  for (const cs of manifest.content_scripts) {
    for (const host of ['https://www.xiaohongshu.com/*', 'https://www.rednote.com/*', 'https://rednote.com/*']) {
      assert.ok(cs.matches.includes(host), `${cs.js} 没挂在 ${host}`);
    }
  }
  const href = `https://www.rednote.com/discovery/item/${NID}?xsec_token=${TOKEN}&xsec_source=pc_feed`;
  const e = X.fromLocation(href, 'chrome-detail');
  assert.strictEqual(e.note_id, NID);
  assert.strictEqual(e.url, href);
  assert.ok(e.has_token);
  assert.ok(X.isFavTab(`https://www.rednote.com/user/profile/${UID}`, '收藏'));
});

console.log(`ok ${n} 组`);
