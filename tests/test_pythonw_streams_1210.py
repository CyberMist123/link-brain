"""1210：计划任务 LinkBrainBiliSync 用 pythonw.exe 跑 `-m link_brain bilibili sync --from-settings`，
pythonw 下 sys.stdout / sys.stderr 是 None。同步本身做完了，收尾 read.dump_json 写结果 JSON 时
`sys.stdout.write` → AttributeError: 'NoneType' object has no attribute 'write'，problems.jsonl 连着 3 天
登记「cli.bilibili 中途出错」。入口先把 None 的流接到 os.devnull；dump_json 自己也兜一道。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import link_brain
from link_brain import cli, problems, read


def _no_std_streams(monkeypatch) -> None:
    # 要在用例体里设：pytest 的输出捕获在 fixture 之后、用例开跑前会把 sys.stdout / stderr 换回它自己的
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)


def test_bilibili_sync_under_pythonw_streams_does_not_crash(monkeypatch, tmp_path):
    from link_brain.sources.bilibili import sync as bili_sync

    def fake_run(args):
        # 真 run 的收尾：结果 JSON 走 dump_json；第三方库（yt-dlp）进度直接 .write 到 stderr
        sys.stderr.write("[download] 42%\n")
        sys.stderr.flush()
        read.dump_json(read.outcome({"synced": 1}, ok=True, message="同步完了"))
        return cli.EXIT_OK

    monkeypatch.setattr(bili_sync, "run", fake_run)
    _no_std_streams(monkeypatch)
    code = cli.main(["bilibili", "sync", "--from-settings", "--vault", str(tmp_path / "vault")])
    assert code == cli.EXIT_OK, "修前：dump_json 里 sys.stdout.write → AttributeError → 记成 cli.bilibili 中途出错"
    assert sys.stdout is not None and sys.stderr is not None
    assert not [r for r in problems.load(include_resolved=False) if r.get("step") == "cli.bilibili"]


def test_ensure_std_streams_rebinds_only_missing(monkeypatch):
    keep = sys.stderr
    monkeypatch.setattr(sys, "stdout", None)
    link_brain.ensure_std_streams()
    assert sys.stdout is not None and sys.stderr is keep, "有的流不动（pytest 捕获 / 真管道照旧）"
    sys.stdout.write("丢进 devnull 🙂\n")
    sys.stdout.flush()


def test_dump_json_without_stdout_is_silent(monkeypatch):
    _no_std_streams(monkeypatch)
    read.dump_json({"ok": True, "message": "没人收也不崩"})


@pytest.mark.skipif(os.name != "nt", reason="pythonw.exe 只有 Windows 有")
def test_real_pythonw_module_entry_exits_clean(tmp_path):
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        pytest.skip("这个解释器旁边没有 pythonw.exe")
    repo = Path(link_brain.__file__).resolve().parent.parent
    marker = tmp_path / "done.txt"
    # 真的 pythonw：stdout/stderr 都是 None；走 -m link_brain 的入口，再让 dump_json 写一行
    code = ("import runpy, sys; sys.argv=['link_brain','version']\n"
            "assert sys.stdout is None and sys.stderr is None\n"
            "try:\n    runpy.run_module('link_brain', run_name='__main__')\n"
            "except SystemExit as e:\n"
            f"    open(r'{marker}', 'w').write(str(e.code))\n")
    env = {**os.environ, "PYTHONPATH": str(repo), "LINK_BRAIN_VAULT": str(tmp_path / "vault")}
    subprocess.run([str(pyw), "-c", code], cwd=str(tmp_path), env=env, timeout=120, check=False)
    assert marker.read_text() == "0"
