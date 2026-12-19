"""1210：夜跑 `index catch-up` 12-08 起连着 3 晚超 30 分钟被强停。

真库现场：catch-up 两分钟内归类做完（index-ai.json 07:48 落盘），随即接管「post-tags」锁开始打细分标签，
积压 ~1245 篇 / 40 一批 ≈ 32 批 × 免费模型一批几分钟，posttags.run 又是「所有批都回来才一起存」——
到 30 分钟整步被杀，一篇也没存下（post-tags.json 停在 12-07），第二晚从头再来。
修后：每回来几批就存；--budget-min 到点不再发新请求，在路上的收完、存好，干净 exit 0，下一晚接着补。
"""
from __future__ import annotations

import time

import pytest

from link_brain import indexai, indextree, nightly
from link_brain import posttags as pt


def _items(n: int) -> list[dict]:
    return [{"id": f"x{i}", "title": f"标题{i}", "tags": ["做饭"], "summary": "s"} for i in range(n)]


class _Meter:
    def __init__(self) -> None:
        self.errors: list = []
        self.calls = 0

    def add(self, res) -> None:
        self.calls += 1


def _fake_tag_batch(calls: list[int], slow_after: int, clock: dict):
    def tag_batch(batch, hint, cfg, meter):
        calls.append(len(batch))
        if len(calls) >= slow_after:
            clock["now"] += 1000            # 第 slow_after 批回来时预算已经用光
        return {str(it["id"]): ["牛排"] for it in batch}
    return tag_batch


def test_posttags_run_stops_at_deadline_and_keeps_done_batches(tmp_path, monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(indexai.time, "monotonic", lambda: clock["now"])
    calls: list[int] = []
    monkeypatch.setattr(pt, "tag_batch", _fake_tag_batch(calls, slow_after=2, clock=clock))
    monkeypatch.setattr(pt, "merge_vocab", lambda *a, **k: pytest.fail("到点了不该再并同义词（又是一次调用）"))
    items = _items(pt.BATCH * 10)
    n = pt.run(tmp_path, items, {"model": "m"}, _Meter(), workers=1, deadline=150.0)
    assert 0 < n < len(items), "到点要收手，不是全打完，也不是一篇不存"
    assert len(calls) < 10, "到点后没开始的批不该再发"
    saved = pt.load(tmp_path)["posts"]
    assert len(saved) == n, "修前：所有批都回来才一起存，被杀就全丢；现在做好的都已落盘"
    assert all(p["ai"] == ["牛排"] for p in saved.values())
    # 第二晚接着打：只打剩下的
    left = pt.pending(items, pt.load(tmp_path))
    assert len(left) == len(items) - n
    calls.clear()
    clock["now"] = 0.0
    monkeypatch.setattr(pt, "tag_batch", _fake_tag_batch(calls, slow_after=10 ** 6, clock=clock))
    monkeypatch.setattr(pt, "merge_vocab", lambda *a, **k: 0)
    assert pt.run(tmp_path, items, {"model": "m"}, _Meter(), workers=1, deadline=None) == len(items) - n
    assert sum(calls) == len(items) - n, "已经打过的不重打（不重复花钱）"
    assert pt.pending(items, pt.load(tmp_path)) == []


def test_posttags_run_saves_progress_while_batches_still_running(tmp_path, monkeypatch):
    """没给预算也每回来 SAVE_EVERY 批存一次：被外面强杀也不至于一篇都没留下。"""
    calls: list[int] = []
    seen_on_disk: list[int] = []

    def tag_batch(batch, hint, cfg, meter):
        seen_on_disk.append(len(pt.load(tmp_path)["posts"]))
        calls.append(len(batch))
        return {str(it["id"]): ["牛排"] for it in batch}

    monkeypatch.setattr(pt, "tag_batch", tag_batch)
    monkeypatch.setattr(pt, "merge_vocab", lambda *a, **k: 0)
    pt.run(tmp_path, _items(pt.BATCH * 8), {"model": "m"}, _Meter(), workers=1)
    assert max(seen_on_disk) >= pt.BATCH * pt.SAVE_EVERY, "后面的批开跑时，前面回来的已经落盘"


def test_pool_map_cancels_unstarted_jobs_after_deadline(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr(indexai.time, "monotonic", lambda: clock["now"])
    ran: list[int] = []

    def fn(i):
        ran.append(i)
        clock["now"] = 10.0 if i >= 1 else 0.0
        return i

    got = [r for _job, r in indexai._pool_map(fn, [(i,) for i in range(20)], _Meter(), workers=1, deadline=5.0)]
    assert got == ran[:len(got)] and len(got) < 20, "到点后还没开始的取消，在路上的照样给回"


def test_indexai_run_skips_rounds_after_deadline(tmp_path, monkeypatch):
    """归类：到点了一轮都不再开（不发新请求），返回 ok + stopped=budget，消息里说下次接着。"""
    from link_brain import storage
    monkeypatch.setattr(indexai, "classifier_ai", lambda: ({"model": "m"}, ""))
    monkeypatch.setattr(indexai, "_wait_settle", lambda v: None)
    monkeypatch.setattr(indexai, "_round_run", lambda *a, **k: pytest.fail("到点了不该再开一轮"))
    monkeypatch.setattr(indextree, "build", lambda *a, **k: {"unclassified": {"count": 3}})
    monkeypatch.setattr(indextree, "auto_adopt", lambda v: {"added": []})
    monkeypatch.setattr(storage, "vault_root", lambda: tmp_path)
    r = indexai.run(tmp_path, auto=True, deadline=time.monotonic() - 1)
    assert r["ok"] and r["stopped"] == "budget" and "下一次接着" in r["message"]


def test_catch_up_budget_ok_and_progress_kept(tmp_path, monkeypatch):
    """catch_up 拿到预算：归类那段带着 deadline 跑，到点收手照样 ok（CLI exit 0），结果里标 stopped=budget。"""
    from link_brain import topics
    monkeypatch.setattr(topics, "refresh_vectors", lambda v: {})
    monkeypatch.setattr(indextree, "_state", lambda v: {})
    monkeypatch.setattr(indextree, "classify_gate", lambda data: "")
    monkeypatch.setattr(indextree, "load", lambda *a, **k: {})
    seen = {}

    def fake_run(v=None, **kw):
        seen.update(kw)
        assert kw["deadline"] is not None and kw["deadline"] > time.monotonic()
        return {"ok": True, "code": "", "message": "按内容归好了；到点先收手，做好的已经存下，剩下的下一次接着归",
                "stopped": "budget"}

    monkeypatch.setattr(indexai, "run", fake_run)
    r = indextree.catch_up(tmp_path, budget_min=24)
    assert r["ok"] and r["stopped"] == "budget" and r["classify"]["stopped"] == "budget"
    assert callable(seen.get("on_progress")), "日志里要看得出卡在哪一段"


def test_catch_up_out_of_budget_skips_paid_parts(tmp_path, monkeypatch):
    from link_brain import topics
    monkeypatch.setattr(topics, "refresh_vectors", lambda v: {})
    monkeypatch.setattr(indextree, "_state", lambda v: {"auto_draft_pending": True})
    monkeypatch.setattr(indextree, "draft", lambda *a, **k: pytest.fail("没预算了不该起草"))
    monkeypatch.setattr(indexai, "run", lambda *a, **k: pytest.fail("没预算了不该归类"))
    monkeypatch.setattr(indexai, "past", lambda d: d is not None)
    r = indextree.catch_up(tmp_path, budget_min=1)
    assert r["ok"] and r["stopped"] == "budget"
    assert r["draft"] == {"skipped": "budget"} and r["classify"] == {"skipped": "budget"}
    assert "下一晚接着补" in r["message"]


def test_catch_up_budget_tightens_to_nightly_step_limit(monkeypatch):
    monkeypatch.delenv(nightly.ENV_STEP_LIMIT, raising=False)
    assert indextree.catch_up_budget(24) == 24
    assert indextree.catch_up_budget(None) is None
    monkeypatch.setenv(nightly.ENV_STEP_LIMIT, "30.0")
    assert indextree.catch_up_budget(24) == 24
    monkeypatch.setenv(nightly.ENV_STEP_LIMIT, "12.0")     # 夜里总时间不够，这一步只给了 12 分钟
    assert indextree.catch_up_budget(24) == 12 - indextree.CATCH_UP_MARGIN_MIN
    monkeypatch.setenv(nightly.ENV_STEP_LIMIT, "坏")
    assert indextree.catch_up_budget(24) == 24


def test_nightly_passes_actual_step_limit_to_child(tmp_path, monkeypatch):
    import sys
    from link_brain.nightly import Nightly, Step
    (tmp_path / "vault").mkdir(exist_ok=True)
    monkeypatch.setattr(Nightly, "running_sync", lambda self: None)
    code = f"import os; print('LIMIT=' + os.environ.get('{nightly.ENV_STEP_LIMIT}', ''))"
    job = Nightly(steps=[Step(nightly.CATCH_UP_STEP, [], 30, argv=[sys.executable, "-c", code], reserve_min=0)],
                  log_path=tmp_path / "n.log", workdir=tmp_path, sleep=lambda s: None)
    job.run()
    assert "LIMIT=30.0" in (tmp_path / "n.log").read_text("utf-8")
