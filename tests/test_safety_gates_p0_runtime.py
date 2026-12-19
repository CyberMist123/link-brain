"""1024 第 1 波 p0-runtime：安全闸门查不出来就关（不碰号）。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from link_brain.procs import ChildResult
from link_brain import accounts, night_captcha, problems, repair, storage

from test_night_captcha_1011 import T0, Clock, FakeReader, _hold, night  # noqa: F401 - night 是 fixture


def _old_download_problem():
    old = (datetime.now().astimezone() - timedelta(hours=1)).isoformat(timespec="seconds")
    problems.report("attachments.download", "TRANSIENT.DOWNLOAD_FAILED", "超时", item_id="xhs-a")
    rows = problems._read_rows()
    rows[0]["ts"] = old
    problems.path().write_text(json.dumps(rows[0], ensure_ascii=False) + "\n", encoding="utf-8")


def test_repair_skips_account_steps_when_risk_state_unreadable(monkeypatch):
    _old_download_problem()

    def boom():
        raise OSError("熔断文件读不出来")
    monkeypatch.setattr(accounts, "risk_hold", boom)
    called = []
    out = repair.run(auto=True, execute=lambda argv, t: called.append(argv) or ChildResult(code=0))
    assert called == [], "查不到风控状态就当有风控，碰号的修复不跑"
    assert out["results"][0]["status"] == "skipped"


def test_night_recover_never_sends_probe_when_marker_cannot_be_written(night, monkeypatch):  # noqa: F811
    """1212 契约 §6：captcha-recover 永不发 /risk/probe；状态文件写不进去也照样停在 exit=5、零开页。"""
    fake = FakeReader(monkeypatch, _hold())
    real = storage.write_json

    def no_write(path, payload):
        if path == night_captcha.state_path():
            raise PermissionError(13, "写不进去")
        return real(path, payload)
    monkeypatch.setattr(storage, "write_json", no_write)
    out = night_captcha.recover(now_fn=Clock(T0 + timedelta(minutes=46)))
    assert fake.probes() == []
    assert out["exit"] == 5 and out["result"] == "still_held"


def test_night_recover_fails_closed_when_restrictions_unreadable(night, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise OSError("限制读不出来")
    monkeypatch.setattr(accounts, "active_restrictions", boom)
    out = night_captcha.recover(now_fn=Clock(T0 + timedelta(minutes=46)))
    assert out["exit"] != 0 and out["result"] == "error"


def test_corrupt_risk_hold_file_blocks_offline_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "profile_dir", lambda: tmp_path)
    (tmp_path / "risk-hold.json").write_text("{坏掉的JSON", encoding="utf-8")
    holds = accounts.restrictions_from_files()
    assert len(holds) == 1 and holds[0]["scope"] == "global" and holds[0]["code"] == "ACCOUNT_RISK"
