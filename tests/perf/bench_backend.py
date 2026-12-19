"""后端大库性能交替对比脚本（正式版 vs 新候选版，同一份 3500 篇合成库，零模型、零联网）。

测项（每轮交替：base -> cand）：
  1. 目录重建：python -m link_brain catalog（子进程全量重建耗时）
  2. MCP search：冷首搜 + 常见词(10) + 多词(10) + 评论命中词(7) + 图片 OCR 命中词(7)
  3. MCP read：12 篇不同形态全文读取 + 10 篇 part="全部评论"
  4. 单篇重新渲染：10 篇不同形态 render_item(vision=False, llm=False)（首次改写 + 二次无变动跳过）
  5. 多篇导出：20 篇 export_bundle（含原图 + 纯文字）

用法：
  python tests/perf/bench_backend.py \
    --base-repo <bc6268d_worktree> \
    --cand-repo <a3ffe0d_worktree> \
    --vault <synth_vault> \
    --python <venv_python> \
    --lb-home <isolated_lb_home> \
    --out-dir <raw_json_dir> \
    --cycles 5
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


COMMON_QUERIES = [
    "咖啡", "大模型", "Python", "徒步", "收纳",
    "健身", "电影", "理财", "穿搭", "论文",
]
MULTI_QUERIES = [
    "悉尼 徒步", "本地 大模型", "电饭煲 鸡肉饭", "Obsidian 卡顿", "敏感肌 护肤",
    "英文 论文", "空气炸锅 鸡腿", "小户型 收纳", "独立 游戏", "慢跑 心率",
]
COMMENT_QUERIES = [
    "冷萃冰滴", "防蓝光镀膜", "静音机械轴", "双层真空杯",
    "便携三脚架", "折叠蓝牙键盘", "磁吸滤镜环",
]
OCR_QUERIES = [
    "保质期十八个月", "功率一千二百瓦", "纯棉高支面料", "铝合金阳极氧化",
    "低温慢煮六十五度", "无糖零脂配方", "双向快充协议",
]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_system_mem() -> dict[str, float | None]:
    try:
        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return {
                "free_ram_mb": round(st.ullAvailPhys / 1_048_576, 1),
                "total_ram_mb": round(st.ullTotalPhys / 1_048_576, 1),
                "mem_load_pct": float(st.dwMemoryLoad),
            }
    except Exception:
        pass
    return {"free_ram_mb": None, "total_ram_mb": None, "mem_load_pct": None}


def get_proc_mem() -> dict[str, float | None]:
    try:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        fn = getattr(ctypes.windll.kernel32, "K32GetProcessMemoryInfo", None)
        if fn is None:
            fn = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        if fn(h, ctypes.byref(pmc), pmc.cb):
            return {
                "ws_mb": round(pmc.WorkingSetSize / 1_048_576, 2),
                "peak_ws_mb": round(pmc.PeakWorkingSetSize / 1_048_576, 2),
            }
    except Exception:
        pass
    return {"ws_mb": None, "peak_ws_mb": None}


def calc_stats(vals: list[float]) -> dict[str, Any]:
    nums = sorted(float(x) for x in vals if x is not None)
    if not nums:
        return {"n": 0, "min": None, "median": None, "p95": None, "max": None, "mean": None, "raw": vals}
    p95_idx = min(len(nums) - 1, max(0, int((len(nums) * 0.95) + 0.999999) - 1))
    return {
        "n": len(nums),
        "min": round(nums[0], 2),
        "median": round(statistics.median(nums), 2),
        "p95": round(nums[p95_idx], 2),
        "max": round(nums[-1], 2),
        "mean": round(sum(nums) / len(nums), 2),
        "raw": [round(float(x), 2) for x in vals],
    }


def _clean_env(vault: Path, lb_home: Path, repo: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["LINK_BRAIN_VAULT"] = str(vault)
    env["LINK_BRAIN_HOME"] = str(lb_home)
    env["LINK_BRAIN_OBSIDIAN_DIR"] = str(vault / ".obsidian")
    env["LINK_BRAIN_PAGE_BLOCK"] = "lb-page"
    env["LINK_BRAIN_XHS_EXE"] = str(lb_home / "no-such-reader.exe")
    env["PYTHONUTF8"] = "1"
    if repo is not None:
        env["PYTHONPATH"] = str(repo)
    for k in (
        "LINK_BRAIN_ALERT_CMD",
        "LINK_BRAIN_XHS_ENDPOINT",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        env.pop(k, None)
    return env


def build_sample_plan(vault: Path) -> dict[str, Any]:
    """从合成库 catalog-data.json 确定性地抽取跨版本共享的固定测试样本集。"""
    arc = vault / "_archive"
    data = json.loads((arc / "catalog-data.json").read_text(encoding="utf-8"))
    items = data["items"]

    xhs_img_empty: list[dict[str, Any]] = []
    xhs_img_short: list[dict[str, Any]] = []
    xhs_img_med: list[dict[str, Any]] = []
    xhs_img_long: list[dict[str, Any]] = []
    xhs_vid: list[dict[str, Any]] = []
    bili_vid: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []

    def _real_comment_count(it: dict[str, Any]) -> int:
        iid = str(it.get("id") or "")
        if "-" not in iid:
            return 0
        src = "bilibili" if iid.startswith("bili-") else "xiaohongshu"
        sid = iid.split("-", 1)[1]
        sp = arc / src / sid / "raw" / "v0001" / "source.json"
        if not sp.is_file():
            return 0
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
            return len(sdoc.get("comments") or [])
        except Exception:
            return 0

    for it in items:
        if (
            len(bili_vid) >= 6
            and len(xhs_vid) >= 6
            and len(xhs_img_empty) >= 4
            and len(xhs_img_short) >= 6
            and len(xhs_img_med) >= 6
            and len(xhs_img_long) >= 6
        ):
            break
        src = it.get("source") or ("bilibili" if str(it.get("id", "")).startswith("bili-") else "xiaohongshu")
        kind = it.get("kind") or "image"
        cmts = _real_comment_count(it)
        it = {**it, "_real_comments": cmts}
        if src == "bilibili":
            if len(bili_vid) < 6:
                bili_vid.append(it)
        elif kind == "video":
            if len(xhs_vid) < 6:
                xhs_vid.append(it)
        else:
            if cmts == 0 and len(xhs_img_empty) < 4:
                xhs_img_empty.append(it)
            elif 1 <= cmts <= 4 and len(xhs_img_short) < 6:
                xhs_img_short.append(it)
            elif 5 <= cmts <= 15 and len(xhs_img_med) < 6:
                xhs_img_med.append(it)
            elif cmts >= 16 and len(xhs_img_long) < 6:
                xhs_img_long.append(it)

    def _entry(it: dict[str, Any]) -> dict[str, Any]:
        iid = it["id"]
        src = "bilibili" if iid.startswith("bili-") else "xiaohongshu"
        sid = iid.split("-", 1)[1]
        return {
            "id": iid,
            "source": src,
            "source_id": sid,
            "kind": it.get("kind"),
            "comments": int(it.get("_real_comments") or 0),
            "note": it.get("note"),
            "agent_md": it.get("agent_md"),
        }

    # 12 篇 MCP read 样本（含 10 篇有评论，供 part="全部评论" 使用）
    read_raw = (
        xhs_img_short[:3]
        + xhs_img_med[:3]
        + xhs_img_long[:3]
        + xhs_vid[:1]
        + bili_vid[:1]
        + xhs_img_empty[:1]
    )
    read_items = [_entry(x) for x in read_raw]
    read_comment_items = [x for x in read_items if x["comments"] > 0][:10]
    if len(read_comment_items) < 10:
        seen = {x["id"] for x in read_comment_items}
        for cand in xhs_img_short + xhs_img_med + xhs_img_long:
            e = _entry(cand)
            if e["id"] not in seen and e["comments"] > 0:
                read_comment_items.append(e)
                seen.add(e["id"])
                if len(read_comment_items) == 10:
                    break

    # 10 篇单篇重渲样本
    render_raw = (
        xhs_img_empty[:1]
        + xhs_img_short[:2]
        + xhs_img_med[:2]
        + xhs_img_long[:2]
        + xhs_vid[:1]
        + bili_vid[:2]
    )
    render_items = [_entry(x) for x in render_raw]

    # 20 篇多篇导出样本（14 XHS 图文 + 3 XHS 视频 + 3 B 站视频）
    export_pool: list[dict[str, Any]] = []
    seen_exp: set[str] = set()
    for grp, need in [
        (xhs_img_long + xhs_img_med + xhs_img_short + xhs_img_empty, 14),
        (xhs_vid, 3),
        (bili_vid, 3),
    ]:
        got = 0
        for it in grp:
            if it["id"] not in seen_exp:
                export_pool.append(_entry(it))
                seen_exp.add(it["id"])
                got += 1
                if got >= need:
                    break

    return {
        "total_items": len(items),
        "queries": {
            "common": COMMON_QUERIES,
            "multi": MULTI_QUERIES,
            "comment": COMMENT_QUERIES,
            "ocr": OCR_QUERIES,
        },
        "read_items": read_items,
        "read_comment_items": read_comment_items,
        "render_items": render_items,
        "export_items": export_pool,
    }


def backup_render_targets(vault: Path, render_items: list[dict[str, Any]], backup_dir: Path) -> None:
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    for idx, it in enumerate(render_items):
        slot = backup_dir / f"{idx:02d}_{it['id']}"
        slot.mkdir(parents=True, exist_ok=True)
        src, sid = it["source"], it["source_id"]
        obj = vault / "_archive" / src / sid
        for rel, name in [
            (vault / it["note"], "visible.md"),
            (obj / "derived" / "agent.md", "agent.md"),
            (obj / "meta.json", "meta.json"),
        ]:
            if rel.is_file():
                shutil.copy2(rel, slot / name)


def restore_render_targets(vault: Path, render_items: list[dict[str, Any]], backup_dir: Path) -> None:
    for idx, it in enumerate(render_items):
        slot = backup_dir / f"{idx:02d}_{it['id']}"
        src, sid = it["source"], it["source_id"]
        obj = vault / "_archive" / src / sid
        # 如果上一次渲染改了可见笔记文件名（例如去掉 __id8 后缀），把新产生的文件删掉再还原旧文件
        meta_path = obj / "meta.json"
        if meta_path.is_file():
            try:
                cur_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                cur_vis = cur_meta.get("visible_note")
                if cur_vis and cur_vis != it["note"]:
                    p = vault / cur_vis
                    if p.is_file():
                        p.unlink()
            except Exception:
                pass
        orig_vis = vault / it["note"]
        if (slot / "visible.md").is_file():
            orig_vis.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(slot / "visible.md", orig_vis)
        if (slot / "agent.md").is_file():
            shutil.copy2(slot / "agent.md", obj / "derived" / "agent.md")
        if (slot / "meta.json").is_file():
            shutil.copy2(slot / "meta.json", meta_path)


def run_worker(args: argparse.Namespace) -> None:
    """单版本单轮隔离执行器：在干净子进程里跑 MCP search / read / render / export。"""
    vault = args.vault.resolve()
    repo = args.repo.resolve()
    lb_home = args.lb_home.resolve()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    backup_dir = args.backup_dir.resolve()

    # 确保从指定 repo 导入 link_brain
    sys.path.insert(0, str(repo))
    import link_brain
    from link_brain import export_bundle, mcp_tools, render

    actual_mod = str(Path(link_brain.__file__).resolve())
    if not actual_mod.lower().startswith(str(repo).lower()):
        raise RuntimeError(f"link_brain imported from wrong repo: {actual_mod} vs expected {repo}")

    out: dict[str, Any] = {
        "label": args.label,
        "repo": str(repo),
        "link_brain_file": actual_mod,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mem_start": get_system_mem(),
    }

    # ── 1) MCP search ──
    ctx = mcp_tools.Ctx(policy=mcp_tools.local_policy(), local=True, who="perf")
    if not args.only_rre:
        t0 = time.perf_counter()
        cold_res = mcp_tools.search(ctx, {"query": "咖啡", "limit": 15})
        cold_first_ms = round((time.perf_counter() - t0) * 1000, 2)

        search_groups: dict[str, list[dict[str, Any]]] = {}
        for grp_name in ("common", "multi", "comment", "ocr"):
            rows = []
            for q in plan["queries"][grp_name]:
                ts = time.perf_counter()
                res = mcp_tools.search(ctx, {"query": q, "limit": 15})
                dt_ms = round((time.perf_counter() - ts) * 1000, 2)
                top = res.get("results") or []
                sample_locs = []
                for r in top[:3]:
                    for h in (r.get("hits") or [])[:2]:
                        if isinstance(h, dict) and h.get("loc"):
                            sample_locs.append(h["loc"])
                rows.append({
                    "q": q,
                    "ms": dt_ms,
                    "found": int(res.get("found") or 0),
                    "returned": len(top),
                    "top_hits": sum(len(r.get("hits") or []) for r in top[:5]),
                    "sample_locs": sample_locs[:4],
                })
            search_groups[grp_name] = rows

        # 清理搜索历史，避免跨轮增长
        hist_file = vault / "_archive" / "search-history.md"
        if hist_file.is_file():
            hist_file.unlink()

        out["mcp_search"] = {
            "cold_first_ms": cold_first_ms,
            "cold_first_found": int(cold_res.get("found") or 0),
            "groups": search_groups,
            "group_medians_ms": {k: calc_stats([r["ms"] for r in v])["median"] for k, v in search_groups.items()},
            "group_max_ms": {k: calc_stats([r["ms"] for r in v])["max"] for k, v in search_groups.items()},
            "mem_after": get_system_mem(),
            "proc_mem": get_proc_mem(),
        }
    else:
        # 预热一次 _items() 缓存，使 read 口径与常驻 MCP 一致
        mcp_tools.find_item(plan["read_items"][0]["id"])
        out["mcp_search"] = None

    # ── 2) MCP read ──
    read_full_rows = []
    for it in plan["read_items"]:
        ts = time.perf_counter()
        res = mcp_tools.read(ctx, {"id": it["id"]})
        dt_ms = round((time.perf_counter() - ts) * 1000, 2)
        read_full_rows.append({
            "id": it["id"],
            "comments": it["comments"],
            "ms": dt_ms,
            "chars": len(res.get("text") or ""),
            "sections": len(res.get("sections") or []),
        })

    read_cmt_rows = []
    for it in plan["read_comment_items"]:
        ts = time.perf_counter()
        res = mcp_tools.read(ctx, {"id": it["id"], "part": "全部评论"})
        dt_ms = round((time.perf_counter() - ts) * 1000, 2)
        read_cmt_rows.append({
            "id": it["id"],
            "comments": it["comments"],
            "ms": dt_ms,
            "chars": len(res.get("text") or ""),
        })

    out["mcp_read"] = {
        "full": read_full_rows,
        "all_comments": read_cmt_rows,
        "full_stats": calc_stats([r["ms"] for r in read_full_rows]),
        "all_comments_stats": calc_stats([r["ms"] for r in read_cmt_rows]),
        "mem_after": get_system_mem(),
        "proc_mem": get_proc_mem(),
    }

    # ── 3) 单篇重新渲染（恢复原始快照后写盘 + 二次无变更跳过） ──
    restore_render_targets(vault, plan["render_items"], backup_dir)
    render_write_rows = []
    for it in plan["render_items"]:
        ts = time.perf_counter()
        r = render.render_item(it["source"], it["source_id"], vision=False, llm=False)
        dt_ms = round((time.perf_counter() - ts) * 1000, 2)
        render_write_rows.append({
            "id": it["id"],
            "source": it["source"],
            "comments": it["comments"],
            "ms": dt_ms,
            "visible_path": str(r.get("visible_path") or ""),
        })

    render_noop_rows = []
    for it in plan["render_items"]:
        ts = time.perf_counter()
        r = render.render_item(it["source"], it["source_id"], vision=False, llm=False)
        dt_ms = round((time.perf_counter() - ts) * 1000, 2)
        render_noop_rows.append({
            "id": it["id"],
            "source": it["source"],
            "comments": it["comments"],
            "ms": dt_ms,
        })
    restore_render_targets(vault, plan["render_items"], backup_dir)

    out["render_single"] = {
        "write_pass": render_write_rows,
        "noop_pass": render_noop_rows,
        "write_stats": calc_stats([r["ms"] for r in render_write_rows]),
        "noop_stats": calc_stats([r["ms"] for r in render_noop_rows]),
        "mem_after": get_system_mem(),
        "proc_mem": get_proc_mem(),
    }

    # ── 4) 多篇导出（20 篇含图 & 20 篇纯文） ──
    exp_ids = [x["id"] for x in plan["export_items"]]
    export_res: dict[str, Any] = {}
    for mode, inc_img in [("with_images", True), ("text_only", False)]:
        ts = time.perf_counter()
        res = export_bundle.export_bundle(
            exp_ids,
            include_images=inc_img,
            question=f"性能测试_{mode}",
            asked_at="2026-12-19T12:00:00+10:00",
        )
        dt_ms = round((time.perf_counter() - ts) * 1000, 2)
        zip_path = Path(res["path"]) if isinstance(res, dict) and res.get("path") else Path(res)
        zip_bytes = zip_path.stat().st_size if zip_path.is_file() else 0
        file_count = 0
        if zip_path.is_file():
            with zipfile.ZipFile(zip_path, "r") as zf:
                file_count = len(zf.namelist())
            zip_path.unlink()
        export_res[mode] = {
            "count": len(exp_ids),
            "ms": dt_ms,
            "zip_bytes": zip_bytes,
            "file_count": file_count,
        }
    exp_dir = vault / "收藏导出"
    if exp_dir.is_dir() and not any(exp_dir.iterdir()):
        exp_dir.rmdir()

    out["export_multi"] = export_res
    out["mem_end"] = get_system_mem()
    out["proc_mem_end"] = get_proc_mem()

    args.out_file.parent.mkdir(parents=True, exist_ok=True)
    args.out_file.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


def run_catalog_once(vault: Path, repo: Path, python_exe: str, lb_home: Path) -> dict[str, Any]:
    mem_before = get_system_mem()
    env = _clean_env(vault, lb_home, repo=None)
    t0 = time.perf_counter()
    proc = subprocess.run(
        [python_exe, "-m", "link_brain", "catalog"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    dt_s = round(time.perf_counter() - t0, 3)
    mem_after = get_system_mem()
    if proc.returncode != 0:
        raise RuntimeError(f"catalog failed in {repo} (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    arc = vault / "_archive"
    return {
        "wall_s": dt_s,
        "catalog_data_bytes": (arc / "catalog-data.json").stat().st_size,
        "search_index_bytes": (arc / "catalog-search-index.json").stat().st_size,
        "mem_before": mem_before,
        "mem_after": mem_after,
    }


def orchestrate(args: argparse.Namespace) -> None:
    vault = args.vault.resolve()
    base_repo = args.base_repo.resolve()
    cand_repo = args.cand_repo.resolve()
    lb_home = args.lb_home.resolve()
    out_dir = args.out_dir.resolve()
    lb_home.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    plan = build_sample_plan(vault)
    plan_path = out_dir / f"{args.prefix}_sample_plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    backup_dir = lb_home / "render-backup"
    backup_render_targets(vault, plan["render_items"], backup_dir)

    cycles_data: list[dict[str, Any]] = []
    try:
        for cyc in range(args.start_cycle, args.start_cycle + args.cycles):
            cyc_rec: dict[str, Any] = {"cycle": cyc, "runs": {}}
            for label, repo in [("base", base_repo), ("cand", cand_repo)]:
                cat_res = None
                if not args.only_rre:
                    print(f"[{args.prefix}] Cycle {cyc} [{label}] catalog rebuild...", flush=True)
                    cat_res = run_catalog_once(vault, repo, args.python_exe, lb_home)
                    print(
                        f"[{args.prefix}] Cycle {cyc} [{label}] catalog={cat_res['wall_s']:.2f}s "
                        f"(freeRAM {cat_res['mem_before']['free_ram_mb']}->{cat_res['mem_after']['free_ram_mb']} MB)",
                        flush=True,
                    )

                worker_out = out_dir / f"{args.prefix}_c{cyc}_{label}.json"
                env = _clean_env(vault, lb_home, repo=repo)
                wcmd = [
                    args.python_exe,
                    str(Path(__file__).resolve()),
                    "--worker",
                    "--label", label,
                    "--repo", str(repo),
                    "--vault", str(vault),
                    "--lb-home", str(lb_home),
                    "--plan", str(plan_path),
                    "--backup-dir", str(backup_dir),
                    "--out-file", str(worker_out),
                ]
                if args.only_rre:
                    wcmd.append("--only-rre")
                proc = subprocess.run(
                    wcmd,
                    cwd=str(repo),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"worker failed (cycle={cyc}, label={label}, rc={proc.returncode}):\n"
                        f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
                    )
                wdata = json.loads(worker_out.read_text(encoding="utf-8"))
                wdata["catalog_build"] = cat_res
                worker_out.write_text(json.dumps(wdata, ensure_ascii=False, indent=2), encoding="utf-8")
                cyc_rec["runs"][label] = wdata
                s_info = ""
                if wdata.get("mcp_search"):
                    ms = wdata["mcp_search"]
                    s_info = (
                        f"search(cold={ms['cold_first_ms']}ms, "
                        f"common={ms['group_medians_ms']['common']}ms, "
                        f"multi={ms['group_medians_ms']['multi']}ms, "
                        f"cmt={ms['group_medians_ms']['comment']}ms, "
                        f"ocr={ms['group_medians_ms']['ocr']}ms) "
                    )
                print(
                    f"[{args.prefix}] Cycle {cyc} [{label}] "
                    f"{s_info}"
                    f"read(full={wdata['mcp_read']['full_stats']['median']}ms, "
                    f"allcmt={wdata['mcp_read']['all_comments_stats']['median']}ms) "
                    f"render(w={wdata['render_single']['write_stats']['median']}ms, "
                    f"noop={wdata['render_single']['noop_stats']['median']}ms) "
                    f"export(img={wdata['export_multi']['with_images']['ms']}ms, "
                    f"txt={wdata['export_multi']['text_only']['ms']}ms) "
                    f"peakWS={wdata['proc_mem_end']['peak_ws_mb']}MB "
                    f"freeRAM={wdata['mem_start']['free_ram_mb']}->{wdata['mem_end']['free_ram_mb']}MB",
                    flush=True,
                )
            cycles_data.append(cyc_rec)
    finally:
        restore_render_targets(vault, plan["render_items"], backup_dir)

    # 汇总统计
    def _agg(label: str) -> dict[str, Any]:
        runs = [c["runs"][label] for c in cycles_data]
        has_search = all(r.get("mcp_search") for r in runs)
        has_cat = all(r.get("catalog_build") for r in runs)
        all_q = lambda g: [r["ms"] for run in runs for r in run["mcp_search"]["groups"][g]] if has_search else []
        return {
            "catalog_build_s": calc_stats([r["catalog_build"]["wall_s"] for r in runs]) if has_cat else None,
            "mcp_search_cold_first_ms": calc_stats([r["mcp_search"]["cold_first_ms"] for r in runs]) if has_search else None,
            "mcp_search_common_ms": calc_stats(all_q("common")) if has_search else None,
            "mcp_search_multi_ms": calc_stats(all_q("multi")) if has_search else None,
            "mcp_search_comment_ms": calc_stats(all_q("comment")) if has_search else None,
            "mcp_search_ocr_ms": calc_stats(all_q("ocr")) if has_search else None,
            "mcp_search_comment_ocr_ms": calc_stats(all_q("comment") + all_q("ocr")) if has_search else None,
            "mcp_read_full_ms": calc_stats([x["ms"] for r in runs for x in r["mcp_read"]["full"]]),
            "mcp_read_all_comments_ms": calc_stats([x["ms"] for r in runs for x in r["mcp_read"]["all_comments"]]),
            "render_single_write_ms": calc_stats([x["ms"] for r in runs for x in r["render_single"]["write_pass"]]),
            "render_single_noop_ms": calc_stats([x["ms"] for r in runs for x in r["render_single"]["noop_pass"]]),
            "export_20_with_images_ms": calc_stats([r["export_multi"]["with_images"]["ms"] for r in runs]),
            "export_20_text_only_ms": calc_stats([r["export_multi"]["text_only"]["ms"] for r in runs]),
            "proc_peak_ws_mb": calc_stats([r["proc_mem_end"]["peak_ws_mb"] for r in runs]),
            "free_ram_start_mb": [
                (r["catalog_build"]["mem_before"]["free_ram_mb"] if has_cat else r["mem_start"]["free_ram_mb"])
                for r in runs
            ],
            "free_ram_end_mb": [r["mem_end"]["free_ram_mb"] for r in runs],
        }

    summary = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "prefix": args.prefix,
        "start_cycle": args.start_cycle,
        "cycles": args.cycles,
        "only_rre": args.only_rre,
        "base_repo": str(base_repo),
        "cand_repo": str(cand_repo),
        "vault": str(vault),
        "base": _agg("base"),
        "cand": _agg("cand"),
    }
    sum_path = out_dir / f"{args.prefix}_summary.json"
    sum_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[{args.prefix}] ALL DONE -> {sum_path}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="后端大库性能交替对比")
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--only-rre", action="store_true", help="仅测 MCP read / 单篇重渲 / 多篇导出（跳过 catalog 与 search）")
    ap.add_argument("--prefix", default="backend", help="输出文件名前缀")
    ap.add_argument("--start-cycle", type=int, default=1)
    ap.add_argument("--label", default="run")
    ap.add_argument("--repo", type=Path, default=None)
    ap.add_argument("--base-repo", type=Path, default=None)
    ap.add_argument("--cand-repo", type=Path, default=None)
    ap.add_argument("--vault", type=Path, required=True)
    ap.add_argument("--python", dest="python_exe", default=sys.executable)
    ap.add_argument("--lb-home", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--out-file", type=Path, default=None)
    ap.add_argument("--plan", type=Path, default=None)
    ap.add_argument("--backup-dir", type=Path, default=None)
    ap.add_argument("--cycles", type=int, default=5)
    args = ap.parse_args()
    if args.worker:
        run_worker(args)
    else:
        orchestrate(args)


if __name__ == "__main__":
    main()
