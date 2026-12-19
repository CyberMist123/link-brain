"""1210：问题面板一直挂着「11-29 17:01 评论补齐 读取服务没在运行」。

那条是 report_blocked 记的步骤级问题（key=comments.fill||DISCONNECTED，item_id=None）；comments.fill 之后每晚
照常补评论，但销账只有 _settle 里的 problems.resolve(STEP, item_id)——按「这一篇」销，步骤级那条从来没人销。
修后：读取服务这次答上来了（fill_one 打开了这篇），就销 comments.fill 的步骤级问题；没补齐的单篇也算（服务是好的）。
"""
from __future__ import annotations

from link_brain import comment_fill, problems
from link_brain.adapters import xiaohongshu as xhs

from test_comments_fill_1009 import ITEM, _floor, _ingest, _raw
from test_render import setup_env


def _open_step_rows() -> list[dict]:
    return [r for r in problems.load(include_resolved=False)
            if r.get("step") == comment_fill.STEP and not r.get("item_id")]


def _blocked_yesterday() -> None:
    problems.report_blocked(comment_fill.STEP, "DISCONNECTED",
                            "补评论停了：读取服务暂不可用：navigation failed: net::ERR_NAME_NOT_RESOLVED", service=True)
    [row] = _open_step_rows()
    assert row["code"] == "TRANSIENT.DISCONNECTED" and row["key"] == "comments.fill||DISCONNECTED"


def test_partial_fill_progress_resolves_old_step_level_disconnected(tmp_path, monkeypatch, capsys):
    setup_env(tmp_path, monkeypatch)
    _ingest(monkeypatch, capsys, _raw([_floor("c1", 9, 2)]))
    _blocked_yesterday()
    # 今天读取服务好了：这篇多拿到几条、还没补齐（不会走 _settle）
    monkeypatch.setattr(xhs, "fetch_detail", lambda *a, **k: _raw([_floor("c1", 9, 5)], cl={
        "floor_limit": 10, "stop_reason": "budget", "replies_partial": [
            {"floor": 1, "comment_id": "c1", "shown": 9, "loaded": 5, "missing": 4, "reason": "budget"}]}))
    out = comment_fill.fill_one(ITEM)
    assert out["done"] is False and out["missing_after"] > 0
    assert _open_step_rows() == [], "修前：只按这一篇销账，步骤级的断网那条一直挂在面板上"
    resolved = [r for r in problems.load(include_resolved=True) if r.get("key") == "comments.fill||DISCONNECTED"]
    assert resolved and resolved[-1].get("resolved_at")


def test_service_still_down_keeps_step_level_row(tmp_path, monkeypatch, capsys):
    setup_env(tmp_path, monkeypatch)
    _ingest(monkeypatch, capsys, _raw([_floor("c1", 9, 2)]))
    _blocked_yesterday()

    def down(*a, **k):
        err = xhs.ServiceDownError("读取服务暂不可用")
        err.code = "DISCONNECTED"
        raise err

    monkeypatch.setattr(xhs, "fetch_detail", down)
    from link_brain.sources.xiaohongshu import adapter
    monkeypatch.setattr(adapter, "SERVICE_RETRIES", 1)     # 不真等 20 + 60 秒的重试间隔
    try:
        comment_fill.fill_one(ITEM)
    except xhs.NeedsHumanError:
        pass
    assert [r["code"] for r in _open_step_rows()] == ["TRANSIENT.DISCONNECTED"], "服务还没好：别销"
