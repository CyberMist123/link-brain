"""1218 第二批：暂停 / 停用 / 卸载之后，后台定时任务被拉起时不再用号；「退出」只删这个收藏库自己的后台任务。
合成目录、假计划任务，不起真进程、不联网、不碰号。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from link_brain import ai_config, nightly, storage, sync_schedule

PID = ai_config.PLUGIN_ID


def _obsidian(root: Path, *, installed=True, enabled=True) -> Path:
    obs = root / ".obsidian"
    obs.mkdir(parents=True, exist_ok=True)
    (obs / "community-plugins.json").write_text(json.dumps([PID] if enabled else ["other"]), encoding="utf-8")
    if installed:
        (obs / "plugins" / PID).mkdir(parents=True, exist_ok=True)
        (obs / "plugins" / PID / "manifest.json").write_text("{}", encoding="utf-8")
    return obs


@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "库"
    v.mkdir()
    monkeypatch.setenv(storage.ENV_VAULT, str(v))
    monkeypatch.delenv("LINK_BRAIN_OBSIDIAN_DIR", raising=False)
    return v


def test_presence_enabled_disabled_missing_unknown(vault):
    assert ai_config.plugin_presence() == "unknown", "没有 Obsidian：纯命令行用，照旧"
    _obsidian(vault)
    assert ai_config.plugin_presence() == "enabled"
    _obsidian(vault, enabled=False)
    assert ai_config.plugin_presence() == "disabled"
    import shutil
    shutil.rmtree(vault / ".obsidian" / "plugins")
    assert ai_config.plugin_presence() == "missing", "卸载了（.obsidian 在、插件目录没了）"


def test_presence_ignores_unrelated_obsidian_above_and_uses_recorded_dir(tmp_path, monkeypatch):
    """收藏库挂在别的 Obsidian 库里：只认装着本插件的那个；上层碰巧有个别的 .obsidian 不算。插件记过的目录优先。"""
    outer = tmp_path / "盘根"
    v = outer / "大库" / "收藏"
    v.mkdir(parents=True)
    monkeypatch.setenv(storage.ENV_VAULT, str(v))
    monkeypatch.delenv("LINK_BRAIN_OBSIDIAN_DIR", raising=False)
    _obsidian(outer, installed=False)                    # 上层一个没装本插件的 Obsidian 库
    assert ai_config.plugin_presence() == "unknown"
    real = _obsidian(outer / "大库")                      # 真正装着插件的那个
    assert ai_config.plugin_presence() == "enabled"
    storage.write_json(storage.user_config_path(), {"obsidian_dirs": {str(v): str(real)}})
    import shutil
    shutil.rmtree(real / "plugins")
    assert ai_config.plugin_presence() == "missing", "插件记过自己在哪：那里没了就是卸载"


@pytest.mark.parametrize("state", ["disabled", "missing"])
def test_nightly_trigger_after_disable_or_uninstall_runs_nothing(vault, monkeypatch, capsys, state):
    """模拟卸载 / 停用后到了定时：夜跑一步都不跑（不退回默认设置接着用号）。"""
    _obsidian(vault, installed=state != "missing", enabled=state != "disabled")
    if state == "missing":
        (vault / ".obsidian" / "plugins").mkdir(exist_ok=True)
    monkeypatch.setattr(nightly.Nightly, "run", lambda self: pytest.fail("停用 / 卸载后不该起夜跑"))
    monkeypatch.setattr("link_brain.procs.run_child", lambda *a, **k: pytest.fail("不该起任何子进程"))
    args = SimpleNamespace(vault=str(vault), budget_min=405, log=None, retry_wait_min=25, dry_run=False)
    code = nightly.run(args)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["end_reason"] == "plugin_off" and not out["ran"]
    assert ("停用" if state == "disabled" else "卸载") in out["message"]


def test_nightly_still_runs_when_obsidian_is_just_closed(vault, monkeypatch, capsys):
    """正常关掉 Obsidian：插件还是启用着，夜跑照常。"""
    _obsidian(vault)
    ran = []
    monkeypatch.setattr(nightly.Nightly, "run", lambda self: ran.append(1) or self._result(0, "ok", ran=True))
    nightly.run(SimpleNamespace(vault=str(vault), budget_min=405, log=None, retry_wait_min=25, dry_run=False))
    assert ran == [1]


def test_bili_schedule_and_remote_service_stop_too(vault, monkeypatch, capsys):
    _obsidian(vault, enabled=False)
    from link_brain.sources.bilibili import sync as bili_sync
    monkeypatch.setattr(ai_config, "load", lambda: pytest.fail("停用后 B 站定时不该读设置往下跑"))
    assert bili_sync.run(SimpleNamespace(vault=str(vault), from_settings=True)) == 0
    assert "已停用" in json.loads(capsys.readouterr().out.strip().splitlines()[-1])["message"]
    from link_brain.remote import cli as remote_cli
    monkeypatch.setattr("link_brain.remote.server.serve", lambda *a, **k: pytest.fail("停用后远程阅读服务不该起"))
    assert remote_cli.run(SimpleNamespace(remote_command="serve", vault=str(vault), settings=None, state_dir=None)) == 0


def test_remove_all_only_removes_this_vaults_own_tasks(vault, monkeypatch):
    states = {sync_schedule.nightly_task_name(): "mine", sync_schedule.bili_task_name(): "other", "LwaMcp": "none"}
    monkeypatch.setattr(sync_schedule, "task_vault_state", lambda name, v, platform=None: states.get(name, "none"))
    removed = []
    monkeypatch.setattr(sync_schedule, "uninstall_nightly", lambda platform=None: removed.append("nightly") or {"ok": True})
    monkeypatch.setattr(sync_schedule, "uninstall_bili", lambda platform=None: removed.append("bili") or {"ok": True})
    monkeypatch.setattr("link_brain.remote.task.unregister", lambda *a, **k: removed.append("remote") or {"ok": True})
    out = sync_schedule.remove_all(str(vault))
    assert removed == ["nightly"], "别的库的 B 站任务、不存在的远程任务都不动"
    assert out["ok"] and "别的收藏库" in out["message"] and "文件都还在" in out["message"]


def test_remove_all_never_touches_the_legacy_nightly_script(vault, monkeypatch):
    monkeypatch.setenv("LINK_BRAIN_NIGHTLY_TASK", "XhsFavSync")
    monkeypatch.setattr(sync_schedule, "task_vault_state", lambda *a, **k: pytest.fail("旧夜跑脚本的任务连查都不查"))
    monkeypatch.setattr(sync_schedule, "uninstall_bili", lambda platform=None: {"ok": True})
    monkeypatch.setattr("link_brain.remote.task.unregister", lambda *a, **k: {"ok": True})
    states = iter(["none", "none"])
    monkeypatch.setattr(sync_schedule, "task_vault_state", lambda name, v, platform=None: next(states))
    out = sync_schedule.remove_all(str(vault))
    assert "XhsFavSync（旧夜跑脚本的任务，不碰）" in out["message"]


def test_task_vault_state_reads_the_action_arguments(vault, monkeypatch):
    monkeypatch.setattr(sync_schedule, "_ps", lambda cmd: (True, f'-m link_brain nightly --vault "{vault}"'))
    assert sync_schedule.task_vault_state("X", str(vault), platform="win32") == "mine"
    monkeypatch.setattr(sync_schedule, "_ps", lambda cmd: (True, '-m link_brain nightly --vault "D:\\别的库"'))
    assert sync_schedule.task_vault_state("X", str(vault), platform="win32") == "other"
    monkeypatch.setattr(sync_schedule, "_ps", lambda cmd: (True, "NONE"))
    assert sync_schedule.task_vault_state("X", str(vault), platform="win32") == "none"
