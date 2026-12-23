# reader-release「版本号与上游基线」一步的离线测试（1223，#5）。
# 为什么：reader/UPSTREAM 在仓库里是 CRLF，ubuntu runner 上 read 会把行尾 \r 留在 sha 末尾，格式检查在编译前就拒掉；
#   普通 test 工作流不跑发布工作流，所以这里把那一步的脚本原样从 YAML 里取出来，用 bash 喂合成的 UPSTREAM 跑。
# 不做什么：不碰网络、不 clone 上游、不触发发布；只替换两个 ${{ }} 表达式（手动触发 + 合成版本号）。
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "reader-release.yml"
STEP_NAME = "版本号与上游基线"
REPO = "https://example.invalid/upstream.git"
SHA = "0123456789abcdef0123456789abcdef01234567"


def _bash():
    exe = shutil.which("bash")
    # Windows 上 System32\bash.exe 是 WSL 入口，路径和 cwd 都对不上；只认 Git for Windows 那种
    if not exe or (os.name == "nt" and "system32" in exe.lower()):
        return None
    try:
        ok = subprocess.run([exe, "-c", "echo ok"], capture_output=True, timeout=30).stdout.strip() == b"ok"
    except (OSError, subprocess.SubprocessError):
        ok = False
    return exe if ok else None


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="没有可用的 bash")


def _step_script() -> str:
    wf = yaml.safe_load(WORKFLOW.read_text("utf-8"))
    steps = [s for s in wf["jobs"]["build"]["steps"] if s.get("name") == STEP_NAME]
    assert len(steps) == 1, f"reader-release.yml 里找不到唯一的「{STEP_NAME}」步骤"
    run = steps[0]["run"]
    run = run.replace("${{ github.event_name }}", "workflow_dispatch").replace("${{ github.event.inputs.version }}", "0.0.1")
    assert "${{" not in run, "这一步多了新的 ${{ }} 表达式，测试要跟着替换"
    return run


def _run(tmp_path: Path, upstream: bytes):
    (tmp_path / "reader").mkdir()
    (tmp_path / "reader" / "UPSTREAM").write_bytes(upstream)
    (tmp_path / "step.sh").write_bytes(_step_script().encode("utf-8"))
    env = {**os.environ, "GITHUB_OUTPUT": "out.txt", "LC_ALL": "C.UTF-8"}
    p = subprocess.run([BASH, "step.sh"], cwd=tmp_path, env=env, capture_output=True, timeout=60)
    out_file = tmp_path / "out.txt"
    out = dict(line.split("=", 1) for line in out_file.read_text("utf-8").splitlines()) if out_file.exists() else {}
    return p.returncode, out, p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")


def _good(eol: bytes) -> bytes:
    lines = [b"# \xe6\xb3\xa8\xe9\x87\x8a", b"", b"  \t", b"# second comment", REPO.encode() + b" " + SHA.encode(), b"# tail"]
    return eol.join(lines) + eol


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"], ids=["LF", "CRLF"])
def test_upstream_lf_and_crlf_parse_same(tmp_path, eol):
    code, out, log = _run(tmp_path, _good(eol))
    assert code == 0, log
    assert out["repo"] == REPO and out["sha"] == SHA and out["tag"] == "reader-v0.0.1"


def test_real_upstream_file_parses(tmp_path):
    raw = (ROOT / "reader" / "UPSTREAM").read_bytes()
    code, out, log = _run(tmp_path, raw)
    assert code == 0, log
    assert len(out["sha"]) == 40 and "\r" not in out["repo"] + out["sha"]
    first = next(ln for ln in raw.decode("utf-8").splitlines() if ln.strip() and not ln.startswith("#"))
    assert first.split() == [out["repo"], out["sha"]]


@pytest.mark.parametrize("record", [
    REPO.encode() + b" " + SHA[:-1].encode(),                    # 39 位
    REPO.encode() + b" " + SHA.upper().encode(),                 # 大写
    REPO.encode(),                                               # 少 sha
    REPO.encode() + b" " + SHA.encode() + b" extra",             # 多一列
    REPO.encode() + b" " + SHA[:20].encode() + b"\r" + SHA[20:].encode(),  # 行中间的 \r 不算行尾，照拒
], ids=["short", "upper", "missing-sha", "extra-field", "mid-cr"])
@pytest.mark.parametrize("eol", [b"\n", b"\r\n"], ids=["LF", "CRLF"])
def test_bad_record_still_rejected(tmp_path, record, eol):
    code, out, log = _run(tmp_path, b"# c" + eol + eol + record + eol)
    assert code != 0 and "sha" not in out, log


@pytest.mark.parametrize("body", [b"", b"# only\r\n\r\n  \r\n", b"# only\n\n"], ids=["empty", "comments-CRLF", "comments-LF"])
def test_no_record_rejected(tmp_path, body):
    code, out, log = _run(tmp_path, body)
    assert code != 0 and "sha" not in out, log
