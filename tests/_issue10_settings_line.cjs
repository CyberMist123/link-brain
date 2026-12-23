// Issue #10 helper (not a test file: run-node.cjs only picks up tests/test_*.cjs).
// Called by tests/test_sync_summary_snapshot_issue10.py with a JSON file of cases:
//   [{ name, now, raw, sum }]   raw = sync-status.json, sum = problems-summary.json, now = ISO time of "the moment the page is looked at"
// For each case it runs the REAL settings-page formatter from the built plugin (main.js, same as the other settings tests):
//   - syncSummaryLine(sum, now)                      -> the 「上次：… · 新增 … · 还剩 …」 piece
//   - LinkBrainActions.prototype.renderSyncRow(...)  -> the full 「收藏同步」 row description the user sees
// and prints one JSON object { <name>: { summary_line, row_desc } } on stdout.
// No real process / vault / network: readSyncFiles is replaced by the given JSON, child_process.spawn throws.
'use strict';
const fs = require('fs'), path = require('path'), vm = require('vm');
const { makeDom } = require('./_fakedom.cjs');

const ROOT = path.resolve(__dirname, '..');
const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));

const dom = makeDom();
class FakeSetting {
  constructor() { this.desc = ''; this.settingEl = { addClass() {} }; }
  setName() { return this; }
  setDesc(d) { this.desc = String(d); FakeSetting.last = this; return this; }
  addButton(cb) {
    const b = { buttonEl: null, setButtonText() { return b; }, setCta() { return b; }, setDisabled() { return b; }, onClick() { return b; } };
    cb(b); return this;
  }
}
const OBS = { Plugin: class {}, PluginSettingTab: class {}, Modal: class {}, Setting: FakeSetting, Notice: class {}, Menu: class {} };
const context = { module: { exports: {} }, process, setTimeout, clearTimeout, setInterval, clearInterval, document: dom.document, URL, console,
  navigator: { clipboard: { writeText: async () => {} } },
  require: n => n === 'obsidian' ? OBS : n === 'child_process' ? { spawn() { throw new Error('no real processes in this test'); } } : require(n) };
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(ROOT, 'obsidian-plugins/link-brain-actions/main.js'), 'utf8'), context);
const Plugin = context.module.exports;

(async () => {
  const out = {};
  for (const c of cases) {
    const nowMs = Date.parse(c.now);
    // renderSyncRow calls syncSummaryLine(sum) without `now`: pin the page's clock so 「今天 / 昨天」 is deterministic
    vm.runInContext(`Date.now = () => ${nowMs};`, context);
    const p = new Plugin();
    p.readSyncFiles = async () => ({ raw: c.raw, sum: c.sum });
    p.scheduleCache = { cur: null };          // scheduleShort(null) = '' -> no 「自动同步：…」 suffix
    p.onDataChanged = () => () => {};
    p.archivePath = f => '_archive/' + f;
    const stop = p.renderSyncRow({});
    for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
    stop();
    out[c.name] = { summary_line: Plugin.syncSummaryLine(c.sum, nowMs), row_desc: FakeSetting.last.desc };
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
