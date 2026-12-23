"""`enrich`：给已经归档的笔记补识图 + 概要（1001）。**不碰号**：只读本地原文，调识图 / 小模型。

为什么单独一步：同步收藏只在「抓取阶段」用号（抓原文 + 本地渲染，不调模型、不识图），
新收的篇标成「待 enrich」；识图、概要放到这里慢慢补。这样：
- 抓取阶段又快又短，号用完就放（账号锁、开页节奏都只罩抓取）；
- 一篇识图卡死（0929 那晚一篇卡了 70 分钟）只卡它自己：每篇一个子进程、20 分钟上限，
  超时连同它起的子进程（OCR / 识图脚本）整棵杀掉；
- 失败记次数：前 3 次每晚都再试；连着 3 次没补成就「暂时放弃」——不推送，问题记录登记
  `TRANSIENT.RETRY_EXHAUSTED`（action=gave_up，带 next_at），按退避隔 2 / 4 / 7 天（之后每 7 天）再自动捡回来一次
  （第 4 批：以前是永久不再试，0921 起失败的几十篇就再也没人管；`--item` 点名随时可重跑）。

候选（`--pending`）：标了待 enrich 的 / 概要失败或缺失的（含从没生成过的）/ 有图没识的。标了的排前面。
状态记在对象目录 `enrich-state.json`：`{pending, fails, last_error, retry_after, updated_at}`。
"""

from __future__ import annotations
from .errtext import errtext

import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import domain, storage

MAX_FAILS = 3
GIVE_UP_BACKOFF_DAYS = (2, 4, 7)  # 第 3 / 4 / ≥5 次失败后隔几个日历日再自动试（封顶 7 天）
ITEM_TIMEOUT_SECONDS = int(os.environ.get("LWA_ENRICH_TIMEOUT", str(20 * 60)))
IMAGE_SUFFIXES = {".webp", ".jpg", ".jpeg", ".png", ".gif", ".avif", ".heic", ".bmp"}
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REGISTERED = 3  # 失败原因已登记在别的问题条目里（和 embed 同一约定，nightly.STEP_EXIT_REGISTERED）
_CHILD_INCOMPLETE = 3  # 子进程跑完了但还缺东西（概要失败 / 有图没识出来）
_CHILD_GONE = 5  # D：做到一半这篇被删了（或删除中）——不算失败、不记次数、不写 enrich-state
_CHILD_API_FAILURE = 4  # 1008：还缺，但缺的原因是接口那一侧（key / 欠费 / 断网 / 限流）——不是这篇的错，不记失败次数
API_STREAK_STOP = 2     # 同一批里连着几篇都撞接口故障就收手：一个原因一条，别逐篇白等、白烧重试


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def retry_after_for(fails: int, now: datetime | None = None) -> str | None:
    """累计 fails 次失败后下次自动重试的时刻（日历日 0 点起）；还没到 MAX_FAILS = None（每晚照试）。"""
    if fails < MAX_FAILS:
        return None
    now = (now or datetime.now().astimezone()).astimezone()
    days = GIVE_UP_BACKOFF_DAYS[min(fails - MAX_FAILS, len(GIVE_UP_BACKOFF_DAYS) - 1)]
    return (now + timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def backing_off(state: dict[str, Any], now: datetime | None = None) -> bool:
    """连着失败够 MAX_FAILS 次、还没到 retry_after：这次不自动捡。旧状态没有 retry_after = 到点了（捡回来再试一次）。"""
    if int(state.get("fails") or 0) < MAX_FAILS:
        return False
    try:
        return datetime.fromisoformat(str(state.get("retry_after"))) > (now or datetime.now().astimezone())
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------
# 统一选材（S4，astra-design §5.1）：批量后处理（视频转写、识图 / 概要）共用这一份优先级和新旧分时。
# 各模块仍自己判断「缺什么」（needs / 语音结论），这里只管谁先、各拿多少时间。
# --------------------------------------------------------------------------

NAMED, NEW_FIRST, RESUME, OLD_FIRST, REDO = 0, 1, 2, 3, 4
# 0 用户点名的；1 新归档缺首次产物；2 已开始、有断点的首次处理；3 旧归档仍缺首次产物；4 已有产物、只是重做 / 改善
NEW_DAYS = 7        # 首次入库（first_archived_at）这么多天内算「新归档」：赶不上当晚的（05:00 B 站、中断的）下一晚仍优先
OLD_SHARE = 0.25    # 有新任务时也给旧首次缺口留的那份时间；任一侧没候选就归还另一侧。首轮建议值，按真实时长回放校准
KINDS = ("first_new", "old_first", "redo", "deferred", "failed", "skipped")
_KIND_OF_TIER = {NAMED: "first_new", NEW_FIRST: "first_new", RESUME: "first_new", OLD_FIRST: "old_first", REDO: "redo"}


def _archived_at(text: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.astimezone()


def tier(first_archived_at: Any, *, first_missing: bool, resumable: bool = False, named: bool = False,
         now: datetime | None = None) -> int:
    """一条候选的优先级（0–4，越小越先）。入库时间读不出 = 当旧的（不冒领新内容的优先权）。"""
    if named:
        return NAMED
    if not first_missing:
        return REDO
    if resumable:
        return RESUME
    at = _archived_at(first_archived_at)
    now = (now or datetime.now().astimezone()).astimezone()
    return NEW_FIRST if at is not None and now - at <= timedelta(days=NEW_DAYS) else OLD_FIRST


def order_key(tier_: int, first_archived_at: Any, rank: int = 0) -> tuple:
    """排序依据：优先级 → 模块内细分（如先语音后画面）→ 入库越新越先。"""
    at = _archived_at(first_archived_at)
    return (tier_, rank, -(at.timestamp() if at else 0.0))


def run_by_priority(items: list[tuple[int, Any]], work, *, deadline: float | None, only_new: bool = False,
                    clock=None) -> list[tuple[int, Any, dict[str, Any]]]:
    """按优先级逐条干活，新旧分时。items = [(tier, payload)]，已按 order_key 排好。

    work(payload, until) → 结果 dict（status=deferred 表示这段时间用完了）；返回 None = 整批收手（如接口连着出事）。
    有 deadline 时：新这一侧（0–2）先做，做到「截止 − OLD_SHARE × 总时长」（没有旧首次缺口就不留）；
    再做旧首次缺口（3）到截止；旧的做完还有时间就还给新的；重做（4）只用两侧都不要的时间。
    only_new：只做新这一侧，照样给旧的留出那一份（第二次调用「剩余候选」用剩下的预算接着做）。
    没轮到的条目结果是 {"status": "deferred"}。返回顺序同 items。"""
    clock = clock or time.monotonic
    results: dict[int, dict[str, Any]] = {}
    stop = {"now": False}

    def phase(queue: list[int], until: float | None) -> list[int]:
        for n, i in enumerate(queue):
            if stop["now"] or (until is not None and clock() >= until):
                return queue[n:]
            got = work(items[i][1], until)
            if got is None:
                stop["now"] = True
                return queue[n:]
            results[i] = got
            if got.get("status") == "deferred":
                return queue[n:]
        return []

    new = [i for i, (t, _) in enumerate(items) if t <= RESUME]
    old = [i for i, (t, _) in enumerate(items) if t == OLD_FIRST]
    redo = [i for i, (t, _) in enumerate(items) if t >= REDO]
    if deadline is None:
        phase(new, None)
        if not only_new:
            phase(old, None)
            phase(redo, None)
    else:
        reserve = OLD_SHARE * max(0.0, deadline - clock()) if old else 0.0
        new = phase(new, deadline - reserve)
        if not only_new:
            old = phase(old, deadline)
            if not old:
                new = phase(new, deadline)
            if not old and not new:
                phase(redo, deadline)
    return [(t, p, results.get(i) or {"status": "deferred"}) for i, (t, p) in enumerate(items)]


def tally(rows: list[tuple[int, Any, dict[str, Any]]], done: tuple[str, ...],
          skipped: tuple[str, ...] = ()) -> dict[str, int]:
    """按来源区分首次处理（新 / 旧缺口）、重做、延期、真实失败（§8.5：不能只给候选总数）。"""
    out = dict.fromkeys(KINDS, 0)
    for t, _, r in rows:
        status = r.get("status")
        if status == "deferred" or r.get("screen") == "deferred":
            out["deferred"] += 1
        elif status == "busy":
            out["busy"] = out.get("busy", 0) + 1
        elif status in done:
            out[_KIND_OF_TIER.get(t, "redo")] += 1
        elif status in skipped:
            out["skipped"] += 1
        else:
            out["failed"] += 1
    return out


def state_path(source_key: str, source_id: str) -> Path:
    return storage.object_dir(source_key, source_id) / "enrich-state.json"


def load_state(source_key: str, source_id: str) -> dict[str, Any]:
    try:
        data = storage.read_json(state_path(source_key, source_id))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(source_key: str, source_id: str, state: dict[str, Any], *, epoch=None) -> None:
    # D：以前看「目录在不在」防复活——被别的写回建回的目录能骗过它。改成锁里复查这篇还活着
    path = state_path(source_key, source_id)
    try:
        with storage.write_back(source_key, source_id, epoch=epoch):
            if not path.parent.exists():
                return
            storage.atomic_write_text(path, json.dumps({**state, "updated_at": _now()}, ensure_ascii=False, indent=2))
    except (storage.ObjectGone, FileNotFoundError):
        return


def mark_pending(source_key: str, source_id: str, reason: str = "新收藏") -> None:
    """抓取阶段收进来的新篇：标成待 enrich（识图 + 概要之后补）。重新抓过的篇也重新算次数。"""
    try:
        _save_state(source_key, source_id, {"pending": True, "fails": 0, "reason": reason})
    except OSError:
        pass


def _summary_configured() -> bool:
    from . import providers
    try:
        return providers.resolve("summaryAI") is not None
    except Exception:  # noqa: BLE001 - 配置读不动就当没配
        return False


def needs(source_key: str, source_id: str, *, llm: bool = True, why: dict[str, str] | None = None) -> list[str]:
    """这篇还缺什么：`summary`（概要失败 / 缺失，llm=True 才算）、`vision`（有图没识）。不含待 enrich 标记本身。
    why（S4）：给了就写进 summary 是 "missing"（从没成过 = 首次缺失）还是 "stale"（已有概要、后补的材料没进去 = 重做）。"""
    from . import llm as llm_mod

    out: list[str] = []
    obj = storage.object_dir(source_key, source_id)
    try:
        meta = storage.read_json(obj / "meta.json")
    except (OSError, ValueError):
        return out
    if not isinstance(meta, dict):
        return out
    if llm:
        doc = llm_mod.load_extracted(source_key, source_id)
        if not doc or doc.get("status") not in ("ok", "skipped"):
            out.append("summary")
            if why is not None:
                why["summary"] = "missing"
        elif doc.get("status") == "skipped" and _summary_configured():
            out.append("summary")  # 以前没配模型跳过了，现在配上了：补
            if why is not None:
                why["summary"] = "missing"
        elif doc.get("status") == "ok":
            # 1209：概要生成后才补上的视频文字稿 / 画面文字 / 识图（夜跑转写、补识图）没进过概要：重做一次
            vpath = storage.derived_dir(source_key, source_id) / "vision.json"
            try:
                vdoc = storage.read_json(vpath) if vpath.exists() else {}
            except (OSError, ValueError):
                vdoc = {}
            if llm_mod.summary_stale(doc, llm_mod.input_sig(vdoc if isinstance(vdoc, dict) else {},
                                                            llm_mod.load_transcript(source_key, source_id))):
                out.append("summary")
                if why is not None:
                    why["summary"] = "stale"
    try:
        manifest = storage.read_json(storage.raw_dir(source_key, source_id, meta["current_version"]) / "manifest.json")
    except (OSError, ValueError, KeyError, TypeError):
        manifest = {}
    # 1104：manifest / 媒体条目形状不对（不是对象、file 不是字符串）就跳过那一条，不让这篇的 needs 抛错
    media = manifest.get("media") if isinstance(manifest, dict) else None
    assets = {m["file"] for m in (media if isinstance(media, list) else [])
              if isinstance(m, dict) and isinstance(m.get("file"), str) and m["file"]
              and Path(m["file"]).suffix.lower() in IMAGE_SUFFIXES and (obj / m["file"]).is_file()}
    if assets:
        vision_path = storage.derived_dir(source_key, source_id) / "vision.json"
        try:
            images = storage.read_json(vision_path).get("images", [])
            done = {x.get("asset") for x in images if isinstance(x, dict)}
        except (OSError, ValueError, AttributeError, TypeError):
            done = set()
        if assets - done:
            out.append("vision")
    return out


LAST_BAD: list[dict[str, Any]] = []   # 1104：上一次 candidates() 跳过的坏篇（run 并进 failed 报出来）


def candidates(*, pending_only_marked: bool = False, bad: list[dict[str, Any]] | None = None,
               tiers: bool = False) -> list[tuple]:
    """[(source_key, source_id, state, needs)]，按统一选材排序（S4 §5.1）：新归档缺首次产物 → 旧归档缺首次产物 →
    只是已有概要失效的重做；同级入库越新越先。tiers=True 时每项多带一个优先级：(key, sid, state, needs, tier)。
    「标了待 enrich」= 首次处理没做完，算首次缺失（新旧按 first_archived_at 判断）。
    连着失败 ≥3 次的按 retry_after 退避，到点再捡。
    1104：逐篇隔离——某篇的数据坏到连「缺什么」都算不出，跳过它（记进 LAST_BAD；bad 给了也记一份：{item_id, status, error}），接着下一篇。"""
    LAST_BAD.clear()
    from . import index as index_mod

    conn = index_mod.connect()
    try:
        rows = index_mod.live_objects(conn, "o.source, o.source_id, o.first_archived_at")   # D：排除删除中 / 已删
    finally:
        conn.close()
    now = datetime.now().astimezone()
    picked = []
    for r in rows:
        key, sid = r["source"], r["source_id"]
        why: dict[str, str] = {}
        try:
            state = load_state(key, sid)
            if backing_off(state):
                continue
            missing = needs(key, sid, why=why)
        except Exception as exc:  # noqa: BLE001 - 一篇坏了不挡整批
            entry = {"item_id": _safe_item_id(key, sid), "status": "failed",
                     "error": f"数据有问题，没法判断缺什么：{errtext(exc)}"[:300], "fails": 0, "gave_up": False}
            LAST_BAD.append(entry)
            if bad is not None:
                bad.append(dict(entry))
            continue
        marked = bool(state.get("pending"))
        if not marked and (not missing or pending_only_marked):
            continue
        first = marked or "vision" in missing or ("summary" in missing and why.get("summary") != "stale")
        t = tier(r["first_archived_at"], first_missing=first, now=now)
        picked.append((order_key(t, r["first_archived_at"]), (key, sid, state, missing, t)))
    picked.sort(key=lambda x: x[0])
    return [c if tiers else c[:4] for _, c in picked]


def _safe_item_id(source_key: str, source_id: str) -> str:
    try:
        return domain.item_id(source_key, source_id)
    except ValueError:
        return ""


# --------------------------------------------------------------------------
# 子进程 + 整棵树限时
# --------------------------------------------------------------------------


def _child_argv(source_key: str, source_id: str, llm: bool) -> list[str]:
    return [sys.executable, "-c",
            "import sys; from link_brain import enrich; "
            "sys.exit(enrich._child(sys.argv[1], sys.argv[2], sys.argv[3] == '1'))",
            source_key, source_id, "1" if llm else "0"]


def _child(source_key: str, source_id: str, llm: bool) -> int:
    """子进程里真正干活：识图（缺的才调）+ 渲染（llm=True 时补概要）。"""
    from . import render as render_mod

    try:
        render_mod.render_item(source_key, source_id, verbose=False, llm=llm, vision=True)
    except storage.ObjectGone:
        return _CHILD_GONE
    left = needs(source_key, source_id, llm=llm)
    if left:
        print(f"还缺：{'、'.join(left)}", file=sys.stderr)
        return _CHILD_API_FAILURE if _api_side_failure(source_key, source_id, left) else _CHILD_INCOMPLETE
    return 0


def _api_side_failure(source_key: str, source_id: str, left: list[str]) -> bool:
    """这篇还缺的东西，是不是因为接口那一侧出事（概要 extracted.json 标了 api_error / 识图最近一次是接口故障码）。"""
    from . import ai_health
    try:
        if "summary" in left:
            from . import llm as llm_mod
            doc = llm_mod.load_extracted(source_key, source_id) or {}
            if doc.get("api_error") or str(doc.get("code") or "") in ai_health.API_CODES:
                return True
        if "vision" in left:
            vision_path = storage.derived_dir(source_key, source_id) / "vision.json"
            if vision_path.exists():
                for img in storage.read_json(vision_path).get("images", []):
                    code = str(((img.get("visual") or {}).get("code")) or "")
                    if code in ai_health.API_CODES:
                        return True
    except (OSError, ValueError):
        pass
    return False


def run_limited(argv: list[str], timeout: float) -> tuple[int | None, str, bool]:
    from . import procs, sync_state
    child = procs.run_child(argv, cwd=Path(__file__).resolve().parents[1], timeout=timeout,
                            control=None, check_stop=sync_state.check_stop)
    if child.cancelled:
        raise procs.TaskStopped()
    return child.code, "\n".join(child.stderr).strip(), child.timed_out


def enrich_one(source_key: str, source_id: str, *, llm: bool = True, timeout: float | None = None) -> dict[str, Any]:
    """补一篇。返回 {item_id, status: done|failed|deferred, error?}；并更新 enrich-state.json。"""
    cap = ITEM_TIMEOUT_SECONDS if timeout is None else max(1.0, min(timeout, ITEM_TIMEOUT_SECONDS))
    item_id = domain.item_id(source_key, source_id)   # S4：用实际来源（以前固定成小红书，B 站出了 xhs-BV…）
    try:
        epoch = storage.object_epoch(source_key, source_id)
    except storage.ObjectGone:
        return {"item_id": item_id, "status": "gone"}
    state = load_state(source_key, source_id)
    error = ""
    timed_out = False
    try:
        before = needs(source_key, source_id, llm=llm)   # 10-03 同步记录：这次要补的是哪几项
    except Exception:  # noqa: BLE001
        before = []
    if os.environ.get("LINK_BRAIN_RENDER_INPROC"):  # 测试里要吃 monkeypatch，就地跑
        try:
            code = _child(source_key, source_id, llm)
        except Exception as exc:  # noqa: BLE001
            code, error = 1, errtext(exc)
    else:
        code, err, timed_out = run_limited(_child_argv(source_key, source_id, llm), cap)
        error = (err.splitlines() or [""])[-1][:300]
    try:
        if storage.object_epoch(source_key, source_id) != epoch:
            code = _CHILD_GONE
    except storage.ObjectGone:
        code = _CHILD_GONE
    if code == _CHILD_GONE:
        return {"item_id": item_id, "status": "gone"}   # D：删了——跳过，不记失败、不写状态、不登记
    if timed_out and cap < ITEM_TIMEOUT_SECONDS:
        # 是这一批的时间预算到了、不是这篇卡死：不记失败，留着下次
        return {"item_id": item_id, "status": "deferred", "error": "时间预算到了，下次接着补"}
    if timed_out:
        error = f"识图/概要超过 {ITEM_TIMEOUT_SECONDS // 60} 分钟，已结束它（归档已存好）"
    from . import problems
    if code == 0:
        new_state = {**state, "fails": 0, "last_error": ""}
        new_state.pop("retry_after", None)
        if llm:
            new_state["pending"] = False
        _save_state(source_key, source_id, new_state, epoch=epoch)
        problems.resolve("enrich.summary", item_id, "TRANSIENT.RETRY_EXHAUSTED")
        _synclog(source_key, source_id, item_id, before, [], "")
        return {"item_id": item_id, "status": "done"}
    if code == _CHILD_API_FAILURE:
        # 接口那一侧的故障：原因已归并进 ai.<能力> 那一条（ai_health），这篇不记失败次数、不单独登记，留着接口好了再补
        left = needs(source_key, source_id, llm=llm)
        reason = "接口故障，等接口好了自动补（原因见问题面板的接口那一条）：还缺 " + "、".join(left)
        _save_state(source_key, source_id, {**state, "last_error": reason}, epoch=epoch)
        _synclog(source_key, source_id, item_id, before, left, reason)
        return {"item_id": item_id, "status": "failed", "error": reason, "fails": int(state.get("fails") or 0),
                "gave_up": False, "retry_after": None, "api_error": True}
    fails = int(state.get("fails") or 0) + 1
    if not error and code == _CHILD_INCOMPLETE:
        error = "还缺：" + "、".join(needs(source_key, source_id, llm=llm))
    error = error or f"退出码 {code}"
    retry_after = retry_after_for(fails)
    new_state = {**state, "fails": fails, "last_error": error}
    if retry_after:
        new_state["retry_after"] = retry_after
    _save_state(source_key, source_id, new_state, epoch=epoch)
    if retry_after:
        # 第 4 批：不再报警。暂时放弃 = TRANSIENT（到 retry_after 自动捡回来），只记不推；
        # 底下那次失败的原因（接口故障 / key 失效…）llm.py / vision.py 已按码登记，key 失效那类会推一次
        problems.report("enrich.summary", "TRANSIENT.RETRY_EXHAUSTED",
                        f"识图 / 概要连着 {fails} 次没补成：{error}"[:200], item_id=item_id,
                        title=_title(source_key, source_id), action="gave_up", next_at=retry_after)
    try:
        left = needs(source_key, source_id, llm=llm)
    except Exception:  # noqa: BLE001
        left = list(before)
    _synclog(source_key, source_id, item_id, before, left, error)
    return {"item_id": item_id, "status": "failed", "error": error, "fails": fails,
            "gave_up": fails >= MAX_FAILS, "retry_after": retry_after}


def _synclog(source_key: str, source_id: str, item_id: str, before: list[str], left: list[str], error: str) -> None:
    """10-03 同步记录：这次补的识图 / 概要，补上了 ✅、还缺 ❌（带原因）。本来就不缺的不记。"""
    try:
        from . import synclog
        title = _title(source_key, source_id)
        for kind in ("vision", "summary"):
            if kind in before:
                synclog.note(kind, item_id, kind not in left, title=title, reason=error or "没补成")
    except Exception as exc:  # noqa: BLE001
        print(f"[synclog] {errtext(exc)}", file=sys.stderr)


def _title(source_key: str, source_id: str) -> str | None:
    try:
        return storage.read_json(storage.object_dir(source_key, source_id) / "meta.json").get("title")
    except (OSError, ValueError):
        return None


def enrich_items(targets: list[tuple[str, str]], *, llm: bool = True, deadline: float | None = None,
                 limit: int = 0, verbose: bool = True, tiers: list[int] | None = None,
                 only_new: bool = False) -> dict[str, Any]:
    """逐篇补；deadline（time.monotonic）到了就收手，剩下的留给下次。
    tiers（S4）：每篇的统一优先级（不给 = 都当新内容、按给的顺序）；按 run_by_priority 新旧分时。
    预算不够开始 / 做到一半被预算截停 = 延期（deferred），不记失败次数、不登记问题。"""
    done, failed = [], []
    count = {"api_streak": 0, "n": 0}
    total = len(targets)

    def work(target: tuple[str, str], until: float | None) -> dict[str, Any] | None:
        key, sid = target
        if limit and len(done) + len(failed) >= limit:
            return None
        if count["api_streak"] >= API_STREAK_STOP:
            # 1008：连着几篇都是接口那一侧出事（key / 欠费 / 断网）——同一个原因，别再一篇篇试；剩下的留给接口好了再补
            if verbose:
                print(f"[enrich] 接口连着出事，这一批先停（剩 {total - count['n']} 篇留着）；原因见问题面板", file=sys.stderr)
            return None
        left = None if until is None else until - time.monotonic()
        if left is not None and left < 30:
            return {"status": "deferred"}
        count["n"] += 1
        item_id = _safe_item_id(key, sid)
        if verbose:
            print(f"[enrich] {count['n']}/{total} {item_id} 识图 / 概要中", file=sys.stderr)
        try:
            out = enrich_one(key, sid, llm=llm, timeout=left)
        except Exception as exc:  # noqa: BLE001 - 1104：一篇在父进程这边就崩了（状态文件 / 数据坏），记它失败、接着下一篇
            out = {"item_id": item_id, "status": "failed", "error": errtext(exc)[:300],
                   "fails": 0, "gave_up": False}
        count["api_streak"] = count["api_streak"] + 1 if out.get("api_error") else 0
        if out["status"] == "done":
            done.append(out["item_id"])
        elif out["status"] not in ("deferred", "gone"):
            failed.append(out)
            if verbose:
                print(f"[enrich] {item_id} 没补成（第 {out.get('fails', 0)} 次）：{out['error']}", file=sys.stderr)
        return out

    items = [(tiers[i] if tiers else NEW_FIRST, t) for i, t in enumerate(targets)]
    started = time.monotonic()
    rows = run_by_priority(items, work, deadline=deadline, only_new=only_new)
    kinds = tally(rows, ("done",), ("gone",))
    return {"done": done, "failed": failed, "deferred": kinds["deferred"], "kinds": kinds,
            "used_s": round(time.monotonic() - started, 1)}


def run(args) -> int:
    """`python -m link_brain enrich [--pending] [--item ID] [--budget-min N] [--limit N]`。stdout 只有一个 JSON。"""
    from .read import dump_json

    budget = float(getattr(args, "budget_min", 0) or 0)
    deadline = time.monotonic() + budget * 60 if budget > 0 else None
    pending_lock = None
    if getattr(args, "pending", False) and not getattr(args, "item", None):
        # 1009：--pending 同一时刻只跑一份（夜跑、「一键装好 / 跑完」、自愈轮都会调它），别把同一篇补两遍、花两份钱
        try:
            pending_lock = storage.file_lock("enrich-pending", wait_s=0, owner="enrich --pending")
            pending_lock.__enter__()
        except storage.LockBusy:
            print("[enrich] 已经有一份在补识图 / 概要，这次不重复跑", file=sys.stderr)
            args.command_result = {"candidates": 0, "done": [], "failed": [], "already_running": True,
                                   "end_reason": "busy", "message": "已有任务在补识图 / 概要"}
            dump_json(args.command_result)
            return EXIT_OK
    try:
        return _run_locked(args, deadline)
    finally:
        if pending_lock is not None:
            pending_lock.__exit__(None, None, None)


def _run_locked(args, deadline) -> int:
    import contextlib

    from . import index as index_mod
    from .read import dump_json

    bad: list[dict[str, Any]] = []   # 1104：候选阶段就算不出缺什么的坏篇，并进 failed 报出来
    with contextlib.redirect_stdout(sys.stderr):
        if getattr(args, "item", None):
            conn = index_mod.connect()
            try:
                row = index_mod.get_object(conn, args.item)
            finally:
                conn.close()
            if not row:
                print(f"没有归档过: {args.item}", file=sys.stderr)
                return EXIT_ERROR
            targets = [(row["source"], row["source_id"])]
            tiers = [NAMED]
        elif getattr(args, "pending", False):
            LAST_BAD.clear()   # 测试替身不一定会清它
            got = candidates(tiers=True)
            targets = [(c[0], c[1]) for c in got]
            # 旧替身只回四元组：都当新内容、按给的顺序
            tiers = [c[4] if len(c) > 4 else NEW_FIRST for c in got]
            bad = [dict(b) for b in LAST_BAD]   # 不传 bad=：candidates 的替身 / 旧调用方照旧只认无参
        else:
            print("需要 --pending 或 --item", file=sys.stderr)
            return EXIT_ERROR
        # S4：only_new = 只做新这一侧（夜跑先跑新内容、后跑剩余候选，两次共享这一步当晚总预算；见 DEROT-S4-HANDOFF）
        out = enrich_items(targets, llm=True, deadline=deadline, limit=int(getattr(args, "limit", 0) or 0),
                           tiers=tiers, only_new=bool(getattr(args, "only_new", False)))
        if bad:
            out["failed"] = bad + out["failed"]
            print(f"[enrich] {len(bad)} 篇数据有问题，跳过：" + "；".join(f"{b['item_id']}（{b['error']}）" for b in bad[:5]),
                  file=sys.stderr)
        gave_up = [f for f in out["failed"] if f.get("gave_up")]
        if gave_up:
            # 第 4 批：不推送（enrich_one 已逐篇登记 TRANSIENT.RETRY_EXHAUSTED，目录页问题入口看得到）
            print(f"[enrich] 连着 {MAX_FAILS} 次没补成、隔几天再自动试：{len(gave_up)} 篇"
                  "（要马上重跑：python -m link_brain enrich --item <item_id>）", file=sys.stderr)
    args.command_result = {"candidates": len(targets), **out}
    if out["deferred"]:
        args.command_result["deferred_reason"] = "budget" if deadline else "limit"
    args.command_result["end_reason"] = "failed" if out["failed"] else "deferred" if out["deferred"] else "completed"
    dump_json(args.command_result)
    if out["failed"] and all(f.get("api_error") for f in out["failed"]):
        # 1016：没补成的全是接口那一侧（403 / 欠费 / 断网）：原因已归并登记在 ai.<能力> 那一条，夜跑只记汇总、不另报「步骤出错」
        return EXIT_REGISTERED
    return EXIT_ERROR if out["failed"] else EXIT_OK
