"""1011（作者：夜里正常跑就行）：没人看着时撞的验证码先不推；还在就今晚安静停，连着两晚才推一次「小红书弹了验证（不是掉登录）」。
掉登录 / 风控跳页照旧当场推。

1212 契约 §6：「冷却 45 分钟后开本号主页自查、干净就自动恢复」已删——captcha-recover 不开页、不调 /risk/probe、不解除任何限制，
等多久都一样；限频冷却照旧等到点（test_ratelimit_1015）。

读取服务一律是假的（accounts.api 替身），不起服务、不联网、不开页。合成数据。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from link_brain import accounts, cli, comment_fill, night_captcha, problems, storage, sync_state
from link_brain import nightly as nightly_mod

TZ = timezone(timedelta(hours=11))
T0 = datetime(2026, 10, 11, 4, 2, 37, tzinfo=TZ)   # 撞验证的时刻


def _hold(code="CAPTCHA_REQUIRED", since=T0):
    return {"code": code, "since": since.isoformat(), "detail": "captcha-element", "tab": "fav", "want_tab": "fav"}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += timedelta(seconds=s)


class FakeReader:
    """假读取服务：/login/session 回限制；别的路由（/risk/probe、/risk/clear、开页）一律不许调。"""

    def __init__(self, monkeypatch, hold):
        self.hold, self.calls = hold, []
        monkeypatch.setattr(accounts, "api", self)
        monkeypatch.setattr(accounts, "ensure_reader", lambda **k: self({"m": "GET"}, "/api/v1/login/session"))

    def __call__(self, method, route, **kw):
        self.calls.append((method, route, kw.get("body")))
        if route == "/api/v1/login/session":
            return {"risk_hold": self.hold}
        raise AssertionError(f"不该调 {route}")

    def probes(self):
        return [c for c in self.calls if c[1] != "/api/v1/login/session"]


@pytest.fixture
def pushes(monkeypatch):
    out = []
    monkeypatch.setattr("link_brain.alert._alert", lambda kind, title, body, **k: out.append((title, body, k)) or True)
    return out


@pytest.fixture
def night(monkeypatch):
    monkeypatch.setenv(night_captcha.ENV_UNATTENDED, "nightly")


def _rows(step="login", include_resolved=False):
    return [r for r in problems.load(include_resolved=include_resolved) if r["step"] == step]


# ---------------------------------------------------------------- 撞上时：先不叫用户

def test_night_captcha_is_listed_not_pushed(night, pushes):
    problems.report_blocked("sync.favorites", "CAPTCHA_REQUIRED", "读收藏时判到验证")
    sync_state.account_problem("CAPTCHA_REQUIRED", "再从别的路撞见一次")
    assert pushes == [], "夜里撞验证不当场推"
    rows = _rows()
    assert [r["code"] for r in rows] == ["TRANSIENT.NIGHT_CAPTCHA"]
    assert rows[0]["group"] == "auto" and "不是掉登录" in rows[0]["reason"] and "连着两晚" in rows[0]["reason"]
    assert "自己再看一眼" not in rows[0]["reason"], "1212：不再冷却后自查，别这么许诺"
    assert night_captcha.night()["incidents"] == 2
    from link_brain import repair
    plan = repair.plan(rows[0])
    assert plan["kind"] == "wait", "自愈轮绝不开页、不清熔断"


def test_daytime_captcha_also_deferred(pushes):
    """1019 作者：非用户本人不可的才叫用户——白天撞的验证也先冷却自查。"""
    problems.report_blocked("sync.favorites", "CAPTCHA_REQUIRED", "用户自己点的同步撞了验证")
    assert pushes == []
    assert _rows()[0]["code"] == "TRANSIENT.NIGHT_CAPTCHA"


def test_night_login_expired_and_risk_jump_still_pushed(night, pushes):
    problems.report_blocked("sync.favorites", "NOT_LOGGED_IN", "游客")
    problems.report_blocked("sync.favorites", "ACCOUNT_RISK", "跳到安全页")
    assert [p[2]["code"] for p in pushes] == ["NEEDS_HUMAN.NOT_LOGGED_IN", "NEEDS_HUMAN.ACCOUNT_RISK"]


def test_night_risk_hold_deferred_only_when_cause_is_captcha(night, pushes, monkeypatch):
    profile = accounts.profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "risk-hold.json").write_text(json.dumps(_hold()), "utf-8")
    problems.report_blocked("attachments.download", "RISK_HOLD", "熔断中")
    assert pushes == [] and _rows()[0]["code"] == "TRANSIENT.NIGHT_CAPTCHA"
    (profile / "risk-hold.json").write_text(json.dumps(_hold("NOT_LOGGED_IN")), "utf-8")
    problems.report_blocked("attachments.download", "RISK_HOLD", "熔断中")
    assert [p[2]["code"] for p in pushes] == ["NEEDS_HUMAN.RISK_HOLD"]


# ---------------------------------------------------------------- 1212：不自查、不解除，跨晚去重照旧


def test_recover_never_probes_never_clears_however_long_we_wait(night, pushes, monkeypatch):
    fake = FakeReader(monkeypatch, _hold())

    def no_lock(*a, **k):
        raise AssertionError("不开页就不拿账号锁")
    monkeypatch.setattr(accounts, "account_session", no_lock)
    for later in (timedelta(minutes=5), timedelta(minutes=46), timedelta(hours=5)):   # 旧的 5 分钟 / 45 分钟冷却早过了
        clock = Clock(T0 + later)
        out = night_captcha.recover(wait=True, sleep=clock.sleep, now_fn=clock)
        assert out["result"] == "still_held" and out["exit"] == night_captcha.EXIT_STOP
        assert clock.now == T0 + later, "验证码类不在这里干等"
    assert fake.probes() == [], "零次 /risk/probe、零次 /risk/clear、零次开页"
    assert fake.hold, "限制原样还在"


def test_favorites_scope_captcha_is_recorded_too(night, pushes, monkeypatch):
    profile = accounts.profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    hold = {**_hold(), "scope": "favorites"}
    (profile / "risk-hold.json").write_text(json.dumps({"version": 2, "holds": [hold]}), "utf-8")
    monkeypatch.setattr(accounts, "ensure_reader", lambda **k: {"contract_version": 2, "auth": {"state": "logged_in"},
                                                                "restrictions": [hold], "logged_in": True})
    out = night_captcha.recover(now_fn=Clock(T0 + timedelta(hours=1)))
    assert out["result"] == "still_held" and out["scope"] == "favorites" and "收藏页签" in out["message"]


def test_not_captcha_keeps_old_behaviour(night, monkeypatch):
    fake = FakeReader(monkeypatch, _hold("NOT_LOGGED_IN"))
    out = night_captcha.recover(wait=True, now_fn=Clock(T0 + timedelta(hours=2)))
    assert out["result"] == "not_captcha" and out["exit"] == 5 and fake.probes() == []


def test_no_hold_is_not_a_recovery(night, monkeypatch):
    FakeReader(monkeypatch, None)
    out = night_captcha.recover(now_fn=Clock(T0 + timedelta(hours=2)))
    assert out["result"] == "no_hold" and out["exit"] == night_captcha.EXIT_STOP


def test_still_there_stops_quietly_then_second_night_pushes_once(night, pushes, monkeypatch):
    problems.report_blocked("sync.favorites", "CAPTCHA_REQUIRED", "第一晚")
    fake = FakeReader(monkeypatch, _hold())
    first = night_captcha.recover(now_fn=Clock(T0 + timedelta(minutes=50)))
    assert first["result"] == "still_held" and first["exit"] == 5 and not first["escalated"]
    assert pushes == [], "第一晚还在：今晚安静停"
    assert _rows()[0]["code"] == "TRANSIENT.NIGHT_CAPTCHA"
    # 同一晚再来一次（比如后台补评论又撞上）：照旧不推
    again = night_captcha.recover(now_fn=Clock(T0 + timedelta(hours=3)))
    assert again["result"] == "still_held" and not again["escalated"] and pushes == []
    # 第二晚：限制留到了下一晚 → 推一次
    second = night_captcha.recover(now_fn=Clock(T0 + timedelta(days=1, minutes=45)))
    assert second["result"] == "still_held" and second["escalated"] is True
    assert len(pushes) == 1 and pushes[0][0] == "小红书弹了验证（不是掉登录）"
    assert "连着 2 晚" in pushes[0][1]
    codes = [r["code"] for r in _rows()]
    assert codes == ["NEEDS_HUMAN.CAPTCHA_REQUIRED"], codes
    # 同一晚再撞：不再推
    night_captcha.recover(now_fn=Clock(T0 + timedelta(days=1, hours=5)))
    assert len(pushes) == 1
    assert fake.probes() == []


def test_a_clean_night_breaks_the_streak(night, pushes, monkeypatch):
    fake = FakeReader(monkeypatch, _hold())
    night_captcha.recover(now_fn=Clock(T0 + timedelta(minutes=50)))
    fake.hold = None   # 第二晚：用户白天在验证窗口里过了，读取组件解除了
    assert night_captcha.recover(now_fn=Clock(T0 + timedelta(days=1, minutes=50)))["result"] == "no_hold"
    fake.hold = _hold(since=T0 + timedelta(days=2))
    out = night_captcha.recover(now_fn=Clock(T0 + timedelta(days=2, minutes=50)))
    assert out["escalated"] is False and pushes == [], "中间那晚没被拦：不算连着两晚"


def test_cooldown_floor(monkeypatch):
    monkeypatch.setenv(night_captcha.ENV_COOLDOWN, "1")
    assert night_captcha.cooldown_min() == 30
    assert night_captcha.cooldown_min(60) == 60


def test_cli_prints_one_json_and_exit(night, monkeypatch, capsys):
    fake = FakeReader(monkeypatch, _hold(since=datetime.now().astimezone() - timedelta(hours=1)))
    code = cli.main(["captcha-recover", "--cooldown-min", "45"])   # 老夜跑脚本还会带 --cooldown-min：认，但不起作用
    lines = capsys.readouterr().out.strip().splitlines()
    out = json.loads(lines[-1]) if lines[-1].startswith("{") else json.loads("\n".join(lines))
    assert code == 5 and out["result"] == "still_held" and out["ok"] is False
    assert fake.probes() == []


# ---------------------------------------------------------------- 后台补评论

def _fill_env(monkeypatch, answers):
    monkeypatch.setattr(comment_fill, "account_wait_reason", lambda: next(answers, ("", "")))
    monkeypatch.setattr(accounts, "lock_wanted", lambda: False)
    monkeypatch.setattr(night_captcha, "recover", lambda **k: pytest.fail("1212：后台补评论不再冷却自查"))
    monkeypatch.setattr(comment_fill.Status, "counts", lambda self, sv: None)


def test_background_fill_stops_on_captcha_without_waiting_or_opening(monkeypatch, pushes, tmp_path):
    """1212 S6（§3.4）：后台补评论撞验证——不再原地读内存状态干等（以前最多 12 小时），一页不开、不推送，写明原因结束（退出 5）。
    旧的 --until-done 照样标「没人看着」（撞验证不当场推）。"""
    _fill_env(monkeypatch, iter(lambda: ("CAPTCHA_REQUIRED", "要验证"), None))
    monkeypatch.setattr(comment_fill, "survey", lambda floors=None, **k: {"ready": [{"item_id": "xhs-a", "title": "t", "mode": "floors"}],
                                                                         "cooling": [], "pending": 1, "stuck": [],
                                                                         "floors": 10, "total": 1, "missing": 0})
    monkeypatch.setattr(comment_fill, "fill_one", lambda *a, **k: pytest.fail("验证还在：一页不开"))
    naps = []
    rc = comment_fill.run(SimpleNamespace(until_done=True, budget_min=0, limit=0, verbose=False), sleep=naps.append)
    assert rc == 5 and naps == [] and pushes == []
    assert night_captcha.unattended(), "旧 --until-done 那一趟标了「没人看着」"
    assert comment_fill.read_status()["state"] == "stopped"


# ---------------------------------------------------------------- 包内夜跑

def test_nightly_recovers_and_reruns_skipped_account_steps(tmp_path, monkeypatch):
    """收藏同步撞全局限制退出 5 → 离线步骤照跑 → captcha-recover 退出 0（1212 起只有限频冷却到点才会）→ 按名单补抓 +
    补跑跳过的碰号步骤。不读收藏列表第二次。"""
    ran = []
    codes = {"sync-favorites": 5, "captcha-recover": 0}

    def fake_run_step(self, step, *, env_extra=None):
        r = nightly_mod.StepResult(step.name)
        if step.account and self.account_stop:
            r.skipped = True
            self.skipped_account.append(step)
            ran.append(("skip", step.name))
            return r
        r.code = codes.get(step.name, 0)
        ran.append(("run", step.name, tuple(step.args)))
        self._classify(step, r, step.timeout_min)
        return r

    monkeypatch.setattr(nightly_mod.Nightly, "run_step", fake_run_step)
    monkeypatch.setattr(nightly_mod, "choose_tab", lambda now: dict(mode="favorites", exit=0, message="读收藏"))
    from link_brain.sources.xiaohongshu import favorites
    monkeypatch.setattr(favorites, "pending_preserve", lambda: {"pending": {}})
    monkeypatch.setattr(nightly_mod.Nightly, "_refine", lambda self, step: self.run_step(step))
    monkeypatch.setattr(nightly_mod.Nightly, "_audit", lambda self, step: (self.run_step(step), 0))
    monkeypatch.setattr(nightly_mod.Nightly, "_repair_round", lambda self, since: None)
    monkeypatch.setattr(nightly_mod.Nightly, "restriction_scope", lambda self: "global")
    job = nightly_mod.Nightly(log_path=tmp_path / "n.log")
    job.run()
    names = [x[1] for x in ran]
    i = names.index("captcha-recover")
    assert names.index("videos --transcribe") < i < names.index("embed"), "离线步骤跑完再自查"
    assert ("skip", "attachments --all") in ran and ("skip", "comments --fill-pending") in ran
    after = names[i + 1:]
    assert after[:4] == ["sync-favorites --from-snapshot", "comments --fill-pending", "attachments --all",
                         "attachments --recheck --logged-in-tail"]   # 1218：补评论挪到附件之前
    assert names.count("sync-favorites") == 1, "收藏列表不再读第二次"
    snap = next(x for x in ran if x[1] == "sync-favorites --from-snapshot")
    assert "--from-snapshot" in snap[2]
    assert not job.account_stop
    env = job._env()
    assert env[night_captcha.ENV_UNATTENDED] == "nightly"


def test_nightly_stays_stopped_when_recover_fails(tmp_path, monkeypatch):
    ran = []
    codes = {"sync-favorites": 5, "captcha-recover": 5}

    def fake_run_step(self, step, *, env_extra=None):
        r = nightly_mod.StepResult(step.name)
        if step.account and self.account_stop:
            r.skipped = True
            self.skipped_account.append(step)
            ran.append(("skip", step.name))
            return r
        r.code = codes.get(step.name, 0)
        ran.append(("run", step.name))
        self._classify(step, r, step.timeout_min)
        return r

    monkeypatch.setattr(nightly_mod.Nightly, "run_step", fake_run_step)
    monkeypatch.setattr(nightly_mod, "choose_tab", lambda now: dict(mode="favorites", exit=0, message="读收藏"))
    from link_brain.sources.xiaohongshu import favorites
    monkeypatch.setattr(favorites, "pending_preserve", lambda: {"pending": {}})
    monkeypatch.setattr(nightly_mod.Nightly, "_refine", lambda self, step: self.run_step(step))
    monkeypatch.setattr(nightly_mod.Nightly, "_audit", lambda self, step: (self.run_step(step), 0))
    monkeypatch.setattr(nightly_mod.Nightly, "_repair_round", lambda self, since: None)
    monkeypatch.setattr(nightly_mod.Nightly, "restriction_scope", lambda self: "global")
    job = nightly_mod.Nightly(log_path=tmp_path / "n.log")
    out = job.run()
    names = [x[1] for x in ran if x[0] == "run"]
    assert "captcha-recover" in names and "sync-favorites --from-snapshot" not in names
    assert names.count("captcha-recover") == 1 and job.account_stop and out["exit"] == nightly_mod.EXIT_NEEDS_HUMAN


def test_nightly_favorites_only_restriction_keeps_other_account_steps(tmp_path, monkeypatch):
    """1212 契约 §2.1：收藏页签上的验证只拦收藏 / 专辑——开跑前就在的收藏限制（choose_tab 带 scopes）不停整晚：
    按名单补抓（不读列表），附件、评论这些单篇的碰号步骤照跑；不跑 captcha-recover。
    1213（Astra §5 R5）：本趟读收藏新撞的验证改为停剩余用号步骤，见 test_p0_py_1213（旧断言「新撞也照跑」已删）。"""
    ran = []
    codes = {"sync-favorites --from-snapshot": 5}

    def fake_run_step(self, step, *, env_extra=None):
        r = nightly_mod.StepResult(step.name)
        if step.account and self.account_stop:
            r.skipped = True
            ran.append(("skip", step.name))
            return r
        r.code = codes.get(step.name, 0)
        ran.append(("run", step.name))
        self._classify(step, r, step.timeout_min)
        return r

    monkeypatch.setattr(nightly_mod.Nightly, "run_step", fake_run_step)
    monkeypatch.setattr(nightly_mod, "choose_tab", lambda now: dict(mode="snapshot", exit=3, message="收藏页签受限",
                                                                    scopes=["favorites"]))
    from link_brain.sources.xiaohongshu import favorites
    monkeypatch.setattr(favorites, "pending_preserve", lambda: {"pending": {}})
    monkeypatch.setattr(nightly_mod.Nightly, "_refine", lambda self, step: self.run_step(step))
    monkeypatch.setattr(nightly_mod.Nightly, "_audit", lambda self, step: (self.run_step(step), 0))
    monkeypatch.setattr(nightly_mod.Nightly, "_repair_round", lambda self, since: None)
    monkeypatch.setattr(nightly_mod.Nightly, "restriction_scope", lambda self: "favorites")
    job = nightly_mod.Nightly(log_path=tmp_path / "n.log")
    job.run()
    names = [x[1] for x in ran if x[0] == "run"]
    assert not [x for x in ran if x[0] == "skip"], ran
    assert names[0] == "sync-favorites --from-snapshot" and "sync-favorites" not in names
    assert "attachments --all" in names and "comments --fill-pending" in names
    assert "captcha-recover" not in names and not job.account_stop and job.fav_stop
