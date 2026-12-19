"""1212 减法重构验收（docs/XHS-ACCOUNT-CONTRACT.md）：账号四维事实、零自动解除、锁缩圈让路。

全部用本机假读取服务（127.0.0.1:0 的 http.server，端口随机，conftest 的护栏照样拦 18060/18061）——
不碰真读取组件、不碰真号。覆盖：
- 蓝图 §6-5：12-11 三连撞回放——收藏页签判到验证（scope=favorites）之后，所有入口（check_admission / albums / 补评论准入 /
  repair --auto / night_captcha / 账号状态行 / 问题面板）零次自动 /risk/clear、零次 /risk/probe、零次 /login/status 深查、
  零次重发；Python「重启」（新解释器）后照旧；等过旧的 5 分钟 / 45 分钟冷却也不自动解除。
- 蓝图 §6-6：忙 / 超时 / 离线 / 冷启动不知道 / 楼中楼限制 / 收藏限制——状态行绝不说「未登录 / 重新扫码」，auth_state 如实。
- 蓝图 §6-4（Python 侧）：后台持锁开页期间看到 lock_wanted → 先 cancel_operation(wait) 拿到 released，之后才放账号锁。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from httpx._api import request as real_httpx_request

from link_brain import actionlog, problems, repair
from link_brain.sources.xiaohongshu import accounts, albums, comment_fill, night_captcha

REPO = Path(__file__).resolve().parents[1]
NOW = datetime.now().astimezone()
FAV_SINCE = (NOW - timedelta(hours=26)).isoformat(timespec="seconds")   # 「昨天」05:57 那种：早过了旧的 5 / 45 分钟冷却
FAV_HOLD = {"scope": "favorites", "code": "CAPTCHA_REQUIRED", "since": FAV_SINCE, "detail": "收藏页签弹了滑块",
            "tab": "fav", "want_tab": "fav", "incident_page": True, "release": "verify_same_scope",
            "evidence": str(Path("C:/fake/home/.link-brain/risk-evidence/20261211-055700"))}
FORBIDDEN = ("/api/v1/risk/clear", "/api/v1/risk/probe", "/api/v1/login/status", "/api/v1/favorites", "/api/v1/boards")
NO_LOGIN_WORDS = ("未登录", "重新扫码", "扫码登录", "去扫码", "重新登录")


class FakeReader:
    """假读取服务：/login/session 回 self.session；记下每个请求（方法、路径、X-LWA-* 头、body）。"""

    def __init__(self, session: dict):
        self.session = session
        self.calls: list[dict] = []
        self.events: list[str] = []
        self.cancel_seen = threading.Event()
        self.block_download = False
        reader = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401 - 安静
                pass

            def _reply(self, status: int, payload: dict):
                raw = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                path = self.path.split("?", 1)[0]
                hdr = {k: v for k, v in self.headers.items() if k.lower().startswith("x-lwa-")}
                reader.calls.append({"method": method, "path": path, "headers": hdr, "body": body})
                if path == "/api/v1/login/session":
                    return self._reply(200, {"success": True, "data": reader.session})
                if path == "/api/v1/operations/cancel":
                    reader.events.append("cancel_received")
                    reader.cancel_seen.set()
                    time.sleep(0.3)   # 读取组件落盘 Cookie → 关浏览器 → 放 profile 锁
                    reader.events.append("browser_released")
                    return self._reply(200, {"success": True, "data": {"cancelled": [body.get("operation_id")],
                                                                       "found": True, "released": True}})
                if path == "/api/v1/attachments/download" and reader.block_download:
                    reader.cancel_seen.wait(10)
                    time.sleep(0.5)
                    return self._reply(499, {"success": False, "code": "CANCELLED", "error": "操作被取消"})
                if path in FORBIDDEN or path.startswith("/api/v1/boards"):
                    return self._reply(423, {"success": False, "code": "RISK_HOLD", "hold": FAV_HOLD})
                return self._reply(200, {"success": True, "data": {}})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def paths(self) -> list[str]:
        return [c["path"] for c in self.calls]

    def forbidden_calls(self) -> list[str]:
        return [p for p in self.paths() if p in FORBIDDEN or p.startswith("/api/v1/boards")]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _session(**over) -> dict:
    s = {"contract_version": 2, "state": "idle", "verifying": False, "lock": None,
         "auth": {"state": "logged_in", "observed_at": NOW.isoformat(timespec="seconds"), "evidence": "page_user",
                  "account_id": "acct-test", "nickname": "测试号"},
         "restrictions": [], "active_operation": None,
         "build_info": {"executable": "fake-reader", "revision": "test", "dirty": False, "contract_version": 2},
         "logged_in": True, "checked_at": NOW.isoformat(timespec="seconds"), "risk_hold": None}
    s.update(over)
    return s


def _write_hold_file(holds: list[dict]) -> None:
    prof = accounts.profile_dir()
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "risk-hold.json").write_text(json.dumps({"version": 2, "holds": holds}, ensure_ascii=False), "utf-8")


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setattr(accounts.httpx, "request", real_httpx_request)   # conftest 默认「读取服务不在」：这里接上假服务
    r = FakeReader(_session(restrictions=[FAV_HOLD]))
    monkeypatch.setenv("LINK_BRAIN_XHS_ENDPOINT", f"http://127.0.0.1:{r.port}/mcp")
    _write_hold_file([FAV_HOLD])
    yield r
    r.close()


def _no_login_words(row: dict) -> None:
    text = " ".join(str(row.get(k) or "") for k in ("message", "next_step"))
    assert not any(w in text for w in NO_LOGIN_WORDS), row
    assert row.get("action") != "login", row


# ---------------------------------------------------------------- §6-5 三连撞回放


def test_favorites_captcha_blocks_only_favorites_scope(reader):
    with pytest.raises(accounts.ReaderError) as exc:
        accounts.check_admission("favorites")
    assert exc.value.code == "RISK_HOLD" and exc.value.hold["scope"] == "favorites"
    accounts.check_admission("general")      # 单篇 / 附件 / 补评论不受收藏页签的验证拦
    accounts.check_risk_hold()
    assert accounts.blocking_restriction("comments") is None
    assert comment_fill.account_wait_reason() == ("", "")
    assert reader.forbidden_calls() == []


def test_replay_1211_every_entry_zero_auto_clear_probe_or_deep_check(reader, monkeypatch, tmp_path):
    # 1) 专辑（收藏页签）：一页不开，退出 5
    code, out = albums.sync(verbose=False, sleep=lambda s: None)
    assert code == albums.EXIT_NEEDS_HUMAN and "RISK_HOLD" in out["stopped"]
    # 2) 夜跑自愈轮（auto）：收藏页签上有限制就不碰号；人点的单条只看 global
    assert repair._risk_hold(True) is True
    assert repair._risk_hold(False) is False
    # 3) 夜里撞验证后的 captcha-recover：不开页、不自查、不解除；记今晚没恢复，连着两晚才升级
    r1 = night_captcha.recover(wait=True, now_fn=lambda: NOW - timedelta(days=1))
    assert r1["result"] == "still_held" and r1["exit"] == night_captcha.EXIT_STOP and not r1.get("escalated")
    r2 = night_captcha.recover(wait=True, now_fn=lambda: NOW)
    assert r2["result"] == "still_held" and r2.get("escalated") is True
    r3 = night_captcha.recover(wait=True, now_fn=lambda: NOW)          # 同一晚再来：不重复叫人
    assert r3["result"] == "still_held" and not r3.get("escalated")
    # 4) 账号状态行（设置页浅查 / 「检查」）：已登录 + 附上收藏限制，不说掉登录、不给扫码
    row, state = accounts.status_report(deep=False, launch=False)
    assert state == "logged_in" and row["state"] == "ready" and row["auth_state"] == "logged_in"
    _no_login_words(row)
    assert [x["scope"] for x in row["restrictions"]] == ["favorites"]
    assert row["restrictions"][0]["evidence_id"] == "20261211-055700"
    assert "evidence" not in row["restrictions"][0] and "fake" not in json.dumps(row["restrictions"], ensure_ascii=False)
    assert row["runtime_info"]["link_brain_file"] and row["build_info"]["executable"] == "fake-reader"
    row2, state2 = accounts.status_report(deep=False, launch=True)
    assert state2 == "logged_in"
    _no_login_words(row2)
    # 5) 问题面板：读面板不改账号结论（reconcile_account 已删），限制原样给出；last_risk 认结构化字段
    assert not hasattr(problems, "reconcile_account")
    summary = problems.page_summary()
    assert "collect_pause" not in summary
    assert [x["scope"] for x in summary["restrictions"]] == ["favorites"]
    lr = problems.last_risk()
    assert lr and lr["at"] == FAV_SINCE and lr["where"] == "读收藏时" and lr["scope"] == "favorites"
    # 6) 早过了旧的 5 分钟（1028 自动解）和 45 分钟（1011 冷却自查）：照旧拦，照旧零解除
    with pytest.raises(accounts.ReaderError):
        accounts.check_admission("favorites")
    assert reader.forbidden_calls() == []
    assert "/api/v1/risk/clear" not in reader.paths() and "/api/v1/risk/probe" not in reader.paths()


def test_replay_survives_python_restart(reader, tmp_path):
    """新解释器（= Python 重启，以前的进程内计数全清零）照样零解除、零深查。"""
    script = (
        "from link_brain.sources.xiaohongshu import accounts\n"
        "accounts.ever_logged_in = lambda: True\n"
        "try:\n"
        "    accounts.check_admission('favorites')\n"
        "    print('ADMITTED')\n"
        "except accounts.ReaderError as e:\n"
        "    print('BLOCKED', e.code, e.hold.get('scope'))\n"
        "row, state = accounts.status_report(deep=False, launch=False)\n"
        "print('STATE', state, row['auth_state'])\n"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run([sys.executable, "-c", script], env=env, cwd=str(tmp_path), capture_output=True,
                         text=True, encoding="utf-8", timeout=120)
    assert "BLOCKED RISK_HOLD favorites" in out.stdout, out.stdout + out.stderr
    assert "STATE logged_in logged_in" in out.stdout, out.stdout + out.stderr
    assert reader.forbidden_calls() == []


def test_api_never_resends_or_clears_on_captcha(reader, monkeypatch):
    """1028 的「撞验证歇 5 分钟、/risk/clear、同一个请求再发一次」已删：撞了原样抛，只发一次。"""
    assert not hasattr(accounts, "_pause_and_clear") and not hasattr(accounts, "CAPTCHA_PAUSE_S")
    with pytest.raises(accounts.ReaderError) as exc:
        accounts.api("GET", "/api/v1/favorites", timeout=10)
    assert exc.value.code == "RISK_HOLD"
    assert reader.paths().count("/api/v1/favorites") == 1
    assert "/api/v1/risk/clear" not in reader.paths()


# ---------------------------------------------------------------- §6-6 状态行如实


@pytest.mark.parametrize("case", ["busy_lock", "timeout", "offline", "cold_start", "comments", "favorites"])
def test_status_row_never_says_logged_out_unless_it_is(case, reader, monkeypatch):
    if case == "busy_lock":
        reader.session = _session(auth={"state": "unknown"}, logged_in=None, lock={"owner": "comments-fill"})
        row, state = accounts.status_report(deep=True, launch=True)
        assert state == "unknown" and row["code"] == "BUSY" and row["auth_state"] == "unknown"
    elif case == "timeout":
        def slow(*a, **k):
            raise accounts.ReaderError("TIMEOUT", detail="read timed out")
        monkeypatch.setattr(accounts, "api", slow)
        row, state = accounts.status_report(deep=False, launch=False)
        assert state == "unknown" and row["auth_state"] == "unknown"
    elif case == "offline":
        monkeypatch.setenv("LINK_BRAIN_XHS_ENDPOINT", "http://127.0.0.1:9/mcp")   # 没人听的端口
        row, state = accounts.status_report(deep=False, launch=False)
        assert state == "unknown" and row["auth_state"] == "unknown" and row["auth"].get("stale") is True
        assert [x["scope"] for x in row["restrictions"]] == ["favorites"]      # 离线也照实附上本机文件里的限制
    elif case == "cold_start":
        reader.session = _session(auth={"state": "unknown"}, logged_in=None, checked_at="")
        reader.session.pop("logged_in")
        row, state = accounts.status_report(deep=False, launch=True)
        assert state == "unknown" and row["auth_state"] == "unknown"
    elif case == "comments":
        until = (NOW + timedelta(hours=20)).isoformat(timespec="seconds")
        hold = {"scope": "comments", "code": "SUB_COMMENTS_COOLDOWN", "since": NOW.isoformat(timespec="seconds"),
                "until": until, "release": "time"}
        _write_hold_file([hold])
        reader.session = _session(restrictions=[hold], sub_comments_until=until)
        row, state = accounts.status_report(deep=False, launch=False)
        assert state == "logged_in" and row["state"] == "ready" and row["sub_comments_until"] == until
        assert row["auth_state"] == "logged_in"
    else:
        row, state = accounts.status_report(deep=False, launch=False)
        assert state == "logged_in" and row["auth_state"] == "logged_in"
    _no_login_words(row)
    assert "/api/v1/login/status" not in reader.paths()


def test_only_real_logged_out_evidence_says_scan(reader):
    reader.session = _session(auth={"state": "logged_out", "evidence": "page_guest"}, logged_in=False, restrictions=[])
    _write_hold_file([])
    row, state = accounts.status_report(deep=False, launch=False)
    assert state == "guest" and row["auth_state"] == "logged_out" and row["action"] == "login"


def test_account_risk_is_not_logged_out(reader):
    hold = {"scope": "global", "code": "ACCOUNT_RISK", "since": NOW.isoformat(timespec="seconds"), "detail": "300011"}
    reader.session = _session(restrictions=[hold], risk_hold=hold)
    row, state = accounts.status_report(deep=False, launch=False)
    assert state == "risk_hold" and row["action"] == "verify" and row["state"] != "expired"
    assert row["auth_state"] == "logged_in"
    assert accounts.SOLUTIONS["ACCOUNT_RISK"][0] != "expired"


# ---------------------------------------------------------------- §6-4 让路：先取消、等 released、再放锁


def test_background_yields_cancel_released_before_account_lock(reader, monkeypatch):
    reader.session = _session(restrictions=[])
    _write_hold_file([])
    reader.block_download = True
    events = reader.events
    real_session = accounts.account_session

    import contextlib

    @contextlib.contextmanager
    def recording_session(owner, wait_s=0, **kw):
        with real_session(owner, wait_s, **kw):
            events.append("lock_acquired")
            try:
                yield
            finally:
                events.append("lock_releasing")

    monkeypatch.setattr(accounts, "account_session", recording_session)
    monkeypatch.setattr(accounts, "PREEMPT_POLL_S", 0.05)
    wanted = threading.Event()
    monkeypatch.setattr(accounts, "lock_wanted", lambda: wanted.is_set())
    monkeypatch.setenv("LWA_TRIGGER", "comments-fill: 后台补评论")
    threading.Timer(0.3, wanted.set).start()       # 有人（用户点了同步）来要号
    with accounts.lease("comments-fill", polite=True, kind="comments") as spec:
        with pytest.raises(accounts.ReaderError) as exc:
            accounts.api("POST", "/api/v1/attachments/download", timeout=30, body={"note_id": "n1"})
    assert exc.value.code == "CANCELLED"
    assert spec["preempted"] == 1 and spec["last_preempt"]["released"] is True
    assert events.index("lock_acquired") < events.index("cancel_received") \
        < events.index("browser_released") < events.index("lock_releasing"), events
    dl = next(c for c in reader.calls if c["path"] == "/api/v1/attachments/download")
    cancel = next(c for c in reader.calls if c["path"] == "/api/v1/operations/cancel")
    assert cancel["body"]["operation_id"] == dl["headers"]["X-LWA-Operation-Id"]
    assert cancel["body"]["wait_ms"] == accounts.CANCEL_WAIT_MS
    assert dl["headers"]["X-LWA-Priority"] == "background"
    assert unquote(dl["headers"]["X-LWA-Trigger"]) == "comments-fill: 后台补评论"
    # 没有人要号时：不取消、不多发请求
    reader.events.clear()
    reader.block_download = False
    wanted.clear()
    with accounts.lease("comments-fill", polite=True, kind="comments") as spec2:
        accounts.api("POST", "/api/v1/attachments/download", timeout=30, body={"note_id": "n2"})
    assert spec2["preempted"] == 0 and "cancel_received" not in reader.events


def test_lease_rechecks_admission_before_each_page(reader):
    """lease 里每次真开页前重查准入：中途读取组件落了 global 限制 → 一页不开就停。"""
    hold = {"scope": "global", "code": "CAPTCHA_REQUIRED", "since": NOW.isoformat(timespec="seconds")}
    reader.session = _session(restrictions=[hold], risk_hold=hold)
    with accounts.lease("attachments", kind="attachments"):
        with pytest.raises(accounts.ReaderError) as exc:
            accounts.api("POST", "/api/v1/attachments/download", timeout=10, body={})
    assert exc.value.code == "RISK_HOLD"
    assert "/api/v1/attachments/download" not in reader.paths()


# ---------------------------------------------------------------- 账本：Go 唯一记录者


def test_python_does_not_write_ledger_rows_for_reader_requests(reader):
    reader.session = _session(restrictions=[])
    _write_hold_file([])
    accounts.api("POST", "/api/v1/attachments/download", timeout=10, body={"note_id": "n3"})
    assert actionlog.read() == []
    dl = next(c for c in reader.calls if c["path"] == "/api/v1/attachments/download")
    assert dl["headers"]["X-LWA-Operation-Id"]
    session_calls = [c for c in reader.calls if c["path"] == "/api/v1/login/session"]
    assert all("X-LWA-Operation-Id" not in c["headers"] for c in session_calls)


def test_ledger_append_uses_lock_and_strips_nul(tmp_path):
    lock = actionlog.lock_path()
    assert lock.name == "account-actions.jsonl.lock"
    row = actionlog.record("verify", ok=True, detail="", item="a\x00b")
    assert row is not None and not lock.exists()
    raw = actionlog.path().read_bytes()
    assert b"\x00" not in raw and b"\\u0000" not in raw
    assert actionlog.read()[-1]["item"] == "ab"
    # 别人（读取组件）正拿着锁：等一会儿；陈旧（> 30 秒）的锁接管
    lock.write_text("1 reader")
    old = time.time() - 60
    os.utime(lock, (old, old))
    assert actionlog.record("verify", ok=True) is not None and not lock.exists()


def test_removed_admission_sources_are_gone():
    for name in ("collect_pause", "collect_quiet_left", "repeat_pause", "consecutive_fail_pause", "note_collect_hold"):
        assert not hasattr(actionlog, name), name
    assert not hasattr(comment_fill, "_deep_login_state")
    assert not hasattr(accounts, "_check_login_hold")
    assert not hasattr(night_captcha, "_claim_probe")


def test_restricted_background_never_searches_fresh_token(monkeypatch):
    from link_brain.sources.xiaohongshu import restricted
    searched = []
    monkeypatch.setattr(restricted, "find_fresh_token", lambda *a, **k: searched.append(a) or "tok")
    monkeypatch.setattr(restricted, "mark", lambda *a, **k: None)
    opened, got = restricted.retry_with_fresh_token("n1", title="t", old_token="", attempt=lambda tok: "x",
                                                    restricted_exc=(RuntimeError,))
    assert (opened, got) == (False, None) and searched == []
    monkeypatch.setattr(restricted, "clear", lambda *a, **k: None)
    opened, got = restricted.retry_with_fresh_token("n1", title="t", old_token="", attempt=lambda tok: "x",
                                                    restricted_exc=(RuntimeError,), manual=True)
    assert (opened, got) == (True, "x") and searched


def test_cancel_background_cli_shape(reader, capsys):
    rc = accounts.run_login(SimpleNamespace(cancel_background=True, wait_ms=500, json=True))
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 1 and out["released"] is False
    assert not any(c["path"] == "/api/v1/operations/cancel" for c in reader.calls)
