"""小红书来源接口，暂时转接现有实现。"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from . import adapter
from .presentation import (comment_gap_text, comment_status_text, is_link_only,
                           source_open_url, suggested_link_url)
from .. import Fetched, FetchOptions, MediaTask, Parsed

name = adapter.SOURCE
version = adapter.ADAPTER_VERSION
capabilities = frozenset({"account", "favorites_sync", "comments_fill", "attachments", "albums"})
# 可选钩子（1212）：媒体资产的稳定标识（CDN 链接里会变的是签名目录，最后一段不变）。ingest 重抓复用旧媒体前据此核对同一资产
media_ident = adapter.media_ident


def comment_view(source, meta):
    from . import comment_fill
    sid = meta.get("source_id") or source.get("source_id")
    state = comment_fill.load_state(meta.get("source") or source.get("source") or name, sid) if sid else {}
    return comment_fill.view_for_render(source, state)


def comment_gap_lines(source, view):
    from .comment_fill import floors_label
    comments = source.get("comments") or []
    cl = (source.get("capture") or {}).get("comment_load") or {}
    if view is not None:
        if int(view.get("missing") or 0) > 0:
            return [f"（评论读到 {len(comments)} 楼，{floors_label(int(view.get('floors') or 10))}的楼中楼还缺 "
                    f"{view['missing']} 条：{view.get('why') or '没读全'}；下面标「还缺」的楼不全）", ""]
    elif int(cl.get("replies_missing") or 0) > 0:
        gaps = cl.get("gaps") or []
        main = max(gaps, key=lambda g: int(g.get("missing") or 0)).get("reason") if gaps else cl.get("stop_reason")
        return [f"（评论读到 {len(comments)} 楼，楼中楼还缺 {cl['replies_missing']} 条："
                f"{adapter.REPLY_GAP_CN.get(str(main or ''), '没读全')}；下面标「还缺」的楼不全）", ""]
    return []


def restricted_text(view):
    from .restricted import GONE_TEXT
    r = (view or {}).get("restricted") if isinstance(view, dict) else None
    return GONE_TEXT if r else ""


def note_albums():
    from . import albums
    return albums.note_albums()


def item_flags(obj_dir):
    from ... import storage
    from .restricted import confirmed
    def load(path):
        try:
            return storage.read_json(path)
        except (OSError, ValueError):
            return {}
    mark = load(obj_dir / "derived" / "web_recheck.json") or {}
    if isinstance(mark, dict) and mark.get("gone"):
        return [{"code": "PERMANENT.NOTE_GONE", "detail": "原帖打不开（可能已删或仅作者可见），本地存档还在"}]
    restricted = load(obj_dir / "derived" / "restricted.json") or {}
    if isinstance(restricted, dict) and confirmed(restricted):
        return [{"code": "PERMANENT.NOTE_GONE", "detail": "原帖打不开了（多半删了或仅作者可见），本地存档还在"}]
    return []


def action_home():
    from . import accounts
    return accounts.home()


def action_lock_holder():
    from . import accounts
    return accounts.lock_holder()


def action_for_route(route):
    r = route.split("?", 1)[0]
    return {"/api/v1/favorites": "favorites", "/api/v1/attachments/download": "attachments",
            "/api/v1/notes/related-file": "attachments", "/api/v1/login/status": "login_check",
            "/api/v1/notes/search-token": "search_token", "/api/v1/risk/probe": "probe",
            "/api/v1/boards": "boards", "/api/v1/boards/notes": "board_notes"}.get(r, "")

# PR③ 删掉 catch 中的副本；这里暂时逐字保留它的链接提取逻辑。
XHS_HOSTS = ("xiaohongshu.com", "rednote.com", "xhslink.cn", "xhslink.com")
TRAILING = "，。、；：！？）)]】》>\"'“”‘’"


def _is_xhs(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in XHS_HOSTS)


def find_urls(message: str) -> list[str]:
    """从任意消息全文里抠出小红书链接，按出现顺序去重。"""
    found: list[str] = []
    for match in adapter.URL_RE.finditer(message or ""):
        url = match.group(0).rstrip(TRAILING)
        if _is_xhs(url) and url not in found:
            found.append(url)
    return found


def matches(url: str) -> bool:
    return bool(adapter.WHITELIST_RE.search(urlsplit(url).hostname or ""))


def parse(text: str) -> Parsed:
    parsed = adapter.parse_input(text)
    return {**parsed, "source": name, "source_id": parsed["note_id"]}


def fetch(parsed: Parsed, opts: FetchOptions) -> Fetched:
    """开页抓详情（服务没起来自己重试）+ 笔记网页版探附件（游客被挡就用登录号补看）。1025 第二波 PR⑤b 从 ingest_url 搬来。

    opts.extra 认这几个小红书自己的键：expand_floors / expand_resume / floors_resume（评论续展，见 comment_fill）。
    raw_files = mcp_raw.json（读取服务原样返回）+ web_raw.json（网页探测原样结果）；context 带 web_probe 给 normalize，
    续展时带上一版 source 给 normalize 合并（只展开了指定的楼，其它楼的楼中楼沿用上一版）。"""
    from ... import problems, storage

    log, ex = opts.log, opts.extra
    expand_floors = ex.get("expand_floors")
    log(f"MCP {adapter.MCP_TOOL} @ {adapter.MCP_ENDPOINT}")
    if opts.progress:
        kw = adapter._detail_kwargs(opts.comment_floors, expand_floors, None)
        cap = int(kw.get("timeout") or 600) // 60
        if kw.get("full_comments"):
            opts.progress("read", f"打开这篇，把评论一楼一楼展开读下来（热门笔记要几分钟到十几分钟，最多 {cap} 分钟）")
        else:
            opts.progress("read", "打开这篇，读正文和首屏评论（没展开的回复之后在后台慢慢补）")
    raw = adapter._fetch_with_retry(parsed, log=log, comment_floors=opts.comment_floors, budget_left=opts.budget_left,
                                    expand_floors=expand_floors, fill_budget_s=None, progress=opts.progress,
                                    expand_resume=ex.get("expand_resume"), floors_resume=ex.get("floors_resume"))
    problems.resolve("ingest", None)  # 抓到了 = 读取服务好着：之前「服务没起来 / 超时」那几条步骤级问题算解决（要在网页探测之前）
    risk = adapter.detail_risk(raw)
    if risk:
        # 1213 P0：首屏正文 / 评论已取得、同时报了平台拒绝——不为附件再额外联网（游客探测也不做），交后台补查；
        # ingest 先把这一版存下，再抛 risk_error 停车
        log(f"读取组件同时报了限制（{risk.get('code')}）：已取得的先存，不再网页探测附件")
        probe = {"ok": False, "error": "账号受限，这次没探测附件（之后补查）", "pending": "attachments_recheck"}
    else:
        probe = _web_probe(parsed, log)
    context: dict[str, Any] = {"web_probe": probe, "log": log, "log_comment_load": True, "refresh": bool(opts.refresh)}
    if risk:
        context["risk_error"] = adapter.risk_error(risk)
    meta_path = storage.object_dir(name, parsed["note_id"]) / "meta.json"
    # 续展要上一版合并；1028（审查 A1）普通重抓（refresh）也要：评论只能并集，不许这次读少了就把当前版本换成少的
    if (expand_floors or opts.refresh) and meta_path.is_file():
        prev_meta = storage.read_json(meta_path)
        ver = prev_meta.get("current_version")
        prev_src = storage.raw_dir(name, parsed["note_id"], ver) / "source.json" if ver else None
        if prev_src is not None and prev_src.is_file():  # 上一版不完整（待重建索引）就不合并，照常存
            context["previous_source"] = storage.read_json(prev_src)
            if expand_floors:
                context["expand_floors"] = list(expand_floors)
    return Fetched(raw_files={"mcp_raw.json": raw, "web_raw.json": probe}, context=context)


def after_publish(parsed: Parsed, version_no: int, manifest: dict[str, Any], source_doc: dict[str, Any]) -> None:
    """1213：新收的这篇按这次实际请求的楼数入库——记下，后台补评论按它算缺口（之后改设置不把它重新排队）。
    复核：绑定 adapter 记下的实际请求楼数，不在发布后重读设置；拿不到（不是这篇的请求）才退回当前设置。"""
    from .comment_fill import floor_target, remember_read_floors
    asked = adapter.REQUESTED_FLOORS.get()
    floors = asked[1] if asked and asked[0] == str(parsed["note_id"]) else floor_target()
    remember_read_floors(name, parsed["note_id"], floors, only_if_missing=True)


def _web_probe(parsed: Parsed, log) -> dict[str, Any]:
    """附件元数据只有笔记网页版有（MCP 不返回），游客可见；失败不阻断。

    1212：正文已经抓回来之后，这里**不再**用登录号浏览器补看（`_probe_logged_in`）——那一步撞风控会把已到手的正文
    整篇丢掉、还多开一次登录号的页。游客探不到就记 `pending=attachments_recheck`（web_raw.json ok=false），
    正文照常先落袋；附件元数据由后台 `attachments --recheck`（走同一套准入）补查。"""
    from ... import domain, problems

    sid = parsed["note_id"]
    log(f"网页探测附件 {adapter.CANONICAL_FMT.format(note_id=sid)}")
    web_probe = adapter.fetch_related_file(sid, parsed.get("xsec_token"))
    if not web_probe["ok"]:
        web_probe = {**web_probe, "pending": "attachments_recheck"}
        log(f"网页探测失败（退回正文线索）: {web_probe['error']}")
        if web_probe.get("blocked"):
            # 游客网页那侧被拦了（验证码 / 登录墙）：正文已经读到，不中止、不当场用登录号补看（1212）；
            # 只缺附件元数据，后台 attachments --recheck 会再补查——TRANSIENT，只记不推。
            problems.report("ingest", "TRANSIENT.WEB_PROBE_BLOCKED",
                            f"网页那侧被拦了，附件信息暂缺：{web_probe['error']}"[:200],
                            item_id=domain.item_id(name, sid))
    else:
        problems.resolve("ingest", domain.item_id(name, sid), "TRANSIENT.WEB_PROBE_BLOCKED")
    return web_probe


def normalize(fetched: Fetched, parsed: Parsed, *, captured_at: str) -> dict[str, Any]:
    ctx = fetched.context
    doc = adapter.normalize(fetched.raw_files["mcp_raw.json"], parsed, captured_at=captured_at,
                            web_probe=ctx.get("web_probe"))
    log = ctx.get("log") or (lambda _m: None)
    # 这次页面上真读到几楼（ingest 据此判「没读到评论，保留旧版」）；adapter.normalize 被打桩成别的东西时不算
    ctx["fresh_comments"] = len(doc.get("comments") or []) if isinstance(doc, dict) else 0
    if ctx.get("expand_floors") and ctx.get("previous_source") is not None:
        # 1008 续读：这次只展开了指定的楼，其它楼的楼中楼沿用上一版（不然新版本反而少了）
        from .comment_fill import _merge_fill
        doc = _merge_fill(doc, ctx["previous_source"], set(ctx["expand_floors"]), captured_at, log)
    elif ctx.get("refresh") and ctx.get("previous_source") is not None:
        # 1028（审查 A1）：普通重抓也并集合并评论——楼数设置比存的少 / 软限流回空评论，当前版本不能反而变少
        from .comment_fill import merge_refresh
        doc = merge_refresh(doc, ctx["previous_source"], captured_at, log)
    if ctx.get("log_comment_load"):
        from .comment_fill import _log_comment_load
        _log_comment_load(doc, log)
    return doc


def meta_fields(source_doc: dict[str, Any]) -> dict[str, Any]:
    """meta.json 里由来源决定的那几项（kind / 标题 / 作者 / 发布时间 / 评论齐没齐 / 附件状态 / 工具版本）。"""
    note = source_doc["note"]
    attachments = note["attachments"]
    statuses = {a.get("status") for a in attachments}
    if not attachments:
        attachments_status = "none"
    elif "downloaded" in statuses:
        attachments_status = "downloaded"
    elif "metadata_only" in statuses:
        attachments_status = "metadata_only"
    else:
        attachments_status = "unavailable"
    return {
        "kind": note["kind"],
        "title": note["title"],
        "author": {k: note["author"][k] for k in ("user_id", "nickname", "profile_url")},
        "published_at": note["published_at"],
        "comments_complete": source_doc["capture"]["comments_complete"],
        "attachments_status": attachments_status,
        "tool_versions": {"adapter": adapter.ADAPTER_VERSION, "mcp_endpoint": adapter.MCP_ENDPOINT},
    }


def fill(parsed: Parsed, conn, existing: dict[str, Any], **kw: Any) -> dict[str, Any]:
    """能力 comments_fill：评论续读（只为评论开页、和上一版合并、没多拿到就不出新版本）。"""
    from .comment_fill import ingest_fill
    return ingest_fill(parsed, conn, existing, **kw)


def fingerprint(source_doc: dict[str, Any]) -> str:
    from ... import index

    return index.normalized_source_sha256(source_doc)


def media_plan(source_doc: dict[str, Any], opts: dict[str, Any]) -> list[MediaTask]:
    # 实现在 adapter.media_plan（1212：comment_fill 续读 / 媒体自愈也要用，从 adapter 取，不反向 import 本包）
    return adapter.media_plan(source_doc, opts)


def attachment_backend():
    """按需加载取件能力，普通来源识别不加载附件队列及转换模块。"""
    import importlib
    return importlib.import_module(__name__ + ".attachments")
