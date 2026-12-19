// 批次 D · L5 player-ui.js（F6-c 按标签连播）：TagPicker（--tags 列表、组字中不滤、回车发出的参数、ok:false 不关 + suggestions、本篇标签预选）；
// PlayerView（src = getResourcePath(lbPath(video))、第 i / N、ended→下一条、循环开 ended 不前进、error 1.5 秒后跳过并标「播不了」、
// 最后一条播完出结束块、第 1 条上一条不动、打开笔记不暂停、onClose 释放 src、恢复态点「继续」前不起 Python）。runPy 是假的。
'use strict';
const assert = require('node:assert/strict');
const path = require('path');
const { ROOT, makeDom, makeWorkspace, makeMetadataCache } = require('./_fakedom.cjs');
const { makeObsidian } = require('./_fakeobsidian.cjs');
const factory = require(path.join(ROOT, 'obsidian-plugins/link-brain-actions/player-ui.js'));
const tick = () => new Promise(r => setTimeout(r, 0));

const ITEMS = [1, 2, 3].map(i => ({ item_id: `xhs-${i}`, title: `T${i}`, author: 'A', note: `Web/Xiaohongshu/T${i}.md`, video: `_archive/x/${i}/v.mp4`, poster: `_archive/x/${i}/c.png`, duration_sec: 62 }));
const PLAY = { ok: true, tag: '健身', order: 'shuffle', seed: 7, start_index: 0, items: ITEMS, skipped: [], suggestions: [] };

function setup({ runPy } = {}) {
  const dom = makeDom(), D = dom.document;
  const obs = makeObsidian(D, {});
  const ws = makeWorkspace();
  const calls = [], timers = [], notices = [], cmds = {}, views = {};
  const note2 = { path: 'LB/Web/Xiaohongshu/T2.md' };
  const plugin = {
    lbPath: p => 'LB/' + p, settings: { media: { loop: false, playlistOrder: 'oldest' } }, saved: 0, saveSettings() { this.saved++; },
    app: { workspace: ws, metadataCache: makeMetadataCache({ [note2.path]: { tags: ['健身', '早餐'], link_brain: { item_id: 'xhs-2' } } }),
      vault: { adapter: { getResourcePath: p => 'app://res/' + p }, getMarkdownFiles: () => [note2], getAbstractFileByPath: p => ({ path: p }) } },
    notify(msg, opts) { notices.push({ msg, opts }); },
    registerView(t, f) { views[t] = f; }, addCommand(c) { cmds[c.id] = c; },
    runPy: async args => { calls.push(args); return { json: runPy ? runPy(args) : null }; },
  };
  const ui = factory(obs, plugin, { setTimeout: (fn, ms) => timers.push({ fn, ms }) });
  ui.attach();
  // getLeaf 给一个能装 ItemView 的叶子
  ws.getLeaf = kind => {
    const leaf = { kind, async setViewState(s) { leaf.vs = s; if (!leaf.view || leaf.view.getViewType() !== s.type) { leaf.view = views[s.type](leaf); if (leaf.view.containerEl && !leaf.view.containerEl.parentNode) D.body.appendChild(leaf.view.containerEl); await leaf.view.onOpen(); } await leaf.view.setState(s.state, {}); },
      async openFile(f) { leaf.opened = f; } };
    ws.leaves.push(leaf); ws.gotLeaves.push(kind);
    return leaf;
  };
  return { D, obs, ws, plugin, ui, calls, timers, notices, cmds, views };
}
const fire = (el, type) => { for (const fn of [...((el.listeners && el.listeners[type]) || [])]) fn({ type, target: el }); };

(async () => {
  // ── TagPicker（可连播 ≥2 条优先、单条碎标签默认折叠、移动高亮不重建 DOM、单击/回车一步直接开播）──
  {
    const S = setup({ runPy: args => args.includes('--tags')
      ? { ok: true, tags: [{ tag: '做饭', count: 5, playable: 5 }, { tag: '健身', count: 4, playable: 3 }, { tag: '早餐', count: 1, playable: 0 }] }
      : args.includes('跑步') ? { ok: false, message: '没有带 #跑步 的视频，是不是要找：#跑步机', suggestions: ['跑步机'] } : PLAY });
    assert.ok(S.cmds['video-playlist']);
    const m = S.ui.openTagPicker({ itemId: 'xhs-2' });
    await m.ready;
    const rows = () => [...m.listEl.querySelectorAll('.lb-tagpick-row')].map(r => (r.childNodes[0] && r.childNodes[0].textContent) || r.textContent);
    assert.deepEqual(rows(), ['#健身 · 3 条（1 条没下载）', '#做饭 · 5 条'], '本篇可连播（≥2 条）排最前，全库可连播紧随其后，单条/0 条默认折叠');
    assert.equal(m.listEl.querySelector('.lb-tagpick-row .lb-tagpick-badge')?.textContent, '本篇', '本篇标签带角标');
    assert.ok(m.listEl.querySelector('.lb-tagpick-fold'), '底部提供展开单条标签入口');
    assert.equal(m.sel, 0, '预选第一个可连播的本篇标签');
    // 上下移动只切 class，不销毁重建 DOM 节点
    const firstNode = m.listEl.querySelector('.lb-tagpick-row');
    m.move(1);
    assert.equal(m.sel, 1);
    assert.equal(m.listEl.querySelector('.lb-tagpick-row'), firstNode, '移动选中态不拆 DOM');
    // 展开单条标签可见 #早餐
    m.listEl.querySelector('.lb-tagpick-fold').click();
    assert.equal(rows().length, 3);
    // 组字中不过滤；搜词时单条标签也能直接搜出来
    m.showSingles = false;
    m.input.value = '做';
    fire(m.input, 'compositionstart');
    for (const fn of m.input.listeners.input) fn({ isComposing: true, keyCode: 229 });
    assert.equal(rows().length, 3);
    fire(m.input, 'compositionend');
    assert.deepEqual(rows(), ['#做饭 · 5 条']);
    // 顺序默认取设置，选了记住
    assert.equal(m.order, 'oldest');
    m.orderBtns.find(b => b.getAttribute('data-order') === 'shuffle').click();
    assert.equal(S.plugin.settings.media.playlistOrder, 'shuffle'); assert.equal(S.plugin.saved, 1);
    // ok:false：不关、显示 suggestions
    await m.start('跑步');
    assert.ok(m.isOpen); assert.ok(m.msgEl.textContent.includes('没有带 #跑步 的视频'));
    assert.equal(m.msgEl.querySelectorAll('.lb-tagpick-sugg').length, 1);
    // 单击行或按回车一步直接开播：参数
    for (const fn of m.input.listeners.keydown) await fn({ key: 'Enter', preventDefault() {} });
    await tick();
    assert.deepEqual(S.calls.at(-1), ['-m', 'link_brain', 'playlist', '--tag', '做饭', '--order', 'shuffle', '--start', 'xhs-2', '--json']);
    assert.ok(!m.isOpen);
    const leaf = S.ws.leaves.at(-1);
    assert.equal(leaf.vs.type, 'lb-player');
  }
  // ── 本机 catalog-data.json 极速索引（零 Python 冷启动）+ 连播输入框快捷键隔离 ──
  {
    const fs = require('fs'), os = require('os');
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'lb-fast-pl-'));
    try {
      const arch = path.join(tmp, '._archive');
      const biliRaw = path.join(arch, 'bilibili', 'BV1fast01', 'raw', 'v0001', 'assets');
      const xhsObj = path.join(arch, 'xiaohongshu', 'x1');
      const xhsRaw = path.join(xhsObj, 'raw', 'v0001', 'assets');
      fs.mkdirSync(biliRaw, { recursive: true });
      fs.mkdirSync(xhsRaw, { recursive: true });
      fs.writeFileSync(path.join(biliRaw, 'video.mp4'), 'v');
      fs.writeFileSync(path.join(biliRaw, 'cover.jpg'), 'c');
      fs.writeFileSync(path.join(arch, 'bilibili', 'BV1fast01', 'meta.json'), JSON.stringify({ item_id: 'bili-BV1fast01', source: 'bilibili', current_version: 1 }));
      fs.writeFileSync(path.join(arch, 'bilibili', 'BV1fast01', 'raw', 'v0001', 'manifest.json'), JSON.stringify({ media: [{ role: 'video', file: 'raw/v0001/assets/video.mp4', download_status: 'ok' }] }));
      fs.writeFileSync(path.join(xhsObj, 'meta.json'), JSON.stringify({ current_version: 1 }));
      fs.writeFileSync(path.join(xhsObj, 'raw', 'v0001', 'manifest.json'), JSON.stringify({ media: [{ role: 'video', file: 'assets/v.mp4', download_status: 'ok' }] }));
      fs.writeFileSync(path.join(xhsObj, 'raw', 'v0001', 'source.json'), JSON.stringify({ note: { video: { duration_sec: 45 } } }));
      fs.writeFileSync(path.join(xhsRaw, 'v.mp4'), 'v');
      fs.writeFileSync(path.join(arch, 'catalog-data.json'), JSON.stringify({
        items: [
          { id: 'bili-BV1fast01', source: 'bilibili', title: 'B站测试', author: 'UP', note: 'Web/Bilibili/B1.md', kind: 'video', tags: ['塞尔达'], ts: '2026-12-02', video: '._archive/bilibili/BV1fast01/raw/v0001/assets/video.mp4', cover: '._archive/bilibili/BV1fast01/raw/v0001/assets/cover.jpg', duration: 120 },
          { id: 'xhs-x1', source: 'xiaohongshu', source_id: 'x1', title: '小红书测试', author: '小红薯', note: 'Web/Xiaohongshu/X1.md', kind: 'video', tags: ['塞尔达/攻略'], ts: '2026-12-01', agent_md: '._archive/xiaohongshu/x1/derived/agent.md' },
        ],
      }));
      const S = setup({ runPy: () => { throw new Error('不该调 Python'); } });
      S.plugin.archiveDir = '._archive';
      S.plugin.archivePath = sub => '._archive/' + sub;
      S.plugin.lbPath = p => p;
      S.plugin.app.vault.adapter.getBasePath = () => tmp;
      S.plugin.app.vault.adapter.exists = async p => fs.existsSync(path.join(tmp, p));
      S.plugin.app.vault.adapter.read = async p => fs.readFileSync(path.join(tmp, p), 'utf8');
      const m = S.ui.openTagPicker({});
      await m.ready;
      assert.equal(S.calls.length, 0, '直接走本机 catalog-data.json，零 Python 调用');
      // 单击第一行一步直接开播（含子标签匹配 2 条）
      m.listEl.querySelector('.lb-tagpick-row').click();
      await tick(); await tick();
      assert.equal(S.calls.length, 0, '开播同样零 Python 调用');
      const view = S.ws.leaves.at(-1).view;
      assert.equal(view.items.length, 2, '含子标签共匹配 2 条视频');
      assert.equal(view.idx, 0);
      // 输入框里按 n / p 不误触切集
      const fakeInput = view.stage.createEl('input', { type: 'text' });
      view.onKey({ key: 'n', target: fakeInput, preventDefault() {} });
      assert.equal(view.idx, 0, '输入框打字时按 n 不误切下一集');
      await view.onClose();

      // M2 回归：多视频标签超过 80 个时，点「展开仅 1 条视频的标签」必须真的展示出单条标签
      {
        const manyTags = Array.from({ length: 100 }, (_, i) => ({ tag: `多条${i}`, count: 5, playable: 5 }))
          .concat([{ tag: '孤立好帖', count: 1, playable: 1 }]);
        const S2 = setup({ runPy: args => args.includes('--tags') ? { ok: true, tags: manyTags } : PLAY });
        const m2 = S2.ui.openTagPicker({});
        await m2.ready;
        const texts = () => [...m2.listEl.querySelectorAll('.lb-tagpick-row')].map(r => r.childNodes[0].textContent);
        assert.ok(!texts().some(t => t.includes('孤立好帖')), '初始折叠单条标签');
        const foldBtn = [...m2.listEl.querySelectorAll('.lb-tagpick-fold')].find(b => b.textContent.includes('展开仅 1 条'));
        assert.ok(foldBtn);
        foldBtn.click();
        assert.ok(texts().some(t => t.includes('#孤立好帖 · 1 条')), '即使前面有 >80 个多视频标签，展开后也能看见单条标签');
      }

      // M5 回归：开播前文件缺失被跳过，补齐视频文件后无需改 catalog-data.json 也能立刻恢复可播
      {
        const xMp4 = path.join(xhsRaw, 'v.mp4');
        fs.unlinkSync(xMp4);
        const mMiss = S.ui.openTagPicker({});
        await mMiss.ready;
        await mMiss.start('塞尔达');
        assert.equal(S.ws.leaves.at(-1).view.items.length, 1, '缺失视频被跳过');
        fs.writeFileSync(xMp4, 'recovered');
        const mRec = S.ui.openTagPicker({});
        await mRec.ready;
        await mRec.start('塞尔达');
        assert.equal(S.ws.leaves.at(-1).view.items.length, 2, '视频文件恢复后立即重新纳入可播列表');
        await S.ws.leaves.at(-1).view.onClose();
      }

      // M6 回归：带 start 的乱序连播保存并恢复后，同一 index 仍是同一条视频
      {
        const mShuf = S.ui.openTagPicker({ itemId: 'xhs-x1' });
        await mShuf.ready;
        mShuf.setOrder('shuffle');
        await mShuf.start('塞尔达');
        const v1 = S.ws.leaves.at(-1).view;
        assert.equal(v1.items[0].item_id, 'xhs-x1', '乱序指定 start 置顶');
        const savedState = v1.getState();
        assert.equal(savedState.start, 'xhs-x1');
        const secondId = v1.items[1].item_id;
        await v1.onClose();

        const resumeLeaf = S.ws.getLeaf('tab');
        await resumeLeaf.setViewState({ type: 'lb-player', state: { ...savedState, index: 1 } });
        resumeLeaf.view.root.querySelector('button').click();
        await tick(); await tick();
        assert.equal(resumeLeaf.view.items[1].item_id, secondId, '乱序恢复后第 2 条与原队列完全一致');
        // M9 回归：播完点「乱序再播」生成无 start 的新队列后，不应残留上一轮的 start，恢复后第 1 条必须一致
        resumeLeaf.view.finish();
        resumeLeaf.view.endEl.querySelector('.lb-player-shuffle').click();
        await tick(); await tick();
        const reshuffledFirst = resumeLeaf.view.items[0].item_id;
        const reshuffledState = resumeLeaf.view.getState();
        assert.equal(reshuffledState.start, undefined, '乱序再播已清除过期 start');
        await resumeLeaf.view.onClose();

        const resumeLeaf2 = S.ws.getLeaf('tab');
        await resumeLeaf2.setViewState({ type: 'lb-player', state: reshuffledState });
        resumeLeaf2.view.root.querySelector('button').click();
        await tick(); await tick();
        assert.equal(resumeLeaf2.view.items[0].item_id, reshuffledFirst, '乱序再播后恢复的第 1 条与关闭前一致');
        await resumeLeaf2.view.onClose();
      }

      // M1 回归：快速切集时上一集迟到的 meta.json 绝不误拆当前集的弹幕控制器
      {
        const bili2Raw = path.join(arch, 'bilibili', 'BV1fast02', 'raw', 'v0001', 'assets');
        fs.mkdirSync(bili2Raw, { recursive: true });
        fs.writeFileSync(path.join(bili2Raw, 'video.mp4'), 'v2');
        fs.writeFileSync(path.join(arch, 'bilibili', 'BV1fast02', 'meta.json'), JSON.stringify({ item_id: 'bili-BV1fast02', source: 'bilibili', current_version: 1 }));
        fs.writeFileSync(path.join(arch, 'bilibili', 'BV1fast02', 'raw', 'v0001', 'manifest.json'), JSON.stringify({ media: [{ role: 'video', file: 'raw/v0001/assets/video.mp4', download_status: 'ok' }] }));
        let releaseSlowA = null;
        const origRead = S.plugin.app.vault.adapter.read;
        S.plugin.app.vault.adapter.read = async p => {
          if (p.includes('BV1fast01/meta.json') && !releaseSlowA) {
            await new Promise(r => { releaseSlowA = r; });
          }
          return origRead(p);
        };
        const twoBili = {
          ok: true, tag: 'B站', order: 'newest', start_index: 0,
          items: [
            { item_id: 'bili-BV1fast01', title: 'A', note: 'A.md', video: '._archive/bilibili/BV1fast01/raw/v0001/assets/video.mp4', duration_sec: 10 },
            { item_id: 'bili-BV1fast02', title: 'B', note: 'B.md', video: '._archive/bilibili/BV1fast02/raw/v0001/assets/video.mp4', duration_sec: 10 },
          ],
        };
        const pv = await S.ui.startPlaylist(twoBili, { tag: 'B站', order: 'newest' });
        await tick();
        // A 还在读 meta.json，立即切到 B
        pv.next();
        for (let i = 0; i < 6; i++) await tick();
        assert.ok(pv.stage.__lbDanmaku && pv.stage.__lbDanmaku.sid === 'BV1fast02', 'B 弹幕已挂上');
        // 放行迟到的 A
        releaseSlowA();
        for (let i = 0; i < 6; i++) await tick();
        assert.ok(pv.stage.__lbDanmaku && pv.stage.__lbDanmaku.sid === 'BV1fast02', '迟到的 A 绝不误拆 B 的弹幕控制器');
        S.plugin.app.vault.adapter.read = origRead;
        await pv.onClose();
      }
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  }
  // ── PlayerView ──
  {
    const S = setup({ runPy: () => PLAY });
    const view = await S.ui.startPlaylist(PLAY, { tag: '健身', order: 'shuffle' });
    const v = view.video;
    assert.equal(v.src, 'app://res/LB/_archive/x/1/v.mp4');
    assert.equal(view.headText.textContent, '#健身 · 乱序 · 第 1 / 3');
    assert.equal(S.calls.length, 0, '直接给的列表不再起 Python');
    view.prev(); assert.equal(view.idx, 0, '第 1 条点上一条不动');
    fire(v, 'ended'); assert.equal(view.idx, 1); assert.ok(view.headText.textContent.endsWith('第 2 / 3'));
    view.toggleLoop(); assert.equal(v.loop, true); assert.equal(view.loopBtn.getAttribute('aria-pressed'), 'true');
    fire(v, 'ended'); assert.equal(view.idx, 1, '循环开着 ended 不前进');
    view.toggleLoop();
    assert.equal(S.plugin.settings.media.loop, false, '不读写笔记页的循环设置');
    // error：1.5 秒后跳过、标「播不了」
    fire(v, 'error');
    assert.ok(view.titleText.textContent.startsWith('播不了'));
    assert.equal(S.timers.at(-1).ms, 1500); S.timers.at(-1).fn();
    assert.equal(view.idx, 2);
    assert.ok(view.ol.children[1].classList.contains('is-failed'));
    // 最后一条 ended：结束块 + 两个按钮
    fire(v, 'ended');
    assert.equal(view.endEl.style.display, '');
    assert.ok(view.endEl.textContent.includes('#健身 的 3 条播完了'));
    assert.ok(view.endEl.querySelector('.lb-player-again') && view.endEl.querySelector('.lb-player-shuffle'));
    view.endEl.querySelector('.lb-player-again').click(); assert.equal(view.idx, 0);
    // 打开笔记：右侧拆分，不暂停
    let paused = 0; v.pause = () => { paused++; };
    await view.openNote();
    assert.equal(S.ws.gotLeaves.at(-1), 'split');
    assert.equal(S.ws.leaves.at(-1).opened.path, 'LB/Web/Xiaohongshu/T1.md');
    assert.equal(paused, 0);
    // 键盘
    view.onKey({ key: 'PageDown', preventDefault() {} }); assert.equal(view.idx, 1);
    view.onKey({ key: 'p', preventDefault() {} }); assert.equal(view.idx, 0);
    // getState
    assert.deepEqual(view.getState(), { tag: '健身', order: 'shuffle', seed: 7, index: 0 });
    // onClose 释放
    await view.onClose();
    assert.equal(paused, 1); assert.ok(!v.getAttribute('src'));
  }
  // ── 全部播不了 ──
  {
    const S = setup();
    const view = await S.ui.startPlaylist({ ...PLAY, items: ITEMS.slice(0, 1) }, {});
    fire(view.video, 'error');
    assert.ok(view.endEl.textContent.startsWith('这组视频都播不了'));
  }
  // ── 恢复态：点「继续」之前不起 Python，用同一个 seed ──
  {
    const S = setup({ runPy: () => PLAY });
    const leaf = S.ws.getLeaf('tab');
    await leaf.setViewState({ type: 'lb-player', state: { tag: '健身', order: 'shuffle', seed: 7, index: 2 } });
    assert.equal(S.calls.length, 0);
    assert.ok(leaf.view.root.textContent.includes('上次在连播 #健身 · 第 3 条'));
    leaf.view.root.querySelector('button').click(); await tick();
    assert.deepEqual(S.calls[0], ['-m', 'link_brain', 'playlist', '--tag', '健身', '--order', 'shuffle', '--seed', '7', '--json']);
    assert.equal(leaf.view.idx, 2);
  }
  console.log('PASS player-ui');
})().catch(e => { console.error(e); process.exit(1); });
