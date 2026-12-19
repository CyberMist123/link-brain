"""推送前隐私闸（.githooks/pre-push 调用；fail-closed：扫不了就不许推）。

三种用法（退出码：0 通过 · 1 有命中 · 2 闸跑不了 / 参数不对 / 什么都没扫到）：

    privacy_gate.py [--remote NAME] <sha>...               pre-push：只扫这次要推、远端还没有的提交
    privacy_gate.py --base <sha> [--skip-email] <sha>...   CI：扫 base 之后的提交
    privacy_gate.py --all [--dist 文件...] [--build]       发布前全量体检：被跟踪的整棵树 + 打出来的包

提交模式查四样：
1. 作者/提交者邮箱必须是 GitHub noreply（或 Claude Code 的 noreply@anthropic.com；个人邮箱一旦进公开历史就只能重写历史才能删）。
2. 新增文件的类型：课表、录音、视频、cookie、密钥库、数据库这类私人文件一律不许进仓。
3. 新增行、新增文件名和提交说明：通用密钥特征 + 本机私有特征清单。
4. 新增的二进制文件（图片等）：原始字节里的私有特征（UTF-8 / UTF-16）+ PNG / JPEG 的文字元数据（不做 OCR）。

--all 查被跟踪的全部文件（源码、测试、补丁、fixtures、docs、构建产物 main.js、图片），按上面 2–4 条扫文件名和内容，
外加 LICENSE 必须在。--dist 扫 wheel / sdist：每个成员的名字和内容，且除了打包工具生成的元数据，成员必须是被跟踪的文件
（vault/、*.local.*、cookies.json 这类本机文件一旦被打进去就会报）；wheel / sdist 里也必须带 LICENSE。
--build 在临时目录离线构建 wheel + sdist（有 uv 用 `uv build --offline`，否则 `python -m build --no-isolation`）再按 --dist 扫。

私有特征清单放 `.githooks/private-patterns.local.txt`（`*.local.*` 已被 ignore，不进仓库）：
一行一个字面串，不分大小写，# 开头是注释——主号 id 前缀、私人域名、个人邮箱之类。
写进公开脚本等于自己把它们公开了，所以只能放本机。清单不存在时拒绝；
确实要在没有清单的机器上跑（CI），设 LWA_GATE_NO_PRIVATE=1。

命中只打印位置和规则名，不打印命中的值。
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_REL = Path(".githooks") / "private-patterns.local.txt"

# noreply@anthropic.com：Claude Code 云端会话固定的提交身份（不是个人邮箱），1023 作者同意放行
NOREPLY = re.compile(r"(@users\.noreply\.github\.com|^noreply@github\.com|^noreply@anthropic\.com)$", re.I)
BLOCKED_FILES = re.compile(
    r"(\.(ics|kdbx|pem|p12|pfx|key|m4a|mp3|wav|flac|mp4|mov|db|sqlite)$"
    r"|(^|/)cookies[^/]*\.json$|(^|/)\.env$)",
    re.I,
)
# 白名单：公开仓里有意放的小样本（合成、不含任何私人内容），路径精确匹配。新增要在提交说明里写清来源。
ALLOWED_FILES = {
    "tests/fixtures/tiny-1s.mp4",  # 1 秒合成测试视频（纯色 + 静音，ffmpeg 生成），播放器 / 媒体工具的 UI 用例用
    "link_brain/assets/asr-sample.wav",  # 随包的合成中文 TTS 样例（约 3 秒，9feca05 引入），voice.SAMPLE 自检语音识别用
}
SECRETS = {
    "openai-style key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    "google api key": re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    "github token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    "bark key": re.compile(r"api\.day\.app/[A-Za-z0-9]{10,}"),
    "telegram bot token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "bearer token": re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}"),
    "xhs session cookie": re.compile(r"web_session[\"'=:\s]+[0-9a-f]{20,}", re.I),
    "xhs share token": re.compile(r"xsec_token=AB[A-Za-z0-9%+/=_-]{20,}"),
    "xhs share short link": re.compile(r"xhslink\.cn/o/(?!FakeLink)[A-Za-z0-9]{9,}"),
}
# 本机文件：无论在哪都不该出现在包里（--dist 的显式黑名单；「成员必须是被跟踪文件」那条通常先报）
LOCAL_ONLY = re.compile(
    r"(^|/)(vault|vault-dev|lwa-uitest-vault|\.link-brain|\.venv|node_modules)/"
    r"|(^|/)[^/]*\.local\.[^/]*$|(^|/)cookies[^/]*\.json$|(^|/)\.env$",
    re.I,
)
# 打包工具自己生成的成员（不在 git 里，但不是本机文件）
GENERATED = re.compile(r"^(PKG-INFO|setup\.cfg|[^/]+\.egg-info/.*|[^/]+\.dist-info/.*)$")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".tif", ".tiff")
PLUGIN_BUNDLE = "obsidian-plugins/link-brain-actions/main.js"


class GateError(RuntimeError):
    """闸跑不了（退出 2）。"""


def git(*args, binary=False):
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        cwd=ROOT, capture_output=True,
        **({} if binary else {"encoding": "utf-8", "errors": "replace"}),
    )
    if proc.returncode:
        err = proc.stderr.decode("utf-8", "replace") if binary else proc.stderr
        raise GateError(f"git {' '.join(args[:2])} failed: {err.strip()[:200]}")
    return proc.stdout


def load_private():
    path = ROOT / PRIVATE_REL
    if not path.exists():
        if os.environ.get("LWA_GATE_NO_PRIVATE") == "1":
            return []
        raise GateError(f"missing {PRIVATE_REL.as_posix()} (set LWA_GATE_NO_PRIVATE=1 to run without it)")
    lines = path.read_text(encoding="utf-8").splitlines()
    return [x.strip().lower() for x in lines if x.strip() and not x.strip().startswith("#")]


# 测试里故意埋的假密钥（验证「密钥永远读不到 / 不外泄」用）：值本身写明是占位的才放过，真样子的照拦。
PLACEHOLDER = re.compile(r"never-leak|fake|dummy|example|placeholder|not-a-real", re.I)


def scan_text(text, private):
    """返回命中的规则名（不带值）。"""
    hits = [name for name, rx in SECRETS.items()
            if any(not PLACEHOLDER.search(m.group(0)) for m in rx.finditer(text))]
    low = text.lower()
    hits += [f"private pattern #{i + 1}" for i, pat in enumerate(private) if pat in low]
    return hits


def is_binary(data):
    return b"\0" in data[:8192]


def _png_text(data):
    """PNG 的 tEXt / zTXt / iTXt 文字块（作者、注释、软件里带的路径之类）。"""
    out, pos = [], 8
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + size]
        pos += 12 + size
        try:
            if kind == b"tEXt":
                out.append(body.replace(b"\0", b" ").decode("latin-1"))
            elif kind == b"zTXt":
                key, _, rest = body.partition(b"\0")
                out.append(key.decode("latin-1") + " " + zlib.decompress(rest[1:]).decode("latin-1"))
            elif kind == b"iTXt":
                key, _, rest = body.partition(b"\0")
                compressed, rest = rest[0], rest[2:]
                lang, _, rest = rest.partition(b"\0")
                tkey, _, text = rest.partition(b"\0")
                text = zlib.decompress(text) if compressed else text
                out.append(" ".join(x.decode("utf-8", "replace") for x in (key, lang, tkey, text)))
            elif kind == b"IEND":
                break
        except (zlib.error, IndexError):
            out.append("")  # 坏块：原始字节那一遍照样会扫
    return out


def _jpeg_text(data):
    """JPEG 的 COM 注释段和 APP1 里的 XMP（EXIF 是二进制，靠原始字节那一遍）。"""
    out, pos = [], 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):  # EOI / 图像数据开始：后面没有元数据了
            break
        size = int.from_bytes(data[pos + 2:pos + 4], "big")
        body = data[pos + 4:pos + 2 + size]
        if marker == 0xFE or (marker == 0xE1 and body.startswith(b"http://ns.adobe.com/xap/")):
            out.append(body.decode("utf-8", "replace"))
        pos += 2 + size
    return out


def scan_binary(data, private):
    """二进制文件：私有特征按 UTF-8 / UTF-16LE 原始字节找；图片的文字元数据再按文字规则扫一遍。"""
    low = data.lower()
    hits = [f"private pattern #{i + 1}" for i, pat in enumerate(private)
            if pat.encode("utf-8") in low or pat.encode("utf-16-le") in low]
    texts = _png_text(data) if data.startswith(b"\x89PNG\r\n\x1a\n") else \
        _jpeg_text(data) if data.startswith(b"\xff\xd8") else []
    for t in texts:
        hits += scan_text(t, private)
    return sorted(set(hits))


def scan_blob(label, data, private):
    """一个文件的内容：文本逐行报「文件:行」，二进制报「文件 (binary)」。"""
    if is_binary(data):
        return [f"{label} (binary): {h}" for h in scan_binary(data, private)]
    out = []
    for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        out += [f"{label}:{n}: {h}" for h in scan_text(line, private)]
    return out


def scan_name(path, private):
    return [f"{path}: file name: {h}" for h in scan_text(path, private)]


def blocked_path(path):
    return bool(BLOCKED_FILES.search(path)) and path not in ALLOWED_FILES


def added_paths(sha):
    """这个提交新增 / 改名 / 复制 / 修改进来的文件路径。

    1008：文件类型不能从 -p 补丁里的「+++ b/<路径>」认——二进制文件（mp4、db、kdbx…）的补丁只有一行
    「Binary files … differ」，没有 +++ 行，旧写法整个漏检。改从 --name-status 拿路径（-z：带空格 / 中文的名字原样）。"""
    out = git("diff-tree", "--root", "-r", "-z", "--no-renames", "--name-status", "--diff-filter=ACMRT", sha)
    parts = [x for x in out.split("\0") if x != ""]
    if parts and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
        parts = parts[1:]  # 单个提交时开头是提交号
    return [parts[i + 1] for i in range(0, len(parts) - 1, 2)]


def binary_paths(sha):
    """这个提交里 git 当二进制处理的文件（numstat 记成 - -）：补丁里看不到内容，要单独取出来扫。"""
    out = git("diff-tree", "--root", "-r", "-z", "--no-renames", "--numstat", "--diff-filter=ACMRT", sha)
    parts = [x for x in out.split("\0") if x != ""]
    if parts and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
        parts = parts[1:]
    return [p.split("\t", 2)[2] for p in parts if p.startswith("-\t-\t")]


def scan_commit(sha, private, check_email=True):
    problems = []
    # 邮箱规则防的是作者个人邮箱进公开历史。只有 CI 入口（--base … --skip-email）才关得掉：pre-push 钩子不传这个开关，
    # 环境变量也不认（1025 Codex 审：原来的 LWA_GATE_SKIP_EMAIL 在本机 shell 里设上同样生效，等于给闸留了个口子）
    if check_email:
        who = git("show", "-s", "--format=%ae%n%ce", sha).split()
        if any(not NOREPLY.search(email) for email in who):
            problems.append("author/committer email is not a GitHub noreply address")
    message = git("show", "-s", "--format=%B", sha)
    problems += [f"commit message: {h}" for h in scan_text(message, private)]
    for path in added_paths(sha):
        if blocked_path(path):
            problems.append(f"{path}: private file type")
        problems += scan_name(path, private)
    for path in binary_paths(sha):
        data = git("cat-file", "blob", f"{sha}:{path}", binary=True)
        problems += [f"{path}: {h} (binary)" for h in scan_binary(data, private)]
    diff = git("diff-tree", "-p", "--root", "-r", "-U0", "--no-color", "--no-ext-diff", sha)
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            name = line[4:].rstrip()  # 带空格的文件名 git 会在末尾补一个 tab
            path = None if name == "/dev/null" else name.removeprefix("b/")
        elif line.startswith("+") and path:
            problems += [f"{path}: {h}" for h in scan_text(line[1:], private)]
    return sorted(set(problems))


def tracked_files():
    return [p for p in git("ls-files", "-z").split("\0") if p]


def scan_tree(private):
    """--all：被跟踪的每个文件（工作区里的内容），返回 (命中, 统计)。一个文件都没扫到算闸跑不了。"""
    files = tracked_files()
    if not files:
        raise GateError("no tracked files to scan")
    problems, stats = [], {"files": 0, "text": 0, "binary": 0, "patch": 0, "image": 0, "bundle": False}
    for path in files:
        if blocked_path(path):
            problems.append(f"{path}: private file type")
        problems += scan_name(path, private)
        disk = ROOT / path
        if not disk.is_file():
            problems.append(f"{path}: tracked but missing on disk (not scanned)")
            continue
        data = disk.read_bytes()
        problems += scan_blob(path, data, private)
        stats["files"] += 1
        stats["binary" if is_binary(data) else "text"] += 1
        stats["patch"] += path.endswith((".patch", ".diff"))
        stats["image"] += path.lower().endswith(IMAGE_EXT)
        stats["bundle"] = stats["bundle"] or path == PLUGIN_BUNDLE
    if stats["files"] == 0:
        raise GateError("tracked files listed but none could be read")
    lic = [p for p in files if re.fullmatch(r"LICEN[CS]E(\.[A-Za-z]+)?", p)]
    if not lic or not any((ROOT / p).is_file() and (ROOT / p).stat().st_size for p in lic):
        problems.append("LICENSE: missing or empty at repository root")
    return sorted(set(problems)), stats


def _archive_members(path):
    """(成员名, 内容) 列表。sdist 去掉最外层的 <名字>-<版本>/。"""
    name = path.name.lower()
    if name.endswith((".whl", ".zip")):
        with zipfile.ZipFile(path) as z:
            return [(i.filename, z.read(i)) for i in z.infolist() if not i.is_dir()], False
    if name.endswith((".tar.gz", ".tgz", ".tar")):
        with tarfile.open(path) as t:
            out = []
            for m in t.getmembers():
                if m.isfile():
                    out.append((m.name.split("/", 1)[1] if "/" in m.name else m.name, t.extractfile(m).read()))
            return out, True
    raise GateError(f"{path.name}: not a wheel / sdist (.whl / .zip / .tar.gz)")


def scan_dist(paths, private, tracked=None):
    """--dist：包里每个成员的名字和内容；成员必须是被跟踪的文件或打包工具生成的元数据；必须带 LICENSE。"""
    tracked = set(tracked_files()) if tracked is None else set(tracked)
    problems, members_total = [], 0
    for p in paths:
        p = Path(p)
        if not p.is_file():
            raise GateError(f"{p}: no such archive")
        members, is_sdist = _archive_members(p)
        if not members:
            raise GateError(f"{p.name}: archive is empty")
        members_total += len(members)
        has_license = False
        for member, data in members:
            label = f"{p.name}!{member}"
            if LOCAL_ONLY.search(member):
                problems.append(f"{label}: local-only file packaged")
            elif member not in tracked and not GENERATED.match(member):
                problems.append(f"{label}: not a tracked file")
            if blocked_path(member):
                problems.append(f"{label}: private file type")
            has_license = has_license or re.search(r"(^|/)LICEN[CS]E(\.[A-Za-z]+)?$", member) is not None
            problems += [f"{p.name}!{h}" for h in scan_name(member, private)]
            problems += scan_blob(label, data, private)
        if not has_license:
            problems.append(f"{p.name}: no LICENSE inside ({'sdist' if is_sdist else 'wheel'})")
    return sorted(set(problems)), members_total


def build_dists(outdir):
    """离线构建 wheel + sdist 到 outdir（不联网装构建依赖：缺了就报闸跑不了）。"""
    if shutil.which("uv"):
        cmd = ["uv", "build", "--offline", "--out-dir", str(outdir)]
    else:
        cmd = [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(outdir)]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace")
    built = sorted(p for p in Path(outdir).iterdir() if p.name.endswith((".whl", ".tar.gz")))
    if proc.returncode or not any(p.name.endswith(".whl") for p in built) \
            or not any(p.name.endswith(".tar.gz") for p in built):
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or [""]
        raise GateError(f"offline build failed ({cmd[0]}): {tail[0][:200]}")
    return built


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # 参数不对：说明 + 退出 2（不许当成「没东西要扫」放行）
        self.print_usage(sys.stderr)
        print(f"privacy gate: bad arguments: {message}", file=sys.stderr)
        raise SystemExit(2)


def parse_args(argv):
    ap = _Parser(prog="privacy_gate.py", allow_abbrev=False,
                 description="Push privacy gate. Exit 0 = clean, 1 = hits, 2 = could not run / bad args / nothing scanned.")
    ap.add_argument("--remote", default=None, help="pre-push: skip commits already on this remote (default origin)")
    ap.add_argument("--base", default=None, help="CI: scan commits after this sha")
    ap.add_argument("--skip-email", action="store_true", help="CI only, needs --base")
    ap.add_argument("--all", action="store_true", help="scan every tracked file in the working tree")
    ap.add_argument("--dist", nargs="+", default=[], metavar="ARCHIVE", help="scan wheel / sdist archives")
    ap.add_argument("--build", action="store_true", help="build wheel + sdist offline into a temp dir and scan them")
    ap.add_argument("shas", nargs="*", help="commit shas (40 hex) for commit mode")
    a = ap.parse_args(argv)
    bad = [s for s in a.shas if not re.fullmatch(r"[0-9a-f]{40}", s)]
    if bad:
        ap.error(f"not a 40-hex commit sha: {bad[0][:60]!r}")
    if a.base is not None and not re.fullmatch(r"[0-9a-f]{40}", a.base):
        ap.error("--base needs a 40-hex commit sha")
    if a.skip_email and a.base is None:
        ap.error("--skip-email only works together with --base")
    if a.base is not None and a.remote is not None:
        ap.error("--base and --remote are mutually exclusive")
    tree_mode = a.all or a.dist or a.build
    if a.shas and tree_mode:
        ap.error("commit shas cannot be combined with --all / --dist / --build")
    if (a.base is not None or a.remote is not None) and not a.shas:
        ap.error("--remote / --base need at least one commit sha to scan")
    if not a.shas and not tree_mode:
        ap.error("nothing to scan: give commit shas, or --all / --dist / --build")
    return a


def run_commits(a, private):
    for sha in a.shas:
        if git("cat-file", "-t", sha).strip() != "commit":
            raise GateError(f"{sha[:8]} is not a commit")
    remote = a.remote or "origin"
    if a.base is not None:
        commits = git("rev-list", *a.shas, f"^{a.base}").split()
        if not commits:
            raise GateError(f"no commits between --base {a.base[:8]} and the given tips: nothing scanned")
    else:
        exclude = [f"--remotes={remote}"] if git("for-each-ref", f"refs/remotes/{remote}").strip() else []
        commits = git("rev-list", *a.shas, "--not", *exclude).split() if exclude else git("rev-list", *a.shas).split()
    blocked = {}
    for sha in commits:
        found = scan_commit(sha, private, check_email=not a.skip_email)
        if found:
            blocked[sha] = found
    where = f"after base {a.base[:8]}" if a.base is not None else f"not yet on {remote}"
    if commits:
        print(f"privacy gate: scanned {len(commits)} commit(s) {where}")
    else:
        # rev-list 已经证明每个 tip 都在远端分支上：这次推送不带任何新内容（例如把已推过的提交挂到新分支名上）
        print(f"privacy gate: 0 new commits - all {len(a.shas)} tip(s) already on {remote}; nothing new to publish")
    for sha, found in blocked.items():
        for item in found:
            print(f"  BLOCK {sha[:8]} {item}", file=sys.stderr)
    return 1 if blocked else 0


def run_tree(a, private):
    problems = []
    if a.all:
        found, st = scan_tree(private)
        problems += found
        print(f"privacy gate --all: scanned {st['files']} tracked file(s): {st['text']} text, {st['binary']} binary, "
              f"{st['patch']} patch, {st['image']} image; plugin bundle main.js: {'yes' if st['bundle'] else 'not tracked'}")
    dists = list(a.dist)
    tmp = None
    try:
        if a.build:
            tmp = tempfile.mkdtemp(prefix="lwa-gate-dist-")
            dists += build_dists(tmp)
        if dists:
            found, n = scan_dist(dists, private)
            problems += found
            print(f"privacy gate --dist: scanned {n} member(s) in {len(dists)} archive(s): "
                  + ", ".join(Path(d).name for d in dists))
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    for item in problems:
        print(f"  BLOCK {item}", file=sys.stderr)
    return 1 if problems else 0


def main(argv):
    try:
        a = parse_args(argv)
    except SystemExit as exc:  # argparse 自己的 --help（0）和参数错误（2）
        return int(exc.code or 0)
    try:
        private = load_private()
        return run_commits(a, private) if a.shas else run_tree(a, private)
    except Exception as exc:  # noqa: BLE001 - fail-closed：闸自己出错也不许推
        print(f"privacy gate could not run: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
