"""link_brain — link-brain 的归档基座。

V1 只处理小红书。设计约束见 docs/TASKBOOK.md，数据格式见 docs/FORMAT.md。
"""

from __future__ import annotations


def _read_version() -> str:
    """版本号只有一个来源：`pyproject.toml` 的 `[project].version`（1102）。

    装成 wheel / `pip install -e .` 之后它在包元数据里，`importlib.metadata` 直接读；
    没装（直接 `PYTHONPATH=仓库 python -m link_brain` 跑源码）就退回读仓库根的 pyproject.toml；
    两样都读不到返回 "0"——不编一个像真的数字，doctor / 报错里看到 "0" 就知道是没装好。
    插件 manifest.json 的 version 是手抄的副本，tests/test_guards.py 守着两处相等。
    """
    try:
        from importlib.metadata import PackageNotFoundError, version
        try:
            return version("link-brain")
        except PackageNotFoundError:
            pass
    except ImportError:
        pass
    try:
        import tomllib
        from pathlib import Path
        pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
        with pyproject.open("rb") as fh:
            v = tomllib.load(fh).get("project", {}).get("version")
        if isinstance(v, str) and v.strip():
            return v.strip()
    except (OSError, ValueError, ImportError):
        pass
    return "0"


__version__ = _read_version()


def ensure_std_streams() -> None:
    """pythonw.exe（计划任务 LinkBrainBiliSync 等后台跑法）下 sys.stdout / sys.stderr 是 None：
    `print()` 碰到 None 会静默不写，但 `sys.stdout.write(...)`（read.dump_json 收尾那行 JSON）、
    第三方库（yt-dlp 往 stderr 写进度）直接 `.write` 就是 AttributeError——1208 起 bilibili sync 连着 3 天
    「中途出错：'NoneType' object has no attribute 'write'」。入口第一件事把 None 的那个接到 os.devnull（1210）。"""
    import os
    import sys
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8", errors="replace"))  # noqa: SIM115 - 进程级，跟进程同寿
            except OSError:
                pass


def _add_vc_runtime_dir() -> object | None:
    """1103：干净 Windows 没装 VC++ 运行库（缺 msvcp140.dll），pyclipper 等 C++ 扩展导入报 DLL load failed。
    `setup install --component ocr` 会装 PyPI 的 msvc-runtime，DLL 落在 sys.prefix（venv 根目录）；但 venv 的 python.exe
    实际起的是基础 Python，Windows 不在 venv 根目录找依赖 DLL——这里把它加进 DLL 搜索路径。返回的句柄要留着（关了就失效）。"""
    import os
    import sys
    if sys.platform != "win32" or not os.path.isfile(os.path.join(sys.prefix, "msvcp140.dll")):
        return None
    try:
        return os.add_dll_directory(sys.prefix)
    except OSError:
        return None


_VC_RUNTIME_DIR = _add_vc_runtime_dir()

# vault 布局常量（唯一真相；其余模块从这里取）
VAULT_DIRNAME = "vault"
VISIBLE_SUBDIR = ("Web", "Xiaohongshu")
INDEX_DB_NAME = "index.db"
RAW_VERSION_PREFIX = "v"
