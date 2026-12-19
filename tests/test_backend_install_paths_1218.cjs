// 1218（issue #95）：一键安装器遇到含中文、空格、#、% 的主目录 / 库目录。
//   1. fileUrl：本地 wheel 地址能往返原路径（Windows 盘符路径和 POSIX 路径两种形状都测；# 和 ? 不许漏成片段 / 查询串，
//      字面的 %25 不许被解两次）；
//   2. ensureBackend 在一个真的「中文 + 空格 + # + %」目录里走完全流程：uv venv / uv pip install 的每个路径都是**单独一个参数**、
//      原样不加引号；写给 uv 的那行直连需求里的 file:// 地址解回来就是刚下载的 wheel；
//   3. 解压：PowerShell 命令整条作为 -Command 后的一个参数、路径用 -LiteralPath 单引号包住；非 Windows 上真用 tar 解进特殊目录；
//   4. run()：不经 shell——特殊字符的脚本路径和参数原样到子进程；起不来的程序返回 code -1，不抛；
//   5. 失败不报成功、不切到坏环境：下载中途断开 / 安装器起不来 / pip 失败时，config.json 的 backend_dir 不动、原来能用的环境还在；
//      断开的下载留着 .part，下一次带 Range 接着下、装好才切。
// 全部是模拟：本地 http 假服务器 + 注入 runImpl（记账 + 造文件），不联网、不起真 uv / Python（CONVENTIONS §7.5）。
// 这里证明的是「参数和地址怎么生成」，不是真 Windows 上 uv 的行为——真机实测另记。
'use strict';
const fs = require('fs'), os = require('os'), path = require('path'), http = require('http'), crypto = require('crypto'), assert = require('assert/strict');
const { fileURLToPath } = require('url');
const { spawnSync } = require('child_process');

const B = require(path.resolve('obsidian-plugins/link-brain-actions/backend-install.js'));
const sha = buf => crypto.createHash('sha256').update(buf).digest('hex');
const P = process.platform;
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'lb-bp-'));
// 用户主目录和库目录的样子：中文、空格、#、%、以及长得像转义的字面 %25（Windows 文件名里这些都合法）
const SPECIAL = ['测试 用户#1', '我的 收藏库 50%off %25'];
const touch = (f, body = '') => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, body); };

// file:// 地址 → 路径（不靠当前平台）：先确认 # / ? 没被解析成片段、查询串，再逐字解码
const parseFileUrl = u => {
  const x = new URL(u);
  assert.equal(x.protocol, 'file:', u);
  assert.equal(x.host, '', '本地文件地址不带主机：' + u);
  assert.equal(x.hash, '', '# 被当成了片段，路径在这里被截断：' + u);
  assert.equal(x.search, '', '? 被当成了查询串，路径在这里被截断：' + u);
  assert.ok(!/\s/.test(u), '地址里不能有空白（写进需求文件的一行里，空白会把它切开）：' + u);
  return decodeURIComponent(x.pathname);
};
const backWin = u => parseFileUrl(u).replace(/^\//, '').replace(/\//g, '\\');
const backPosix = u => parseFileUrl(u);

// —— 本地假服务器：/files/<name> 支持 Range；cutNext 里的名字下一次（不带 Range 的）请求只发一半就断开 ——
const files = {}, hits = [];
const cutNext = new Set();
const server = http.createServer((req, res) => {
  hits.push({ url: req.url, range: req.headers.range || null });
  const m = /^\/files\/(.+)$/.exec(req.url);
  const body = m && files[m[1]];
  if (!body) { res.writeHead(404); return res.end('no'); }
  const r = /^bytes=(\d+)-$/.exec(req.headers.range || '');
  if (r) {
    const from = Number(r[1]);
    if (from >= body.length) { res.writeHead(416); return res.end(); }
    res.writeHead(206, { 'Content-Length': body.length - from, 'Content-Range': `bytes ${from}-${body.length - 1}/${body.length}` });
    return res.end(body.subarray(from));
  }
  res.writeHead(200, { 'Content-Length': body.length });
  if (cutNext.delete(m[1])) {   // 说好发整个文件，发一半就掐线（模拟下载中途断网）
    res.write(body.subarray(0, Math.floor(body.length / 2)), () => setTimeout(() => res.destroy(), 50));
    return;
  }
  res.end(body);
});
const listen = () => new Promise(r => server.listen(0, '127.0.0.1', () => r(`http://127.0.0.1:${server.address().port}`)));

(async () => {
  // —— 1. fileUrl 往返 ——
  {
    const winCases = [
      'C:\\plain\\dl\\link_brain-0.2.5-py3-none-any.whl',
      'D:\\有 空格\\w.whl',
      'D:\\中文目录\\w.whl',
      'D:\\a#b\\w.whl',
      'D:\\100%\\w.whl',
      'D:\\%41 不是 A\\w.whl',
      'D:\\字面 %25 不解两次\\w.whl',
      'D:\\测试 用户#1\\我的 收藏库 50%off %25\\.link-brain\\downloads\\link_brain-0.2.5-py3-none-any.whl',
    ];
    for (const p of winCases) {
      const u = B.fileUrl(p, path.win32);
      assert.ok(u.startsWith('file:///' + p[0] + ':/'), 'Windows 盘符路径 → file:///X:/…：' + u);
      assert.equal(backWin(u), p, 'Windows 路径往返：' + p + ' → ' + u);
    }
    const posixCases = [
      '/plain/dl/w.whl',
      '/home/测试 用户#1/我的 收藏库 50%off %25/.link-brain/downloads/w.whl',
      '/tmp/问号?x=1/w.whl',   // POSIX 文件名里 ? 合法
      '/tmp/a#b#c/%E4%B8%AD/w.whl',
    ];
    for (const p of posixCases) {
      const u = B.fileUrl(p, path.posix);
      assert.ok(u.startsWith('file:///'), u);
      assert.equal(backPosix(u), p, 'POSIX 路径往返：' + p + ' → ' + u);
    }
    // 不传第二个参数 = 当前平台的规则；再用 Node 自己的 fileURLToPath 交叉核一遍（独立实现）
    const real = path.join(tmp, ...SPECIAL, 'downloads', 'link_brain-0.2.5-py3-none-any.whl');
    assert.equal(fileURLToPath(B.fileUrl(real)), real, '当前平台：Node 的 fileURLToPath 解回原路径');
    assert.equal(B.fileUrl('/plain/dl/w.whl', path.posix), 'file:///plain/dl/w.whl', '普通目录的地址和以前一样');
  }

  const base = await listen();
  files.lock = Buffer.from('jieba==0.42.1 --hash=sha256:' + '0'.repeat(64) + '\n');
  files.uv = Buffer.from('fake uv archive');
  for (const v of ['0.2.0', '0.3.0', '0.4.0', '0.5.0']) files[`link_brain-${v}-py3-none-any.whl`] = crypto.randomBytes(256 * 1024 + 7);
  const releaseOf = v => ({ version: v, wheelUrl: `${base}/files/link_brain-${v}-py3-none-any.whl`, wheelSha256: sha(files[`link_brain-${v}-py3-none-any.whl`]),
    lockUrl: base + '/files/lock', lockSha256: sha(files.lock) });
  const uvRelease = { version: '0.13.6', asset: { name: 'uv-fake.tar.gz', sha256: sha(files.uv), url: base + '/files/uv' } };

  // 假 uv：记下每次调用的程序和参数（原样），照真 uv 的效果造文件。uvDead = 安装器起不来；failAt = 让某一步失败
  const calls = [];
  let uvDead = false, failAt = null;
  const runImpl = async (exe, args, opts = {}) => {
    calls.push({ exe, args: [...args] });
    for (const a of args) assert.equal(typeof a, 'string', '每个参数都是字符串');
    const name = path.basename(exe);
    if (name === 'tar') { touch(path.join(args[args.indexOf('-C') + 1], P === 'win32' ? 'uv.exe' : 'uv'), '#!/bin/sh\n'); return { code: 0, out: '', err: '' }; }
    if (/^uv(\.exe)?$/.test(name)) {
      if (uvDead) return { code: -1, out: '', err: `spawn ${exe} ENOENT` };
      if (args[0] === '--version') return { code: 0, out: 'uv 0.13.6\n', err: '' };
      if (args[0] === 'python') return { code: 0, out: '', err: '' };
      if (args[0] === 'venv') { touch(B.venvPython(args[1], P)); return { code: 0, out: '', err: '' }; }
      if (args[0] === 'pip') {
        if (failAt === 'pip') return { code: 1, out: '', err: 'error: No solution found when resolving dependencies\n' };
        touch(B.venvBackend(path.dirname(path.dirname(args[3])), P), '#!/bin/sh\n');
        return { code: 0, out: '', err: '' };
      }
    }
    if (/^link-brain(\.exe)?$/.test(name)) return { code: 0, out: args[0] === 'version' ? '{"ok": true, "version": "' + path.basename(path.dirname(path.dirname(exe))) + '"}\n' : '{"ok": true}\n', err: '' };
    throw new Error('意外的子进程 ' + exe + ' ' + args.join(' '));
  };
  const home = path.join(tmp, ...SPECIAL, '.link-brain');
  const opts = { env: { ...process.env, LINK_BRAIN_HOME: home }, home, uvRelease, runImpl, platform: P };
  const uvName = P === 'win32' ? 'uv.exe' : 'uv';
  const dl = path.join(home, 'downloads');
  const stateOf = (out, stage) => out.stages && out.stages[stage] && out.stages[stage].state;
  const notSuccess = out => { assert.equal(out.ok, false, JSON.stringify(out)); assert.ok(out.code, '失败带故障码'); assert.doesNotMatch(out.message, /后端装好了|后端已更新到|后端已经装好/, '失败不说成装好了'); };

  // —— 2. 特殊目录里走完全流程：每个路径是单独一个参数 ——
  {
    let out = await B.ensureBackend(null, { ...opts, release: releaseOf('0.2.0') });
    assert.equal(out.ok, true, JSON.stringify(out));
    const py = path.join(home, 'py');
    assert.equal(out.dir, py);
    assert.deepEqual(B.readConfig(home), { backend_dir: py }, 'config.json 里是完整原路径');
    const uvCalls = calls.filter(c => path.basename(c.exe) === uvName);
    for (const c of uvCalls) assert.equal(c.exe, B.uvExe(home, P), '起的是特殊目录里的 uv，路径原样');
    const tar = calls.find(c => path.basename(c.exe) === 'tar');
    assert.deepEqual(tar.args, ['-xzf', path.join(dl, 'uv-fake.tar.gz'), '-C', path.join(home, 'bin'), '--strip-components=1'], '解压：压缩包和目标目录各是一个参数');
    assert.deepEqual(uvCalls.find(c => c.args[0] === 'venv').args, ['venv', py, '--python', '3.12', '--seed', '--quiet'], 'uv venv：环境目录是一个参数');
    const lockFile = path.join(dl, 'requirements-0.2.0.lock'), wheelReq = path.join(dl, 'link-brain-0.2.0.txt'), wheelFile = path.join(dl, 'link_brain-0.2.0-py3-none-any.whl');
    assert.deepEqual(uvCalls.find(c => c.args[0] === 'pip').args,
      ['pip', 'install', '--python', B.venvPython(py, P), '--require-hashes', '-r', lockFile, '-r', wheelReq], 'uv pip install：python、依赖清单、wheel 需求文件各是一个参数');
    for (const c of calls) for (const a of c.args) assert.ok(!/^["'].*["']$/.test(a), '参数不靠加引号过关：' + a);
    // 写给 uv 的那行直连需求：地址解回来就是刚下载的 wheel
    const line = fs.readFileSync(wheelReq, 'utf8');
    const m = /^link-brain\[ocr,bilibili,docs\] @ (\S+) --hash=sha256:([0-9a-f]{64})\n$/.exec(line);
    assert.ok(m, '需求行的形状：' + line);
    assert.ok(!/\s#/.test(line), '行里没有「空白 + #」（需求文件里那是注释的开头）');
    parseFileUrl(m[1]);
    assert.equal(fileURLToPath(m[1]), wheelFile, 'wheel 地址往返成原路径');
    assert.equal(sha(fs.readFileSync(fileURLToPath(m[1]))), m[2], '地址指到的文件就是校验过的那个 wheel');
    assert.equal(sha(fs.readFileSync(lockFile)), sha(files.lock));
  }

  // —— 3. 解压命令 ——
  {
    const cmds = [];
    const winRun = async (exe, args) => { cmds.push({ exe, args: [...args] }); touch(path.join(tmp, 'win', ...SPECIAL, "it's", 'bin', 'uv.exe')); return { code: 0, out: '', err: '' }; };
    const archive = path.join(tmp, 'win', ...SPECIAL, "it's", 'downloads', 'uv-x86_64-pc-windows-msvc.zip'), bin = path.join(tmp, 'win', ...SPECIAL, "it's", 'bin');
    const ex = await B.extractUv(archive, bin, { platform: 'win32', runImpl: winRun });
    assert.equal(ex.ok, true, JSON.stringify(ex));
    assert.equal(cmds.length, 1);
    assert.equal(cmds[0].exe, 'powershell.exe');
    assert.equal(cmds[0].args.at(-2), '-Command', '整条命令是 -Command 后面的一个参数');
    const q = s => "'" + s.replace(/'/g, "''") + "'";
    assert.equal(cmds[0].args.at(-1), `Expand-Archive -LiteralPath ${q(archive)} -DestinationPath ${q(bin)} -Force`, '路径走 -LiteralPath、单引号包住（#、%、空格、中文在单引号里都是字面）');
    if (P !== 'win32' && spawnSync('tar', ['--version']).status === 0) {   // 真 tar 解进特殊目录
      const src = path.join(tmp, 'pack', 'uv-x86_64-unknown-linux-gnu'); fs.mkdirSync(src, { recursive: true });
      fs.writeFileSync(path.join(src, 'uv'), '#!/bin/sh\necho uv 0.13.6\n');
      const tgz = path.join(tmp, 'pack', ...SPECIAL, 'uv.tar.gz'); fs.mkdirSync(path.dirname(tgz), { recursive: true });
      assert.equal(spawnSync('tar', ['-czf', tgz, '-C', path.join(tmp, 'pack'), 'uv-x86_64-unknown-linux-gnu']).status, 0);
      const h = path.join(tmp, 'realtar', ...SPECIAL);
      const ex3 = await B.extractUv(tgz, path.join(h, 'bin'), { platform: P });
      assert.equal(ex3.ok, true, JSON.stringify(ex3));
      assert.equal(ex3.path, path.join(h, 'bin', 'uv'));
      assert.equal(fs.readFileSync(ex3.path, 'utf8').trim().split('\n').pop(), 'echo uv 0.13.6');
    }
  }

  // —— 4. run()：不经 shell ——
  {
    const script = path.join(tmp, 'run', ...SPECIAL, '回显 参数#.cjs');
    touch(script, 'console.log(JSON.stringify(process.argv.slice(2)));\n');
    const args = [path.join(tmp, 'run', ...SPECIAL, 'py'), '--python', '3.12', 'a b', '#不是注释', '50%off %25 %PATH%', '$HOME `x` & | > "q"'];
    const r = await B.run(process.execPath, [script, ...args]);
    assert.equal(r.code, 0, r.err);
    assert.deepEqual(JSON.parse(r.out.trim().split('\n').pop()), args, '参数原样、个数不变地到了子进程');
    const dead = await B.run(path.join(tmp, 'run', ...SPECIAL, '不存在 的#' + uvName), ['--version']);
    assert.equal(dead.code, -1, '起不来的程序：返回 -1，不抛');
    assert.ok(dead.err, '带上原因');
  }

  // —— 5. 失败不报成功、不切到坏环境 ——
  {
    const py = path.join(home, 'py'), v3 = path.join(home, 'py-0.3.0');
    const before = B.readConfig(home);
    const whl3 = 'link_brain-0.3.0-py3-none-any.whl';
    // 5a 升级时下载 wheel 中途断开
    cutNext.add(whl3); calls.length = 0; hits.length = 0;
    let out = await B.ensureBackend(null, { ...opts, upgrade: true, release: releaseOf('0.3.0') });
    notSuccess(out);
    assert.equal(out.code, 'TRANSIENT.NETWORK', JSON.stringify(out));
    assert.match(out.message, /下载 link-brain中断.*下次接着下/);
    assert.equal(stateOf(out, 'install'), 'failed');
    assert.ok(!('check' in out.stages), '后面的自检没跑');
    assert.ok(!calls.some(c => c.args[0] === 'pip'), 'wheel 没下完就不装');
    assert.deepEqual(B.readConfig(home), before, '下载断了：config.json 一个字没动');
    assert.equal(B.managedDir(home), py, '当前后端还是原来那份');
    assert.ok(fs.existsSync(B.venvBackend(py, P)), '原来能用的环境还在');
    assert.ok(!fs.existsSync(path.join(dl, whl3)), '没下完的不改成正式文件名');
    const partSize = fs.statSync(path.join(dl, whl3 + '.part')).size;
    assert.ok(partSize > 0 && partSize < files[whl3].length, '残片留着，下次接着下');
    // 5b 再点一次（网络恢复）：带 Range 续传，装好才切过去
    calls.length = 0; hits.length = 0;
    out = await B.ensureBackend(null, { ...opts, upgrade: true, release: releaseOf('0.3.0') });
    assert.equal(out.ok, true, JSON.stringify(out));
    assert.deepEqual(hits.filter(h => h.url.endsWith(whl3)).map(h => h.range), [`bytes=${partSize}-`], '带 Range 续传');
    assert.equal(sha(fs.readFileSync(path.join(dl, whl3))), sha(files[whl3]), '拼起来和原文件一样');
    assert.deepEqual(B.readConfig(home), { backend_dir: v3, backend_prev_dir: py }, '装好、自检过了才切');
    // 5c 安装器起不来（升级）：停在第一步，不切、原环境不动
    uvDead = true; calls.length = 0;
    out = await B.ensureBackend(null, { ...opts, upgrade: true, release: releaseOf('0.4.0') });
    uvDead = false;
    notSuccess(out);
    assert.equal(out.code, 'PERMANENT.BAD_PACKAGE'); assert.match(out.message, /uv 解压出来了但跑不起来/);
    assert.equal(stateOf(out, 'uv'), 'failed');
    assert.deepEqual(Object.keys(out.stages), ['uv'], '后面的步不跑');
    assert.ok(!calls.some(c => ['python', 'venv', 'pip'].includes(c.args[0])), '起不来就不建环境、不装');
    assert.deepEqual(B.readConfig(home), { backend_dir: v3, backend_prev_dir: py }, '安装器起不来：不切');
    assert.ok(fs.existsSync(B.venvBackend(v3, P)) && fs.existsSync(B.venvBackend(py, P)), '当前和上一版环境都还在');
    assert.ok(!fs.existsSync(path.join(home, 'py-0.4.0')), '没建出半个新环境');
    // 5d 安装器起不来（全新安装）：不写 backend_dir、不说装好了
    const freshHome = path.join(tmp, 'fresh', ...SPECIAL, '.link-brain');
    uvDead = true; calls.length = 0;
    out = await B.ensureBackend(null, { ...opts, home: freshHome, env: { ...process.env, LINK_BRAIN_HOME: freshHome }, release: releaseOf('0.2.0') });
    uvDead = false;
    notSuccess(out);
    assert.equal(stateOf(out, 'uv'), 'failed');
    assert.deepEqual(B.readConfig(freshHome), {}, '没装成不写 backend_dir');
    assert.equal(B.managedInfo({ env: { LINK_BRAIN_HOME: freshHome }, platform: P, home: freshHome }).installed, false);
    // 5e pip 失败（升级）：新目录建了一半，但不切、原环境不动
    failAt = 'pip'; calls.length = 0;
    out = await B.ensureBackend(null, { ...opts, upgrade: true, release: releaseOf('0.5.0') });
    failAt = null;
    notSuccess(out);
    assert.equal(out.code, 'PERMANENT.BAD_PACKAGE'); assert.match(out.message, /安装 link-brain 没成功/);
    assert.equal(stateOf(out, 'install'), 'failed');
    assert.deepEqual(B.readConfig(home), { backend_dir: v3, backend_prev_dir: py }, 'pip 失败：不切');
    assert.ok(fs.existsSync(B.venvBackend(v3, P)), '当前环境还在');
    assert.ok(!fs.existsSync(B.venvBackend(path.join(home, 'py-0.5.0'), P)), '半成品目录里没有后端程序，不会被当成装好的');
    assert.equal(B.managedInfo({ env: opts.env, platform: P, home }).dir, v3);
  }

  server.close();
  // 临时目录清理只是尽力而为：download() 中途断开时，.part 的写入流不会被关掉，句柄一直占到进程退出。
  // Windows 上占着的文件删不干净，rmSync 会报 ENOTEMPTY（CI windows-latest 实测）；这不是本用例要判的东西。
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch {}
  console.log('PASS backend-install paths (1218): file URL round-trip (space / 中文 / # / % / ?), single-argument paths through uv venv + pip + extract, no-shell run(), interrupted download + dead installer + pip failure keep the working backend');
})().catch(e => { console.error(e); server.close(); process.exit(1); });
