"""Issue #10 offline repro: 「收藏同步」 settings line after a snapshot-only round.

Chain under test (all real code, synthetic data, no reader / network / real account):
  sync_state.record("running") + record("finished", payload)   -> sync-status.json
  problems.write_summary() (called by record)                   -> problems-summary.json  (sync = sync_state.page_state())
  main.js syncSummaryLine + renderSyncRow (via node helper)     -> the text the settings page shows

Payload shapes mirror link_brain/sources/xiaohongshu/favorites.py:sync_favorites() output
(incremental list read vs read_mode="snapshot"/list_read=False).

Round 1 always 10:00 (list read OK, 0 new); round 2 at 11:30. Page looked at one minute after each round.

Fixed 1223: on a snapshot-only round (snapshot_only, state ready/blocked) syncSummaryLine takes the time from
finished_at and says 「按名单补抓」, so the time and the count come from the same round; the earlier list read is still
shown by 「上次发现」. Backend fields are unchanged (last_success still carries round 1 -- that part was always right).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime as _real_datetime, timedelta
from pathlib import Path

import pytest

from link_brain import alert as alert_mod, problems, sync_state

HELPER = Path(__file__).with_name("_issue10_settings_line.cjs")
T1 = _real_datetime(2026, 12, 23, 10, 0)   # naive local: record() does datetime.now().astimezone()
T2 = _real_datetime(2026, 12, 23, 11, 30)
NEW4 = ["xhs-n1", "xhs-n2", "xhs-n3", "xhs-n4"]

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def list_read_payload(at, new_ids=()):
    new_ids = list(new_ids)
    out = {"favorites": 20, "synced": len(new_ids), "items": [{"item_id": i, "status": "new"} for i in new_ids],
           "read_mode": "incremental", "pool": 20, "list_read": True, "discovered_count": 20,
           "body_saved_count": len(new_ids), "media_incomplete_count": 0, "opened_count": len(new_ids),
           "favorites_read": 20, "incremental": True, "list_read_at": at.astimezone().isoformat()}
    if new_ids:
        out["fetched_new"] = new_ids
    return out


def snapshot_payload(new_ids=(), **extra):
    new_ids = list(new_ids)
    out = {"favorites": 30, "synced": len(new_ids), "items": [{"item_id": i, "status": "new"} for i in new_ids],
           "read_mode": "snapshot", "pool": 30, "list_read": False, "discovered_count": 0,
           "body_saved_count": len(new_ids), "media_incomplete_count": 0, "opened_count": len(new_ids),
           "pending_preserve_count": 0, **extra}
    if new_ids:
        out["fetched_new"] = new_ids
    return out


RESTRICTION = {"scope": "favorites", "code": "CAPTCHA_REQUIRED", "text": "收藏页签要过滑块（合成）", "since": "2026-12-23T11:00:00+11:00"}

SCENARIOS = {
    # the issue's path: list read OK with 0 new, then a snapshot-only round saves 4
    "snapshot_4_new": [(T1, list_read_payload(T1)), (T2, snapshot_payload(NEW4))],
    # control: second round reads the list normally and saves 4
    "list_read_4_new": [(T1, list_read_payload(T1)), (T2, list_read_payload(T2, NEW4))],
    # control: snapshot-only round that saves nothing
    "snapshot_0_new": [(T1, list_read_payload(T1)), (T2, snapshot_payload())],
    # control: no earlier successful list read at all (no last_success to carry)
    "no_history_snapshot_4_new": [(T2, snapshot_payload(NEW4))],
    # extra: snapshot forced by a favorites-tab restriction (state=blocked), 4 saved from the list
    "restricted_snapshot_4_new": [(T1, list_read_payload(T1)), (T2, snapshot_payload(NEW4, restriction=RESTRICTION))],
}


@pytest.fixture
def clock(monkeypatch):
    box = {"now": T1}

    class FakeDatetime(_real_datetime):
        @classmethod
        def now(cls, tz=None):
            return box["now"] if tz is None else box["now"].astimezone(tz)

    monkeypatch.setattr(sync_state, "datetime", FakeDatetime)
    monkeypatch.setattr(alert_mod, "_alert", lambda *a, **k: True)   # restricted round reports a problem: never push
    return box


def _render(cases, tmp_path):
    src = tmp_path / "issue10-cases.json"
    src.write_text(json.dumps(cases, ensure_ascii=False), "utf-8")
    proc = subprocess.run(["node", str(HELPER), str(src)], capture_output=True, text=True, encoding="utf-8",
                          timeout=120, cwd=str(HELPER.parent.parent))
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def run_scenario(name, clock, tmp_path):
    """Run each round through the real writer and render what the settings page shows after it."""
    rounds, cases = [], []
    for i, (at, payload) in enumerate(SCENARIOS[name], 1):
        clock["now"] = at
        sync_state.record("running", message="正在同步收藏")
        sync_state.record("finished", payload=json.loads(json.dumps(payload)))
        raw = json.loads(sync_state.path().read_text("utf-8"))
        summary = json.loads(problems.summary_path().read_text("utf-8"))
        key = f"{name}/r{i}"
        rounds.append({"key": key, "raw": raw, "sync": summary["sync"]})
        cases.append({"name": key, "now": (at + timedelta(minutes=1)).astimezone().isoformat(), "raw": raw, "sum": summary})
    shown = _render(cases, tmp_path)
    for r in rounds:
        r.update(shown[r["key"]])
    return rounds


# Exact strings the page shows (row_desc = full 「收藏同步」 description; summary_line = syncSummaryLine part).
ROUND1 = {"summary_line": "上次：今天 10:00 · 新增 0 篇 · 还剩 0 篇",
          "row_desc": "上次：今天 10:00 · 新增 0 篇 · 还剩 0 篇 · 上次发现 今天 10:00 · 发现 20 篇 · 正文入库 0 篇"}
EXPECTED_NOW = {
    "snapshot_4_new": [ROUND1, {
        "summary_line": "上次：今天 11:30 · 按名单补抓 · 新增 4 篇 · 还剩 0 篇",   # #10: time + count both from round 2
        "row_desc": "上次：今天 11:30 · 按名单补抓 · 新增 4 篇 · 还剩 0 篇 · 上次发现 今天 10:00 · 发现 0 篇 · 上次入库 今天 11:30 · 正文入库 4 篇"}],
    "list_read_4_new": [ROUND1, {
        "summary_line": "上次：今天 11:30 · 新增 4 篇 · 还剩 0 篇",
        "row_desc": "上次：今天 11:30 · 新增 4 篇 · 还剩 0 篇 · 上次发现 今天 11:30 · 发现 20 篇 · 上次入库 今天 11:30 · 正文入库 4 篇"}],
    "snapshot_0_new": [ROUND1, {
        "summary_line": "上次：今天 11:30 · 按名单补抓 · 新增 0 篇 · 还剩 0 篇",   # the 11:30 round is now visible too
        "row_desc": "上次：今天 11:30 · 按名单补抓 · 新增 0 篇 · 还剩 0 篇 · 上次发现 今天 10:00 · 发现 0 篇 · 正文入库 0 篇"}],
    "no_history_snapshot_4_new": [{
        "summary_line": "上次：今天 11:30 · 按名单补抓 · 新增 4 篇 · 还剩 0 篇",   # no list read ever: still gets its own time
        "row_desc": "上次：今天 11:30 · 按名单补抓 · 新增 4 篇 · 还剩 0 篇 · 发现 0 篇 · 上次入库 今天 11:30 · 正文入库 4 篇"}],
    "restricted_snapshot_4_new": [ROUND1, None],   # filled in by the test below (label comes from the problems registry)
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_issue10_pins_current_settings_text(name, clock, tmp_path):
    rounds = run_scenario(name, clock, tmp_path)
    for got, want in zip(rounds, EXPECTED_NOW[name]):
        print(f"{got['key']}: row_desc={got['row_desc']!r}")
        if want is not None:
            assert {k: got[k] for k in want} == want, got["key"]

    last = rounds[-1]
    sync = last["sync"]
    t2 = T2.astimezone().isoformat()
    t1 = T1.astimezone().isoformat()
    if name == "snapshot_4_new":
        # root cause, as written by sync_state._record_locked: last_success carried from round 1, new from round 2
        assert sync["last_success"] == t1 and sync["new"] == 4
        # fields already in problems-summary.json's sync section that a fix could use (no new state needed)
        assert sync["finished_at"] == t2 and sync["updated_at"] == t2
        assert sync["snapshot_only"] is True and sync["list_read"] is False and sync["end_reason"] == "completed"
        assert sync["last_list_read_at"] == t1 and sync["last_ingested_at"] == t2 and sync["body_saved_count"] == 4
        assert sync["message"] == "未读收藏列表，按名单补抓"   # the row now says 「按名单补抓」 itself
    if name == "restricted_snapshot_4_new":
        assert sync["state"] == "blocked" and sync["last_success"] == t1 and sync["new"] == 4
        assert last["summary_line"] == "上次：今天 11:30 · 按名单补抓 · 新增 4 篇 · 还剩 0 篇"
        # the row gets a state head here (label / message), so the line is at least prefixed with 「暂缓 / 要验证」
        assert last["row_desc"].endswith("上次：今天 11:30 · 按名单补抓 · 新增 4 篇 · 还剩 0 篇 · 上次发现 今天 10:00 · 发现 0 篇 · 上次入库 今天 11:30 · 正文入库 4 篇")
        assert last["row_desc"].split(" · ")[0] in (sync["label"], sync["message"]) and sync["label"]


def test_issue10_summary_line_time_and_count_come_from_the_same_round(clock, tmp_path):
    line = run_scenario("snapshot_4_new", clock, tmp_path)[-1]["summary_line"]
    assert not ("上次：今天 10:00" in line and "新增 4 篇" in line), line


def test_issue10_failed_snapshot_round_keeps_last_success(tmp_path):
    """A failed round may not carry a result (sync_state only rewrites `new` when it has a payload), so the
    snapshot wording is limited to ready / blocked: a failed snapshot round still dates the line by last_success."""
    t1, t2 = T1.astimezone().isoformat(), T2.astimezone().isoformat()
    sync = {"state": "failed", "snapshot_only": True, "list_read": False, "last_success": t1, "finished_at": t2,
            "updated_at": t2, "new": 4, "deferred": 0}
    now = (T2 + timedelta(minutes=1)).astimezone().isoformat()
    got = _render([{"name": "failed", "now": now, "raw": None, "sum": {"sync": sync}}], tmp_path)["failed"]
    assert got["summary_line"] == "上次：今天 10:00 · 新增 4 篇 · 还剩 0 篇"
