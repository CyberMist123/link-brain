"""隐藏布局大库重建索引与增量构建 A/B 基准脚本（均衡先手交替：base->cand / cand->base）。

测项（每版至少 5 次，默认 6 轮 = 3 次先手 + 3 次后手）：
1. python -m link_brain reindex（每次先删 index.db，测完整重建耗时，并核对 objects/sources/relations 条目数与 item_id 集合哈希完全一致）
2. python -m link_brain index build：有变化（改动 索引.md 触发重算）与没变化（无改动短路）各测
3. python -m link_brain catalog --if-dirty：在没有待重建（无 catalog-dirty.json）时的耗时，核对不重写 catalog-data.json
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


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


def free_ram_mb() -> float:
    st = _MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(st)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return round(st.ullAvailPhys / 1_048_576, 1)
    return -1.0


def clean_env(vault: Path, lb_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY", "LINK_BRAIN_ALERT_CMD", "LINK_BRAIN_XHS_ENDPOINT",
    ):
        env.pop(k, None)
    env["LINK_BRAIN_HOME"] = str(lb_home)
    env["LINK_BRAIN_VAULT"] = str(vault)
    env["LINK_BRAIN_OBSIDIAN_DIR"] = str(vault / ".obsidian")
    env["LINK_BRAIN_PAGE_BLOCK"] = "lb-page"
    env["LINK_BRAIN_XHS_EXE"] = str(lb_home / "no-such-reader.exe")
    env["PYTHONUTF8"] = "1"
    return env


def archive_dir(vault: Path) -> Path:
    return vault / "._archive" if (vault / "._archive").is_dir() else vault / "_archive"


def run_cli(python_exe: str, repo: Path, env: dict[str, str], args: list[str]) -> dict[str, Any]:
    ram_before = free_ram_mb()
    t0 = time.perf_counter()
    proc = subprocess.run(
        [python_exe, "-m", "link_brain", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    dt = round(time.perf_counter() - t0, 4)
    ram_after = free_ram_mb()
    return {
        "args": args,
        "rc": proc.returncode,
        "elapsed_s": dt,
        "elapsed_ms": round(dt * 1000, 1),
        "free_ram_before_mb": ram_before,
        "free_ram_after_mb": ram_after,
        "stdout_head": proc.stdout[:300],
        "stdout_tail": proc.stdout[-400:],
        "stderr": proc.stderr[-800:],
    }


def inspect_index_db(db_path: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {"exists": False}
    conn = sqlite3.connect(str(db_path))
    try:
        item_ids = [r[0] for r in conn.execute("SELECT item_id FROM objects ORDER BY item_id").fetchall()]
        sources_cnt = conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
        relations_cnt = conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
        digest = hashlib.sha256("\n".join(item_ids).encode("utf-8")).hexdigest()
        return {
            "exists": True,
            "db_size_kb": round(db_path.stat().st_size / 1024, 1),
            "objects_count": len(item_ids),
            "sources_count": sources_cnt,
            "relations_count": relations_cnt,
            "item_ids_sha256": digest,
        }
    finally:
        conn.close()


def parse_last_json(stdout: str) -> dict[str, Any] | None:
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("{") and ln.endswith("}"):
            try:
                return json.loads(ln)
            except Exception:
                pass
    return None


def toggle_index_md(vault: Path, token: str) -> None:
    idx_md = vault / "索引.md"
    raw = idx_md.read_text(encoding="utf-8")
    raw = re.sub(r"\n%% perf-marker: [^\n]+ %%\s*$", "", raw)
    raw = raw.rstrip("\n") + f"\n%% perf-marker: {token} %%\n"
    idx_md.write_text(raw, encoding="utf-8")


def stats(vals: list[float]) -> dict[str, Any]:
    nums = sorted(x for x in vals if isinstance(x, (int, float)))
    if not nums:
        return {"n": 0, "min": None, "median": None, "max": None, "mean": None, "raw": vals}
    mid = len(nums) // 2
    med = nums[mid] if len(nums) % 2 else round((nums[mid - 1] + nums[mid]) / 2, 3)
    return {
        "n": len(nums),
        "min": round(nums[0], 3),
        "median": round(med, 3),
        "max": round(nums[-1], 3),
        "mean": round(sum(nums) / len(nums), 3),
        "raw": [round(x, 3) for x in vals],
    }


def summarize(out_dir: Path) -> dict[str, Any]:
    files = sorted(out_dir.glob("r7_reindex_c*_*.json"))
    by_ver: dict[str, list[dict[str, Any]]] = {"base": [], "cand": []}
    for fp in files:
        m = re.match(r"r7_reindex_c(\d+)_(base|cand)\.json$", fp.name)
        if not m:
            continue
        by_ver[m.group(2)].append(json.loads(fp.read_text(encoding="utf-8")))

    def agg(label: str) -> dict[str, Any]:
        runs = by_ver[label]
        if not runs:
            return {}
        first_runs = [r for r in runs if r.get("order_pos") == "first"]
        second_runs = [r for r in runs if r.get("order_pos") == "second"]
        return {
            "runs": len(runs),
            "first_count": len(first_runs),
            "second_count": len(second_runs),
            "reindex_s": stats([r["reindex"]["elapsed_s"] for r in runs if "reindex" in r]),
            "reindex_first_s": stats([r["reindex"]["elapsed_s"] for r in first_runs if "reindex" in r]),
            "reindex_second_s": stats([r["reindex"]["elapsed_s"] for r in second_runs if "reindex" in r]),
            "reindex_objects_counts": [r["reindex"]["db"]["objects_count"] for r in runs if "reindex" in r],
            "reindex_hashes": list(dict.fromkeys(r["reindex"]["db"]["item_ids_sha256"] for r in runs if "reindex" in r)),
            "index_build_changed_ms": stats([r["index_build_changed"]["elapsed_ms"] for r in runs if "index_build_changed" in r]),
            "index_build_unchanged_ms": stats([r["index_build_unchanged"]["elapsed_ms"] for r in runs if "index_build_unchanged" in r]),
            "catalog_if_dirty_clean_ms": stats([r["catalog_if_dirty_clean"]["elapsed_ms"] for r in runs if "catalog_if_dirty_clean" in r]),
        }

    summary = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "base": agg("base"),
        "cand": agg("cand"),
    }
    if summary["base"].get("reindex_hashes") and summary["cand"].get("reindex_hashes"):
        summary["item_ids_exact_match"] = (
            len(summary["base"]["reindex_hashes"]) == 1
            and len(summary["cand"]["reindex_hashes"]) == 1
            and summary["base"]["reindex_hashes"][0] == summary["cand"]["reindex_hashes"][0]
        )
    (out_dir / "r7_reindex_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-repo", type=Path, required=True)
    ap.add_argument("--cand-repo", type=Path, required=True)
    ap.add_argument("--vault", type=Path, required=True)
    ap.add_argument("--lb-home", type=Path, required=True)
    ap.add_argument("--python", dest="python_exe", required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--cycles", type=int, default=6)
    ap.add_argument("--start-cycle", type=int, default=1)
    args = ap.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    env = clean_env(args.vault, args.lb_home)
    arc = archive_dir(args.vault)
    assert arc.name == "._archive", f"Expected hidden layout ._archive, got {arc}"

    for c in range(args.start_cycle, args.cycles + 1):
        # 奇数轮 base->cand，偶数轮 cand->base，保证先手/后手严格均衡
        pair = [("base", args.base_repo), ("cand", args.cand_repo)] if (c % 2 == 1) else [("cand", args.cand_repo), ("base", args.base_repo)]
        for idx, (label, repo) in enumerate(pair):
            order_pos = "first" if idx == 0 else "second"
            print(f"\n[r7-reindex] Cycle {c}/{args.cycles} [{label}] ({order_pos}) freeRAM={free_ram_mb()}MB", flush=True)

            # 1A. reindex（删干净 index.db 重建）
            for fn in ("index.db", "index.db-wal", "index.db-shm", "catalog-dirty.json"):
                p = arc / fn
                if p.exists():
                    p.unlink()
            reidx = run_cli(args.python_exe, repo, env, ["reindex"])
            reidx["db"] = inspect_index_db(arc / "index.db")
            m_cnt = re.search(r"回填\s+(\d+)\s+个对象", reidx["stdout_head"])
            reidx["reported_count"] = int(m_cnt.group(1)) if m_cnt else None
            print(
                f"  reindex: {reidx['elapsed_s']:.2f}s rc={reidx['rc']} objects={reidx['db'].get('objects_count')} "
                f"sources={reidx['db'].get('sources_count')} hash={str(reidx['db'].get('item_ids_sha256'))[:12]}",
                flush=True,
            )

            # 清掉 reindex 留下的 catalog-dirty.json，确保后面 catalog --if-dirty 测的是「没有待重建」
            dirty_file = arc / "catalog-dirty.json"
            if dirty_file.exists():
                dirty_file.unlink()

            # 1B-1. index build（有变化）
            toggle_index_md(args.vault, f"c{c}-{label}-{time.time_ns()}")
            ib_chg = run_cli(args.python_exe, repo, env, ["index", "build"])
            ib_chg["json"] = parse_last_json(ib_chg["stdout_tail"])
            print(
                f"  index build (changed): {ib_chg['elapsed_ms']:.1f}ms rc={ib_chg['rc']} "
                f"unchanged={ib_chg['json'].get('unchanged') if ib_chg['json'] else None}",
                flush=True,
            )

            # 1B-2. index build（没变化）
            ib_noop = run_cli(args.python_exe, repo, env, ["index", "build"])
            ib_noop["json"] = parse_last_json(ib_noop["stdout_tail"])
            print(
                f"  index build (unchanged): {ib_noop['elapsed_ms']:.1f}ms rc={ib_noop['rc']} "
                f"unchanged={ib_noop['json'].get('unchanged') if ib_noop['json'] else None}",
                flush=True,
            )

            # 1C. catalog --if-dirty（无待重建）
            if dirty_file.exists():
                dirty_file.unlink()
            cat_data = arc / "catalog-data.json"
            mtime_before = cat_data.stat().st_mtime_ns if cat_data.exists() else None
            cat_clean = run_cli(args.python_exe, repo, env, ["catalog", "--if-dirty"])
            mtime_after = cat_data.stat().st_mtime_ns if cat_data.exists() else None
            cat_clean["catalog_data_untouched"] = (mtime_before == mtime_after)
            cat_clean["json"] = parse_last_json(cat_clean["stdout_tail"])
            print(
                f"  catalog --if-dirty (clean): {cat_clean['elapsed_ms']:.1f}ms rc={cat_clean['rc']} "
                f"untouched={cat_clean['catalog_data_untouched']}",
                flush=True,
            )

            rec = {
                "cycle": c,
                "label": label,
                "order_pos": order_pos,
                "repo": str(repo),
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "reindex": reidx,
                "index_build_changed": ib_chg,
                "index_build_unchanged": ib_noop,
                "catalog_if_dirty_clean": cat_clean,
            }
            out_file = args.out_dir / f"r7_reindex_c{c}_{label}.json"
            out_file.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
            summarize(args.out_dir)

    summary = summarize(args.out_dir)
    print("\n=== REINDEX SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
