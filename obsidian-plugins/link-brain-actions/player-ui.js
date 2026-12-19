// player-ui.js — 批次 D · L5 F6-c：按标签连播视频（1219 提速 + 一步开播 + 连播弹幕与全屏选集）。
//   openTagPicker({itemId})：优先直接按本机 catalog-data.json（带 mtime 内存缓存）毫秒级出标签与列表，无本地文件系统时退回 runPy；
//   弹窗自动聚焦搜索框、顺序置顶、单击/回车一步直接开播、默认收起「仅 1 条」孤立碎标签、按需限量渲染避免几千节点卡顿；
//   播放视图（ItemView 'lb-player'）：自动下一条、上一条 / 下一条、单曲循环（播放器自己的，默认关，不读写 settings.media.loop）、
//   B 站视频自动挂载 danmaku.js（原弹幕 + 批注弹幕 + 全屏底部感应发弹幕框）、全屏内选集抽屉、打开笔记（右侧拆分，播放器继续播）。
//   重启恢复标签页时不自动起 Python，点「继续」才读。
'use strict';

const VIEW_TYPE = 'lb-player';
const ORDER_TEXT = { parts: '分集', newest: '新→旧', oldest: '旧→新', shuffle: '乱序' };
const SPEEDS = [1, 1.25, 1.5, 2, 0.75];
const MAX_TAG_ROWS = 80;
const mmss = s => { const n = Math.round(Number(s) || 0); return n ? `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}` : ''; };
const norm = t => String(t || '').trim().replace(/^#+/, '').trim().toLowerCase();
const tagMatch = (itemTags, q) => {
  const nq = norm(q);
  if (!nq) return false;
  for (const t of itemTags || []) {
    const nt = norm(t);
    if (nt === nq || nt.startsWith(nq + '/')) return true;
  }
  return false;
};

let MN = null, FS = null, DM = null, archiveLayout = null;
try { MN = require('./media-nav.js'); FS = MN.fullscreen || null; } catch { MN = null; FS = null; }
try { DM = require('./danmaku.js'); } catch { DM = null; }
try { archiveLayout = require('./archive-layout.js'); } catch { archiveLayout = null; }

// 确定性伪随机洗牌（同 seed 稳定复现恢复态）
function seededShuffle(arr, seed) {
  let s = (Number(seed) || 1) >>> 0;
  if (!s) s = 1;
  const rand = () => {
    s = (s + 0x6D2B79F5) >>> 0;
    let t = Math.imul(s ^ (s >>> 15), 1 | s);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(rand() * (i + 1));
    const tmp = arr[i]; arr[i] = arr[j]; arr[j] = tmp;
  }
  return arr;
}

module.exports = (obsidian, plugin, deps = {}) => {
  const app = () => plugin.app;
  const later = deps.setTimeout || ((fn, ms) => setTimeout(fn, ms));
  let pending = null;
  let catalogCache = null; // { sig, items, videoMap, tags }

  async function py(args, label) {
    try { const r = await plugin.runPy(args, { label, timeoutMs: 120000, okCodes: [0, 1, 2] }); return r && r.json; }
    catch (e) { return (e && e.result && e.result.json) || { ok: false, message: (e && e.message) || String(e) }; }
  }
  const playlistArgs = ({ tag, order, seed, start }) => ['-m', 'link_brain', 'playlist', '--tag', tag, '--order', order,
    ...(seed != null && order === 'shuffle' ? ['--seed', String(seed)] : []), ...(start ? ['--start', start] : []), '--json'];

  // ── 桌面本机极速索引：直接读 catalog-data.json + mtime 缓存，省掉每次 5.5 秒的 Python 冷启动全盘扫描 ──
  function localFsCtx() {
    if (deps.disableLocalIndex) return null;
    const ad = app()?.vault?.adapter;
    if (!ad || typeof ad.getBasePath !== 'function') return null;
    let fs = null, path = null;
    try { fs = require('fs'); path = require('path'); } catch { return null; }
    const vaultBase = ad.getBasePath();
    if (!vaultBase) return null;
    const lbRel = rel => (typeof plugin.lbPath === 'function' ? plugin.lbPath(rel) : rel);
    const rebase = rel => {
      if (typeof plugin.rebaseArchivePath === 'function') return plugin.rebaseArchivePath(rel);
      if (archiveLayout && typeof archiveLayout.rebaseArchivePath === 'function') return archiveLayout.rebaseArchivePath(rel, plugin.archiveDir, plugin.trashDir);
      return String(rel || '').replace(/\\/g, '/');
    };
    if (typeof plugin.archivePath !== 'function' && !archiveLayout) return null;   // 不知道归档在哪就不猜，退回走后端
    const catVaultRel = typeof plugin.archivePath === 'function'
      ? plugin.archivePath('catalog-data.json')
      : lbRel(archiveLayout.archivePath(plugin.archiveDir, 'catalog-data.json'));
    const catalogAbs = path.join(vaultBase, catVaultRel);
    if (!fs.existsSync(catalogAbs)) return null;
    const rootAbs = path.dirname(path.dirname(catalogAbs)); // 收藏库根（支持子目录挂载）
    const absOf = rel => path.join(vaultBase, lbRel(rebase(rel)));
    const relFromRoot = abs => path.relative(rootAbs, abs).replace(/\\/g, '/');
    const archiveDirName = path.basename(path.dirname(catalogAbs));
    return { fs, path, vaultBase, rootAbs, catalogAbs, archiveDirName, absOf, relFromRoot, rebase };
  }

  function resolveVideoMeta(ctx, it, { verifyVersion = false } = {}) {
    const { fs, path, rootAbs, archiveDirName, absOf, relFromRoot, rebase } = ctx;
    // 扫全库标签计数（verifyVersion=false）时，B 站等在 catalog-data.json 已自带 video 相对路径：一次 existsSync 即可，零 JSON 读取；
    // 实际点选某标签开播（verifyVersion=true）时走下面当前版本 manifest 核验，确保重抓升级版本或刚恢复下载的文件不会错用旧缓存。
    if (!verifyVersion && typeof it.video === 'string' && it.video) {
      const vRel = rebase(it.video);
      const vAbs = absOf(vRel);
      if (fs.existsSync(vAbs)) {
        const cRel = typeof it.cover === 'string' && it.cover ? rebase(it.cover) : '';
        return {
          status: 'ok',
          video: vRel,
          poster: cRel && fs.existsSync(absOf(cRel)) ? cRel : '',
          duration_sec: typeof it.duration === 'number' ? it.duration : null,
          rawAbs: null,
        };
      }
    }
    const itemId = String(it.id || '');
    const dash = itemId.indexOf('-');
    const srcGuess = dash > 0 ? itemId.slice(0, dash) : '';
    const sidGuess = dash > 0 ? itemId.slice(dash + 1) : '';
    let objAbs = null;
    if (it.agent_md) {
      const cand = path.dirname(path.dirname(absOf(it.agent_md)));
      if (fs.existsSync(path.join(cand, 'meta.json'))) objAbs = cand;
    }
    if (!objAbs) {
      const src = it.source || srcGuess;
      const sid = it.source_id || sidGuess;
      if (src && sid) {
        const cand = path.join(rootAbs, archiveDirName, src, sid);
        if (fs.existsSync(path.join(cand, 'meta.json'))) objAbs = cand;
      }
    }
    if (!objAbs) return { status: 'none' };
    let meta, manifest, rawAbs;
    try {
      meta = JSON.parse(fs.readFileSync(path.join(objAbs, 'meta.json'), 'utf8'));
      const ver = 'v' + String(Number(meta.current_version) || 0).padStart(4, '0');
      rawAbs = path.join(objAbs, 'raw', ver);
      manifest = JSON.parse(fs.readFileSync(path.join(rawAbs, 'manifest.json'), 'utf8'));
    } catch { return { status: 'none' }; }
    const resolveAsset = file => {
      if (!file || typeof file !== 'string') return null;
      const clean = file.replace(/\\/g, '/');
      if (/(^|\/)\.\.(\/|$)/.test(clean)) return null;
      return clean.startsWith('raw/') ? path.join(objAbs, clean) : path.join(rawAbs, clean);
    };
    const media = Array.isArray(manifest && manifest.media) ? manifest.media : [];
    const vids = media.filter(m => m && m.role === 'video');
    if (!vids.length) return { status: 'none' };
    const ok = vids.find(m => m.download_status === 'ok');
    if (!ok) return { status: 'not_downloaded' };
    const vAbs = resolveAsset(ok.file);
    if (!vAbs || !fs.existsSync(vAbs)) return { status: 'missing' };
    let poster = '';
    if (typeof it.cover === 'string' && it.cover) {
      const cRel = rebase(it.cover);
      if (fs.existsSync(absOf(cRel))) poster = cRel;
    }
    if (!poster) {
      const cov = media.find(m => m && m.role === 'video_cover' && m.file);
      const cAbs = cov ? resolveAsset(cov.file) : null;
      if (cAbs && fs.existsSync(cAbs)) poster = relFromRoot(cAbs);
    }
    return {
      status: 'ok',
      video: relFromRoot(vAbs),
      poster,
      duration_sec: typeof it.duration === 'number' ? it.duration : undefined,
      rawAbs,
    };
  }

  function buildTagsList(videos, videoMap) {
    const counts = new Map();
    for (const it of videos) {
      const v = videoMap.get(it);
      if (!v || v.status === 'none') continue;
      for (const rawTag of it.tags || []) {
        const key = String(rawTag || '').trim().replace(/^#+/, '').trim();
        if (!key) continue;
        const low = key.toLowerCase();
        let row = counts.get(low);
        if (!row) { row = { tag: key, count: 0, playable: 0 }; counts.set(low, row); }
        row.count += 1;
        if (v.status === 'ok') row.playable += 1;
      }
    }
    return [...counts.values()]
      .filter(r => r.count >= 1)
      .sort((a, b) => (b.playable - a.playable) || (b.count - a.count) || a.tag.localeCompare(b.tag));
  }

  async function ensureLocalCatalog(ctx) {
    const st = await ctx.fs.promises.stat(ctx.catalogAbs);
    const sig = `${ctx.catalogAbs}|${st.mtimeMs}|${st.size}`;
    if (catalogCache && catalogCache.sig === sig) return catalogCache;
    const raw = await ctx.fs.promises.readFile(ctx.catalogAbs, 'utf8');
    const data = JSON.parse(raw.replace(/^\uFEFF/, ''));
    if (!data || !Array.isArray(data.items)) throw new Error('目录还没建好：先刷新目录');
    const videos = [];
    const videoMap = new Map();
    for (const it of data.items) {
      if (!it || it.kind !== 'video') continue;
      const v = resolveVideoMeta(ctx, it);
      videos.push(it);
      videoMap.set(it, v);
    }
    const tags = buildTagsList(videos, videoMap);
    catalogCache = { sig, videos, videoMap, tags };
    return catalogCache;
  }

  async function loadTagsFast() {
    const ctx = localFsCtx();
    if (!ctx) return py(['-m', 'link_brain', 'playlist', '--tags', '--json'], '读取标签');
    try {
      const idx = await ensureLocalCatalog(ctx);
      return { ok: true, code: '', message: `${idx.tags.length} 个标签下有视频`, tags: idx.tags };
    } catch {
      return py(['-m', 'link_brain', 'playlist', '--tags', '--json'], '读取标签');
    }
  }

  async function buildPlaylistFast({ tag, order = 'newest', seed = null, start = null }) {
    const ctx = localFsCtx();
    if (!ctx && order === 'parts') return null;
    if (!ctx) return py(playlistArgs({ tag, order, seed, start }), '连播');
    try {
      const idx = await ensureLocalCatalog(ctx);
      const label = String(tag || '').trim().replace(/^#/, '').trim();
      const hits = order === 'parts'
        ? idx.videos.filter(it => String(it.id).replace(/_p\d+$/, '') === 'bili-' + label)
        : idx.videos.filter(it => tagMatch(it.tags, label));
      const items = [], skipped = [];
      let statusChanged = false;
      for (const it of hits) {
        // M5：对命中标签的条目一律按当前版本 meta.json + manifest.json 实时复核（既能恢复此前缺失后补好的视频，也能认出版本更新）
        const prevStatus = idx.videoMap.get(it)?.status;
        const v = resolveVideoMeta(ctx, it, { verifyVersion: true });
        if (prevStatus !== v.status) statusChanged = true;
        idx.videoMap.set(it, v);
        if (v.status === 'ok') {
          if (v.duration_sec === undefined && v.rawAbs) {
            v.duration_sec = null;
            try {
              const sj = JSON.parse(ctx.fs.readFileSync(ctx.path.join(v.rawAbs, 'source.json'), 'utf8'));
              const dur = sj?.note?.video?.duration_sec;
              if (typeof dur === 'number' && dur > 0) v.duration_sec = dur;
            } catch {}
          }
          items.push({
            item_id: it.id,
            title: it.title || '',
            author: it.author || '',
            note: it.note || '',
            video: v.video,
            poster: v.poster || '',
            duration_sec: v.duration_sec ?? null,
            date: it.date || '',
            _ts: String(it.ts || ''),
          });
        } else if (v.status === 'not_downloaded' || v.status === 'missing') {
          skipped.push({
            item_id: it.id,
            title: it.title || '',
            reason: v.status === 'not_downloaded' ? '视频没下载' : '视频文件不在了',
          });
        }
      }
      if (statusChanged) idx.tags = buildTagsList(idx.videos, idx.videoMap);
      if (!items.length) {
        const sugg = new Map();
        const q = norm(label);
        for (const it of idx.videos) {
          for (const rawT of it.tags || []) {
            const k = String(rawT || '').trim().replace(/^#/, '').trim();
            const kl = k.toLowerCase();
            if (q && kl.includes(q) && kl !== q) sugg.set(k, (sugg.get(k) || 0) + 1);
          }
        }
        const suggestions = [...sugg.entries()]
          .sort((a, b) => (b[1] - a[1]) || a[0].localeCompare(b[0]))
          .slice(0, 5)
          .map(([k]) => k);
        let msg = `没有带 #${label} 的视频` + (skipped.length ? `（${skipped.length} 条没下载）` : '');
        if (suggestions.length) msg += '，是不是要找：' + suggestions.map(s => '#' + s).join('、');
        return { ok: false, code: '', message: msg, tag: label, order, seed, start_index: 0, items: [], skipped, suggestions };
      }
      items.sort((a, b) => b._ts.localeCompare(a._ts));
      let usedSeed = seed;
      if (order === 'parts') items.sort((a,b)=>a.item_id.localeCompare(b.item_id,'en',{numeric:true}));
      else if (order === 'oldest') items.reverse();
      else if (order === 'shuffle') {
        if (usedSeed == null) usedSeed = Date.now();
        items.sort((a, b) => String(a.item_id).localeCompare(String(b.item_id)));
        seededShuffle(items, usedSeed);
      }
      let start_index = 0;
      if (start) {
        const found = items.findIndex(x => x.item_id === start);
        if (found >= 0) {
          if (order === 'shuffle') items.unshift(items.splice(found, 1)[0]);
          else start_index = found;
        }
      }
      for (const x of items) delete x._ts;
      const msg = `#${label} 有 ${items.length} 条视频` + (skipped.length ? `（${skipped.length} 条没下载，跳过了）` : '');
      return { ok: true, code: '', message: msg, tag: label, order, seed: usedSeed, start_index, items, skipped, suggestions: [] };
    } catch {
      if (order === 'parts') return null;
      return py(playlistArgs({ tag, order, seed, start }), '连播');
    }
  }

  function noteTagsOf(itemId) {
    if (!itemId) return [];
    try {
      for (const f of app().vault.getMarkdownFiles()) {
        const fm = app().metadataCache.getFileCache(f)?.frontmatter;
        if (fm && fm.link_brain && fm.link_brain.item_id === itemId) {
          const t = fm.tags;
          return (Array.isArray(t) ? t : typeof t === 'string' ? t.split(',') : []).map(x => String(x).trim().replace(/^#/, '')).filter(Boolean);
        }
      }
    } catch {}
    return [];
  }

  class TagPickerModal extends obsidian.Modal {
    constructor(a, { itemId = null, noteTags = null } = {}) {
      super(a);
      this.itemId = itemId; this.noteTags = noteTags || noteTagsOf(itemId);
      this.tags = []; this.view = []; this.rendered = []; this.rowEls = [];
      this.query = ''; this.sel = 0; this.composing = false; this.showSingles = false; this.starting = false;
      this.multiLimit = MAX_TAG_ROWS; this.singleLimit = MAX_TAG_ROWS;
      this.order = (plugin.settings && plugin.settings.media && plugin.settings.media.playlistOrder) || 'newest';
    }
    onOpen() {
      const c = this.contentEl; c.empty?.(); c.classList.add('lb-tagpick');
      this.titleEl?.setText?.('按标签连播视频');
      this.input = c.createEl('input', { type: 'text', cls: 'lb-tagpick-input', attr: { placeholder: '搜标签，点选或按回车直接开播…' } });
      const topBar = c.createEl('div', { cls: 'lb-tagpick-top' });
      const seg = topBar.createEl('div', { cls: 'lb-tagpick-order' });
      this.orderBtns = Object.keys(ORDER_TEXT).map(k => {
        const b = seg.createEl('button', { text: ORDER_TEXT[k], attr: { type: 'button', 'data-order': k } });
        b.addEventListener('click', () => { this.setOrder(k); try { this.input?.focus?.(); } catch {} });
        return b;
      });
      this.status = topBar.createEl('span', { cls: 'lb-tagpick-status', text: '读取标签…' });
      this.msgEl = c.createEl('div', { cls: 'lb-tagpick-msg' });
      this.listEl = c.createEl('div', { cls: 'lb-tagpick-list' });
      this.input.addEventListener('compositionstart', () => { this.composing = true; });
      this.input.addEventListener('compositionend', () => { this.composing = false; this.filter(this.input.value); });
      this.input.addEventListener('input', e => { if (e.isComposing || this.composing || e.keyCode === 229) return; this.filter(this.input.value); });
      this.input.addEventListener('keydown', e => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault?.(); this.move(e.key === 'ArrowDown' ? 1 : -1); }
        else if (e.key === 'Enter') { e.preventDefault?.(); this.start(); }
      });
      this.paintOrder();
      try { this.input.focus?.(); } catch {}
      later(() => { try { this.input?.focus?.(); } catch {} }, 0);
      this.ready = this.load();
      return this.ready;
    }
    setOrder(k) {
      this.order = k;
      if (plugin.settings) { plugin.settings.media = { ...(plugin.settings.media || {}), playlistOrder: k }; try { plugin.saveSettings?.(); } catch {} }
      this.paintOrder();
    }
    paintOrder() { for (const b of this.orderBtns || []) { const on = b.getAttribute('data-order') === this.order; b.classList.toggle('is-active', on); b.setAttribute('aria-pressed', String(on)); } }
    async load() {
      const j = await loadTagsFast();
      if (!j || !j.ok) { this.status.textContent = (j && j.message) || '标签没读出来'; return; }
      const mineList = this.noteTags.map(norm);
      this.mineSet = new Set(mineList);
      // 排序：本篇可连播（≥2 条）→ 全库可连播（≥2 条，按可播条数降序）→ 本篇单条/未下载 → 全库单条/未下载
      const tier = t => {
        const isMine = this.mineSet.has(norm(t.tag));
        const multi = (t.playable || 0) >= 2;
        if (isMine && multi) return 0;
        if (multi) return 1;
        if (isMine) return 2;
        return 3;
      };
      this.tags = [...(j.tags || [])].sort((a, b) => {
        const ta = tier(a), tb = tier(b);
        if (ta !== tb) return ta - tb;
        if (ta === 0 || ta === 2) {
          const d = (b.playable || 0) - (a.playable || 0);
          if (d) return d;
          return mineList.indexOf(norm(a.tag)) - mineList.indexOf(norm(b.tag));
        }
        return ((b.playable || 0) - (a.playable || 0)) || ((b.count || 0) - (a.count || 0)) || String(a.tag).localeCompare(String(b.tag));
      });
      this.status.textContent = this.tags.length ? `共 ${this.tags.length} 个标签 · 点选即播` : '还没有带视频的标签';
      this.filter('');
      const pre = this.rendered.findIndex(t => this.mineSet.has(norm(t.tag)) && t.playable >= 2);
      const fallbackPre = pre >= 0 ? pre : this.rendered.findIndex(t => this.mineSet.has(norm(t.tag)) && t.playable >= 1);
      if (fallbackPre >= 0) { this.sel = fallbackPre; this.syncSel(); }
    }
    filter(q) {
      this.query = q;
      const n = norm(q);
      this.view = this.tags.filter(t => !n || norm(t.tag).includes(n));
      this.multiLimit = MAX_TAG_ROWS;
      this.singleLimit = MAX_TAG_ROWS;
      this.sel = 0;
      this.paint();
    }
    move(d) {
      const len = this.rendered.length;
      if (!len) return;
      this.sel = (this.sel + d + len) % len;
      this.syncSel(true);
    }
    syncSel(scroll = false) {
      for (let i = 0; i < this.rowEls.length; i++) {
        const on = i === this.sel;
        this.rowEls[i].classList.toggle('is-selected', on);
        if (on && scroll) { try { this.rowEls[i].scrollIntoView?.({ block: 'nearest' }); } catch {} }
      }
    }
    paint() {
      this.listEl.empty?.(); if (!this.listEl.empty) this.listEl.textContent = '';
      this.rowEls = [];
      this.rendered = [];
      const hasQuery = !!norm(this.query);
      const multiList = this.view.filter(t => (t.playable || 0) >= 2);
      const singleList = this.view.filter(t => (t.playable || 0) < 2);

      const appendRow = (t) => {
        const i = this.rendered.length;
        this.rendered.push(t);
        const miss = (t.count || 0) - (t.playable || 0);
        const isMine = this.mineSet && this.mineSet.has(norm(t.tag));
        const label = `#${t.tag} · ${t.playable} 条` + (miss > 0 ? `（${miss} 条没下载）` : '');
        const row = this.listEl.createEl('div', {
          cls: 'lb-tagpick-row' + (isMine ? ' is-mine' : ''),
          text: label,
        });
        if (isMine) row.createEl('span', { cls: 'lb-tagpick-badge', text: '本篇' });
        // 一步开播：单击任意标签行直接进连播（不再整表重绘，也不必再挪到底下点「开始」）
        row.addEventListener('mouseenter', () => { if (this.sel !== i) { this.sel = i; this.syncSel(false); } });
        row.addEventListener('click', () => { this.sel = i; this.syncSel(false); this.start(t.tag); });
        this.rowEls.push(row);
      };

      if (hasQuery || multiList.length === 0) {
        const shown = this.view.slice(0, this.multiLimit);
        shown.forEach(appendRow);
        const rest = this.view.length - shown.length;
        if (rest > 0) {
          const more = this.listEl.createEl('button', {
            cls: 'lb-tagpick-fold lb-tagpick-more',
            text: `继续显示更多标签（还有 ${rest} 个）`,
            attr: { type: 'button' },
          });
          more.addEventListener('click', () => { this.multiLimit += MAX_TAG_ROWS; this.paint(); try { this.input?.focus?.(); } catch {} });
        }
      } else {
        const multiShown = multiList.slice(0, this.multiLimit);
        multiShown.forEach(appendRow);
        const multiRest = multiList.length - multiShown.length;
        if (multiRest > 0) {
          const moreMulti = this.listEl.createEl('button', {
            cls: 'lb-tagpick-fold lb-tagpick-more',
            text: `继续展开更多多视频标签（还有 ${multiRest} 个，或直接输入关键词筛选）`,
            attr: { type: 'button' },
          });
          moreMulti.addEventListener('click', () => { this.multiLimit += MAX_TAG_ROWS; this.paint(); try { this.input?.focus?.(); } catch {} });
        }
        if (singleList.length > 0) {
          const foldBtn = this.listEl.createEl('button', {
            cls: 'lb-tagpick-fold',
            text: this.showSingles ? `收起仅 1 条视频的标签（共 ${singleList.length} 个）` : `展开仅 1 条视频的标签（${singleList.length} 个）`,
            attr: { type: 'button', 'aria-expanded': String(!!this.showSingles) },
          });
          foldBtn.addEventListener('click', () => {
            this.showSingles = !this.showSingles;
            if (!this.showSingles) this.singleLimit = MAX_TAG_ROWS;
            this.paint();
            try { this.input?.focus?.(); } catch {}
          });
          // M2：展开后独立给单条标签分配展示名额，不会被前面上千个多视频标签挤掉
          if (this.showSingles) {
            const singleShown = singleList.slice(0, this.singleLimit);
            singleShown.forEach(appendRow);
            const singleRest = singleList.length - singleShown.length;
            if (singleRest > 0) {
              const moreSingle = this.listEl.createEl('button', {
                cls: 'lb-tagpick-fold lb-tagpick-more',
                text: `继续显示更多单条标签（还有 ${singleRest} 个）`,
                attr: { type: 'button' },
              });
              moreSingle.addEventListener('click', () => { this.singleLimit += MAX_TAG_ROWS; this.paint(); try { this.input?.focus?.(); } catch {} });
            }
          }
        }
      }
      if (this.sel >= this.rendered.length) this.sel = Math.max(0, this.rendered.length - 1);
      this.syncSel(false);
    }
    async start(tagOverride) {
      if (this.starting) return null;
      const picked = tagOverride || (this.rendered && this.rendered[this.sel] && this.rendered[this.sel].tag) || norm(this.query);
      if (!picked) return null;
      this.msgEl.empty?.(); this.msgEl.textContent = '';
      this.starting = true;
      try {
        const opts = { tag: picked, order: this.order, start: this.itemId };
        const j = await buildPlaylistFast(opts);
        if (!j || !j.ok) {
          this.msgEl.textContent = (j && j.message) || '没读到这组视频';
          for (const s of (j && j.suggestions) || []) {
            const a = this.msgEl.createEl('button', { cls: 'lb-tagpick-sugg', text: '#' + s, attr: { type: 'button' } });
            a.addEventListener('click', () => this.start(s));
          }
          return j;
        }
        this.close();
        await startPlaylist(j, { tag: j.tag || picked, order: this.order, start: this.itemId });
        return j;
      } finally {
        this.starting = false;
      }
    }
  }

  class PlayerView extends obsidian.ItemView {
    constructor(leaf) {
      super(leaf);
      this.items = null; this.idx = 0; this.loop = false; this.failed = new Set(); this.st = {}; this.speed = 0;
      this._dmCtl = null; this._dmSeq = 0; this._docEsc = null;
    }
    getViewType() { return VIEW_TYPE; }
    getDisplayText() { return this.st.tag ? `连播 #${this.st.tag}` : '连播'; }
    getIcon() { return 'list-video'; }
    getState() {
      const base = { tag: this.st.tag, order: this.st.order, seed: this.st.seed, index: this.idx };
      if (this.st.start) base.start = this.st.start;
      return base;
    }
    async setState(state, result) {
      this.st = {
        tag: state && state.tag,
        order: (state && state.order) || 'newest',
        seed: state && state.seed,
        ...(state && state.start ? { start: state.start } : {}),
      };
      if (pending) { const p = pending; pending = null; this.load(p, p.start_index || 0); }
      else if (!this.items && this.st.tag) this.paintResume((state && state.index) || 0);
      return super.setState ? super.setState(state, result) : undefined;
    }
    async onOpen() {
      this.root = this.contentEl.createEl('div', { cls: 'lb-player' });
      this.contentEl.addEventListener('keydown', e => this.onKey(e));
      const doc = this.contentEl.ownerDocument;
      if (doc && typeof doc.addEventListener === 'function') {
        this._docEsc = e => {
          if (!e || e.defaultPrevented || (e.key !== 'Escape' && e.key !== 'Esc')) return;
          if (this.drawer && !this.drawer.hidden) {
            const fs = (doc.fullscreenElement === this.stage) || !!(this.stage && this.stage.classList.contains('is-lb-fullscreen'));
            const t = e.target;
            if (fs || (t && this.contentEl.contains(t))) {
              e.preventDefault?.(); e.stopPropagation?.();
              this.toggleDrawer(false);
            }
          }
        };
        doc.addEventListener('keydown', this._docEsc);
      }
      if (!this.contentEl.hasAttribute('tabindex')) this.contentEl.tabIndex = 0;
    }
    async onClose() {
      const doc = this.contentEl && this.contentEl.ownerDocument;
      if (this._docEsc && doc && typeof doc.removeEventListener === 'function') {
        doc.removeEventListener('keydown', this._docEsc);
        this._docEsc = null;
      }
      if (this.stage && this.stage.__lbFs && FS) await FS.exit(this.stage);
      this.release();
    }
    _detachDanmaku() {
      this._dmSeq++;
      if (this.stage) this.stage.__lbDanmakuPending = null;
      if (this._dmCtl) {
        try { this._dmCtl.destroy?.(); } catch {}
        this._dmCtl = null;
      }
      if (this.stage && this.stage.__lbDanmaku) {
        try { this.stage.__lbDanmaku.destroy?.(); } catch {}
        this.stage.__lbDanmaku = null;
      }
    }
    _attachDanmaku(it) {
      this._detachDanmaku();
      if (!DM || typeof DM.attach !== 'function' || !it || !this.stage || !this.video) return;
      const seq = this._dmSeq;
      const wantId = String(it.item_id || '');
      try {
        const p = DM.attach({
          plugin,
          media: this.stage,
          video: this.video,
          bar: this.tools,
          itemId: wantId,
          notice: m => plugin.notify?.(m),
        });
        if (p && typeof p.then === 'function') {
          p.then(ctl => {
            if (!ctl) return;
            if (seq !== this._dmSeq || (wantId && ctl.itemId && ctl.itemId !== wantId)) {
              if (ctl !== this._dmCtl && (!this.stage || this.stage.__lbDanmaku !== ctl)) {
                try { ctl.destroy?.(); } catch {}
              }
              return;
            }
            this._dmCtl = ctl;
          }).catch(err => console.error('[lb] 连播弹幕没挂上', err));
        }
      } catch (err) { console.error('[lb] 连播弹幕没挂上', err); }
    }
    release() {
      this._detachDanmaku();
      const v = this.video;
      if (v) { try { v.pause(); } catch {} v.removeAttribute('src'); try { v.load(); } catch {} }
    }
    paintResume(index) {
      this.ensureRoot(); this.root.empty?.(); this.root.textContent = '';
      const b = this.root.createEl('div', { cls: 'lb-player-resume', text: `上次在连播 #${this.st.tag} · 第 ${index + 1} 条` });
      const go = b.createEl('button', { text: '继续', attr: { type: 'button' } });
      go.addEventListener('click', async () => {
        const j = await buildPlaylistFast({ tag: this.st.tag, order: this.st.order, seed: this.st.seed, start: this.st.start });
        if (j && j.ok) this.load({ ...j, _start: this.st.start }, Math.min(index, (j.items || []).length - 1));
        else plugin.notify((j && j.message) || '没读到这组视频', { kind: 'error' });
      });
    }
    ensureRoot() { if (!this.root) this.root = this.contentEl.createEl('div', { cls: 'lb-player' }); }
    load(j, index = 0) {
      this._detachDanmaku();
      this.items = j.items || []; this.failed = new Set(); this.loop = false;
      // M9：仅当本轮队列明确带 _start 时才记入 st.start；「乱序再播」等未传 start 的新队列必须清掉旧 start，避免恢复时错位
      const startKey = j && j._start ? j._start : null;
      this.st = { tag: j.tag, order: j.order, seed: j.seed, ...(startKey ? { start: startKey } : {}) };
      this.ensureRoot(); this.root.empty?.(); this.root.textContent = '';
      const head = this.root.createEl('div', { cls: 'lb-player-head' });
      this.headText = head.createEl('span', { cls: 'lb-player-pos' });
      const sw = head.createEl('button', { text: '换标签…', attr: { type: 'button' } });
      sw.addEventListener('click', () => openTagPicker({ itemId: this.items?.[this.idx]?.item_id || null }));

      this.stage = this.root.createEl('div', { cls: 'lb-player-stage' });
      const v = this.video = this.stage.createEl('video', { cls: 'lb-player-video' });
      v.autoplay = true; v.playsInline = true; v.preload = 'auto'; v.setAttribute('playsinline', '');
      v.addEventListener('ended', () => this.onEnded());
      v.addEventListener('error', () => this.onError());

      const tools = this.tools = this.stage.createEl('div', { cls: 'lb-player-tools' });
      tools.addEventListener('dblclick', e => { e?.stopPropagation?.(); });
      tools.addEventListener('click', e => { e?.stopPropagation?.(); });
      const btn = (cls, text, fn, label) => {
        const b = tools.createEl('button', { cls, text, attr: { type: 'button', 'aria-label': label || text } });
        b.addEventListener('click', e => { if (e && e.detail && typeof b.blur === 'function') b.blur(); fn(); });
        return b;
      };
      btn('lb-player-prev', '⏮ 上一条', () => this.prev());
      this.speedBtn = btn('lb-player-speed', '1×', () => this.cycleSpeed(), '倍速');
      this.speedBtn.setRate = rate => this.cycleSpeed(SPEEDS.indexOf(rate));
      this.loopBtn = btn('lb-player-loop', '循环', () => this.toggleLoop(), '单曲循环');
      this.loopBtn.setAttribute('aria-pressed', 'false');
      btn('lb-player-next', '下一条 ⏭', () => this.next());
      this.pickBtn = btn('lb-player-pick', '选集', () => this.toggleDrawer(), '选集列表');
      this.pickBtn.setAttribute('aria-expanded', 'false');
      this.fullBtn = btn('lb-player-full', '⛶ 全屏', () => this.toggleFull(), '全屏');
      this.fullBtn.setAttribute('aria-pressed', 'false');
      this.fullBtn.setAttribute('title', '铺满屏幕（F）；再点或 Esc 退出');

      v.setAttribute('controlslist', 'nofullscreen');
      v.addEventListener('dblclick', e => { e.preventDefault?.(); this.toggleFull(); });
      v.addEventListener('click', e => {
        if (!e || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.target !== v) return;
        if (v.controls && typeof v.getBoundingClientRect === 'function') {
          const r = v.getBoundingClientRect();
          if (r && r.height > 96 && typeof e.clientY === 'number' && e.clientY > r.bottom - 48) return;
        }
        e.preventDefault?.();
        if (v.paused || v.ended) { try { const p = v.play?.(); if (p && p.catch) p.catch(() => {}); } catch {} }
        else { try { v.pause?.(); } catch {} }
      });

      this.fsTitle = this.stage.createEl('div', { cls: 'lb-player-fs-title' });
      // 全屏内也可随时挑集的浮层抽屉
      this.drawer = this.stage.createEl('div', { cls: 'lb-player-fs-drawer' });
      this.drawer.hidden = true;
      const dHead = this.drawer.createEl('div', { cls: 'lb-player-fs-drawer-head' });
      this.drawerTitle = dHead.createEl('span', { text: '选集' });
      const dClose = dHead.createEl('button', { text: '收起', attr: { type: 'button' } });
      dClose.addEventListener('click', () => this.toggleDrawer(false));
      this.drawerOl = this.drawer.createEl('ol', { cls: 'lb-player-fs-drawer-list' });

      this.endEl = this.stage.createEl('div', { cls: 'lb-player-end' });
      this.endEl.style.display = 'none';
      try {
        if (MN?.MediaNav?.bindHoverControls) MN.MediaNav.bindHoverControls(this.stage, v, tools);
        else plugin.mediaNav?.hoverControls?.(this.stage, v, tools);
      } catch {}

      const t = this.root.createEl('div', { cls: 'lb-player-title' });
      this.titleText = t.createEl('span');
      const open = t.createEl('button', { text: '打开笔记', attr: { type: 'button' } });
      open.addEventListener('click', () => this.openNote());

      const det = this.root.createEl('details', { cls: 'lb-player-list' });
      det.createEl('summary', { text: `列表（${this.items.length} 条）` });
      this.ol = det.createEl('ol');
      this.items.forEach((it, i) => {
        const label = `${it.title || '（无标题）'}` + (mmss(it.duration_sec) ? ` · ${mmss(it.duration_sec)}` : '');
        const li = this.ol.createEl('li', { text: label });
        li.addEventListener('click', () => this.play(i));
        const dli = this.drawerOl.createEl('li', { text: label });
        dli.addEventListener('click', () => { this.play(i); this.toggleDrawer(false); });
      });
      this.play(Math.max(0, index));
    }
    toggleDrawer(force) {
      if (!this.drawer) return;
      const open = typeof force === 'boolean' ? force : !!this.drawer.hidden;
      this.drawer.hidden = !open;
      this.pickBtn?.setAttribute('aria-expanded', String(open));
      if (open && this.drawerOl && this.drawerOl.children[this.idx]) {
        try { this.drawerOl.children[this.idx].scrollIntoView?.({ block: 'nearest' }); } catch {}
      } else if (!open && this.stage) {
        this.stage.__lbFsScheduleHide?.(1500);
      }
    }
    src(rel) {
      const rebased = typeof plugin.rebaseArchivePath === 'function' ? plugin.rebaseArchivePath(rel) : rel;
      return app().vault.adapter.getResourcePath(plugin.lbPath(rebased));
    }
    play(i) {
      if (!this.items || i < 0 || i >= this.items.length) return;
      this.idx = i;
      const it = this.items[i], v = this.video;
      this.endEl.style.display = 'none';
      this._detachDanmaku();
      v.loop = this.loop;
      if (it.poster) v.setAttribute('poster', this.src(it.poster)); else v.removeAttribute('poster');
      v.src = this.src(it.video);
      if (this.speed) v.playbackRate = SPEEDS[this.speed];
      try { const p = v.play?.(); if (p && p.catch) p.catch(() => {}); } catch {}
      this.paintPos();
      this._attachDanmaku(it);
      app().workspace?.requestSaveLayout?.();
    }
    paintPos() {
      const it = this.items[this.idx] || {};
      this.headText.textContent = `#${this.st.tag} · ${ORDER_TEXT[this.st.order] || ''} · 第 ${this.idx + 1} / ${this.items.length}`;
      this.titleText.textContent = [it.title, it.author, mmss(it.duration_sec)].filter(Boolean).join(' · ');
      if (this.fsTitle) this.fsTitle.textContent = `第 ${this.idx + 1} / ${this.items.length} · ` + (it.title || '（无标题）');
      if (this.drawerTitle) this.drawerTitle.textContent = `#${this.st.tag}（${this.idx + 1} / ${this.items.length}）`;
      [...(this.ol?.children || [])].forEach((li, i) => { li.classList.toggle('is-current', i === this.idx); li.classList.toggle('is-failed', this.failed.has(i)); });
      [...(this.drawerOl?.children || [])].forEach((li, i) => { li.classList.toggle('is-current', i === this.idx); li.classList.toggle('is-failed', this.failed.has(i)); });
    }
    next() { if (this.idx < this.items.length - 1) this.play(this.idx + 1); else this.finish(); }
    prev() { if (this.idx > 0) this.play(this.idx - 1); }
    onEnded() { if (this.loop) return; this.next(); }
    onError() {
      if (!this.items) return;
      this.failed.add(this.idx); this.paintPos();
      this.titleText.textContent = '播不了 · ' + this.titleText.textContent;
      if (this.failed.size >= this.items.length) { this.showEnd(`这组视频都播不了：${this.video.error ? '文件不在了或解码不了' : '原因不明'}`, false); return; }
      const at = this.idx;
      later(() => { if (this.idx === at) this.next(); }, 1500);
    }
    finish() { this.showEnd(`#${this.st.tag} 的 ${this.items.length} 条播完了`, true); }
    showEnd(text, buttons) {
      const e = this.endEl; e.empty?.(); e.textContent = ''; e.style.display = '';
      e.createEl('div', { text });
      if (!buttons) return;
      const again = e.createEl('button', { cls: 'lb-player-again', text: '从头再播', attr: { type: 'button' } });
      again.addEventListener('click', () => this.play(0));
      if (this.st.order === 'parts') return;
      const shuf = e.createEl('button', { cls: 'lb-player-shuffle', text: '乱序再播', attr: { type: 'button' } });
      shuf.addEventListener('click', async () => {
        const j = await buildPlaylistFast({ tag: this.st.tag, order: 'shuffle' });
        if (j && j.ok) this.load(j, 0);
      });
    }
    toggleFull() {
      if (!this.stage || !FS) { plugin.notify?.('这里开不了全屏：更新 Link Brain Actions 插件后再试', { kind: 'warn' }); return null; }
      const list = this.ol ? [this.ol] : [];
      return FS.toggle(this.stage, { keep: list, onChange: on => {
        this.fullBtn?.setAttribute('aria-pressed', String(on));
        if (this.fullBtn) this.fullBtn.textContent = on ? '⛶ 退出全屏' : '⛶ 全屏';
        if (!on) this.toggleDrawer(false);
        try { this.contentEl.focus?.(); } catch {}
      } });
    }
    toggleLoop() { this.loop = !this.loop; this.video.loop = this.loop; this.loopBtn.setAttribute('aria-pressed', String(this.loop)); this.loopBtn.classList.toggle('is-active', this.loop); }
    cycleSpeed(index = (this.speed + 1) % SPEEDS.length) { this.speed = index; this.video.playbackRate = SPEEDS[this.speed]; this.speedBtn.textContent = SPEEDS[this.speed] + '×'; }
    async openNote() {
      const it = this.items && this.items[this.idx];
      if (!it || !it.note) return;
      const file = app().vault.getAbstractFileByPath(plugin.lbPath(it.note));
      if (!file) { plugin.notify('这篇笔记找不到了：可能改了名或删了', { kind: 'warn' }); return; }
      const ws = app().workspace;
      let leaf = this.noteLeaf;
      if (!leaf || (ws.getLeavesOfType && !ws.getLeavesOfType('markdown').includes(leaf))) leaf = this.noteLeaf = ws.getLeaf('split', 'vertical');
      await leaf.openFile(file);
    }
    onKey(e) {
      if (!e || e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
      const t = e.target;
      if (t && typeof t.closest === 'function' && t.closest('input, textarea, select, [contenteditable="true"], .cm-editor')) return;
      const k = e.key;
      if (k === 'Escape' && this.drawer && !this.drawer.hidden) { e.preventDefault?.(); e.stopPropagation?.(); this.toggleDrawer(false); return; }
      if (k === 'PageDown' || k === 'n' || k === 'N') { e.preventDefault?.(); this.next(); }
      else if (k === 'PageUp' || k === 'p' || k === 'P') { e.preventDefault?.(); this.prev(); }
      else if (k === 'l' || k === 'L') { e.preventDefault?.(); this.toggleLoop(); }
      else if (k === 'f' || k === 'F') { e.preventDefault?.(); this.toggleFull(); }
    }
  }

  async function startPlaylist(j, { tag, order, start = null } = {}) {
    const ws = app().workspace;
    let leaf = (ws.getLeavesOfType && ws.getLeavesOfType(VIEW_TYPE)[0]) || ws.getLeaf('tab');
    pending = { ...j, tag: j.tag || tag, order: j.order || order, ...(start ? { _start: start } : {}) };
    const stObj = { tag: pending.tag, order: pending.order, seed: j.seed, index: j.start_index || 0, ...(start ? { start } : {}) };
    await leaf.setViewState({ type: VIEW_TYPE, active: true, state: stObj });
    if (pending && leaf.view && typeof leaf.view.load === 'function') { const p = pending; pending = null; leaf.view.load(p, p.start_index || 0); }
    ws.revealLeaf?.(leaf);
    return leaf.view;
  }

  function openTagPicker({ itemId = null, noteTags = null } = {}) {
    const m = new TagPickerModal(app(), { itemId, noteTags });
    m.open();
    return m;
  }

  return {
    VIEW_TYPE,
    attach() {
      plugin.registerView?.(VIEW_TYPE, leaf => new PlayerView(leaf));
      plugin.addCommand?.({ id: 'video-playlist', name: '按标签连播视频…', callback: () => openTagPicker({}) });
    },
    partsFor: id => buildPlaylistFast({ tag:id.replace(/^bili-/, '').replace(/_p\d+$/, ''), order:'parts' }),
    openTagPicker, startPlaylist, TagPickerModal, PlayerView,
    clearCache() { catalogCache = null; },
  };
};
