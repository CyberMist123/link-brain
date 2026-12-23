"""#9 排查：Chrome 扩展队列里的笔记被小红书跳到推荐首页（/explore?source=404，没出验证界面），
用户却看到「网页版要验证」，连着三篇后整批停下。

这份只做**离线复现**，钉住**现在**的行为，不改任何生产策略（停批、重试、跳过、排序都不动）：
- 四类合成输入：(a) 明确的 404 首页跳转 (b) 真要验证（拼图滑块）(c) 掉登录 (d) 普通网络失败；
  每类走真的 adapter.tool_error → ingest.ingest_url → catch._catch_one → mac_queue.run_queue，
  只把最底下那一下 `xhs.fetch_detail`（或 `_call_mcp`）换成假的，抛读取组件会给的那种报错。
- 仅保留明确 404 跳转的布尔标志；不记录完整查询参数。旧版无标志时仍按原有单篇限制处理。
- 失败满 MAX_ATTEMPTS 次以后、扩展再推同一条链接的实际结果（第 6 节）：只是现状记录，策略未定，不代表期望行为。

全部合成数据：不联网、不碰读取服务端口、不碰真号（conftest 的闸门兜底）。
"""

from __future__ import annotations

import re
import subprocess
import shutil
from pathlib import Path

import httpx
import pytest

from link_brain import catch, mac_native_host, mac_queue, procs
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
    "a_404_home": lambda nid: xhs.tool_error("get_feed_detail", "获取Feed详情失败: [NOTE_RESTRICTED] [REDIRECT_404] 页面跳转到 404，这篇笔记暂时无法查看"),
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
    a = CASES["a_404_home"](NIDS[0])
    assert isinstance(a, xhs.NoteRestrictedError)
    assert "404" in str(a) and "验证" not in str(a)
    b = CASES["b_captcha"](NIDS[0])
    assert isinstance(b, xhs.AccountBlockedError) and b.code == "CAPTCHA_REQUIRED"
    c = CASES["c_logged_out"](NIDS[0])
    assert isinstance(c, xhs.AccountBlockedError) and c.code == "NOT_LOGGED_IN"
    d2 = CASES["d2_page_timeout"](NIDS[0])
    assert type(d2) is xhs.AdapterError, "单篇开页超时 = 普通失败（不是号出事、也不是服务挂了）"


def test_legacy_reader_does_not_infer_404_from_path_alone():
    redirect = str(CASES["a_404_home"](NIDS[0]))
    legacy_1016 = str(xhs.tool_error("get_feed_detail", go_restricted(NIDS[0], "/explore")))
    assert redirect != legacy_1016 and "验证" in legacy_1016


# --------------------------------------------------------------------------- 2. 单篇经 catch 的结果

@pytest.mark.parametrize("case,status,code,error_head", [
    ("a_404_home", "error", "NOTE_RESTRICTED", "ItemRestricted: 页面跳转到 404"),
    ("b_captcha", "blocked", "CAPTCHA_REQUIRED", ""),
    ("c_logged_out", "blocked", "NOT_LOGGED_IN", ""),
    ("d1_reader_unreachable", "blocked", "DISCONNECTED", "读取服务未连接"),
    ("d2_page_timeout", "error", None, "SourceError: MCP get_feed_detail 报错: 获取Feed详情失败: navigation failed"),
])
def test_catch_one_result_per_case(monkeypatch, case, status, code, error_head):
    calls = _install(monkeypatch, case)
    got = _catch(url(NIDS[0]))
    assert got["status"] == status
    assert got.get("code") == code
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
    expected = "NOTE_RESTRICTED" if case == "a_404_home" else ""
    assert all(e["code"] == expected for e in out["items"])
    if case == "a_404_home":
        for nid in NIDS[:3]:
            err = q[nid]["last_error"]
            assert err.startswith("ItemRestricted: 页面跳转到 404"), err   # 用户看到的就是这句
            assert "验证" not in err and "source=404" not in err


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
    """(a) 失败的条目现状：RETRY_GAP_H 小时后会再开；满 MAX_ATTEMPTS 次后不再自动重试。
    这时扩展再推同一条链接只会被判 duplicate，状态停在 failed、不回到待抓（见第 6 节）；
    只有换了口令的新链接才回到 pending。策略未定，只记录。"""
    from datetime import timedelta
    _install(monkeypatch, "a_404_home")
    _run(1)
    assert mac_queue.load()["items"][NIDS[0]]["attempts"] == 1
    assert mac_queue._eligible(mac_queue.load()) == []
    later = mac_queue._now() + timedelta(hours=mac_queue.RETRY_GAP_H, minutes=1)
    assert [i["note_id"] for i in mac_queue._eligible(mac_queue.load(), later)] == [NIDS[0]]


# --------------------------------------------------------------------------- 4. 读取组件（Go 补丁文本）跳转判定
# 这一节用正则钉的是 reader/link-brain-reader.patch 的原文：补丁更新时预期要改（哪怕只改写法、不改行为）。

def _patch_text() -> str:
    return PATCH.read_text("utf-8")


def _go_const(name: str) -> str:
    m = re.search(r"^\+const " + name + r" = `(.*?)`", _patch_text(), re.M | re.S)
    assert m, name
    return m.group(1).replace("\n+", "\n")


@pytest.mark.skipif(not shutil.which("node"), reason="requires node")
def test_reader_only_reports_explicit_redirect_not_query_values():
    js = _go_const("noteStateJS")
    test = """
const assert = require('node:assert/strict');
const window = {}, document = {title:""};
let location = {};
const probe = """ + js + """;
for (const [pathname,search,expected] of [
    ['/explore','?private=synthetic&source=404',true],
    ['/explore','?source=4040',false],
    ['/explore','',false],
    ['/login','?source=404',false]
]) {
    location = {pathname, search};
    const raw = probe('note');
    assert.equal(JSON.parse(raw).redirect404,expected);
    assert(!raw.includes('synthetic'));
}
"""
    subprocess.run(["node", "-e", test], check=True)


def test_reader_risk_probe_has_search_but_only_uses_it_for_login_pages():
    """丢失点 ②：风控探针 riskProbeJS 其实读了 location.search，但 ClassifyRiskQuery 只在 /website-login/* 上看它；
    /explore + 没有验证 → nil（"停在 /explore 不是号的事（单篇限制另判）"），search 就此不再往下传。
    钉的是补丁原文，补丁更新时预期要改。"""
    text = _patch_text()
    probe = re.search(r"^\+const riskProbeJS = `.*?\}`", text, re.M | re.S).group(0)
    assert "search: location.search" in probe
    assert 'assert.Nil(t, ClassifyRiskQuery("/explore", "", false)' in text


def test_catch_keeps_item_code(monkeypatch):
    _install(monkeypatch, "a_404_home")
    assert _catch(url(NIDS[0])).get("code") == "NOTE_RESTRICTED"


# --------------------------------------------------------------------------- 6. 现状记录：失败满 MAX_ATTEMPTS 次后，扩展再推同一条链接
# 只是把现在的实际结果钉住，**不是期望行为，修复策略未定**（是重回待抓、还是如实告诉用户「之前抓不到，已放弃」，
# 都没拍板）。以后改了策略，这几条预期要跟着翻，不算回归。

def _fail_until_max_attempts(monkeypatch) -> None:
    """(a) 真跑 MAX_ATTEMPTS 趟队列，每趟之间把 last_attempt_at 往前挪过 RETRY_GAP_H（= 假装过了 6 小时）。"""
    from datetime import timedelta
    calls = _install(monkeypatch, "a_404_home")
    mac_queue.enqueue([{"url": url(NIDS[0])}])
    for n in range(1, mac_queue.MAX_ATTEMPTS + 1):
        mac_queue.run_queue(fetch=_catch, admit=lambda: ("", ""), sleep=lambda s: None, quota=Quota(),
                            min_sleep=0, max_sleep=0)
        it = mac_queue.load()["items"][NIDS[0]]
        assert (it["status"], it["attempts"]) == ("failed", n)
        with mac_queue.edit() as q:
            q["items"][NIDS[0]]["last_attempt_at"] = mac_queue._iso(
                mac_queue._now() - timedelta(hours=mac_queue.RETRY_GAP_H, minutes=1))
    assert calls == [NIDS[0]] * mac_queue.MAX_ATTEMPTS


def test_status_quo_repush_same_link_after_max_attempts_is_duplicate_and_stays_failed(monkeypatch):
    """现状记录（策略未定）：满 MAX_ATTEMPTS 次后，扩展列表页 check 报 failed；用户用**同一条链接**再推
    （native host 的 enqueue，和扩展走的是同一个入口）→ 判 duplicate、不拉起补抓（runner=nothing_new，
    即使自动补抓开着）；队列里仍是 failed、attempts 不变，_eligible 为空、has_work() 为 False（夜跑整步跳过）。
    也就是说：不报错、也不会再抓。"""
    from datetime import timedelta
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "1")   # 自动补抓开着：没拉起不是因为开关关了
    spawned: list[int] = []
    monkeypatch.setattr(mac_queue, "_spawn_runner", lambda: spawned.append(1) or "spawned")
    _fail_until_max_attempts(monkeypatch)
    before = dict(mac_queue.load()["items"][NIDS[0]])

    chk = mac_native_host.handle({"action": "check", "note_ids": [NIDS[0]]})
    assert chk == {"ok": True, "in_library": [], "queued": [], "failed": [NIDS[0]]}

    r = mac_native_host.handle({"action": "enqueue", "source": "chrome-detail",
                                "items": [{"url": url(NIDS[0]), "note_id": NIDS[0]}]})
    assert r["ok"] is True
    assert (r["ids"]["duplicate"], r["ids"]["added"], r["ids"]["refreshed"]) == ([NIDS[0]], [], [])
    assert (r["added"], r["refreshed"], r["duplicate"], r["pending"]) == (0, 0, 1, 0)
    assert r["failed_duplicates"] == [NIDS[0]]
    assert r["runner"] == "nothing_new" and spawned == []

    it = mac_queue.load()["items"][NIDS[0]]
    assert (it["status"], it["attempts"], it["url"]) == ("failed", mac_queue.MAX_ATTEMPTS, before["url"])
    assert it["last_error"] == before["last_error"]
    assert mac_queue._eligible(mac_queue.load()) == []
    assert mac_queue.has_work() is False
    # 再过多久也一样：attempts 满了，_eligible 不看时间直接跳过
    assert mac_queue._eligible(mac_queue.load(), mac_queue._now() + timedelta(days=30)) == []


def test_status_quo_repush_with_new_token_after_max_attempts_goes_back_to_pending(monkeypatch):
    """对照（现状记录，策略未定）：同一篇换了口令（链接不同）再推 → refreshed、回到 pending、能再抓。
    attempts 不清零（仍是 MAX_ATTEMPTS），只是 pending 不看 attempts。"""
    monkeypatch.setenv(mac_queue.AUTORUN_ENV, "0")
    _fail_until_max_attempts(monkeypatch)
    new_url = url(NIDS[0]).replace("ABsynth%3D", "ABsynth2%3D")
    r = mac_native_host.handle({"action": "enqueue", "source": "chrome-detail",
                                "items": [{"url": new_url, "note_id": NIDS[0]}]})
    assert (r["ids"]["refreshed"], r["ids"]["duplicate"]) == ([NIDS[0]], [])
    assert r["runner"] == "off"   # 换了链接才会去问要不要拉起补抓（这里开关关着）
    it = mac_queue.load()["items"][NIDS[0]]
    assert (it["status"], it["attempts"], it["url"]) == ("pending", mac_queue.MAX_ATTEMPTS, new_url)
    assert [i["note_id"] for i in mac_queue._eligible(mac_queue.load())] == [NIDS[0]]
    assert mac_queue.has_work() is True


CONTENT_JS = ROOT / "extensions" / "lwa-xhs-collector" / "content.js"


def _js_function(name: str) -> str:
    m = re.search(r"^  (?:async )?function " + name + r"\(.*?^  \}", CONTENT_JS.read_text("utf-8"), re.M | re.S)
    assert m, name
    return m.group(0)


def test_failed_duplicates_are_not_counted_as_queued():
    import subprocess
    import shutil
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    handlers = "\n".join(_js_function(x) for x in ("markFor","push","finishFav"))
    subprocess.run([node, "-"], input=handlers + """
const assert = require('node:assert/strict'), known = new Map();
const fav = {map:new Map([['a',{}],['b',{}]]),btn:{dataset:{},querySelector(){}}};
let message;
function flash(text) { message=text; }
function put(){}
function setState(btn,state,tip){ btn.dataset.state=state; btn.title=tip; }
async function native(){return {ok:true,duplicate:2,failed_duplicates:['a'],ids:{duplicate:['a','b']}};}
(async()=>{
  const btn={dataset:{}};
  await push(btn,{note_id:'a'},'test');
  assert.equal(btn.dataset.state,'err');
  await finishFav();
  assert.equal(markFor('a')[0],'err');
  assert.equal(markFor('b')[0],'done');
  assert.match(message,/已入队 1 篇/);
  assert.match(message,/1 篇.*失败/);
})().catch(e=>{console.error(e);process.exitCode=1;});
""", text=True, encoding="utf-8", check=True)
