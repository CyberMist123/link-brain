// 回归：中断续装、重复升级、自检超时。
'use strict';
const fs = require('fs'), os = require('os'), path = require('path'), http = require('http'), crypto = require('crypto');

const B = require(path.resolve('obsidian-plugins/link-brain-actions/backend-install.js'));
const sha = buf => crypto.createHash('sha256').update(buf).digest('hex');
const P = process.platform;
const touch = (f, body = '') => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, body); };
const results = [];
const check = (id, title, ok, detail) => { results.push({ id, ok }); console.log(`${ok ? 'PASS' : 'FAIL'} ${id} ${title}${detail ? '\n       ' + detail : ''}`); };

const files = {};
let serverDown = false;
const server = http.createServer((req, res) => {
  if (serverDown) { req.socket.destroy(); return; }
  const m = /^\/files\/(.+)$/.exec(req.url);
  const body = m && files[m[1]];
  if (!body) { res.writeHead(404); return res.end('no'); }
  const r = /^bytes=(\d+)-$/.exec(req.headers.range || '');
  if (r) {
    const from = Number(r[1]);
    if (from >= body.length) { res.writeHead(416); return res.end(); }
    res.writeHead(206, { 'Content-Length': body.length - from });
    return res.end(body.subarray(from));
  }
  res.writeHead(200, { 'Content-Length': body.length });
  res.end(body);
});
const listen = () => new Promise(r => server.listen(0, '127.0.0.1', () => r(`http://127.0.0.1:${server.address().port}`)));

function world(base, tag) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), `lb-rc1-${tag}-`));
  const home = path.join(tmp, '.link-brain');
  const state = { failAt: null, versionCode: 0, versionOf: {}, calls: [] };
  const runImpl = async (exe, args, opts = {}) => {
    state.calls.push({ exe, args: [...args] });
    const name = path.basename(exe);
    if (name === 'tar') { touch(path.join(args[args.indexOf('-C') + 1], P === 'win32' ? 'uv.exe' : 'uv'), '#!/bin/sh\n'); return { code: 0, out: '', err: '' }; }
    if (/^uv(\.exe)?$/.test(name)) {
      if (args[0] === '--version') return { code: 0, out: 'uv fake\n', err: '' };
      if (args[0] === 'python') return { code: 0, out: '', err: '' };
      if (args[0] === 'venv') {
        const dir = args[1];
        const clear = args.includes('--clear') || (opts.env && opts.env.UV_VENV_CLEAR === '1');
        if (fs.existsSync(path.join(dir, 'pyvenv.cfg')) && !clear) {
          return { code: 2, out: '', err: `error: Failed to create virtual environment\n  Caused by: A virtual environment already exists at: ${dir}\n\nhint: Use the \`--clear\` flag or set \`UV_VENV_CLEAR=1\` to replace the existing virtual environment\n` };
        }
        if (clear) fs.rmSync(dir, { recursive: true, force: true });
        touch(path.join(dir, 'pyvenv.cfg'), 'home = fake\n');
        touch(B.venvPython(dir, P));
        return { code: 0, out: '', err: '' };
      }
      if (args[0] === 'pip') {
        if (state.failAt === 'pip') return { code: 1, out: '', err: 'error: Failed to fetch: connection reset\n' };
        const dir = path.dirname(path.dirname(args[3]));
        touch(B.venvBackend(dir, P), '#!/bin/sh\n');
        // 记下这个目录里装的是哪一版（读 wheel 需求文件名）
        const req = args[args.length - 1];
        state.versionOf[dir] = (/link-brain-(.+)\.txt$/.exec(req) || [])[1] || '?';
        return { code: 0, out: '', err: '' };
      }
    }
    if (/^link-brain(\.exe)?$/.test(name) || /^python/.test(name)) {
      if (state.versionCode !== 0) return { code: state.versionCode, out: '', err: '超过 2 分钟没有结果，已停止' };
      const dir = path.dirname(path.dirname(exe));
      return { code: 0, out: args[0] === 'version' ? JSON.stringify({ ok: true, version: state.versionOf[dir] || '?' }) + '\n' : '{"ok": true}\n', err: '' };
    }
    throw new Error('意外的子进程 ' + exe + ' ' + args.join(' '));
  };
  const uvRelease = { version: 'fake', asset: { name: 'uv-fake.tar.gz', sha256: sha(files.uv), url: base + '/files/uv' } };
  const releaseOf = (v, wheelKey = `whl-${v}`) => ({ version: v, wheelUrl: `${base}/files/${wheelKey}/link_brain-${v}-py3-none-any.whl`.replace(`/files/${wheelKey}/`, `/files/${wheelKey}`),
    wheelSha256: sha(files[wheelKey]), lockUrl: base + '/files/lock', lockSha256: sha(files.lock) });
  const opts = { env: { ...process.env, LINK_BRAIN_HOME: home }, home, uvRelease, runImpl, platform: P };
  return { tmp, home, state, opts, releaseOf };
}

(async () => {
  const base = await listen();
  files.lock = Buffer.from('jieba==0.42.1 --hash=sha256:' + '0'.repeat(64) + '\n');
  files.uv = Buffer.from('fake uv archive');
  for (const k of ['whl-0.2.4', 'whl-0.2.5', 'whl-0.2.5b', 'whl-0.2.6']) files[k] = crypto.randomBytes(64 * 1024 + 3);
  // releaseOf 里的 URL 末段要是文件名：给每个 wheel 再挂一个带文件名的别名
  const rel = (w, v, key = `whl-${v}`) => { const r = w.releaseOf(v, key); const name = `${key}--link_brain-${v}-py3-none-any.whl`; files[name] = files[key]; r.wheelUrl = `${base}/files/${name}`; return r; };

  // ── G1：全新安装中途失败（环境目录已建、程序还没装上）后再点一次，应能接着装完 ──
  {
    const w = world(base, 'g1');
    w.state.failAt = 'pip';
    const first = await B.ensureBackend(null, { ...w.opts, release: rel(w, '0.2.5') });
    w.state.failAt = null;
    const second = await B.ensureBackend(null, { ...w.opts, release: rel(w, '0.2.5') });
    check('G1', '全新安装第 4 步失败后重试，应装好（期望 ok:true）',
      first.ok === false && second.ok === true,
      `第一次 ok=${first.ok}；重试 ok=${second.ok} code=${second.code || ''} message=${String(second.message || '').slice(0, 90)}`);
  }

  // ── G2：升级中途失败（py-<新版本> 已建）后再点「更新后端」，应能接着升完；期间当前版本不动 ──
  {
    const w = world(base, 'g2');
    await B.ensureBackend(null, { ...w.opts, release: rel(w, '0.2.4') });
    w.state.failAt = 'pip';
    const first = await B.ensureBackend(null, { ...w.opts, upgrade: true, release: rel(w, '0.2.6') });
    const cfgMid = B.readConfig(w.home);
    w.state.failAt = null;
    const second = await B.ensureBackend(null, { ...w.opts, upgrade: true, release: rel(w, '0.2.6') });
    check('G2a', '升级失败后 backend_dir 仍指向原来能用的那份（期望不变）',
      first.ok === false && cfgMid.backend_dir === path.join(w.home, 'py') && fs.existsSync(B.venvBackend(path.join(w.home, 'py'), P)),
      `backend_dir=${path.relative(w.home, cfgMid.backend_dir || '')}`);
    check('G2b', '升级失败后再点一次，应升到新版（期望 ok:true）',
      second.ok === true,
      `重试 ok=${second.ok} code=${second.code || ''} message=${String(second.message || '').slice(0, 90)}`);
  }

  // ── G3：同一版本号再升级一次（候选包重打、版本号没变）：上一版要留着，「退回上一版」要能回到另一份 ──
  {
    const w = world(base, 'g3');
    await B.ensureBackend(null, { ...w.opts, release: rel(w, '0.2.4') });                       // 老用户：py = 0.2.4
    await B.ensureBackend(null, { ...w.opts, upgrade: true, release: rel(w, '0.2.5') });        // 升到 py-0.2.5，上一版 = py
    const before = B.readConfig(w.home);
    const prevDir = before.backend_prev_dir;
    // 假 uv 在这一步放行已有目录（模拟「uv 肯覆盖」的情形），只看安装器自己的目录记账
    const lenient = { ...w.opts, env: { ...w.opts.env, UV_VENV_CLEAR: '1' } };
    const again = await B.ensureBackend(null, { ...lenient, upgrade: true, release: rel(w, '0.2.5', 'whl-0.2.5b') });
    const after = B.readConfig(w.home);
    check('G3a', '同版本号再升级后，上一版目录还在（期望保留）',
      again.ok === true && !!prevDir && fs.existsSync(B.venvBackend(prevDir, P)),
      `升级前 上一版=${path.relative(w.home, prevDir || '')}；升级后该目录${fs.existsSync(prevDir || '') ? '还在' : '已被删除'}`);
    check('G3b', '同版本号再升级后，backend_prev_dir 不等于 backend_dir（期望两个不同目录）',
      !!after.backend_prev_dir && path.resolve(after.backend_prev_dir) !== path.resolve(after.backend_dir),
      `backend_dir=${path.relative(w.home, after.backend_dir || '')} backend_prev_dir=${path.relative(w.home, after.backend_prev_dir || '')}`);
  }

  // ── G4：已装好的后端自检一时没过（超时），此时又连不上下载地址：原来那份程序不应被删掉 ──
  {
    const w = world(base, 'g4');
    await B.ensureBackend(null, { ...w.opts, release: rel(w, '0.2.5') });
    const exe = B.venvBackend(path.join(w.home, 'py'), P);
    const had = fs.existsSync(exe);
    w.state.versionCode = -2;       // 自检的两个命令都超时
    serverDown = true;              // 下载地址连不上
    const out = await B.ensureBackend(null, { ...w.opts, release: rel(w, '0.2.5') });
    serverDown = false;
    check('G4', '自检超时 + 断网时，原来的后端程序还在（期望保留）',
      had && out.ok === false && fs.existsSync(exe),
      `之前有程序=${had}；这次 ok=${out.ok} code=${out.code || ''}；之后程序${fs.existsSync(exe) ? '还在' : '已被删除'}；message=${String(out.message || '').slice(0, 70)}`);
  }

  server.close();
  const failed = results.filter(r => !r.ok).map(r => r.id);
  console.log(failed.length ? `\n${failed.length} 项 FAIL：${failed.join(', ')}` : '\n全部 PASS');
  process.exit(failed.length ? 1 : 0);
})().catch(e => { console.error(e); process.exit(2); });
