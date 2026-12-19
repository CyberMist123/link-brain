"""1218 隐私闸不许空跑报绿：参数不认识 / 什么都没扫到 / 私有清单缺失 → 非 0；--all 扫整棵被跟踪的树，--dist 扫 wheel / sdist。

全部用 tmp 里的假仓库和假清单（合成串），不读本机真清单。
"""

import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import privacy_gate as gate  # noqa: E402

SECRET = "zz-synthetic-handle"   # 假的「私有特征」
SHA0 = "0" * 40


def _git(root, *a):
    return subprocess.run(["git", *a], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "x@users.noreply.github.com")
    _git(tmp_path, "config", "user.name", "x")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / ".gitignore").write_text("*.local.*\n", encoding="utf-8")   # 和真仓一样：清单不进 git
    (tmp_path / ".githooks").mkdir()
    (tmp_path / ".githooks" / "private-patterns.local.txt").write_text(f"# 注释\n{SECRET}\n", encoding="utf-8")
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.delenv("LWA_GATE_NO_PRIVATE", raising=False)
    return tmp_path


def _commit(root, files, msg="add"):
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", msg)
    return _git(root, "rev-parse", "HEAD")


def _png_with_text(text):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"tEXt", b"Comment\x00" + text.encode("latin-1"))
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


# ---- 参数：不认识 / 没东西扫 → 2 ------------------------------------------------

@pytest.mark.parametrize("argv", [
    [],                                   # 以前空跑返回 0
    ["--bogus"],
    ["--al"],                             # 不许缩写
    ["--remote", "origin"],               # 有 remote 没 sha
    ["--base", SHA0],
    ["not-a-sha"],
    ["--skip-email", SHA0],               # --skip-email 只跟 --base
    ["--all", SHA0],                      # 两种模式不能混
    ["--base", SHA0, "--remote", "origin", SHA0],
    ["--base", "abc", SHA0],
])
def test_bad_or_empty_arguments_exit_2(argv, capsys):
    assert gate.main(argv) == 2
    assert "bad arguments" in capsys.readouterr().err


def test_missing_private_list_refuses(repo, capsys):
    _commit(repo, {"LICENSE": "MIT\n", "a.py": "x = 1\n"})
    (repo / ".githooks" / "private-patterns.local.txt").unlink()
    assert gate.main(["--all"]) == 2
    assert "missing .githooks/private-patterns.local.txt" in capsys.readouterr().err


def test_missing_private_list_allowed_only_with_env(repo, monkeypatch):
    _commit(repo, {"LICENSE": "MIT\n", "a.py": "x = 1\n"})
    (repo / ".githooks" / "private-patterns.local.txt").unlink()
    monkeypatch.setenv("LWA_GATE_NO_PRIVATE", "1")
    assert gate.main(["--all"]) == 0


# ---- --all：整棵被跟踪的树 --------------------------------------------------------

def test_all_on_empty_repo_is_not_green(repo, capsys):
    assert gate.main(["--all"]) == 2
    assert "no tracked files" in capsys.readouterr().err


def test_all_clean_tree_passes(repo, capsys):
    _commit(repo, {"LICENSE": "MIT\n", "src/a.py": "x = 1\n", "reader/x.patch": "+ok\n"})
    assert gate.main(["--all"]) == 0
    out = capsys.readouterr().out
    assert "scanned 4 tracked file(s)" in out and "1 patch" in out


def test_all_reports_every_surface_without_printing_values(repo, capsys):
    _commit(repo, {
        "LICENSE": "MIT\n",
        "src/a.py": "x = 1\ny = 'path/" + SECRET.upper() + "/z'\n",             # 不分大小写
        "tests/test_b.py": "ok\n",
        "reader/link.patch": "+++ b/x.go\n+const id = \"" + SECRET + "\"\n",
        "obsidian-plugins/link-brain-actions/main.js": "var a = 1;\n// " + SECRET + "\n",
        f"docs/{SECRET}-notes.md": "fine\n",                                     # 文件名
        "docs/shot.png": _png_with_text("author " + SECRET),                     # 图片文字元数据
        "docs/raw.bin": b"\x00\x01" + SECRET.encode("utf-16-le") + b"\x00",      # 二进制里的 UTF-16
        "data/cookies.json": "{}\n",                                             # 私人文件类型
    })
    assert gate.main(["--all"]) == 1
    cap = capsys.readouterr()
    err = cap.err
    assert "src/a.py:2: private pattern #1" in err
    assert "reader/link.patch:2: private pattern #1" in err
    assert "obsidian-plugins/link-brain-actions/main.js:2: private pattern #1" in err
    assert f"docs/{SECRET}-notes.md: file name: private pattern #1" in err   # 文件名本身就是位置
    assert "docs/shot.png (binary): private pattern #1" in err
    assert "docs/raw.bin (binary): private pattern #1" in err
    assert "data/cookies.json: private file type" in err
    assert "main.js: yes" in cap.out and "1 image" in cap.out
    # 除了文件名那一条，不打印命中的值
    assert err.replace(f"docs/{SECRET}-notes.md", "").lower().count(SECRET) == 0


def test_all_requires_license(repo, capsys):
    _commit(repo, {"src/a.py": "x = 1\n"})
    assert gate.main(["--all"]) == 1
    assert "LICENSE: missing" in capsys.readouterr().err


def test_all_secret_regex_still_applies(repo, capsys):
    realish = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    _commit(repo, {"LICENSE": "MIT\n", "a.txt": "token " + realish + "\n"})
    assert gate.main(["--all"]) == 1
    assert "a.txt:1: github token" in capsys.readouterr().err


# ---- --dist：wheel / sdist ---------------------------------------------------------

def _wheel(path, members):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


def test_dist_clean_wheel_passes(repo, tmp_path):
    _commit(repo, {"LICENSE": "MIT\n", "pkg/__init__.py": "x = 1\n"})
    whl = _wheel(tmp_path / "pkg-0.1-py3-none-any.whl", {
        "pkg/__init__.py": "x = 1\n",
        "pkg-0.1.dist-info/METADATA": "Name: pkg\n",
        "pkg-0.1.dist-info/licenses/LICENSE": "MIT\n",
    })
    assert gate.main(["--dist", str(whl)]) == 0


def test_dist_flags_local_files_untracked_members_and_missing_license(repo, tmp_path, capsys):
    _commit(repo, {"LICENSE": "MIT\n", "pkg/__init__.py": "x = 1\n"})
    whl = _wheel(tmp_path / "pkg-0.1-py3-none-any.whl", {
        "pkg/__init__.py": "x = 1\n",
        "pkg/stray.py": "y = 2\n",                     # 本机有、git 里没有
        "pkg/assets/data.local.json": "{}",
        "vault/_archive/a.md": "note\n",
        "pkg/cookies.json": "{}",
        "pkg/leak.txt": "id " + SECRET + "\n",
        "pkg-0.1.dist-info/METADATA": "Name: pkg\n",
    })
    assert gate.main(["--dist", str(whl)]) == 1
    err = capsys.readouterr().err
    assert "pkg/stray.py: not a tracked file" in err
    assert "pkg/assets/data.local.json: local-only file packaged" in err
    assert "vault/_archive/a.md: local-only file packaged" in err
    assert "pkg/cookies.json: local-only file packaged" in err
    assert "pkg/leak.txt:1: private pattern #1" in err
    assert "no LICENSE inside (wheel)" in err


def test_dist_sdist_strips_top_dir(repo, tmp_path):
    import io
    import tarfile
    _commit(repo, {"LICENSE": "MIT\n", "pkg/__init__.py": "x = 1\n"})
    sd = tmp_path / "pkg-0.1.tar.gz"
    with tarfile.open(sd, "w:gz") as t:
        for name, data in {"pkg-0.1/LICENSE": b"MIT\n", "pkg-0.1/pkg/__init__.py": b"x = 1\n",
                           "pkg-0.1/PKG-INFO": b"Name: pkg\n", "pkg-0.1/pkg.egg-info/SOURCES.txt": b"x\n"}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    assert gate.main(["--dist", str(sd)]) == 0


@pytest.mark.parametrize("kind", ["empty", "missing", "wrong-type"])
def test_dist_nothing_to_scan_is_not_green(repo, tmp_path, kind):
    _commit(repo, {"LICENSE": "MIT\n"})
    if kind == "empty":
        target = _wheel(tmp_path / "e-0.1-py3-none-any.whl", {})
    elif kind == "missing":
        target = tmp_path / "nope.whl"
    else:
        target = tmp_path / "x.txt"
        target.write_text("x", encoding="utf-8")
    assert gate.main(["--dist", str(target)]) == 2


# ---- 提交模式 -------------------------------------------------------------------

def test_commit_message_and_binary_metadata_blocked(repo, capsys):
    base = _commit(repo, {"LICENSE": "MIT\n"})
    tip = _commit(repo, {"shot.png": _png_with_text(SECRET)}, msg=f"add shot for {SECRET}")
    assert gate.main(["--base", base, tip]) == 1
    err = capsys.readouterr().err
    assert "commit message: private pattern #1" in err
    assert "shot.png: private pattern #1 (binary)" in err
    assert SECRET not in err


def test_commit_new_file_name_blocked(repo, capsys):
    base = _commit(repo, {"LICENSE": "MIT\n"})
    tip = _commit(repo, {f"notes/{SECRET}.md": "fine\n"})
    assert gate.main(["--base", base, tip]) == 1
    assert "file name: private pattern #1" in capsys.readouterr().err


def test_base_with_no_new_commits_is_not_green(repo, capsys):
    tip = _commit(repo, {"LICENSE": "MIT\n"})
    assert gate.main(["--base", tip, tip]) == 2
    assert "nothing scanned" in capsys.readouterr().err


def test_unknown_commit_is_not_green(repo):
    _commit(repo, {"LICENSE": "MIT\n"})
    assert gate.main(["--remote", "origin", "1" * 40]) == 2


def test_remote_mode_scans_new_and_explains_already_pushed(repo, capsys):
    first = _commit(repo, {"LICENSE": "MIT\n"})
    _git(repo, "update-ref", "refs/remotes/origin/main", first)
    tip = _commit(repo, {"a.py": "x = 1\n"})
    assert gate.main(["--remote", "origin", tip]) == 0
    assert "scanned 1 commit(s) not yet on origin" in capsys.readouterr().out
    # 已经在远端上的提交挂到新分支名：rev-list 证明没有新内容，明说而不是默默放行
    assert gate.main(["--remote", "origin", first]) == 0
    assert "0 new commits - all 1 tip(s) already on origin" in capsys.readouterr().out
