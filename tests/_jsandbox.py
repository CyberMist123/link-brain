"""1212 集成验收（J1–J5）用的真子进程沙箱：真 `python -m link_brain`、临时库 / 家目录、假读取组件、进程与联网账本。

不是测试文件（不以 test_ 开头）。每条命令在一个全新 Python 子进程里跑，环境里：
- LINK_BRAIN_HOME / LINK_BRAIN_VAULT / USERPROFILE / HOME / TEMP 全部指到临时目录；
- 读取组件地址指向本进程起的假读取组件（只记账：每个请求记下方法和路径后直接断开，等同「读取组件不可用」），
  组件 exe 指到不存在的路径（拉不起真组件）；
- PYTHONPATH 最前面是一个 sitecustomize：每个起来的 Python 进程把 pid / ppid / 原始命令行写进进程账本；
  除假读取组件端口和本进程自己监听的回环端口（asyncio 自连）外，一律拒绝联网并记账；拒绝起读取组件、浏览器、
  按进程名结束进程、改计划任务的命令，拒绝打开网页 / 文件；
- 收尾只结束账本里由本沙箱拉起、且创建时间对得上的 pid（绝不按进程名结束）。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = sys.executable

SITECUSTOMIZE = r'''
import os, sys, json, time, socket, subprocess
_L = os.environ.get("J_LEDGER")
_PORT = os.environ.get("J_READER_PORT") or ""
_LOCAL = ("127.0.0.1", "localhost", "::1")
_mine = set()


def _log(kind, **kw):
    if not _L:
        return
    try:
        with open(_L, "a", encoding="utf-8") as f:
            f.write(json.dumps(dict(kind=kind, pid=os.getpid(), t=time.time(), **kw), ensure_ascii=False) + "\n")
    except Exception:
        pass


_log("start", ppid=os.getppid(), argv=list(getattr(sys, "orig_argv", sys.argv)), cwd=os.getcwd())

_listen = socket.socket.listen


def listen(self, *a):
    r = _listen(self, *a)
    try:
        _mine.add(int(self.getsockname()[1]))
    except Exception:
        pass
    return r


def _ok(addr):
    try:
        host, port = str(addr[0]), int(addr[1])
    except Exception:
        return True
    return host in _LOCAL and (str(port) == _PORT or port in _mine)


_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex


def connect(self, addr):
    if not _ok(addr):
        _log("net", addr=str(addr))
        raise ConnectionRefusedError("J sandbox: network refused " + str(addr))
    return _connect(self, addr)


def connect_ex(self, addr):
    if not _ok(addr):
        _log("net", addr=str(addr))
        return 10061
    return _connect_ex(self, addr)


_gai = socket.getaddrinfo


def getaddrinfo(host, *a, **k):
    if host is not None and str(host) not in _LOCAL:
        _log("net", addr="dns:" + str(host))
        raise socket.gaierror("J sandbox: dns refused " + str(host))
    return _gai(host, *a, **k)


socket.socket.listen, socket.socket.connect, socket.socket.connect_ex = listen, connect, connect_ex
socket.getaddrinfo = getaddrinfo

_BAD = ("xiaohongshu-mcp", "link-brain-reader", "relatedfile", "chrome.exe", "msedge", "firefox",
        "schtasks", "register-scheduledtask", "set-scheduledtask", "disable-scheduledtask", "enable-scheduledtask",
        "unregister-scheduledtask", "start-scheduledtask", "stop-process", "/im ")
_RealPopen = subprocess.Popen


class _Popen(_RealPopen):
    def __init__(self, args, *a, **kw):
        s = args if isinstance(args, (str, bytes)) else " ".join(os.fsdecode(x) if isinstance(x, (str, bytes, os.PathLike)) else str(x) for x in args)
        s = os.fsdecode(s)
        low = s.lower()
        if any(b in low for b in _BAD):
            _log("blocked", argv=s[:600])
            raise PermissionError("J sandbox blocked: " + s[:200])
        _log("spawn", argv=s[:2000])
        super().__init__(args, *a, **kw)


subprocess.Popen = _Popen


def _refuse(*a, **k):
    _log("blocked", argv="open:" + " ".join(map(str, a))[:300])
    raise PermissionError("J sandbox: open refused")


if hasattr(os, "startfile"):
    os.startfile = _refuse
try:
    import webbrowser
    webbrowser.open = webbrowser.open_new = webbrowser.open_new_tab = _refuse
except Exception:
    pass
'''


class FakeReader:
    """假读取组件（本机 HTTP）：每个请求记下方法、路径、JSON 请求体和操作头。

    routes 为空（默认）= 「读取组件不可用」：记账后直接断开，不回任何响应（调用方看到 DISCONNECTED）。
    routes = {路径: 可调用(method, body) -> (状态码, dict) | None}；返回 None 或没有这条路由 → 同样断开。
    """

    def __init__(self, routes: dict | None = None):
        import http.server

        reader = self
        self.routes = dict(routes or {})
        self.requests: list[dict] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except ValueError:
                    body = raw.decode("utf-8", "replace")
                path = self.path.split("?", 1)[0]
                reader.requests.append({"method": self.command, "path": self.path, "body": body, "t": time.time(),
                                        "op": self.headers.get("X-LWA-Operation-Id") or "", "trigger": self.headers.get("X-LWA-Trigger") or ""})
                fn = reader.routes.get(path)
                got = fn(self.command, body) if fn else None
                if got is None:
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                status, payload = got
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = do_PUT = _handle

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


V2_SESSION = {"state": "idle", "risk_hold": None, "lock": None, "contract_version": 2}


def v2_routes(favorites: list | None = None, *, released: bool = True) -> dict:
    """在线、空闲、按当前契约 v2 应答的假读取组件：收藏列表给 favorites；取消回执 released。"""
    items = favorites if favorites is not None else []
    return {"/api/v1/login/session": lambda m, b: (200, dict(V2_SESSION)),
            "/api/v1/favorites": lambda m, b: (200, {"nickname": "tester", "items": list(items)}),
            "/api/v1/operations/cancel": lambda m, b: (200, {"cancelled": [], "released": released}),
            "/api/v1/notes/related-file": lambda m, b: (200, {"success": True, "related_file": None})}


def fav(note_id: str) -> dict:
    return {"note_id": note_id, "xsec_token": "T", "title": "t" + note_id[-4:],
            "url": f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=T"}


# 读取组件上「只问状态、不开页」的路由；其余（/mcp 工具、收藏、专辑、笔记、附件、窗口、扫码、风控解除、取消）都算碰号
STATUS_ROUTES = ("/api/v1/login/session", "/api/v1/login/status")


@dataclass
class Result:
    argv: list[str]
    code: int | None
    elapsed: float
    stdout: str
    stderr: str
    timed_out: bool
    payload: dict = field(default_factory=dict)
    new_ledger: list[dict] = field(default_factory=list)
    new_requests: list[dict] = field(default_factory=list)

    @property
    def starts(self) -> list[dict]:
        return [e for e in self.new_ledger if e["kind"] == "start"]

    @property
    def net(self) -> list[dict]:
        return [e for e in self.new_ledger if e["kind"] == "net"]

    @property
    def blocked(self) -> list[dict]:
        return [e for e in self.new_ledger if e["kind"] == "blocked"]

    @property
    def account_requests(self) -> list[dict]:
        return [r for r in self.new_requests if r["path"].split("?", 1)[0] not in STATUS_ROUTES]


class Sandbox:
    def __init__(self, root: Path, *, code_root: Path = REPO, routes: dict | None = None):
        self.root = Path(root)
        self.code_root = Path(code_root)
        self.home = self.root / "lbhome"
        self.vault = self.root / "vault"
        self.user = self.root / "user"
        self.tmp = self.root / "tmp"
        self.site = self.root / "site"
        for d in (self.home, self.vault, self.user, self.tmp, self.site):
            d.mkdir(parents=True, exist_ok=True)
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.ledger = self.root / "ledger.jsonl"
        self.ledger.touch()
        self.reader = FakeReader(routes)
        self._ledger_seen = 0
        self._req_seen = 0

    # ---------------------------------------------------------------- 环境
    def env(self, extra: dict | None = None, *, code_root: Path | None = None) -> dict:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LINK_BRAIN_", "LWA_", "XHS_", "PYTEST_")) and k not in ("PYTHONPATH", "COV_CORE_SOURCE")}
        code = Path(code_root or self.code_root)
        env.update({
            "PYTHONPATH": os.pathsep.join([str(self.site), str(code)]),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "J_LEDGER": str(self.ledger), "J_READER_PORT": str(self.reader.port),
            "LINK_BRAIN_HOME": str(self.home), "LINK_BRAIN_VAULT": str(self.vault),
            "USERPROFILE": str(self.user), "HOME": str(self.user), "TEMP": str(self.tmp), "TMP": str(self.tmp),
            "XHS_PROFILE_DIR": str(self.root / "xhs-profile"),
            "LINK_BRAIN_XHS_EXE": str(self.root / "no-such-reader.exe"),
            "LINK_BRAIN_XHS_TOOL_DIR": str(self.root / "no-tool-dir"),
            "LINK_BRAIN_RELATEDFILE_EXE": str(self.root / "no-such-relatedfile.exe"),
            "LINK_BRAIN_XHS_ENDPOINT": f"http://127.0.0.1:{self.reader.port}/mcp",
            "LWA_OPEN_GAP": "0,0", "LWA_FETCH_REST": "0,0", "LWA_CAPTCHA_AUTO_MAX": "0",
            "J_FIXTURE": str(FIXTURE), "J_FETCH_LOG": str(self.root / "fetch.log"),
        })
        if extra:
            env.update({k: v for k, v in extra.items() if v is not None})
            for k, v in extra.items():
                if v is None:
                    env.pop(k, None)
        return env

    # ---------------------------------------------------------------- 账本
    def ledger_rows(self) -> list[dict]:
        rows = []
        for line in self.ledger.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        return rows

    def alive_starts(self, rows: list[dict] | None = None) -> list[dict]:
        """账本里由本沙箱拉起、现在还活着的 Python（创建时间对得上才算同一个进程，防 PID 复用）。"""
        from link_brain import procs
        out = []
        for e in (rows if rows is not None else self.ledger_rows()):
            if e.get("kind") != "start" or int(e["pid"]) == os.getpid():
                continue
            born = procs.created_of(int(e["pid"]))
            if born is not None and born <= e["t"] + 1 and born >= e["t"] - 60:
                out.append(e)
        return out

    def reap(self) -> list[int]:
        """只结束本沙箱账本里、创建时间对得上的进程（绝不按进程名）。返回结束掉的 pid。"""
        from link_brain import procs
        killed = []
        for e in self.alive_starts():
            if procs._terminate(int(e["pid"])):
                killed.append(int(e["pid"]))
        return killed

    # ---------------------------------------------------------------- 执行
    def run(self, argv: list[str], *, timeout: float = 120, env: dict | None = None, code_root: Path | None = None,
            module: str = "link_brain", cwd: Path | None = None, settle: float = 0.0) -> Result:
        full = [PY, "-m", module, *argv] if module else [PY, *argv]
        t0 = time.monotonic()
        p = subprocess.Popen(full, cwd=str(cwd or self.root), env=self.env(env, code_root=code_root),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        timed_out = False
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            from link_brain import procs
            procs.kill_tree(p.pid, exclude=())
            out, err = p.communicate(timeout=30)
        elapsed = time.monotonic() - t0
        if settle:
            time.sleep(settle)
        rows = self.ledger_rows()
        new_rows, self._ledger_seen = rows[self._ledger_seen:], len(rows)
        reqs = list(self.reader.requests)
        new_reqs, self._req_seen = reqs[self._req_seen:], len(reqs)
        stdout = out.decode("utf-8", "replace")
        payload = {}
        for line in reversed(stdout.splitlines()):
            if line.lstrip().startswith("{"):
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    payload = obj
                    break
        return Result(argv=list(argv), code=None if timed_out else p.returncode, elapsed=elapsed, stdout=stdout,
                      stderr=err.decode("utf-8", "replace"), timed_out=timed_out, payload=payload,
                      new_ledger=new_rows, new_requests=new_reqs)

    def driver(self, code: str, *args: str, timeout: float = 120, env: dict | None = None,
               code_root: Path | None = None) -> Result:
        """在沙箱里跑一段 Python（真子进程，同一套环境和账本）。DRIVER_PRELUDE 先于 code 执行。"""
        return self.run(["-c", DRIVER_PRELUDE + code, *args], timeout=timeout, env=env, code_root=code_root, module="")

    def configure_account(self):
        """这台电脑扫码登录过（accounts.json 有 user_id）：读取组件状态会真的去问。"""
        (self.home / "accounts.json").write_text(json.dumps({"user_id": "u-test", "nickname": "tester"}), encoding="utf-8")

    def close(self):
        self.reap()
        self.reader.close()


FIXTURE = REPO / "tests" / "fixtures" / "mcp_raw_sanitized.json"
NOTE_ID = "0000000000000000deadbeef"

# 驱动脚本的公共前言：假抓详情（脱敏样本，可换笔记号，不下图）、记每次抓详情。只换网络那一侧，入口仍是真的。
DRIVER_PRELUDE = r'''
import json, os, sys
from pathlib import Path
from link_brain.adapters import xiaohongshu as xhs
FIX = json.loads(Path(os.environ["J_FIXTURE"]).read_text(encoding="utf-8"))
FETCH_LOG = Path(os.environ["J_FETCH_LOG"])

def raw_for(note_id, floors=None, has_more=False, count="1"):
    raw = json.loads(json.dumps(FIX).replace("0000000000000000deadbeef", note_id))
    raw["data"]["note"]["imageList"] = []
    raw["data"]["note"]["desc"] = "正文 " + note_id
    raw["data"]["note"]["interactInfo"]["commentCount"] = str(count)
    if floors is not None:
        raw["data"]["comments"] = {"list": floors, "cursor": "", "hasMore": has_more}
    return raw

def parsed_for(note_id):
    return {"note_id": note_id, "xsec_token": "T", "canonical_url": xhs.CANONICAL_FMT.format(note_id=note_id),
            "input_url": f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=T", "input_kind": "url"}

def _parse_input(text, client=None):
    import re
    m = re.search(r"([0-9a-f]{24})", text)
    return parsed_for(m.group(1) if m else "0000000000000000deadbeef")

RAWS = {}
def _fetch(note_id, token=None, **kw):
    with FETCH_LOG.open("a", encoding="utf-8") as f:
        f.write(note_id + "\n")
    return RAWS.get(note_id) or raw_for(note_id)

xhs.parse_input = _parse_input
xhs.fetch_detail = _fetch
'''


def fetched(sb: Sandbox) -> list[str]:
    p = sb.root / "fetch.log"
    return p.read_text(encoding="utf-8").split() if p.exists() else []
