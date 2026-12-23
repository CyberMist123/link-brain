"""#9 排查：Chrome 扩展队列里的笔记被小红书跳到推荐首页（/explore?source=404，没出验证界面），
用户却看到「网页版要验证」，连着三篇后整批停下。

这份只做**离线复现**，钉住**现在**的行为，不改任何生产策略（停批、重试、跳过、排序都不动）：
- 四类合成输入：(a) 明确的 404 首页跳转 (b) 真要验证（拼图滑块）(c) 掉登录 (d) 普通网络失败；
  每类走真的 adapter.tool_error → ingest.ingest_url → catch._catch_one → mac_queue.run_queue，
  只把最底下那一下 `xhs.fetch_detail`（或 `_call_mcp`）换成假的，抛读取组件会给的那种报错。
- 读取组件（Go 补丁 reader/link-brain-reader.patch）不编译、不起浏览器：只按补丁文本钉住
  「页面停在哪」只取 location.pathname、丢掉 location.search（source=404 在这里就没了）。
- 以后想要的行为（不是已拍板的策略，只是「信息别丢」）用 xfail(strict=True) 标着，修好时会提示翻成正常用例。

全部合成数据：不联网、不碰读取服务端口、不碰真号（conftest 的闸门兜底）。
"""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from link_brain import catch, mac_queue, procs
from link_brain.adapters import xiaohongshu as xhs
from link_brain.sources.xiaohongshu import accounts as xhs_accounts

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "reader" / "link-brain-reader.patch"
NIDS = [f"6650aaaabbbbcccc9999{i:04x}" for i in range(1, 6)]   # 合成 id


def url(nid: str) -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=ABsynth%3D&xsec_source=pc_collect"


def go_restricted(nid: str, path: str) -> str:
    """读取组件 NoteRestrictedError.Error() 的原样格式（经 MCP「获取Feed详情失败: 」前缀，同 test_restricted_1011.GO_TEXT）。"""
    return (f"获取Feed详情失败: [NOTE_RESTRICTED] 详情页没渲染出这篇笔记（页面状态里找不到 {nid}，"
            f"页面停在 {path}）：网页版限制了这篇，要人工打开看一眼")


# 四类（d 拆成两种：读取服务整个连不上 / 读取服务在、单篇开页超时）
CASES = {
    # (a) 跳到推荐首页：浏览器地址是 /explore?source=404，可读取组件只读 location.pathname → 文本里只剩 /explore
    "a_404_home": lambda nid: xhs.tool_error("get_feed_detail", go_restricted(nid, "/explore")),
    # (b) 看得见的拼图滑块（RiskPage → ClassifyRiskQuery 的 Detail 原文）
    "b_captcha": lambda nid: xhs.tool_error(
        "get_feed_detail", "获取Feed详情失败: [CAPTCHA_REQUIRED] 小红书要求安全验证（拼图滑块），已停止操作"),
    # (c) 页面上有登录框（ClassifyMissingNote: Login == guest）
    "c_logged_out": lambda nid: xhs.tool_error(
        "get_feed_detail", "获取Feed详情失败: [NOT_LOGGED_IN] 打开笔记：读取服务的号是游客"),
    # (d1) 读取服务连不上（httpx.ConnectError 经 _call_tool → ServiceDownError DISCONNECTED）
    "d1_reader_unreachable": "connect",
    # (d2) 读取服务在，单篇开页网络超时（MCP isError 文本，没有任何风险码 / 服务挂了的字）
    "d2_page_timeout": lambda nid: xhs.tool_error(
        "get_feed_detail", "获取Feed详情失败: navigation failed: net::ERR_TIMED_OUT"),
}


@pytest.fixture(autouse=True)
def queue_env(tmp_path, monkeypatch):
    monkeypatch.setenv(mac_queue.QUEUE_ENV, str(tmp_path / "mq" / "mac-queue.json"))
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "0")
    monkeypatch.delenv(mac_queue.DAILY_ENV, raising=False)
    monkeypatch.delenv(procs.TASK_ENV, raising=False)
    # 链接 → 合成 parsed（不解析短链、不联网）
    monkeypatch.setattr(xhs, "parse_input", lambda text, client=None: {
        "note_id": mac_queue.note_id_from_url(text), "xsec_token": "ABsynth=",
        "canonical_url": xhs.CANONICAL_FMT.format(note_id=mac_queue.note_id_from_url(text)),
        "input_url": text, "input_kind": "url"})
    monkeypatch.setattr(xhs_accounts, "pace", lambda what="开页": 0.0)
    monkeypatch.setattr(xhs_accounts, "pace_done", lambda: None)
    monkeypatch.setattr(xhs.time, "sleep", lambda s: None)   # 服务没起来的重试退避（20s / 60s）不真等，重试次数照旧


class Quota:
    broken = ""

    def exhausted(self) -> bool:
        return False

    def add(self, note_id=None) -> bool:
        return True


def _install(monkeypatch, case: str) -> list[str]:
    """让 xhs.fetch_detail 按 case 失败；返回被开页的 note_id 清单。"""
    calls: list[str] = []
    make = CASES[case]
    if make == "connect":
        async def refuse(tool, arguments, *, endpoint, timeout):
            raise httpx.ConnectError("All connection attempts failed")
        monkeypatch.setattr(xhs, "_call_mcp", refuse)
        monkeypatch.setattr(xhs_accounts, "check_release_fence", lambda: None)
        monkeypatch.setattr(xhs_accounts, "ensure_live_v2_reader", lambda: None)

        def fake(note_id, token, **kw):
            calls.append(note_id)
            # 走真的 _call_tool 异常归类（_call_mcp 已换成假的，端口 9 永远不会被连）
            return xhs._call_tool("get_feed_detail", {"feed_id": note_id}, endpoint="http://127.0.0.1:9/mcp")
    else:
        def fake(note_id, token, **kw):
            calls.append(note_id)
            raise make(note_id)
    monkeypatch.setattr(xhs, "fetch_detail", fake)
    return calls


def _catch(u: str) -> dict:
    """= mac_queue.fetch_one 去掉号锁那一层（号锁另有 test_mac_queue 覆盖）。"""
    return catch._catch_one(u, message=None, origin="cli", actor="human", verbose=False, lock=None)


def _run(n: int = 5) -> dict:
    mac_queue.enqueue([{"url": url(nid)} for nid in NIDS[:n]])
    return mac_queue.run_queue(fetch=_catch, admit=lambda: ("", ""), sleep=lambda s: None, quota=Quota(),
                               min_sleep=0, max_sleep=0)


# --------------------------------------------------------------------------- 1. 适配器怎么认（tool_error）

def test_adapter_classification_per_case():
    """tool_error 对四类的现状：只有 (a) 落成 ItemRestricted（「这篇在小红书网页版要验证才能看」），且原文里只剩 /explore。"""
    a = CASES["a_404_home"](NIDS[0])
    assert isinstance(a, xhs.NoteRestrictedError) and not isinstance(a, xhs.NeedsHumanError)
    assert str(a).startswith("这篇在小红书网页版要验证才能看"), "404 首页跳转现在被说成「网页版要验证」"
    assert "页面停在 /explore）" in str(a) and "source=404" not in str(a), "跳转的 search 部分到 Python 时已经没了"

    b = CASES["b_captcha"](NIDS[0])
    assert isinstance(b, xhs.AccountBlockedError) and b.code == "CAPTCHA_REQUIRED"
    c = CASES["c_logged_out"](NIDS[0])
    assert isinstance(c, xhs.AccountBlockedError) and c.code == "NOT_LOGGED_IN"
    d2 = CASES["d2_page_timeout"](NIDS[0])
    assert type(d2) is xhs.AdapterError, "单篇开页超时 = 普通失败（不是号出事、也不是服务挂了）"


def test_adapter_404_path_alone_cannot_tell_home_redirect_from_old_restricted_text():
    """1011 / 1016 的老「网页版要验证」报错同样是「页面停在 /explore」（docs/ERRORS.md 第 21 条：号被软限频时也这样），
    所以 Python 只凭路径分不出「404 首页跳转」和老的那类——必须读取组件把 search 带过来。"""
    redirect = str(CASES["a_404_home"](NIDS[0]))
    legacy_1016 = str(xhs.tool_error("get_feed_detail", go_restricted(NIDS[0], "/explore")))
    assert redirect == legacy_1016


# --------------------------------------------------------------------------- 2. 单篇经 catch 的结果

@pytest.mark.parametrize("case,status,code,error_head", [
    ("a_404_home", "error", None, "ItemRestricted: 这篇在小红书网页版要验证才能看"),
    ("b_captcha", "blocked", "CAPTCHA_REQUIRED", ""),
    ("c_logged_out", "blocked", "NOT_LOGGED_IN", ""),
    ("d1_reader_unreachable", "blocked", "DISCONNECTED", "读取服务未连接"),
    ("d2_page_timeout", "error", None, "SourceError: MCP get_feed_detail 报错: 获取Feed详情失败: navigation failed"),
])
def test_catch_one_result_per_case(monkeypatch, case, status, code, error_head):
    calls = _install(monkeypatch, case)
    got = _catch(url(NIDS[0]))
    assert got["status"] == status
    assert got.get("code") == code, "(a) 的 NOTE_RESTRICTED 码在 catch 的通用 except 里丢了：条目上没有 code"
    assert str(got.get("error") or "").startswith(error_head)
    expect_calls = xhs.SERVICE_RETRIES if case == "d1_reader_unreachable" else 1
    assert calls == [NIDS[0]] * expect_calls


# --------------------------------------------------------------------------- 3. 整趟队列：提示 / 连败 / 停批

@pytest.mark.parametrize("case", ["a_404_home", "d2_page_timeout"])
def test_queue_per_item_failures_count_streak_and_stop_after_three(monkeypatch, case):
    """(a)(d2) 现状：每篇记 failed、streak+1，第 3 篇后 fail_streak 收手；退出 0、ok=True，剩下的留 pending。"""
    calls = _install(monkeypatch, case)
    out = _run(5)
    assert calls == NIDS[:mac_queue.FAIL_STREAK_STOP]
    assert (out["stopped"], out["exit"], out["ok"], out["code"]) == ("fail_streak", mac_queue.EXIT_OK, True, "")
    assert out["failed_items"] == mac_queue.FAIL_STREAK_STOP and out["done"] == 0
    assert out["message"].endswith(f"；连着 {mac_queue.FAIL_STREAK_STOP} 篇没抓成，先停下")
    q = mac_queue.load()["items"]
    for nid in NIDS[:3]:
        assert q[nid]["status"] == "failed" and q[nid]["attempts"] == 1
    assert [q[n]["status"] for n in NIDS[3:]] == ["pending", "pending"]
    assert all(e["code"] == "" for e in out["items"]), "队列条目上也没有码"
    if case == "a_404_home":
        for nid in NIDS[:3]:
            err = q[nid]["last_error"]
            assert err.startswith("ItemRestricted: 这篇在小红书网页版要验证才能看"), err   # 用户看到的就是这句
            assert "source=404" not in err and "页面停在 /explore）" in err


@pytest.mark.parametrize("case,code", [("b_captcha", "CAPTCHA_REQUIRED"), ("c_logged_out", "NOT_LOGGED_IN"),
                                       ("d1_reader_unreachable", "DISCONNECTED")])
def test_queue_account_or_service_trouble_stops_on_first_item(monkeypatch, case, code):
    """(b)(c)(d1) 现状：第一篇就 blocked → 立刻停、退出 5；不靠连败计数（streak 只到 1）。"""
    calls = _install(monkeypatch, case)
    out = _run(5)
    assert set(calls) == {NIDS[0]}
    assert (out["stopped"], out["exit"], out["ok"], out["code"], out["end_reason"]) == (
        "blocked", mac_queue.EXIT_NEEDS_HUMAN, False, code, "blocked")
    assert out["failed_items"] == 1
    q = mac_queue.load()["items"]
    assert q[NIDS[0]]["status"] == "failed" and [q[n]["status"] for n in NIDS[1:]] == ["pending"] * 4


def test_queue_logged_out_known_before_start_defers_without_opening(monkeypatch):
    """(c) 另一条路：开工前 admission 已知掉登录 → 一页不开、不记失败、不计连败（同 test_mac_queue 的参数化用例）。"""
    calls = _install(monkeypatch, "c_logged_out")
    mac_queue.enqueue([{"url": url(n)} for n in NIDS[:3]])
    out = mac_queue.run_queue(fetch=_catch, admit=lambda: ("NOT_LOGGED_IN", "掉登录了"), sleep=lambda s: None,
                              quota=Quota())
    assert calls == [] and out["stopped"] == "account" and out["exit"] == 0 and out["failed_items"] == 0


def test_queue_streak_resets_on_success_between_redirects(monkeypatch):
    """连败只数「连着」的：跳首页 → 成功 → 跳首页 → 跳首页，不停（streak 中途清零），第 5 篇照抓。"""
    seq = iter(["fail", "ok", "fail", "fail", "ok"])

    def fetch(u):
        nid = mac_queue.note_id_from_url(u)
        if next(seq) == "ok":
            return {"status": "new", "item_id": f"xhs-{nid}"}
        return {"status": "error", "error": "ItemRestricted: " + str(CASES["a_404_home"](nid))}
    mac_queue.enqueue([{"url": url(n)} for n in NIDS])
    out = mac_queue.run_queue(fetch=fetch, admit=lambda: ("", ""), sleep=lambda s: None, quota=Quota(),
                              min_sleep=0, max_sleep=0)
    assert out["stopped"] == "" and out["fetched"] == 5 and out["failed_items"] == 3


def test_redirected_items_come_back_after_retry_gap_until_max_attempts(monkeypatch):
    """(a) 失败的条目现状：RETRY_GAP_H 小时后会再开，最多 MAX_ATTEMPTS 次；不会被永久跳过（策略未定，只记录）。"""
    from datetime import timedelta
    _install(monkeypatch, "a_404_home")
    _run(1)
    assert mac_queue.load()["items"][NIDS[0]]["attempts"] == 1
    assert mac_queue._eligible(mac_queue.load()) == []
    later = mac_queue._now() + timedelta(hours=mac_queue.RETRY_GAP_H, minutes=1)
    assert [i["note_id"] for i in mac_queue._eligible(mac_queue.load(), later)] == [NIDS[0]]


# --------------------------------------------------------------------------- 4. 读取组件（Go 补丁文本）在哪丢了跳转

def _patch_text() -> str:
    return PATCH.read_text("utf-8")


def _go_const(name: str) -> str:
    m = re.search(r"^\+const " + name + r" = `(.*?)`", _patch_text(), re.M | re.S)
    assert m, name
    return m.group(1)


def test_reader_note_state_reads_pathname_only():
    """丢失点 ①：noteStateJS 只取 location.pathname（/explore?source=404 → "/explore"），NoteState 没有 Search 字段。"""
    js = _go_const("noteStateJS")
    assert "path: location.pathname" in js and "location.search" not in js and "location.href" not in js
    struct = re.search(r"^\+type NoteState struct \{(.*?)^\+\}", _patch_text(), re.M | re.S).group(1)
    assert "Search" not in struct


def test_reader_risk_probe_has_search_but_only_uses_it_for_login_pages():
    """丢失点 ②：风控探针 riskProbeJS 其实读了 location.search，但 ClassifyRiskQuery 只在 /website-login/* 上看它；
    /explore + 没有验证 → nil（"停在 /explore 不是号的事（单篇限制另判）"），search 就此不再往下传。"""
    text = _patch_text()
    probe = re.search(r"^\+const riskProbeJS = `.*?\}`", text, re.M | re.S).group(0)
    assert "search: location.search" in probe
    assert 'assert.Nil(t, ClassifyRiskQuery("/explore", "", false)' in text


def test_reader_classify_missing_note_has_no_redirect_branch():
    """ClassifyMissingNote：不是游客、不在登录页 → 一律 NOTE_RESTRICTED；补丁自带的用例连 /404 也判成它。
    给用户的话固定是 NoteRestrictedText「这篇在小红书网页版要验证才能看」。"""
    text = _patch_text()
    body = re.search(r"^\+func ClassifyMissingNote\(.*?^\+\}", text, re.M | re.S).group(0)
    assert "404" not in body and "Search" not in body and "source" not in body
    assert 'assert.NotNil(t, AsNoteRestricted(ClassifyMissingNote("n1", NoteState{Path: "/404", Login: "pending"})))' in text
    assert '+const NoteRestrictedText = "这篇在小红书网页版要验证才能看"' in text


# --------------------------------------------------------------------------- 5. 以后想要的（只是「信息别丢」，策略未定）

@pytest.mark.xfail(strict=True, reason="#9 提议：读取组件把 location.search 带进 NoteState / 报错文本（未实现）")
def test_future_reader_keeps_redirect_query():
    assert "location.search" in _go_const("noteStateJS")


@pytest.mark.xfail(strict=True, reason="#9 提议：catch 把 ItemRestricted 的码（NOTE_RESTRICTED）留在条目上（未实现）")
def test_future_catch_keeps_item_code(monkeypatch):
    _install(monkeypatch, "a_404_home")
    assert _catch(url(NIDS[0])).get("code") == "NOTE_RESTRICTED"
