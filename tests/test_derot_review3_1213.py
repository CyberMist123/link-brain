"""1213 第二修复轮定向复核（astra-review3.md）四处最小修：N1 媒体元素结构、N3 旧待办载体损坏不覆盖、N5 无任务身份的直接用号、N9 零帧。"""
import json
import os
import subprocess
from pathlib import Path

from link_brain import procs, screentext, storage, visual
from link_brain.sources.bilibili import favorites as bfav
from link_brain.sources.bilibili import sync as bsync
from link_brain.sources.xiaohongshu import accounts


def test_n1_media_null_element_is_not_saved(tmp_path):
    v = tmp_path / "v0001"
    v.mkdir()
    (v / "manifest.json").write_text(json.dumps({"media": [None]}), encoding="utf-8")
    (v / "source.json").write_text(json.dumps({"note": {"title": "t"}}), encoding="utf-8")
    assert storage._body_saved("xiaohongshu", tmp_path, v) is False
    (v / "manifest.json").write_text(json.dumps({"media": []}), encoding="utf-8")
    assert storage._body_saved("xiaohongshu", tmp_path, v) is True


def _legacy(payload):
    root = bfav.sync_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / bsync.LAST_SYNC).write_text(json.dumps(payload), encoding="utf-8")
    return root / bsync.LAST_SYNC


def test_n3_legacy_field_wrong_type_is_corrupt_not_empty():
    assert not bsync.unsaved_path().exists()
    _legacy({"ok": True})
    assert bsync._load_unsaved() == ({}, "missing")
    for bad in ([], None, "x"):
        _legacy({"ok": True, "unsaved": bad})
        assert bsync._load_unsaved()[1] == "corrupt"


def test_n3_run_that_saw_corrupt_never_overwrites_even_if_reread_succeeds():
    p = _legacy({"ok": True, "unsaved": {"BV1": {"state": "unconfirmed"}}})
    before = p.read_text(encoding="utf-8")
    assert bsync._write_last({"ok": True, "unsaved_store": "corrupt", "unsaved": {}}) is False
    assert p.read_text(encoding="utf-8") == before


def test_n5_direct_account_use_gets_root_task_and_keeps_unconfirmed(monkeypatch):
    monkeypatch.delenv(procs.TASK_ENV, raising=False)
    op = accounts.new_operation("comments", trigger="manual")
    seen = {}
    with accounts.active_turn(op):
        task = os.environ.get(procs.TASK_ENV)
        seen["task"] = task
        assert task and op["operation_id"] in (accounts.task_state(task).get("active") or {})

        def mark(state):
            state["active"][op["operation_id"]]["unconfirmed"] = True
        accounts._change(task, mark)
    assert procs.TASK_ENV not in os.environ
    assert op["operation_id"] in (accounts.task_state(seen["task"]).get("active") or {})   # 释放未确认：任务文件留着接手


def test_n5_clean_direct_use_leaves_nothing(monkeypatch):
    monkeypatch.delenv(procs.TASK_ENV, raising=False)
    op = accounts.new_operation("comments", trigger="manual")
    with accounts.active_turn(op):
        task = os.environ[procs.TASK_ENV]
    assert procs.TASK_ENV not in os.environ and not accounts.task_path(task).exists()


def test_n9_zero_frames_is_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(visual, "available", lambda: True)
    monkeypatch.setattr(subprocess, "run", lambda args, **k: subprocess.CompletedProcess(args, 0))
    monkeypatch.setattr(visual, "local_ocr", lambda path: {"status": "ok", "lines": []})
    out = screentext.extract(tmp_path / "v.mp4")
    assert out["status"] == "failed" and "没有抽到" in out["error"]


def test_n5_root_identity_never_leaks_when_registration_fails(monkeypatch):
    monkeypatch.delenv(procs.TASK_ENV, raising=False)

    def boom(task, fn):
        raise OSError("disk full")
    monkeypatch.setattr(accounts, "_change", boom)
    import pytest
    with pytest.raises(OSError):
        with accounts.active_turn(accounts.new_operation("comments", trigger="manual")):
            pass
    assert procs.TASK_ENV not in os.environ


def test_no_periodic_full_read_by_default(monkeypatch):
    """1202 她定：默认不按天自动全量（1212 重构误改回 14 天，1213 首晚撞到）。"""
    from datetime import datetime, timedelta
    from link_brain.sources.xiaohongshu import favorites
    monkeypatch.delenv("LWA_FAV_FULL_MAX_DAYS", raising=False)
    assert favorites.FULL_MAX_DAYS == 0
    now = datetime.now().astimezone()
    monkeypatch.setattr(favorites, "load_snapshot", lambda *a, **k: {"items": [{"note_id": "x"}],
                                                                   "full_at": (now - timedelta(days=60)).isoformat()})
    assert favorites.read_mode(now=now)[0] == "incremental"
