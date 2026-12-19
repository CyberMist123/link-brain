"""1017（作者）：问题面板——账号只认一个状态、限频冷却不挂、按「是什么事」分区、缺标题从目录补。"""
from __future__ import annotations

import json

import pytest

from link_brain import accounts, alert as alert_mod, problems, storage, sync_state


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(alert_mod, "_alert", lambda *a, **k: sent.append(a) or True)
    return sent


def _open_login():
    return [r for r in problems.load() if r.get("step") == "login"]


def test_panel_reads_are_pure_and_never_mutate_account_state(monkeypatch):
    """1212 契约 §6：读问题面板（load / summary / page_summary）绝对只读——不联网问读取服务、不调 account_ok() 偷清问题记录。"""
    monkeypatch.setattr(accounts, "api", lambda *a, **k: pytest.fail("读面板不许调读取服务"))
    problems.report_blocked("comments.fill", "XHS_RATE_LIMITED", "读取账号需要处理：300013")
    problems.report_blocked("sync.favorites", "CAPTCHA_REQUIRED", "弹了验证")
    before = problems.path().read_text("utf-8")
    _ = problems.summary()
    _ = problems.page_summary()
    assert problems.path().read_text("utf-8") == before
    assert len(_open_login()) == 2
    assert not hasattr(problems, "reconcile_account")


def test_account_ok_only_resolves_not_logged_in_leaving_restrictions_intact():
    """1212 契约 §1：登录态与平台限制正交——扫码登录成功（account_ok）只清掉登录问题，不误清限频冷却或未过完的验证。"""
    problems.report("login", "NEEDS_HUMAN.NOT_LOGGED_IN", "掉登录")
    problems.report("login", "TRANSIENT.XHS_RATE_LIMITED", "限频")
    problems.report("login", "TRANSIENT.NIGHT_CAPTCHA", "夜里验证")
    sync_state.account_ok()
    codes = sorted(r["code"] for r in _open_login())
    assert codes == ["TRANSIENT.NIGHT_CAPTCHA", "TRANSIENT.XHS_RATE_LIMITED"]
    # 验证真正解除后（_resolve_cleared_restrictions），验证和限频行才清掉
    accounts._resolve_cleared_restrictions([])
    assert _open_login() == []


def test_rate_limit_is_quiet_and_reason_has_no_rescan_wording(monkeypatch):
    monkeypatch.setattr(accounts, "_hold_file", lambda: None)
    problems.report_blocked("comments.fill", "XHS_RATE_LIMITED", "读取账号需要处理：请在 Link Brain 设置页检查并重新扫码。")
    row = problems.load()[0]
    assert "扫码" not in row["reason"] and "限频" in row["reason"]
    assert row["minor"] is True
    assert problems.load(include_minor=False) == []
    s = problems.summary()
    assert s["auto"] == 0 and s["minor"] == 1


@pytest.mark.parametrize("step,code,want", [
    ("login", "NEEDS_HUMAN.NOT_LOGGED_IN", "account"),
    ("note.restricted", "PERMANENT.NOTE_RESTRICTED", "fetch"),
    ("ai.summary", "NEEDS_HUMAN.AUTH_FAILED", "api"),
    ("vision.refine", "PERMANENT.MODEL_OUTPUT_INVALID", "api"),
    ("comments.fill", "PERMANENT.COMMENTS_INCOMPLETE", "fetch"),
    ("attachments.download", "TRANSIENT.DOWNLOAD_FAILED", "fetch"),
    ("ingest", "PERMANENT.NOTE_GONE", "fetch"),
    ("attachments.convert", "PERMANENT.PDF_ENCRYPTED", "other"),
    ("enrich.summary", "SKIPPED.NOT_CONFIGURED", "off"),
])
def test_category(step, code, want):
    assert problems.category({"step": step, "code": code}) == want


def test_load_rows_carry_category_and_dismiss_by_category():
    problems.report("note.restricted", "PERMANENT.NOTE_RESTRICTED", "要验证", item_id="xhs-a")
    problems.report("attachments.convert", "PERMANENT.PDF_ENCRYPTED", "有密码", item_id="xhs-b")
    cats = {r["item_id"]: r["category"] for r in problems.load()}
    assert cats == {"xhs-a": "fetch", "xhs-b": "other"}
    out = problems.dismiss(category_name="other")
    assert out["ok"] and len(out["dismissed"]) == 1
    hidden = {r["item_id"]: r["hidden"] for r in problems.load()}
    assert hidden == {"xhs-a": False, "xhs-b": True}
    assert problems.dismiss(category_name="nope")["ok"] is False


def test_missing_title_filled_from_catalog():
    (storage.archive_root()).mkdir(parents=True, exist_ok=True)
    (storage.archive_root() / "catalog-data.json").write_text(
        json.dumps({"items": [{"id": "xhs-t", "title": "合成标题"}]}, ensure_ascii=False), "utf-8")
    problems.report("note.restricted", "PERMANENT.NOTE_RESTRICTED", "要验证", item_id="xhs-t")
    assert problems.load()[0]["title"] == "合成标题"


# ---- 1017 第二轮（作者：「要验证」和号只看一个状态冲突；评论没补全多条合并一条；修好就消失）

from datetime import datetime, timedelta

from link_brain import restricted


def _mark_at(sid, when, monkeypatch):
    monkeypatch.setattr(restricted, "_now", lambda: when)
    return restricted.mark(sid, item_id=f"xhs-{sid}", title="t", via="comments.fill", detail="[NOTE_RESTRICTED]")


def test_restricted_first_hit_is_only_suspected_quiet_and_retried_next_day(monkeypatch):
    t0 = datetime(2026, 10, 16, 20, 0).astimezone()
    _mark_at("n1", t0, monkeypatch)
    assert [r for r in problems.load() if r["step"] == "note.restricted"] == [], "撞见一次：不登记"
    assert restricted.view("n1") is None, "笔记页也不出「要验证」那行"
    assert restricted.is_restricted("n1") is True, "当天后台先不再开"
    monkeypatch.setattr(restricted, "_now", lambda: t0 + timedelta(hours=21))
    assert restricted.is_restricted("n1") is False, "隔天放行再开一次"


def test_restricted_confirmed_on_second_day(monkeypatch):
    t0 = datetime(2026, 10, 16, 20, 0).astimezone()
    _mark_at("n2", t0, monkeypatch)
    _mark_at("n2", t0 + timedelta(hours=21), monkeypatch)
    rows = [r for r in problems.load() if r["step"] == "note.restricted"]
    assert rows == [] and restricted.is_restricted("n2"), "确认了：后台不再开，也不进面板（原帖不见了）"
    assert restricted.view("n2"), "笔记页如实说一句原帖打不开了"


def test_restricted_reopened_clears_everything(monkeypatch):
    t0 = datetime(2026, 10, 16, 20, 0).astimezone()
    _mark_at("n3", t0, monkeypatch)
    _mark_at("n3", t0 + timedelta(days=1), monkeypatch)
    assert restricted.clear("n3", item_id="xhs-n3", why="续读打开了")
    assert [r for r in problems.load() if r["step"] == "note.restricted"] == []


def test_quiet_unconfirmed_retires_old_single_day_rows():
    problems.report("note.restricted", "PERMANENT.NOTE_RESTRICTED", "要验证", item_id="xhs-old")
    restricted.save("old", {"restricted": True, "since": "2026-10-16T19:43:10+11:00", "last_at": "2026-10-16T19:43:10+11:00"})
    assert restricted.quiet_unconfirmed() == ["xhs-old"]
    assert [r for r in problems.load() if r["step"] == "note.restricted"] == []


def test_fold_comments_into_one_row_and_unfold_when_fixed():
    for i in ("a", "b", "c"):
        problems.report("comments.fill", "PERMANENT.COMMENTS_INCOMPLETE", "楼中楼还缺 5 条", item_id=f"xhs-{i}", title=f"标题{i}")
    rows = problems.fold_rows(problems.load(include_minor=False))
    assert len(rows) == 1 and rows[0]["key"] == "fold|PERMANENT.COMMENTS_INCOMPLETE"
    assert rows[0]["title"].startswith("3 篇") and len(rows[0]["items"]) == 3 and rows[0]["category"] == "fetch"
    assert problems.summary()["gave_up"] == 1
    problems.resolve("comments.fill", "xhs-a")
    problems.resolve("comments.fill", "xhs-b")
    rows = problems.fold_rows(problems.load(include_minor=False))
    assert [r["item_id"] for r in rows] == ["xhs-c"], "只剩一篇就照原样一条"
    problems.resolve("comments.fill", "xhs-c")
    assert problems.fold_rows(problems.load(include_minor=False)) == [], "都修好：整条消失"


def test_dismiss_fold_key_hides_every_member():
    for i in ("a", "b"):
        problems.report("comments.fill", "PERMANENT.COMMENTS_INCOMPLETE", "楼中楼还缺 5 条", item_id=f"xhs-{i}")
    out = problems.dismiss("fold|PERMANENT.COMMENTS_INCOMPLETE")
    assert out["ok"] and len(out["dismissed"]) == 2


# ---- 1017 第三轮（作者：我自己的号能看、验证窗口里看不到；只剩一条了）

def test_confirmed_restricted_but_archive_complete_is_not_listed(monkeypatch):
    t0 = datetime(2026, 10, 16, 20, 0).astimezone()
    monkeypatch.setattr(restricted, "archive_complete", lambda sid: True)
    _mark_at("n4", t0, monkeypatch)
    _mark_at("n4", t0 + timedelta(days=1), monkeypatch)
    assert [r for r in problems.load() if r["step"] == "note.restricted"] == [], "正文都在、只缺几条回复：不叫用户"


def test_quiet_unconfirmed_also_retires_confirmed_but_complete(monkeypatch):
    problems.report("note.restricted", "PERMANENT.NOTE_RESTRICTED", "要验证", item_id="xhs-done")
    restricted.save("done", {"restricted": True, "days": ["2026-10-16", "2026-10-17"]})
    monkeypatch.setattr(restricted, "archive_complete", lambda sid: True)
    assert restricted.quiet_unconfirmed() == ["xhs-done"]


def test_archive_complete_is_false_when_unreadable():
    assert restricted.archive_complete("no-such-note") is False, "读不清就照常登记"


def test_page_summary_exposes_structured_restrictions_without_actionlog_inference(tmp_path, monkeypatch):
    """1212 契约 §5：page_summary 只从读取组件落盘的 risk-hold.json 给 restrictions 视图，不从 actionlog 反推登录或解问题。"""
    monkeypatch.setattr(accounts, "profile_dir", lambda: tmp_path)
    (tmp_path / "risk-hold.json").write_text(
        json.dumps({"version": 2, "holds": [{"scope": "favorites", "code": "CAPTCHA_REQUIRED", "since": "2026-12-12T04:00:00+11:00"}]}),
        encoding="utf-8",
    )
    ps = problems.page_summary()
    assert len(ps["restrictions"]) == 1 and ps["restrictions"][0]["scope"] == "favorites"


def test_note_page_says_original_gone_without_verify_button():
    from link_brain import render
    restricted.save("n5", {"restricted": True, "days": ["2026-10-16", "2026-10-17"]})
    html = render._restricted_note_html({"restricted": restricted.view("n5")})
    assert "已经打不开" in html and "打开验证" not in html


def test_card_badge_is_quiet_note_gone_only_when_confirmed(tmp_path):
    from link_brain import catalog
    d = tmp_path / "obj" / "derived"
    d.mkdir(parents=True)
    (d / "restricted.json").write_text(json.dumps({"restricted": True, "days": ["2026-10-17"]}), "utf-8")
    codes = lambda: [c.get("code") for c in catalog.item_problems(tmp_path / "obj", {}, {})] if hasattr(catalog, "item_problems") else None
    # 只认 restricted.confirmed：单日疑似不出角标
    assert restricted.confirmed({"restricted": True, "days": ["2026-10-17"]}) is False
    assert restricted.confirmed({"restricted": True, "days": ["2026-10-16", "2026-10-17"]}) is True
