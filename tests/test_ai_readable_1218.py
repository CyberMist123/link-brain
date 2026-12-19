"""1218 第二批（AI 可读性 / 隐私）：机读版话题行不冒充标题、看图指路、远程与导出不露本机路径、个人 Wiki 开关、空配置不外发。
全程合成数据，不联网、不调模型、不起进程。"""
from __future__ import annotations

from link_brain import agentmd, mcp_tools

from test_agentmd_1008 import _render
from test_mcp_tools import vault  # noqa: F401  （fixture：合成收藏库）

_REAL_REBUILD = mcp_tools.rebuild_catalog_async   # vault fixture 会把它换成桩，这里先留住真的


# ---------------------------------------------------------------- 2：行首话题串不冒充标题


def test_tight_hash_at_line_start_is_escaped_only_there():
    assert agentmd.escape_tight_hash("正文\n#猫咪[话题]# #日常[话题]#") == "正文\n\\#猫咪[话题]# #日常[话题]#"
    assert agentmd.escape_tight_hash("  ##两个井号") == "  \\##两个井号"
    # 井号后带空格的、行中间的、单独一个井号的都不动
    for keep in ("# 真标题", "看这里 #话题[话题]#", "#", "#  ", "价格 #1"):
        assert agentmd.escape_tight_hash(keep) == keep


def test_topic_line_in_body_does_not_become_a_heading_or_part():
    body = "第一段正文\n\n#猫咪[话题]# #日常[话题]#\n#收纳[话题]#"
    text = _render(source={"note": {"title": "t", "body": body}})
    assert "\n\\#猫咪[话题]# #日常[话题]#\n\\#收纳[话题]#" in text
    assert "第一段正文" in text
    lines = text.splitlines()
    assert [l for l in lines if l.startswith("#") and not l.startswith(("# ", "## "))] == []
    _, sections = mcp_tools.split_sections(text)
    assert [name for name, _ in sections] == ["原文"]


# ---------------------------------------------------------------- 3：看图指路写 image，read_asset 留作别名


def test_image_guidance_uses_new_name_and_old_name_still_callable():
    from link_brain.remote import tools as rtools
    listed = " ".join(t["description"] + str(t["inputSchema"]) for t in mcp_tools.TOOLS)
    assert "read_asset" not in listed and "image" in mcp_tools.NAMES
    assert "read_asset" not in [t["name"] for t in mcp_tools.TOOLS]
    assert mcp_tools.LEGACY["read_asset"] is mcp_tools.HANDLERS["image"], "旧名照样能调"
    read_desc = next(t["description"] for t in rtools.TOOLS if t["name"] == "read")
    assert "用 image 读" in read_desc
    rows = agentmd.image_section([{"asset": "raw/v0001/assets/image-001.webp", "status": "ok", "ocr": "字"}],
                                 lambda a: "_archive/xiaohongshu/t/" + a)
    assert rows[0].endswith("需要看原图用 image。")


# ---------------------------------------------------------------- 4：导出包 / 远程不露本机绝对路径


def test_export_bundle_writes_vault_relative_note_path(tmp_path, monkeypatch):
    from zipfile import ZipFile

    from link_brain.export_bundle import export_bundle
    from test_export_bundle import fixture
    fixture(tmp_path, monkeypatch)
    result = export_bundle(["example"], True, "答案")
    vault = str(tmp_path)
    with ZipFile(result["path"]) as archive:
        for name in archive.namelist():
            data = archive.read(name)
            if name.endswith(".md"):
                text = data.decode("utf-8")
                assert vault not in text and vault.replace("\\", "/") not in text, name
        md = archive.read("测试资料_未知作者_小红书.md").decode("utf-8")
    assert "本地原文（收藏库内）：Web/a.md" in md


def test_remote_tool_results_never_carry_vault_absolute_path(vault, monkeypatch):
    """远程渠道（ctx.local=False）每个工具（含旧名字）调一遍：结果里不出现收藏库的本机绝对路径。"""
    import json

    from link_brain import ask as ask_mod
    from link_brain.remote.policy import Denied, Policy
    from test_remote_mcp import NOTE

    monkeypatch.setattr(ask_mod, "answer", lambda q, **kw: {"status": "ok", "answer": "答",
                                                            "markdown_path": str(vault / "x.md")})
    c = mcp_tools.Ctx(policy=Policy.build(vault, ["@xhs"]), local=False, who="测试")
    calls = [("search", {"query": "蒜香鱼片"}), ("search", {"detail": "brief"}), ("read", {"id": "abc12345"}),
             ("read", {"path": NOTE}), ("files", {}), ("files", {"path": "_archive"}), ("files", {"path": NOTE}),
             ("topics", {"action": "create", "name": "鱼", "keywords": ["鱼片"]}), ("topics", {"action": "get", "topic": "鱼"}),
             ("selections", {"action": "save", "ids": ["abc12345"], "name": "s"}), ("selections", {"action": "get", "ref": "1"}),
             ("recent", {"days": 3650}), ("history", {}), ("index", {}), ("wiki", {}), ("guide", {}), ("skills", {}),
             ("ask", {"question": "鱼片"}),
             ("lb_search", {"query": "蒜香鱼片"}), ("lb_retrieve", {"question": "蒜香鱼片"}), ("lb_selections", {}),
             ("lb_selection", {"name": "s"}), ("read_selection", {"name": "s"}), ("list", {})]
    needles = {str(vault), str(vault).replace("\\", "/"), json.dumps(str(vault))[1:-1]}
    denied = []
    for name, args in calls:
        try:
            out = mcp_tools.call(c, name, args)
        except Denied:
            denied.append(name)
            continue
        text = json.dumps(out, ensure_ascii=False, default=str)
        assert not any(n in text for n in needles), name
    assert denied == [], denied
    sel = mcp_tools.call(c, "lb_selection", {"name": "s"})
    assert sel["items"][0]["agent_md"] == "_archive/xiaohongshu/abc12345/derived/agent.md"
    # 本机连接照旧给绝对路径（给本机 agent 直接打开）
    local = mcp_tools.Ctx(policy=Policy.build(vault, ["@xhs"]), local=True, who="本机")
    assert str(vault) in mcp_tools.call(local, "lb_selection", {"name": "s"})["items"][0]["agent_md"]


def test_catalog_rebuild_child_gets_the_requested_vault_not_the_default(vault, tmp_path, monkeypatch):
    """默认库 A（LINK_BRAIN_VAULT）、请求库 B（这次连接的 policy.root）：后台重建目录的子进程要拿到 B。假 Popen，不真起进程。"""
    import os
    import subprocess

    from link_brain.remote.policy import Policy
    seen: list[dict] = []

    class FakePopen:
        def __init__(self, argv, **kw):
            seen.append({"argv": argv, "env": kw.get("env")})

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(mcp_tools, "rebuild_catalog_async", _REAL_REBUILD)   # vault fixture 打的桩换回真的
    assert os.environ["LINK_BRAIN_VAULT"] == str(vault)                        # A = 默认库
    other = tmp_path / "vault-b"
    other.mkdir()
    assert mcp_tools.rebuild_catalog_async(other) == "queued"
    assert seen[-1]["argv"][-1] == "catalog" and seen[-1]["env"]["LINK_BRAIN_VAULT"] == str(other)
    assert mcp_tools.rebuild_catalog_async() == "queued"
    assert seen[-1]["env"]["LINK_BRAIN_VAULT"] == str(vault), "没指定也显式带上当前库"
    # 经 topics 工具：子进程拿到的是这次连接的库（policy.root），不是默认库
    c = mcp_tools.Ctx(policy=Policy.build(other, ["@xhs"]), local=False, who="测试")
    out = mcp_tools.topics(c, {"action": "create", "name": "鱼", "keywords": ["鱼片"]})
    assert out["catalog"] == "queued"
    assert seen[-1]["env"]["LINK_BRAIN_VAULT"] == str(c.policy.root) != str(vault)


# ---------------------------------------------------------------- 5：个人 Wiki 工具跟着开关走


def _set_features(vault, features):
    import json
    p = vault / ".obsidian" / "plugins" / "link-brain-actions" / "data.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"features": features}), encoding="utf-8")


def test_pwiki_listed_only_when_personal_wiki_feature_on(vault):
    from link_brain import ai_config
    from link_brain.remote.policy import Denied, Policy
    assert ai_config.data_json_path().parent.name == "link-brain-actions"
    c = mcp_tools.Ctx(policy=Policy.build(vault, ["@xhs"]), local=False, who="测试")
    local = mcp_tools.Ctx(policy=Policy.build(vault, ["@xhs"]), local=True, who="本机")
    # 新库：没写开关、也没有 PersonalWiki/ → 关
    assert "pwiki" not in [t["name"] for t in mcp_tools.listed_tools()]
    for cx in (c, local):
        try:
            mcp_tools.call(cx, "pwiki", {})
        except Denied as d:
            assert d.code == "DISABLED" and "没开" in d.message
        else:
            raise AssertionError("关着时应回「这个功能没开」")
    # 用过的照开（库里已有 PersonalWiki/）
    (vault / "PersonalWiki").mkdir()
    assert "pwiki" in [t["name"] for t in mcp_tools.listed_tools()]
    assert isinstance(mcp_tools.call(c, "pwiki", {}), dict)   # 开着能调
    # 显式关掉：即使有 PersonalWiki/ 也不列
    _set_features(vault, {"personalWiki": False})
    assert "pwiki" not in [t["name"] for t in mcp_tools.listed_tools()]
    _set_features(vault, {"personalWiki": True})
    names = [t["name"] for t in mcp_tools.listed_tools()]
    assert names == mcp_tools.NAMES                     # 开着：和完整工具表一样（本机、远程共用 listed_tools）
    mcp_tools.call(local, "pwiki", {})                  # 开着能调，不抛


def test_stdio_tools_list_follows_personal_wiki_switch(vault, monkeypatch):
    from link_brain import mcp_server
    sent = []
    monkeypatch.setattr(mcp_server, "_result", lambda rid, res: sent.append(res))
    mcp_server._handle_tools_list(1, {})
    assert "pwiki" not in [t["name"] for t in sent[-1]["tools"]]
    _set_features(vault, {"personalWiki": True})
    mcp_server._handle_tools_list(2, {})
    assert "pwiki" in [t["name"] for t in sent[-1]["tools"]]


# ---------------------------------------------------------------- 6：完全没配模型时不外发


MODEL_CAPS = ("textAI", "summaryAI", "visionAI", "visionAI.refine", "embedAI")


def _no_outbound(monkeypatch):
    """记下任何外发 / 调模型的尝试（并让它失败）：httpx 任意地址（记主机名）、urllib、socket 直连、
    文本模型真正发出去的那一步（text_stream.http_call / cli_call；text_stream.call 本身是闸门，没配就回 skipped）、embedding。"""
    import os
    import socket
    import urllib.request

    import httpx

    from link_brain import llm, semantic, text_stream
    tried: list[str] = []

    def refuse(what):
        def _f(*a, **k):
            tried.append(what)
            raise RuntimeError("空配置下不该外发：" + what)
        return _f

    def http_refuse(self, request):
        tried.append("httpx:" + request.url.host)
        raise httpx.ConnectError("空配置下不该外发", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", http_refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", http_refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse("urllib"))
    monkeypatch.setattr(socket, "create_connection", refuse("socket"))
    monkeypatch.setattr(text_stream, "http_call", refuse("text_stream.http_call"))
    monkeypatch.setattr(text_stream, "cli_call", refuse("text_stream.cli_call"))
    monkeypatch.setattr(semantic, "_post_embeddings", refuse("embeddings"))
    real_call_model = llm.call_model

    def call_model(instruction, text, cfg):
        if cfg is not None:
            tried.append("call_model")
        return real_call_model(instruction, text, cfg)
    monkeypatch.setattr(llm, "call_model", call_model)
    for name in list(os.environ):   # 环境变量里的 key 也算「配了」：这条要的是完全空配置
        if "API_KEY" in name.upper() or name.upper().endswith("_KEYS"):
            monkeypatch.delenv(name, raising=False)
    return tried


def test_empty_config_resolves_no_model(monkeypatch):
    from link_brain import ai_config, providers
    _no_outbound(monkeypatch)
    assert not ai_config.data_json_path().exists()
    for cap in MODEL_CAPS:
        assert providers.resolve(cap) is None, cap
        assert providers.resolve(cap, {}) is None, cap
        assert providers.why_not(cap, {}), cap
    # 只有空白的地址 / key 也算没配
    blank = {"textAI": {"mode": "http", "endpoint": "   ", "model": "m", "apiKey": "  "},
             "visionAI": {"mode": "http", "endpoint": "\t", "model": "m"},
             "embedAI": {"mode": "http", "apiKey": "   ", "apiKeyEnv": ""}}
    for cap in MODEL_CAPS:
        assert providers.resolve(cap, blank) is None, cap
    # 用户自己填了地址、没填 key 的免密本地服务（如本机 Ollama）：是主动配置，照常给出
    local = {"textAI": {"mode": "http", "endpoint": "http://127.0.0.1:11434/v1/chat/completions", "model": "qwen3"}}
    cfg = providers.resolve("textAI", local)
    assert cfg and cfg["endpoint"].startswith("http://127.0.0.1:11434") and not cfg.get("apiKey")


def test_empty_config_search_read_ask_never_call_out(vault, monkeypatch):
    from link_brain import retrieval
    from link_brain.remote.policy import Policy
    tried = _no_outbound(monkeypatch)
    res = retrieval.search("蒜香鱼片")
    assert res["results"], "词法检索照常出结果"
    for local in (True, False):
        c = mcp_tools.Ctx(policy=Policy.build(vault, ["@xhs"]), local=local, who="测试")
        assert mcp_tools.search(c, {"query": "蒜香鱼片"})["found"] >= 1
        assert mcp_tools.read(c, {"id": "abc12345"})["text"]
        out = mcp_tools.ask(c, {"question": "蒜香鱼片怎么腌"})   # 没配文本模型：如实说没配，检索部分也不外发
        assert isinstance(out, dict)
    assert tried == [], tried


def test_empty_config_archiving_never_calls_out(tmp_path, monkeypatch):
    from link_brain import cli, render as render_mod
    from test_llm import _ids, setup_env
    setup_env(tmp_path, monkeypatch)
    tried = _no_outbound(monkeypatch)
    cli.main(["ingest", "https://example.invalid/share"])    # 合成帖：抓帖子本身的图（example.invalid）不算调模型
    _, source, source_id = _ids(tmp_path)
    render_mod.render_item(source, source_id, llm=True)
    assert [t for t in tried if t != "httpx:example.invalid"] == [], tried
