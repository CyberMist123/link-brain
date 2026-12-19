"""1212 集成验收：Astra 独立终审（astra-review.md 第六节）「修复后最需要补的八个集成反例」。

每条都在隔离临时库里跑真入口（真 CLI 子进程 / 真夜跑编排 / 真首装监督器），只换外部依赖
（假读取组件、假抓详情、假 B 站列表与下载器、本地替身子进程）。不碰真号、不联网、不碰主树。

判定约定：验收轮在 137e1c8 上复现成立的反例曾标 `xfail(strict=True)`；1212 修复轮（fix-p / fix-c，集成 derot/integ）
修好后标记已全部删除，现在都是普通回归用例。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from _jsandbox import REPO, Sandbox, fav, fetched, v2_routes

TESTS = str(Path(__file__).resolve().parent)
SYNC = "from link_brain import cli\nsys.exit(cli.main(['sync-favorites', '--limit', '0']))"
MANUAL = {"LINK_BRAIN_SYNC_TRIGGER": "manual"}
N1, N2 = "aaaaaaaaaaaaaaaaaaaa0001", "aaaaaaaaaaaaaaaaaaaa0002"


def _old_code(tmp_path_factory) -> Path | None:
    """d300051 的只读副本：优先用 LWA_J_OLD_CODE 指的目录，否则 `git archive d300051 link_brain` 导到临时目录。"""
    import os
    import subprocess
    import tarfile
    explicit = os.environ.get("LWA_J_OLD_CODE")
    if explicit and (Path(explicit) / "link_brain" / "__init__.py").is_file():
        return Path(explicit)
    dest = tmp_path_factory.mktemp("old-d300051")
    tar = dest / "old.tar"
    try:
        with tar.open("wb") as fh:
            subprocess.run(["git", "archive", "d300051", "link_brain"], cwd=REPO, stdout=fh, check=True, timeout=120)
        with tarfile.open(tar) as tf:
            tf.extractall(dest)
    except Exception:  # noqa: BLE001
        return None
    return dest


@pytest.fixture(scope="module")
def old_code(tmp_path_factory):
    path = _old_code(tmp_path_factory)
    if path is None:
        pytest.skip("取不到 d300051 的代码（需要 git）")
    return path


@pytest.fixture
def sb(tmp_path):
    box = Sandbox(tmp_path / "box", routes=v2_routes([]))
    box.configure_account()
    yield box
    box.close()


def _favs(box: Sandbox, ids: list[str]) -> None:
    box.reader.routes.update(v2_routes([fav(i) for i in ids]))


def _ledger(box: Sandbox) -> dict:
    return json.loads((box.vault / "_archive" / "fav-list.json").read_text(encoding="utf-8"))


def _pending(box: Sandbox) -> set[str]:
    out: set[str] = set()
    for part in (_ledger(box).get("accounts") or {}).values():
        out |= set((part or {}).get("pending_preserve") or {})
    return out


def _problems(box: Sandbox) -> list[dict]:
    """问题面板此刻显示的（真 CLI `problems list`，未解决的）。"""
    r = box.run(["problems", "list"])
    assert r.code == 0, r.stderr[-400:]
    return list(r.payload.get("problems") or [])


# ============================================================================ 1（A1）RAW 不在，永久待办不得销账


def test_r1_index_and_meta_without_raw_body_keeps_pending(sb):
    _favs(sb, [N1, N2])
    r = sb.driver(SYNC, env=MANUAL)
    assert r.code == 0, r.stderr[-800:]
    obj = sb.vault / "_archive" / "xiaohongshu" / N1
    body = obj / "raw" / "v0001" / "source.json"
    assert body.is_file() and (obj / "meta.json").is_file()
    # 当前 RAW 正文丢了（中断 / 同步盘回滚 / 手误）：索引行和 meta 都还在
    body.unlink()
    # 它还在永久待办里（例如上次在销账前中断）
    led = _ledger(sb)
    part = next(iter(led["accounts"].values()))
    part.setdefault("pending_preserve", {})[N1] = {"discovered_at": "2026-12-12T03:00:00+11:00", "xsec_token": "T",
                                                    "url": fav(N1)["url"], "title": "t"}
    (sb.vault / "_archive" / "fav-list.json").write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")
    before = fetched(sb).count(N1)
    r = sb.driver(SYNC, env=MANUAL)
    # 修复轮 P：补抓发布的是新版本号（RAW 不可变、号码不复用，v0001 目录一个字节都不动），所以「正文回来了」看 meta 指的当前版本
    cur = json.loads((obj / "meta.json").read_text(encoding="utf-8")).get("current_version") or 0
    body_now = obj / "raw" / f"v{int(cur):04d}" / "source.json"
    refetched = fetched(sb).count(N1) > before and body_now.is_file()
    assert N1 in _pending(sb) or refetched, (
        f"RAW 正文不在却销了待办、也没补抓：rc={r.code} pending={sorted(_pending(sb))} body={body_now.is_file()}")


# ============================================================================ 2（A2）旧版真实写入后新版待办仍在

BILI_DRIVER = r'''
sys.path.insert(0, os.environ["J_TESTS"])
import test_bili_stub_eligibility_1212 as T
from link_brain import ingest, cli
class MP:
    def setattr(self, o, n, v): setattr(o, n, v)
T.ytdlp.missing_tools = lambda: []
SNAPS = json.loads(os.environ["J_SNAPS"])
T._wire(MP(), {"snaps": SNAPS})
FAIL = set(json.loads(os.environ.get("J_FAIL") or "[]"))
def fake_ingest(url, **kw):
    bv = url.rsplit("/", 1)[1]
    with FETCH_LOG.open("a", encoding="utf-8") as f:
        f.write(bv + "\n")
    if bv in FAIL:
        raise T._err("DOWNLOAD_FAILED", "下载器失败（yt-dlp 退出码 1）：HTTP 412")
    if bv.startswith("BV1stub"):
        raise T._err("DOWNLOAD_FAILED", T.KEYERROR)
    return T.saved_bili_url(url)   # 第二修复轮 N8：下载后是否已保存只问盘上，替身也真落盘
ingest.ingest_url = fake_ingest
ingest.after_commit = lambda *a, **k: None
from link_brain.sources.bilibili import sync
sync.time.sleep = lambda s: None
sys.exit(cli.main(["bilibili", "sync", "--json"]))
'''


def _bili(box: Sandbox, snaps: list, *, fail=(), code_root=None):
    return box.driver(BILI_DRIVER, env={"J_TESTS": TESTS, "J_SNAPS": json.dumps(snaps), "J_FAIL": json.dumps(list(fail))},
                      code_root=code_root, timeout=180)


def _last_sync(box: Sandbox) -> dict:
    hits = list(box.vault.rglob("last-sync.json"))
    return json.loads(hits[0].read_text(encoding="utf-8")) if hits else {}


def _bili_snaps():
    sys.path.insert(0, TESTS)
    import test_bili_stub_eligibility_1212 as T
    first = [T._snap(1, "A", [T._stub("BV1stub00001"), T._normal("BV1norm00001", "坏一次", fav_time=5)])]
    partial = [T._snap(1, "A", [T._normal("BV1other0001", "别的", fav_time=9)], complete=False)]
    return first, partial


def _last_sync_path(box: Sandbox) -> Path:
    hits = list(box.vault.rglob("last-sync.json"))
    assert hits, "B 站同步没写 last-sync.json"
    return hits[0]


def test_r2_bili_unsaved_survives_a_real_write_by_d300051(sb, old_code):
    first, partial = _bili_snaps()
    r = _bili(sb, first, fail=["BV1norm00001"])
    assert r.code is not None and r.code in (0, 1), r.stderr[-800:]
    r = _bili(sb, partial)      # 快照只读到一部分：两条靠 present:false 留在待办里
    unsaved = json.loads(_last_sync_path(sb).read_text(encoding="utf-8")).get("unsaved") or {}
    assert {"BV1stub00001", "BV1norm00001"} <= set(unsaved), unsaved
    # 回滚 / 旧驻留进程：d300051 完成一次真实 B 站同步写入（同一份局部快照）
    r_old = _bili(sb, partial, code_root=old_code)
    assert r_old.code is not None and "Traceback" not in r_old.stderr, r_old.stderr[-800:]
    # 再升级：新版读回
    _bili(sb, partial)
    unsaved = json.loads(_last_sync_path(sb).read_text(encoding="utf-8")).get("unsaved") or {}
    assert {"BV1stub00001", "BV1norm00001"} <= set(unsaved), f"旧版写过一次后待办丢了：{sorted(unsaved)}"


# ============================================================================ 3（A3）B 站索引在、视频文件缺失

BV = "BV1AbCdEfGhJ"
SEED_BILI_OBJECT = r'''
sys.path.insert(0, os.environ["J_TESTS"])
import test_bilibili_source as S
from link_brain import ingest, storage
from link_brain.sources.bilibili import login, ytdlp
ytdlp.ffmpeg_ok = lambda: True
ytdlp.version = lambda: "0.test"
login.has_cookies = lambda: False
ytdlp.run = S._fake_run()
ytdlp.probe_video = S._probe_ok
out = ingest.ingest_url(S.URL)
assert out["exit_code"] == 0, out
obj = storage.object_dir("bilibili", S.BV)
video = next(obj.rglob("video.mp4"))
video.unlink()          # 视频主体丢了（下载半截被清 / 同步盘回滚）：索引行、meta、manifest 都还在
print(json.dumps({"ok": True, "deleted": str(video)}))
'''


def test_r3_bili_index_hit_without_video_keeps_problem_and_eligibility(sb):
    sys.path.insert(0, TESTS)
    import test_bili_stub_eligibility_1212 as T
    snaps = [T._snap(1, "A", [T._normal(BV, "会下坏的视频", fav_time=5)])]
    r = _bili(sb, snaps, fail=[BV])
    assert any(p.get("code") == "TRANSIENT.VIDEO_DOWNLOAD_FAILED" for p in _problems(sb)), r.stderr[-600:]
    r = sb.driver(SEED_BILI_OBJECT, env={"J_TESTS": TESTS})
    assert r.code == 0 and r.payload.get("ok"), r.stderr[-800:]
    before = fetched(sb).count(BV)
    r = _bili(sb, snaps, fail=[BV])      # 再下一次仍失败
    eligible = fetched(sb).count(BV) > before
    still_open = any(p.get("code") == "TRANSIENT.VIDEO_DOWNLOAD_FAILED" and p.get("item_id") == f"bili-{BV}"
                     for p in _problems(sb))
    assert eligible and still_open, (f"视频文件不在：重新具备下载资格={eligible}，原下载故障仍打开={still_open}；"
                                     f"last={json.dumps(_last_sync(sb).get('counts'), ensure_ascii=False)}")


# ============================================================================ 4（A4）旧宽取消 + 读取组件离线，围栏不得消失


def test_r4_legacy_broad_cancel_with_reader_offline_keeps_fence(sb):
    fence = sb.home / "release-unconfirmed.json"
    fence.write_text(json.dumps({"operation_id": "op-a", "reason": "stop_task", "error": "UNCONFIRMED", "at": time.time()}),
                     encoding="utf-8")
    # 读取组件离线（端口没人听 → 连接被拒）。沙箱只放行假组件端口，别的回环端口一律连接被拒。
    offline = {"LINK_BRAIN_XHS_ENDPOINT": "http://127.0.0.1:9/mcp"}
    for wait in ("15000", "0"):      # 旧插件停止按钮 / 旧插件「再问一次」
        r = sb.run(["login", "--cancel-active", "--wait-ms", wait, "--json"], env=offline)
        assert fence.exists(), f"旧宽取消（--wait-ms {wait}）在离线时撤掉了围栏：{r.payload}"
    r = sb.driver(SYNC, env={**MANUAL, **offline})
    assert r.code == 6 and not r.account_requests, "围栏在：后续不许碰号"


# ============================================================================ 5（A5）首装内部超时按原 operation ID 停止并回传释放事实

HOLD_TURN = """import sys, time, pathlib
from link_brain.sources.xiaohongshu import accounts
with accounts.browser_turn('detail') as op:
    pathlib.Path(sys.argv[1]).write_text(op['operation_id'])
    time.sleep(60)
"""


def test_r5_first_run_internal_timeout_stops_by_operation_id(tmp_path, monkeypatch):
    import subprocess
    from link_brain.setup import pipeline
    from link_brain.sources.xiaohongshu import accounts
    owner = tmp_path / "owner"
    calls = []
    monkeypatch.setattr(accounts, "cancel_operation",
                        lambda operation_id=None, **kw: calls.append(operation_id) or {"released": False, "error": "UNCONFIRMED"})
    real = subprocess.Popen

    def local_provider(argv, **kw):      # 首装那一步（sync-favorites）换成：开页中、迟迟不返回的本地替身
        assert list(argv[1:3]) == ["-m", "link_brain"]
        return real([sys.executable, "-c", HOLD_TURN, str(owner)], **kw)
    monkeypatch.setattr(subprocess, "Popen", local_provider)
    t0 = time.monotonic()
    got = pipeline.run_command(["sync-favorites", "--limit", "0"], timeout_min=0.1, on_line=lambda line: None)
    assert time.monotonic() - t0 < 60
    assert owner.exists(), "替身没进到开页"
    assert calls == [owner.read_text()], f"超时没按原 operation ID 请求取消：{calls}"
    released = got.released
    assert released is False, f"首装结果没回传「释放未确认」：{got!r}"


# ============================================================================ 6（B2）视频两轮延期结算


def _video_nightly(monkeypatch, tmp_path, payloads):
    from link_brain import nightly, procs
    now = [0.0]
    seen = []

    def child(argv, timeout, **kw):
        seen.append(list(argv[3:]))
        now[0] += 60
        return procs.ChildResult(code=0, payload=payloads[len(seen) - 1])
    monkeypatch.setattr(procs, "run_child", child)
    steps = [s for s in nightly.default_steps() if s.args[0] == "videos"]
    job = nightly.Nightly(steps=steps, workdir=tmp_path, clock=lambda: now[0])
    monkeypatch.setattr(job, "_repair_round", lambda since: None)
    out = job.run()
    assert len(seen) == 2 and "--only-new" in seen[0] and "--only-new" not in seen[1]
    return out


def _videos_json(results):
    from link_brain import enrich, videos
    kinds = enrich.tally([(r["tier"], None, r) for r in results], ("ok",))
    return videos.batch_result(results, kinds, 30.0)


def test_r6_first_pass_deferred_20_second_pass_all_done_reports_zero(monkeypatch, tmp_path):
    first = _videos_json([{"item_id": f"xhs-v{i}", "status": "deferred", "tier": 3} for i in range(20)])
    second = _videos_json([{"item_id": f"xhs-v{i}", "status": "ok", "tier": 3} for i in range(20)])
    out = _video_nightly(monkeypatch, tmp_path, [first, second])
    assert out["deferred"] == 0 and out["end_reason"] != "deferred", (out["deferred"], out["end_reason"], out["message"])


def test_r6_speech_done_screen_deferred_counts_as_deferred(monkeypatch, tmp_path):
    first = _videos_json([{"item_id": "xhs-v1", "status": "ok", "tier": 1}])
    second = _videos_json([{"item_id": "xhs-v2", "status": "ok", "screen": "deferred", "tier": 3}])
    out = _video_nightly(monkeypatch, tmp_path, [first, second])
    assert out["deferred"] >= 1 and out["end_reason"] == "deferred", (out["deferred"], out["end_reason"])


# ============================================================================ 7（B1）真实子 CLI 纯延期 enrich 不得提前消历史超时

SEED_ENRICH = r'''
from link_brain import cli, problems
for i in range(3):
    nid = "cccccccccccccccccccc000%d" % i
    RAWS[nid] = raw_for(nid)
    assert cli.main(["ingest", f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=T"]) in (0, 2)
problems.report("nightly.enrich-pending", "TRANSIENT.STEP_TIMEOUT", "enrich --pending 超时（70.0 分钟被停）",
                item_id=None, title="enrich --pending")
problems.write_summary()
print(json.dumps({"ok": True}))
'''


def _open_enrich_timeout(box: Sandbox) -> bool:
    return any(p.get("step") == "nightly.enrich-pending" and p.get("code") == "TRANSIENT.STEP_TIMEOUT" for p in _problems(box))


def test_r7_real_child_enrich_pure_deferral_keeps_old_timeout_open(sb):
    r = sb.driver(SEED_ENRICH)
    assert r.code == 0, r.stderr[-800:]
    assert _open_enrich_timeout(sb)
    # 夜跑第二轮的实际命令形状（剩余预算很小 → 这一轮全部延期，没有任何真实失败）
    r = sb.run(["enrich", "--pending", "--budget-min", "0.01"])
    assert r.code == 0 and (r.payload.get("deferred") or 0) > 0 and not r.payload.get("failed"), (r.code, r.payload)
    assert _open_enrich_timeout(sb), "纯延期（没跑完）的子命令把历史超时告警提前标成了已解决"


# ============================================================================ 8（B3）补评论一篇成功一篇真实失败，四处一致


def test_r8_fill_mixed_success_and_real_failure(monkeypatch, capsys, tmp_path):
    """单篇真实失败 + 另一篇正常返回：退出码 / 夜跑步骤 / 同步记录 / 问题面板必须都显示「有失败」。"""
    from link_brain import cli, nightly, problems, procs, synclog
    from link_brain.adapters import xiaohongshu as xhs
    from link_brain.sources.xiaohongshu import accounts, comment_fill as cf
    rows = [{"item_id": f"xhs-{c * 24}", "title": c, "mode": "expand", "targets": ["c1"], "missing": 3,
             "more_floors": False, "attempts": 0} for c in "ab"]

    def survey(*a, **k):
        return {"floors": 10, "ready": list(rows), "cooling": [], "stuck": [], "restricted": [], "media": [],
                "missing": 6, "pending": 2}
    monkeypatch.setattr(cf, "survey", survey)
    monkeypatch.setattr(cf, "sub_quota", lambda now=None: (6, None))
    monkeypatch.setattr(cf, "_rebuild_catalog", lambda: None)
    monkeypatch.setattr(cf, "forget_unproven_gone", lambda: 0)
    monkeypatch.setattr(cf, "remember_reached_end", lambda: 0)
    monkeypatch.setattr(accounts, "require_v2_reader", lambda: None)
    monkeypatch.setattr(accounts, "account_state", lambda *a, **k: ("", ""))

    class _Lease:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(accounts, "lease", lambda *a, **k: _Lease())

    def fill_one(item_id, **k):
        if item_id.endswith("b" * 24):
            raise xhs.AdapterError("MCP get_feed_detail 报错: 读取超时")
        return {"done": True, "filled": 3, "missing_before": 3, "missing_after": 0, "mode": "expand", "opened": True}
    monkeypatch.setattr(cf, "fill_one", fill_one)
    monkeypatch.setenv("LWA_FETCH_REST", "0,0")
    run_id = synclog.begin("nightly")
    monkeypatch.setenv(synclog.ENV_RUN, run_id)
    rc = cli.main(["comments", "--fill-pending", "--budget-min", "40"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    failed_id = f"xhs-{'b' * 24}"
    facts = {"rc": rc, "ok": payload.get("ok"), "failed": len(payload.get("failed") or []),
             "panel": any(r.get("item_id") == failed_id or r.get("step") == cf.STEP
                          for r in problems.load(include_resolved=False))}
    # 夜跑：拿同一份结果当这一步的子进程结果，看步骤怎么结算
    monkeypatch.setattr(procs, "run_child", lambda argv, timeout, **kw: procs.ChildResult(code=rc, payload=payload))
    step = next(s for s in nightly.default_steps() if s.args[0] == "comments")
    job = nightly.Nightly(steps=[step], workdir=tmp_path)
    res = job.run_step(step)
    facts["nightly_exit"] = res.code
    logged = next(r for r in synclog.load() if r["run_id"] == run_id)
    assert any(it["id"] == failed_id and not it["ok"] for it in logged["items"]), logged
    assert facts["failed"] == 1, facts
    assert rc != 0 and payload.get("ok") is False and res.code != 0 and facts["panel"], f"有真实失败却按成功结算：{facts}"
