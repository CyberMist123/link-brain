// agent-view.js — 1202：机读版（derived/agent.md）只读自定义视图标签页（BRIEF §1.3）。
// 两种布局（_archive / ._archive）统一用同一套 ItemView：
// - 用 MarkdownRenderer 渲染只读阅读态，文字可选中可复制；
// - 标签标题为「<笔记标题> · 机读版」，支持同时开多个、重启 Obsidian 经 getState/setState 恢复；
// - 绝不对隐藏路径调 openLinkText，文件不存在时给友好提示、不创建空文件。
'use strict';

const archiveLayout = require('./archive-layout.js');
const hiddenMedia = require('./hidden-media.js');

const VIEW_TYPE = 'link-brain-agent-view';
const AGENT_SUFFIX_RE = /\/derived\/agent\.md$/i;

// 1220 作者：一个复制 md 文件本身（能直接贴进微信 / AI 对话框当附件），一个复制文字；图标要能分清、不要边框、不要一排长字
const svg = d => `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
const COPY_ICONS = {
  file: svg('<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zm0 0v5h5M8.5 17v-4.5l2 2.3 2-2.3V17m3-4.5V17m-1.3-1.3 1.3 1.3 1.3-1.3"/>'),
  text: svg('<path d="M5 7V5h14v2M12 5v14m-3 0h6"/>'),
  save: svg('<path d="M12 4v11m-4.5-4.5L12 15l4.5-4.5M5 20h14"/>'),
};

// Markdown → 能直接贴进聊天框的纯文字：去掉语法符号，字和链接文字都留
function mdToText(md) {
  return String(md || '').replace(/\r\n/g, '\n')
    .replace(/^---\n[\s\S]*?\n---\n+/, '')
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/!\[\[[^\]]*\]\]|!\[[^\]]*\]\([^)]*\)/g, '')
    .replace(/\[\[([^\]|]+)\|([^\]]+)\]\]/g, '$2').replace(/\[\[([^\]]+)\]\]/g, '$1')
    .replace(/\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)/g, '$1')
    .replace(/^\s*(?:```|~~~).*$/gm, '')
    .replace(/^\s{0,3}#{1,6}\s+/gm, '').replace(/^\s{0,3}(?:>\s?)+/gm, '')
    .replace(/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/gm, '')
    .replace(/\*\*([^*\n]+)\*\*/g, '$1').replace(/==([^=\n]+)==/g, '$1').replace(/~~([^~\n]+)~~/g, '$1').replace(/`([^`\n]+)`/g, '$1')
    .replace(/<\/?[a-z][^>\n]*>/gi, '')
    .replace(/[ \t]+$/gm, '').replace(/\n{3,}/g, '\n\n').trim();
}

function stripLinkDecor(raw) {
  let s = String(raw || '').trim();
  if (!s) return '';
  // 去掉 [[...]] 外壳、别名 |...、锚点 #...、查询参数 ?...
  if (s.startsWith('[[') && s.endsWith(']]')) s = s.slice(2, -2).trim();
  const pipe = s.indexOf('|');
  if (pipe >= 0) s = s.slice(0, pipe).trim();
  const hash = s.indexOf('#');
  if (hash >= 0) s = s.slice(0, hash).trim();
  const q = s.indexOf('?');
  if (q >= 0) s = s.slice(0, q).trim();
  try { s = decodeURIComponent(s); } catch {}
  return s.replace(/\\/g, '/').replace(/^\/+/, '');
}

function isAgentPath(raw) {
  const clean = stripLinkDecor(raw);
  return !!clean && AGENT_SUFFIX_RE.test(clean);
}

// 规范化成库相对路径（带 lbRoot 并 rebase 到当前归档目录名）；非法/越界路径返回 null。
function resolveAgentPath(plugin, rawPath, { raw = false } = {}) {
  let clean = stripLinkDecor(rawPath);
  if (!clean || !AGENT_SUFFIX_RE.test(clean)) return null;
  // 处理以 ../ 开头的相对路径或完整 URL
  const extracted = archiveLayout.extractArchiveRel(clean);
  if (extracted) {
    clean = extracted.rel;
  } else {
    const segs = clean.split('/');
    if (segs.some(s => !s || s === '.' || s === '..')) return null;
  }
  const root = String(plugin?.lbRoot || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
  let rel = clean;
  if (root && rel.startsWith(root + '/')) rel = rel.slice(root.length + 1);
  const rebased = typeof plugin?.rebaseArchivePath === 'function'
    ? plugin.rebaseArchivePath(rel)
    : archiveLayout.rebaseArchivePath(rel, plugin?.archiveDir, plugin?.trashDir);
  if (!AGENT_SUFFIX_RE.test(rebased)) return null;
  const info = archiveLayout.extractArchiveRel(rebased);
  if (!info || !info.source || !info.sourceId) return null;
  if (raw && root && clean.startsWith(root + '/')) return root + '/' + rebased;
  return root ? root + '/' + rebased : rebased;
}

function extractTitleFromMarkdown(md, fallback = '', relPath = '') {
  const given = String(fallback || '').trim();
  if (given) return given;
  const text = String(md || '');
  // 1. YAML frontmatter title:
  const fm = /^---\r?\n([\s\S]*?)\r?\n---/.exec(text);
  if (fm) {
    const m = /^title\s*:\s*(.+)$/m.exec(fm[1]);
    if (m) {
      const t = m[1].trim().replace(/^["']|["']$/g, '').trim();
      if (t) return t;
    }
  }
  // 2. 第一行 # 标题
  const h1 = /^#\s+(.+)$/m.exec(text);
  if (h1 && h1[1].trim()) return h1[1].trim();
  // 3. 退回来源 id
  const info = archiveLayout.extractArchiveRel(relPath);
  return (info && info.sourceId) || '';
}

function noteTitleFromDom(el, plugin) {
  try {
    const direct = el?.getAttribute?.('data-lb-title');
    if (direct && direct.trim()) return direct.trim();
    const leafEl = el?.closest?.('.workspace-leaf-content') || el?.closest?.('.view-content');
    const h = leafEl?.querySelector?.('.lb-note-title');
    if (h && h.textContent && h.textContent.trim()) return h.textContent.trim();
    const af = plugin?.app?.workspace?.getActiveFile?.();
    if (af) {
      const fm = plugin?.app?.metadataCache?.getFileCache?.(af)?.frontmatter;
      if (fm && typeof fm.title === 'string' && fm.title.trim()) return fm.title.trim();
      if (af.basename) return af.basename;
    }
  } catch {}
  return '';
}

module.exports = function createAgentView(obsidian, plugin, deps = {}) {
  const BaseItemView = (obsidian && obsidian.ItemView) || class FakeItemView {
    constructor(leaf) { this.leaf = leaf; this.contentEl = null; }
  };
  const app = () => plugin.app;

  class AgentView extends BaseItemView {
    constructor(leaf) {
      super(leaf);
      this.st = { path: '', title: '', itemId: '', backPath: '' };
      this._renderDispose = null;
      this._renderSeq = 0;
      this._rootEl = null;
    }
    getViewType() { return VIEW_TYPE; }
    getDisplayText() { return this.st.title ? `${this.st.title} · 机读版` : '机读版'; }
    getIcon() { return 'file-text'; }
    getState() { return { path: this.st.path || '', title: this.st.title || '', itemId: this.st.itemId || '', backPath: this.st.backPath || '' }; }
    async setState(state, result) {
      const s = state && typeof state === 'object' ? state : {};
      this.st = {
        path: String(s.path || ''),
        title: String(s.title || ''),
        itemId: String(s.itemId || ''),
        backPath: String(s.backPath || ''),
      };
      try { this.leaf?.updateHeader?.(); } catch {}
      await this.render();
      return super.setState ? super.setState(state, result) : undefined;
    }
    _disposeRender() {
      if (this._renderDispose) {
        try { this._renderDispose(); } catch {}
        this._renderDispose = null;
      }
    }
    _ensureRoot() {
      if (this._rootEl && this._rootEl.parentNode === this.contentEl) return this._rootEl;
      if (!this.contentEl) return null;
      this.contentEl.empty?.();
      if (!this.contentEl.empty) this.contentEl.textContent = '';
      if (this.contentEl.style) this.contentEl.style.userSelect = 'text';
      const D = this.contentEl.ownerDocument || (typeof document !== 'undefined' ? document : null);
      const box = typeof this.contentEl.createDiv === 'function'
        ? this.contentEl.createDiv({ cls: 'markdown-preview-view markdown-rendered lb-agent-view' })
        : (D ? D.createElement('div') : null);
      if (box && box.parentNode !== this.contentEl) {
        box.className = 'markdown-preview-view markdown-rendered lb-agent-view';
        this.contentEl.appendChild(box);
      }
      if (box && box.style) box.style.userSelect = 'text';
      this._rootEl = box;
      return box;
    }
    async onOpen() {
      this._ensureRoot();
      if (this.st.path) await this.render();
    }
    async onClose() {
      this._renderSeq++;
      this._disposeRender();
      this._rootEl = null;
    }
    _paintEmpty(box, msg, pathText = '') {
      const D = box.ownerDocument || (typeof document !== 'undefined' ? document : null);
      if (!D) return;
      const card = D.createElement('div');
      card.className = 'lb-agent-empty';
      const p = D.createElement('p');
      p.textContent = msg;
      card.appendChild(p);
      if (pathText) {
        const sub = D.createElement('div');
        sub.className = 'lb-agent-path';
        sub.textContent = pathText;
        card.appendChild(sub);
      }
      box.appendChild(card);
    }
    async render() {
      const seq = ++this._renderSeq;
      this._disposeRender();
      const box = this._ensureRoot();
      if (!box) return false;
      box.empty?.();
      if (!box.empty) box.textContent = '';

      if (plugin._readyPromise) {
        try { await plugin._readyPromise; } catch {}
      }
      if (seq !== this._renderSeq) return false;

      const fullPath = resolveAgentPath(plugin, this.st.path);
      if (!fullPath) {
        this._paintEmpty(box, '找不到有效的机读版路径（只支持打开归档对象里的 derived/agent.md）。', this.st.path);
        return false;
      }
      // 同步规范化后的路径，便于重启恢复
      this.st.path = fullPath;

      const adapter = app()?.vault?.adapter;
      if (!adapter || typeof adapter.read !== 'function') {
        this._paintEmpty(box, '当前环境暂时读不到归档文件。', fullPath);
        return false;
      }
      let exists = true;
      if (typeof adapter.exists === 'function') {
        try { exists = await adapter.exists(fullPath); } catch { exists = false; }
      }
      if (seq !== this._renderSeq) return false;
      if (!exists) {
        this._paintEmpty(box, '找不到这份机读版文件（可能尚未生成、已被删除，或归档尚未重建）。', fullPath);
        return false;
      }

      let md = '';
      try {
        md = String((await adapter.read(fullPath)) || '');
      } catch (e) {
        if (seq !== this._renderSeq) return false;
        this._paintEmpty(box, '机读版读取失败：' + ((e && e.message) || e), fullPath);
        return false;
      }
      if (seq !== this._renderSeq) return false;

      const resolvedTitle = extractTitleFromMarkdown(md, this.st.title, fullPath);
      if (resolvedTitle && resolvedTitle !== this.st.title) {
        this.st.title = resolvedTitle;
        try { this.leaf?.updateHeader?.(); } catch {}
      }

      const D = box.ownerDocument || (typeof document !== 'undefined' ? document : null);
      if (D) {
        const head = D.createElement('div');
        head.className = 'lb-agent-head';
        const left = D.createElement('div');
        left.className = 'lb-agent-head-left';
        const canHistBack = !!(this.leaf?.history?.backHistory?.length);
        if (canHistBack || this.st.backPath) {
          const backBtn = D.createElement('a');
          backBtn.className = 'lb-agent-back';
          backBtn.textContent = '← 返回';
          backBtn.setAttribute('href', '#');
          backBtn.addEventListener?.('click', ev => {
            ev?.preventDefault?.();
            ev?.stopPropagation?.();
            if (this.leaf?.history?.backHistory?.length && typeof this.leaf.history.back === 'function') {
              this.leaf.history.back();
            } else if (this.st.backPath) {
              if (typeof plugin.openVaultNote === 'function') plugin.openVaultNote(this.st.backPath, false).catch(() => {});
              else app()?.workspace?.openLinkText?.(this.st.backPath, '', false);
            }
          });
          left.appendChild(backBtn);
        }
        const badge = D.createElement('span');
        badge.className = 'lb-agent-badge';
        badge.textContent = '机读版';
        left.appendChild(badge);
        const action = (label, icon, run) => {
          const button = D.createElement('button');
          button.type = 'button';
          button.className = 'lb-agent-act';
          button.innerHTML = icon;
          button.setAttribute('aria-label', label);
          const name = D.createElement('span');
          name.textContent = label;
          button.appendChild(name);
          button.onclick = async () => {
            try { await run(); }
            catch (e) { plugin.notify?.(label + '失败：' + e.message, { kind: 'error' }); }
          };
          left.appendChild(button);
        };
        const fileName = (resolvedTitle || '机读版').replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').trim().slice(0, 80) + '.md';
        if (typeof plugin.copyTextAsFile === 'function' && !obsidian?.Platform?.isMobile) action('复制文件', COPY_ICONS.file, () => plugin.copyTextAsFile(fileName, md));
        action('复制文字', COPY_ICONS.text, async () => {
          await D.defaultView.navigator.clipboard.writeText(mdToText(md));
          plugin.notify?.('已复制纯文字');
        });
        action('导出', COPY_ICONS.save, () => {
          const link = D.createElement('a');
          link.download = fileName;
          link.href = URL.createObjectURL(new Blob([md], { type: 'text/markdown;charset=utf-8' }));
          link.click();
          setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        });
        const pathEl = D.createElement('span');
        pathEl.className = 'lb-agent-path';
        pathEl.textContent = fullPath;
        head.appendChild(left);
        head.appendChild(pathEl);
        box.appendChild(head);
      }

      const body = D ? D.createElement('div') : box;
      if (body !== box) {
        body.className = 'lb-agent-body markdown-preview-sizer';
        body.setAttribute('data-lb-readonly', 'true');
        box.appendChild(body);
      }

      try {
        if (typeof plugin.renderMarkdownScoped === 'function') {
          const handle = await plugin.renderMarkdownScoped(md, body, fullPath);
          if (seq !== this._renderSeq) { handle?.dispose?.(); return false; }
          this._renderDispose = handle?.dispose || null;
        } else if (obsidian?.MarkdownRenderer?.render) {
          const Comp = obsidian.Component;
          const comp = typeof Comp === 'function' ? new Comp() : null;
          try { comp?.load?.(); } catch {}
          await obsidian.MarkdownRenderer.render(app(), md, body, fullPath, comp || this);
          if (seq !== this._renderSeq) { try { comp?.unload?.(); } catch {} return false; }
          this._renderDispose = comp ? () => { try { comp.unload(); } catch {} } : null;
        } else {
          body.textContent = md;
        }
      } catch (e) {
        if (seq !== this._renderSeq) return false;
        this._paintEmpty(box, '机读版渲染失败：' + ((e && e.message) || e), fullPath);
        return false;
      }

      // 隐藏布局下机读版内如果含相对媒体链接也一并转 getResourcePath
      try { hiddenMedia.rewriteContainer(body, fullPath, adapter); } catch {}
      // 拦截机读版里的内部链接：可见笔记/附件照常打开，另一份 agent.md 走机读版视图，隐藏路径绝不调 openLinkText
      if (typeof body.addEventListener === 'function') {
        body.addEventListener('click', e => {
          const a = e?.target?.closest?.('a.internal-link, a.lb-agent-link');
          if (!a) return;
          const href = a.getAttribute('data-lb-agent') || a.getAttribute('data-href') || a.getAttribute('href') || '';
          if (!href) return;
          if (isAgentPath(href)) {
            e.preventDefault(); e.stopPropagation();
            openAgentView(href, { newTab: true }).catch(() => {});
            return;
          }
          const clean = stripLinkDecor(href);
          if (archiveLayout.isArchiveRel(clean)) {
            e.preventDefault(); e.stopPropagation();
            plugin.notify?.('这是归档内部路径，不在编辑器里直接打开', { kind: 'warn' });
            return;
          }
          if (a.classList?.contains('internal-link')) {
            e.preventDefault(); e.stopPropagation();
            if (typeof plugin.openVaultNote === 'function') plugin.openVaultNote(clean, !!(e.ctrlKey || e.metaKey)).catch(() => {});
            else app()?.workspace?.openLinkText?.(clean, fullPath, !!(e.ctrlKey || e.metaKey));
          }
        });
      }
      return true;
    }
  }

  async function openAgentView(rawPath, { title = '', itemId = '', backPath = '', newTab = true, forceNew = false } = {}) {
    if (plugin._readyPromise) {
      try { await plugin._readyPromise; } catch {}
    }
    const fullPath = resolveAgentPath(plugin, rawPath);
    if (!fullPath) {
      plugin.notify?.('找不到有效的机读版路径', { kind: 'warn' });
      return null;
    }
    const ws = app()?.workspace;
    if (!ws) return null;
    // 同一份机读版已经开着且没强求新开 → 直接切过去；不同的机读版各自开新标签页，支持同时开多个
    if (newTab && !forceNew && typeof ws.getLeavesOfType === 'function') {
      const existing = (ws.getLeavesOfType(VIEW_TYPE) || []).find(l => {
        const st = l?.view?.getState?.() || l?.getViewState?.()?.state;
        return st && resolveAgentPath(plugin, st.path) === fullPath;
      });
      if (existing) {
        if (title && existing.view?.st && !existing.view.st.title) {
          existing.view.st.title = String(title);
          try { existing.updateHeader?.(); } catch {}
        }
        try { ws.revealLeaf?.(existing); } catch {}
        return existing;
      }
    }
    const leaf = typeof ws.getLeaf === 'function' ? ws.getLeaf(newTab ? 'tab' : false) : null;
    if (!leaf || typeof leaf.setViewState !== 'function') return null;
    await leaf.setViewState({
      type: VIEW_TYPE,
      active: true,
      state: { path: fullPath, title: String(title || ''), itemId: String(itemId || ''), backPath: String(backPath || '') },
    }, { history: !newTab });
    try { ws.revealLeaf?.(leaf); } catch {}
    return leaf;
  }

  let unpatchOpenLink = null;
  let detached = false;

  function patchOpenLinkText() {
    const ws = app()?.workspace;
    if (!ws || typeof ws.openLinkText !== 'function') return () => {};
    const orig = ws.openLinkText;
    let live = true;
    const wrapped = function (linktext, sourcePath, newLeaf, openViewState, ...rest) {
      if (live) {
        const clean = stripLinkDecor(linktext);
        if (isAgentPath(clean)) {
          const title = noteTitleFromDom(null, plugin);
          return openAgentView(clean, { title, newTab: true });
        }
        // 绝不对隐藏目录（._archive / ._trash）调 openLinkText，防止 Obsidian 误建空文件
        const extracted = archiveLayout.extractArchiveRel(clean);
        if ((extracted && extracted.hidden) || clean.split('/').some(s => s === archiveLayout.DIRNAMES.hidden.archive || s === archiveLayout.DIRNAMES.hidden.trash)) {
          plugin.notify?.('隐藏归档文件请通过专用视图查看，不能直接用编辑标签打开', { kind: 'warn' });
          return Promise.resolve();
        }
      }
      return orig.call(this, linktext, sourcePath, newLeaf, openViewState, ...rest);
    };
    wrapped.lbOriginal = orig;
    ws.openLinkText = wrapped;
    return () => {
      live = false;
      if (ws.openLinkText === wrapped) ws.openLinkText = orig;
    };
  }

  function handleDocActivate(e) {
    if (detached) return;
    const target = e && e.target;
    const a = target && typeof target.closest === 'function' ? target.closest('a.lb-agent-link, a.internal-link') : null;
    if (!a) return;
    // 机读版视图内部的链接由 AgentView 自己接管
    if (a.closest && a.closest('.lb-agent-view')) return;
    const href = a.getAttribute('data-lb-agent') || a.getAttribute('data-href') || a.getAttribute('href') || '';
    if (!isAgentPath(href)) return;
    if (e.type === 'keydown' && e.key !== 'Enter' && e.key !== ' ') return;
    try { e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation?.(); } catch {}
    const title = noteTitleFromDom(a, plugin);
    const itemId = a.getAttribute('data-lb-item') || '';
    const backPath = app()?.workspace?.getActiveFile?.()?.path || '';
    const wantNewTab = !!(e.ctrlKey || e.metaKey || e.shiftKey);
    openAgentView(href, { title, itemId, backPath, newTab: wantNewTab, forceNew: !!(e.shiftKey) }).catch(err => {
      console.error('[lb] 机读版打不开', err);
      plugin.notify?.('机读版打不开：' + ((err && err.message) || err), { kind: 'error' });
    });
  }

  return {
    VIEW_TYPE,
    AgentView,
    openAgentView,
    isAgentPath,
    resolveAgentPath,
    extractTitleFromMarkdown,
    attach() {
      detached = false;
      if (typeof plugin.registerView === 'function' && typeof obsidian?.ItemView === 'function') {
        plugin.registerView(VIEW_TYPE, leaf => new AgentView(leaf));
      }
      unpatchOpenLink = patchOpenLinkText();
      const D = deps.document || (typeof document !== 'undefined' ? document : null);
      if (D && typeof D.addEventListener === 'function') {
        D.addEventListener('click', handleDocActivate, true);
        D.addEventListener('keydown', handleDocActivate, true);
        const removeDoc = () => {
          D.removeEventListener('click', handleDocActivate, true);
          D.removeEventListener('keydown', handleDocActivate, true);
        };
        if (typeof plugin.register === 'function') plugin.register(removeDoc);
        this._removeDoc = removeDoc;
      }
      return true;
    },
    detach() {
      detached = true;
      if (unpatchOpenLink) { try { unpatchOpenLink(); } catch {} unpatchOpenLink = null; }
      if (this._removeDoc) { try { this._removeDoc(); } catch {} this._removeDoc = null; }
    },
  };
};

module.exports.VIEW_TYPE = VIEW_TYPE;
module.exports.isAgentPath = isAgentPath;
module.exports.resolveAgentPath = resolveAgentPath;
module.exports.extractTitleFromMarkdown = extractTitleFromMarkdown;
module.exports.stripLinkDecor = stripLinkDecor;
module.exports.mdToText = mdToText;
