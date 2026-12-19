"""1212 补评论：读取组件真点了展开却一条没多拿到（停在 sub_paused），也算白开。

12-08～12-10 真库那篇缺 23 条的：连着 7 次「点 4–5 次展开 → 楼中楼额度用完 sub_paused → 缺 23 → 23」，每次 6–7 分钟，
累计开了 33 次还在开。两层原因：① 没多拿到时不写新版本，fill_one 读到的 comment_load 是上一版的（停因永远是旧的 sub_paused）；
② sub_paused 不算真试过。现在：判停 / 点击数以这一次读取组件的回话为准；1212 起每次实际开页都算一次（不豁免）。
"""
from __future__ import annotations

import pytest

from link_brain import comment_fill, problems
from link_brain.adapters import xiaohongshu as xhs

from test_comments_fill_1009 import ITEM, NOTE_ID, _floor, _ingest, _raw
from test_render import setup_env

TOP = [_floor("c1", 25, 2)] + [_floor(f"c{i}", 1, 1) for i in range(2, 11)]

@pytest.fixture(autouse=True)
def _her_floors_10(monkeypatch):
    """1213 起默认 20 楼（ai_config.COMMENT_FLOORS_DEFAULT）；本文件的用例按她现在的设置 10 楼写。"""
    from link_brain import ai_config
    monkeypatch.setitem(ai_config.DEFAULTS["sync"], "commentFloors", 10)



def _paused_cl(clicks):
    cl = {"floor_limit": 10, "stop_reason": "sub_paused", "replies_partial": [
        {"floor": 1, "comment_id": "c1", "shown": 25, "loaded": 2, "missing": 23, "reason": "sub_paused"}]}
    if clicks is not None:
        cl["clicks"] = clicks
    return cl


def test_clicked_but_nothing_gained_counts_as_fruitless(tmp_path, monkeypatch, capsys):
    setup_env(tmp_path, monkeypatch)
    _ingest(monkeypatch, capsys, _raw(TOP, cl=_paused_cl(None)))   # 存下的那版：停在 sub_paused、缺 23
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: _raw(TOP, cl=_paused_cl(4)))
    out = None
    for _ in range(comment_fill.FRUITLESS_LIMIT):
        out = comment_fill.fill_one(ITEM)
    state = comment_fill.load_state("xiaohongshu", NOTE_ID)
    assert out["missing_after"] == 23
    assert state["fruitless"] == comment_fill.FRUITLESS_LIMIT and state["stuck"] is True
    assert [h.get("clicks") for h in state["history"]][-3:] == [4, 4, 4]
    assert state.get("resume_stale") in (None, True)
    rows = [r for r in problems.load() if r.get("step") == comment_fill.STEP and not r.get("resolved_at")]
    assert len(rows) == 1 and "还缺 23 条" in rows[0]["reason"]


def test_gate_closed_without_clicks_still_counts_as_an_open(tmp_path, monkeypatch, capsys):
    """1212（蓝图 §5.6）：读取组件的楼中楼闸关着、一下没点（clicks=0）——页还是真开了一次。每次实际开页都计入上限，
    连着 3 次没实质增益就暂停这篇（3/7/14 天后再试），不再因为「闸关着」豁免而一天开好几趟空跑。"""
    setup_env(tmp_path, monkeypatch)
    _ingest(monkeypatch, capsys, _raw(TOP, cl=_paused_cl(None)))
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: _raw(TOP, cl=_paused_cl(0)))
    for _ in range(comment_fill.FRUITLESS_LIMIT):
        comment_fill.fill_one(ITEM)
    state = comment_fill.load_state("xiaohongshu", NOTE_ID)
    assert state.get("stuck") is True and state["fruitless"] == comment_fill.FRUITLESS_LIMIT
    # 停了之后后台不再开（直到慢速重试那天）
    n = len(state["history"])
    out = comment_fill.fill_one(ITEM)
    assert out["reason"].startswith("连着几次补不上") and len(comment_fill.load_state("xiaohongshu", NOTE_ID)["history"]) == n


def test_judges_by_this_reply_not_the_stored_version(tmp_path, monkeypatch, capsys):
    """存下的那版停在 floor_limit（像是真试过），这次读取组件说闸关着没点：不算这篇读不全（以前拿旧版判，反过来也会错）。"""
    setup_env(tmp_path, monkeypatch)
    stored = {"floor_limit": 10, "stop_reason": "floor_limit", "replies_partial": [
        {"floor": 1, "comment_id": "c1", "shown": 25, "loaded": 2, "missing": 23, "reason": "budget"}]}
    _ingest(monkeypatch, capsys, _raw(TOP, cl=stored))
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: _raw(TOP, cl=_paused_cl(0)))
    comment_fill.fill_one(ITEM)
    state = comment_fill.load_state("xiaohongshu", NOTE_ID)
    # 以这一次的回话为准记停因；1212 起这次实际开了页、缺口没少，就记一次没进展（不豁免）
    assert state["history"][-1]["stop"] == "sub_paused" and state.get("no_progress") == 1
