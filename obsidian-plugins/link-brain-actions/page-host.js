// page-host.js — 1102：LWA 页面（目录 / 星标 / 问收藏 / Wiki / 回收站 / B 站挑选 / 每篇笔记的批注块）由插件自己执行，不再要 Dataview。
//
// md 里是一小段 ```lb-page 代码块（link_brain/catalog.py `_page_bootstrap()` 生成），块里写脚本名，可再带几行参数：
//
//     ```lb-page
//     catalog-page.js
//     ```
//     ```lb-page
//     annotate-view.js
//     itemId: "xhs-…"
//     notePath: "_archive/xiaohongshu/…/notes.json"
//     ```
//
// 这里做的事和 link_brain/assets/page-bootstrap.js（旧的 dataviewjs 引导）完全一样：找仓根 → 读（或复用已编译的）_archive/<脚本>
// → 给一个和 Dataview 一样的 `dv`（container / component / current() / page() / el() / paragraph() / __lbCodeVer）和 `app` → 跑脚本。
// 页面代码（lb-page-lib.js 和各 view）只用这几样，不用 Dataview 的查询 API，所以一行都不用改。
// 「找仓根 + 读 + 编译 + 按版本缓存」那段（lb-page-core）唯一源在 page-bootstrap.js，下面是逐字副本：
// python tools/sync_tokens.py 拷，tests/test_page_host.cjs 锁住两边一致。
//
// 和 Dataview 一样的重跑：库里任何一篇 .md 变了（2.5 秒防抖），可见的块清空容器再跑一遍（页面靠 lb-page-lib 的 reuseDom 原样挂回旧 DOM，不闪）；
// component.render() = 立刻重跑（lb-page-lib 的 deferIfHidden 用它）。块被 Obsidian 摘掉 / 插件卸载时 component 卸载，页面自己的 onUnload 收尾。
// 插件没启用（手机上，或用户关了它）时 Obsidian 把这块当普通代码显示一行脚本名，不报错。
'use strict';

// lb-page-core:begin
// 1202：从本页往上找第一个带 ._archive 或 _archive 的目录（优先走 adapter.exists，兼容点号隐藏布局）；
// 返回 {root, archiveDir, trashDir, layout}。
async function lbFindRoot(app, folder) {
  const ad = app && app.vault && app.vault.adapter;
  const has = async p => {
    if (ad && typeof ad.exists === "function") { try { if (await ad.exists(p)) return true; } catch {} }
    try { return !!app.vault.getAbstractFileByPath(p); } catch { return false; }
  };
  let cur = folder || "";
  for (;;) {
    const pre = cur ? cur + "/" : "";
    const hasHid = await has(pre + "._archive");
    const hasVis = await has(pre + "_archive");
    if (hasHid || hasVis) {
      const layout = hasHid && hasVis ? "conflict" : (hasHid ? "hidden" : "visible");
      const archiveDir = hasHid && !hasVis ? "._archive" : "_archive";
      const trashDir = hasHid && !hasVis ? "._trash" : "_trash";
      return { root: cur, archiveDir, trashDir, layout };
    }
    if (!cur) return { root: "", archiveDir: "_archive", trashDir: "_trash", layout: "visible" };
    cur = cur.includes("/") ? cur.slice(0, cur.lastIndexOf("/")) : "";
  }
}
function lbRebaseArc(rel, archiveDir, trashDir) {
  const s = String(rel || "").replace(/\\/g, "/");
  if (!s) return s;
  const i = s.indexOf("/"), head = i < 0 ? s : s.slice(0, i), tail = i < 0 ? "" : s.slice(i);
  if (head === "_archive" || head === "._archive") return archiveDir + tail;
  if (head === "_trash" || head === "._trash") return trashDir + tail;
  return s;
}
// 找仓根与当前归档目录 → 读（或复用已编译的）<archiveDir>/<script> → 编译成 AsyncFunction(dv, app, ...names)。
// 返回 {root, archiveDir, trashDir, layout, file, ver, run, error}：同一文件同一版本（mtime:size）同一组参数名只编译一次。
// known（可选）：调用方已经找好的 lbFindRoot 结果（插件 page-host 按目录记着，不必每次重跑都再问几遍盘）；不给就现找。
async function lbLoadPage(app, folder, script, names, known) {
  const loc = known || await lbFindRoot(app, folder);
  const { root, archiveDir, trashDir, layout } = loc;
  const file = (root ? root + "/" : "") + archiveDir + "/" + script;
  let stat = null;
  try { if (app?.vault?.adapter?.stat) stat = await app.vault.adapter.stat(file); } catch {}
  if (!stat) { try { stat = app.vault.getAbstractFileByPath(file)?.stat || null; } catch {} }
  const ver = stat && stat.mtime ? stat.mtime + ":" + stat.size : "";
  const params = ["dv", "app"].concat(names || []);
  const key = file + "|" + params.join(",");
  const cache = (globalThis.__lbPageCode = globalThis.__lbPageCode || {});
  if (ver && cache[key] && cache[key].ver === ver) return { root, archiveDir, trashDir, layout, file, ver, run: cache[key].fn, error: null };
  try {
    const code = await app.vault.adapter.read(file);
    // 脚本里有顶层 await / return，必须用 AsyncFunction 构造。末尾的 sourceURL 给这段匿名代码一个名字：
    // 报错堆栈和 CPU profile 里能认出是哪张页的脚本（issue 2 量「时间花在谁身上」要按脚本归类）
    const fn = new (Object.getPrototypeOf(async function () {}).constructor)(...params, code + "\n//# sourceURL=lb-page/" + script);
    if (ver) cache[key] = { ver, fn };
    return { root, archiveDir, trashDir, layout, file, ver, run: fn, error: null };
  } catch (e) { return { root, archiveDir, trashDir, layout, file, ver, run: null, error: e }; }
}
// lb-page-core:end

const LANG = 'lb-page';
const RERUN_MS = 2500;   // 和 Dataview 默认的刷新间隔一样
const SCRIPT_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]*\.js$/;   // 只认 _archive 下的一个文件名：不许带路径、不许 ..
const KEY_RE = /^([A-Za-z_$][A-Za-z0-9_$]*)\s*:\s*(.*)$/;
const RESERVED = new Set(['dv', 'app', 'script', 'arguments', 'eval']);
// 一开头就要整份目录数据的页面脚本（issue 2）：读页面脚本的同时先把 catalog-data.json 读起来（plugin.catalogPrefetch），两件事并行
const DATA_SCRIPTS = new Set(['catalog-page.js', 'starred-page.js', 'chat-page.js']);
const DATA_FILE = 'catalog-data.json';

// 块内容 → {script, params, error}。第一行不带冒号的是脚本名（也可写 `script: x.js`）；其余 `名字: 值` 是参数，值按 JSON 解析，解析不了当字符串。
// 以 Path 结尾的参数是仓根相对路径，运行时补上仓根前缀（批注块的 notePath；和旧引导里的 lbPath 一样）。
function parseBlock(source) {
  const out = { script: '', params: {}, error: '' };
  for (const raw of String(source == null ? '' : source).split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#') || line.startsWith('//')) continue;
    const m = KEY_RE.exec(line);
    if (!m) { if (!out.script) { out.script = line; continue; } out.error = '看不懂这一行：' + line; break; }
    let value = m[2].trim();
    try { value = JSON.parse(value); } catch { /* 不是 JSON：当字符串 */ }
    if (m[1] === 'script') { out.script = String(value); continue; }
    if (RESERVED.has(m[1])) { out.error = '参数名不能用 ' + m[1]; break; }
    out.params[m[1]] = value;
  }
  if (!out.error && !out.script) out.error = '没写要跑哪个页面脚本';
  else if (!out.error && !SCRIPT_RE.test(out.script)) out.error = '页面脚本名不对：' + out.script;
  return out;
}

function folderOf(p) { const s = String(p || ''); return s.includes('/') ? s.slice(0, s.lastIndexOf('/')) : ''; }

module.exports = function pageHost(obsidian, plugin) {
  const app = plugin.app;
  const live = new Set();   // 正在显示的块（插件卸载时逐个卸掉）
  let attached = false;
  // 启动时间线（issue 2）：每个页面脚本第一次「开始处理 / 脚本就绪 / 跑完」各记一个点（之后的重跑不再记）
  const mark = name => { try { if (plugin && typeof plugin.bootMarkOnce === 'function') plugin.bootMarkOnce(name); } catch {} };

  // 仓根只找一次（issue 2）：lbFindRoot 每层目录要问两次盘（._archive / _archive），以前每个块每次重跑都从头找一遍
  //（笔记在 Web/Xiaohongshu 下 = 6 次，每 2.5 秒的重跑、每开一篇笔记都来一遍）。按「页面所在目录」记住结果；
  // 插件认出的布局（仓根 / 归档目录名）一变就全部作废；用记住的位置读不到页面脚本时（库被挪动、在 Obsidian 外面换了布局）作废重找一次。
  const locMemo = new Map();
  let locMemoSig = null;
  const locSig = () => [plugin && plugin.lbRoot, plugin && plugin.archiveDir, plugin && plugin.trashDir, plugin && plugin.archiveLayout].join('|');
  async function locate(folder, { fresh = false } = {}) {
    const sig = locSig();
    if (sig !== locMemoSig) { locMemo.clear(); locMemoSig = sig; }
    const hit = fresh ? null : locMemo.get(folder);
    if (hit) return { loc: hit, memo: true };
    const loc = await lbFindRoot(app, folder);
    if (locSig() === sig) locMemo.set(folder, loc);
    return { loc, memo: false };
  }
  const sameLoc = (a, b) => !!a && !!b && a.root === b.root && a.archiveDir === b.archiveDir && a.trashDir === b.trashDir && a.layout === b.layout;
  // 目录数据先读起来：只在这张页一开头就要它、插件又提供了这条路时（手机上插件不接管数据，页面自己读）
  function prefetchData(script, loc) {
    if (!DATA_SCRIPTS.has(script) || !plugin || typeof plugin.catalogPrefetch !== 'function') return;
    try { plugin.catalogPrefetch({ file: (loc.root ? loc.root + '/' : '') + loc.archiveDir + '/' + DATA_FILE, script }); } catch {}
  }

  // 页面出错时的提示框：只占这一块，不往外抛（Obsidian 渲染这一段的其余内容照常）
  function failBox(el, text) {
    try {
      const doc = el.ownerDocument || document;
      const box = doc.createElement('div');
      box.className = 'lb-page-fail';
      box.textContent = text;
      el.appendChild(box);
      return box;
    } catch { return null; }
  }

  // 和 Dataview 的 dv 一样大小的那几样（页面只用这些）
  function makeDv(el, child, sourcePath) {
    const folder = folderOf(sourcePath);
    const name = String(sourcePath || '').split('/').pop() || '';
    const dv = {
      container: el,
      component: child,
      current: () => ({ file: { path: sourcePath || '', folder, name } }),
      page(p) {
        try { const fm = app.metadataCache?.getCache?.(p)?.frontmatter; return fm ? Object.assign({}, fm, { file: { path: p } }) : null; } catch { return null; }
      },
      // 字符串按 Markdown 渲染（和 Dataview 一样；只给兜底提示用，页面正文走插件的 renderMarkdownScoped）
      el(tag, text, attrs) {
        const doc = el.ownerDocument || document;
        const node = doc.createElement(tag || 'div');
        if (attrs && attrs.cls) node.className = [].concat(attrs.cls).join(' ');
        const md = typeof plugin.neutralizeMarkdown === 'function' ? plugin.neutralizeMarkdown(String(text == null ? '' : text)) : String(text == null ? '' : text);
        const MR = obsidian && obsidian.MarkdownRenderer;
        try {
          if (MR && typeof MR.render === 'function') MR.render(app, md, node, sourcePath || '', child);
          else if (MR && typeof MR.renderMarkdown === 'function') MR.renderMarkdown(md, node, sourcePath || '', child);
          else node.textContent = md;
        } catch { node.textContent = md; }
        el.appendChild(node);
        return node;
      },
      paragraph(text, attrs) { return dv.el('p', text, attrs); },
      header(level, text, attrs) { return dv.el('h' + (Number(level) || 1), text, attrs); },
      span(text, attrs) { return dv.el('span', text, attrs); },
    };
    return dv;
  }

  function clear(el) { if (typeof el.empty === 'function') el.empty(); else el.innerHTML = ''; }

  // 跑一次：读脚本 → 跑；读不到 / 跑出错都只在这一块里说一句（entry.lastError 记下原因，测试 / 诊断读它）
  // env：额外传给脚本的名字（只给测试外壳注入假时钟等，块里写的参数都是 JSON）
  // requireLive（1217）：checkCode 发起的那一轮要求容器在文档里，读完脚本时已被摘掉就不跑（只管这一轮，不影响排在后面的普通重跑）
  async function runOnce(entry, block, el, child, sourcePath, env, { requireLive = false } = {}) {
    if (plugin && plugin._readyPromise) {
      try { await plugin._readyPromise; } catch {}
    }
    if (entry.alive === false) return false;
    const names = Object.keys(block.params);
    const envNames = Object.keys(env || {}).filter(k => !RESERVED.has(k) && !(k in block.params));
    mark('page:block:' + block.script);
    const folder = folderOf(sourcePath);
    let found = await locate(folder);
    prefetchData(block.script, found.loc);
    let page = await lbLoadPage(app, folder, block.script, names.concat(envNames), found.loc);
    if (!page.run && found.memo) {
      // 记住的位置读不到脚本：重找一次；位置真变了才再读（没变就是脚本本来就不在，照原样报）
      const again = await locate(folder, { fresh: true });
      if (!sameLoc(again.loc, found.loc)) { found = again; prefetchData(block.script, found.loc); page = await lbLoadPage(app, folder, block.script, names.concat(envNames), found.loc); }
    }
    mark('page:loaded:' + block.script);
    entry.file = page.file;   // 1217：这一块用的是哪份脚本（checkCode 比对版本）；版本等跑成功了才记（GPT 审查 #2：失败要能重试）
    if (entry.alive === false) return false;   // 读脚本期间这一块被卸载了：不再跑（GPT 审查 #7）
    if (requireLive && !el.isConnected) return false;   // 读脚本期间容器被摘掉了：不跑（失败记录、版本都不动，下次检查照样重试）
    if (!page.run) {
      const why = page.error && (page.error.message || String(page.error)) || '没找到';
      entry.lastError = page.error || new Error(why);
      failBox(el, '页面脚本没读到（' + why + '）：点右上「…」→ 刷新目录');
      return false;
    }
    const prefix = p => {
      const rebased = lbRebaseArc(p, page.archiveDir, page.trashDir);
      return page.root ? page.root + '/' + rebased : rebased;
    };
    const values = names.map(k => (/Path$/.test(k) && typeof block.params[k] === 'string' ? prefix(block.params[k]) : block.params[k]))
      .concat(envNames.map(k => env[k]));
    const dv = makeDv(el, child, sourcePath);
    dv.__lbCodeVer = page.ver;
    dv.__lbRoot = page.root;
    dv.__lbArchiveDir = page.archiveDir;
    dv.__lbTrashDir = page.trashDir;
    dv.__lbLayout = page.layout;
    // 这张页要整份目录数据时，跑完告诉插件「页面库这次有没有经 catalogRead 来取」（下次启动要不要为它预取看这个）
    const dataPage = DATA_SCRIPTS.has(block.script) && plugin && typeof plugin.catalogNotePage === 'function';
    const calledBefore = dataPage ? (plugin._catalogReadCalls || 0) : 0;
    const hadData = dataPage ? !!(plugin.catalogCache && plugin.catalogCache.data) : false;
    try {
      await page.run(dv, app, ...values);
      mark('page:ran:' + block.script);
      if (dataPage) { try { plugin.catalogNotePage({ script: block.script, calledBefore, hadData }); } catch {} }
      entry.ver = page.ver; entry.lastError = null;   // 1217（GPT 三审 #1）：跑成功才清失败记录、推进版本；中途退出保留原状态
      return true;
    } catch (e) {
      entry.lastError = e;
      console.error('[lb] 页面 ' + block.script + ' 出错', e);
      failBox(el, '页面出错了（' + (e && e.message || e) + '）：点右上「…」→ 刷新目录 后再打开；还不行到设置页「修复」里复制报错');
      return false;
    }
  }

  // 返回这一块的 entry {child, el, script, sourcePath, rerun, lastError}（块写错 / 没有 MarkdownRenderChild 时 null）
  async function processBlock(source, el, ctx, opts = {}) {
    const block = parseBlock(source);
    const sourcePath = (ctx && ctx.sourcePath) || '';
    if (block.error) { failBox(el, 'LWA 页面块写错了：' + block.error); return null; }
    const Child = obsidian && obsidian.MarkdownRenderChild;
    const child = Child ? new Child(el) : null;
    if (!child) { failBox(el, '这个 Obsidian 版本没有 MarkdownRenderChild，页面显示不了'); return null; }
    let alive = true, running = null, again = false, timer = null;
    const entry = { child, el, script: block.script, sourcePath, lastError: null, alive: true };
    // 重跑：和 Dataview 一样先清空容器再跑；跑着的时候又要重跑 → 跑完再来一次（不叠两份）
    const rerun = async ({ requireLive = false } = {}) => {
      if (!alive) return;
      if (running) { again = true; return running; }
      running = (async () => {
        let live1 = requireLive;
        do {
          again = false;
          const need = live1; live1 = false;
          if (need && !el.isConnected) continue;   // checkCode 那一轮：容器不在文档里就不清空、不跑
          clear(el);
          await runOnce(entry, block, el, child, sourcePath, opts.env, { requireLive: need });
        } while (again && alive);
      })().finally(() => {
        running = null;
        // 1217：检查时这一块正忙（记了 pendingCheck）→ 跑完只补查它自己（GPT 四审 #1：补查全部会给别的忙块再记 pendingCheck，两个持续失败的块互相触发、无限重试）
        if (entry.pendingCheck && alive) { entry.pendingCheck = false; recheckSoon(entry); }
      });
      return running;
    };
    entry.rerun = rerun;
    entry.busy = () => running;   // checkCode 用：正在跑的那次（首次渲染 / 数据刷新）先等它跑完再比版本（GPT 复审 #2）
    child.render = rerun;
    child.register(() => { alive = false; entry.alive = false; if (timer) clearTimeout(timer); timer = null; live.delete(entry); });
    // 库里的 .md 变了（同步写笔记、批注落盘、目录重建）→ 2.5 秒后重跑看得见的这一块（Dataview 也是这样）
    const schedule = file => {
      // issue 2：Obsidian 开库时给库里每个文件各发一次 create（几万个文件就是几万次）——那不是「库里有东西变了」，布局就绪之前的一律不理
      if (app.workspace && app.workspace.layoutReady === false) return;
      const fp = String(file && file.path || '');
      if (!alive || !file || !/\.md$/i.test(fp)) return;
      if (/(?:^|\/)PersonalWiki\//i.test(fp) && block.script !== 'wiki-view.js') return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => { timer = null; if (alive && el.isConnected) rerun().catch(e => console.error('[lb] 页面重跑失败', e)); }, RERUN_MS);
    };
    if (app.vault && typeof app.vault.on === 'function') for (const ev of ['modify', 'create', 'delete', 'rename']) child.registerEvent(app.vault.on(ev, schedule));
    if (app.workspace && typeof app.workspace.on === 'function') child.registerEvent(app.workspace.on('link-brain:refresh-pages', () => { if (alive && el.isConnected) rerun().catch(() => {}); }));
    if (ctx && typeof ctx.addChild === 'function') ctx.addChild(child); else if (typeof child.load === 'function') child.load();
    live.add(entry);
    try { await rerun(); } catch (e) { entry.lastError = e; console.error('[lb] 页面没画上', e); failBox(el, '页面没画上：' + (e && e.message || e)); }
    return entry;
  }

  // 1217 实机：脚本在隐藏的 ._archive 里，Obsidian 不为它发 modify 事件——部署新脚本后看得见的页面不会重跑，
  // 一直是旧代码画的卡片配新样式（丝带变白椭圆、Esc 被另一份新实例的监听顶掉）。窗口重新拿到焦点 / 换标签页时
  // 比一次脚本版本（mtime:size），变了就重跑那一块（新代码 reuseDom 发现 codeVer 不同会拆掉旧页重画，见 1020）。
  // 1217（GPT 三审后改简单）：检查不等任何重跑——正在跑的块记 pendingCheck、跑完自己补查；检查发起的重跑也不等（一个卡住的页不拖住别的页）
  let checking = null, recheck = false;
  const statVer = async file => {
    let st = null;
    try { if (app.vault && app.vault.adapter && typeof app.vault.adapter.stat === 'function') st = await app.vault.adapter.stat(file); } catch {}
    return st && st.mtime ? st.mtime + ':' + st.size : '';
  };
  // 查一块：要不要用磁盘上的新版本重跑。self=true 是它自己跑完后的补查（这时只看它自己，不给别的块记 pendingCheck）
  // base：这一轮开始时这块的成功版本（全局检查一开头记下）。取到的版本号要是在那之后这块又成功跑过一次（ver 变了），
  // 这个版本号就可能比它最近一次成功还旧——作废，改为单独给它补查一次（重新 stat）。GPT 五审 #1 #2：共享 seen 缓存 / 第二次 stat 的重复跑
  const recheckSoon = entry => setTimeout(() => { checkOne(entry, new Map(), { self: true }).catch(() => {}); }, 0);
  async function checkOne(entry, seen, { self = false, base } = {}) {
    if (!entry.alive || !(entry.el && entry.el.isConnected)) return;
    if (entry.busy && entry.busy()) { if (!self) entry.pendingCheck = true; return; }   // 先看忙不忙，再看有没有 file（GPT 四审 #2：首次加载读脚本时 file 还没有，不能就此丢掉这次检查）
    if (!entry.file) return;
    const before = self ? entry.ver : base;   // GPT 六审 #1：全局检查时 base 可能就是 undefined（这块还没成功跑过），不能当成「没传」
    let v = seen.get(entry.file);
    if (v === undefined) { v = await statVer(entry.file); seen.set(entry.file, v); }
    if (entry.busy && entry.busy()) { if (!self) entry.pendingCheck = true; return; }   // stat 期间普通重跑插进来、还在跑
    if (entry.ver !== before) { recheckSoon(entry); return; }   // 这一轮开始后它又成功跑过：手上的版本号可能过时，作废、单独补查
    // 跳过：拿不到版本；版本没变且上次跑成功了（同一版本上次失败 → 照样重试）；期间被卸载 / 摘掉
    if (!v || (v === entry.ver && !entry.lastError) || !entry.alive || !(entry.el && entry.el.isConnected)) return;
    if (entry.busy && entry.busy()) { if (!self) entry.pendingCheck = true; return; }
    entry.rerun({ requireLive: true }).catch(e => console.error('[lb] 换新脚本重跑失败', e));   // 不等：一个卡住的页不拖住别的页
  }
  // 1217（GPT 三审后改简单）：检查不等任何重跑——正在跑的块记 pendingCheck、跑完自己补查；检查发起的重跑也不等
  async function checkCode() {
    if (checking) { recheck = true; return checking; }   // 检查进行中又被触发（可能刚部署）：这一轮完了再补查一轮
    checking = (async () => {
      do {
        recheck = false;
        const seen = new Map();
        const list = [...live], bases = new Map(list.map(e => [e, e.ver]));
        for (const entry of list) await checkOne(entry, seen, { base: bases.get(entry) });
      } while (recheck);
    })().finally(() => { checking = null; });
    return checking;
  }
  // 测试 / 诊断：等所有块手上的那次跑完
  async function idle() {
    const busyNow = () => [...live].map(e => e.busy && e.busy()).filter(Boolean);
    for (let i = 0; i < 20; i++) { const b = busyNow(); if (!b.length) return; await Promise.allSettled(b); }
    if (busyNow().length) throw new Error('idle：20 轮后还有块在跑');
  }

  return {
    LANG,
    live,
    checkCode,
    idle,
    process: processBlock,
    attach() {
      if (attached || typeof plugin.registerMarkdownCodeBlockProcessor !== 'function') return false;
      const kick = () => { checkCode().catch(() => {}); };
      try { if (typeof plugin.registerDomEvent === 'function' && typeof window !== 'undefined') plugin.registerDomEvent(window, 'focus', kick); } catch {}
      try { if (typeof plugin.registerEvent === 'function' && app.workspace && typeof app.workspace.on === 'function') plugin.registerEvent(app.workspace.on('active-leaf-change', kick)); } catch {}
      plugin.registerMarkdownCodeBlockProcessor(LANG, (source, el, ctx) => processBlock(source, el, ctx).catch(e => { console.error('[lb] lb-page 块出错', e); failBox(el, '页面没画上：' + (e && e.message || e)); }));
      attached = true;
      return true;
    },
    // 插件卸载：已画出来的块逐个卸掉（页面的 onUnload 摘 host、停监听 / 定时器）
    detach() {
      for (const entry of [...live]) { try { entry.child.unload(); } catch {} }
      live.clear();
    },
    // 空闲预热（issue 2，plugin.prewarmCatalog）：把一张页的脚本先读好、编译好，放进和真打开时同一份按版本的缓存；不画任何东西
    async prewarm(folder, script) {
      if (!SCRIPT_RE.test(String(script || ''))) return false;
      const found = await locate(String(folder || ''));
      const page = await lbLoadPage(app, String(folder || ''), script, [], found.loc);
      return !!page.run;
    },
    // 别处（重建目录之后、设置里换了东西）要页面立刻重跑：和 Dataview 的 refresh-views 一样
    refreshAll() { for (const entry of [...live]) { try { if (entry.el.isConnected) entry.rerun(); } catch {} } },
  };
};
module.exports.parseBlock = parseBlock;
module.exports.lbFindRoot = lbFindRoot;
module.exports.lbLoadPage = lbLoadPage;
module.exports.LANG = LANG;
module.exports.RERUN_MS = RERUN_MS;
