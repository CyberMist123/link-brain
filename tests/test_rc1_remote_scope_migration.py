"""RC1 合成库回归用例。"""
from __future__ import annotations

import json

from link_brain import mcp_tools as mt
from link_brain.remote import server as server_mod
from link_brain.remote.store import AuthStore, granted_scope


def _strip_scopes(path):
    """把存档改回升级前的样子：任何记录都没有 scope 字段。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    for table in ("access", "refresh", "personal"):
        for rec in data.get(table, {}).values():
            rec.pop("scope", None)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_legacy_connections_come_back_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "home"))
    st = AuthStore(tmp_path / "remote")
    client = st.register_client("旧客户端", ["https://example.invalid/cb"])
    pair = st.issue_oauth(client["client_id"], scope=granted_scope(True, True))   # 先发一对带全权限的，再抹掉 scope
    personal = st.new_personal("旧访问令牌", scope=granted_scope(True, True))
    _strip_scopes(st.path)
    st = AuthStore(tmp_path / "remote")                                          # 升级后重开

    for bearer in (pair["access_token"], personal["token"]):
        ident = st.authenticate(bearer)
        assert ident and ident["scope"] == "read", ident
        names = {t["name"] for t in mt.remote_tools(ident["scope"])}
        assert "ask" not in names, "旧连接不应看到会调用模型的工具"
        topics = next(t for t in mt.remote_tools(ident["scope"]) if t["name"] == "topics")
        assert topics["inputSchema"]["properties"]["action"]["enum"] == ["list", "get"], "旧连接的主题工具应只读"

    # 旧 refresh 令牌轮换：仍是只读；想顺手要更大的权限 → 拒绝
    assert st.issue_oauth(client["client_id"], old_refresh=pair["refresh_token"], scope="read edit") is None
    again = st.issue_oauth(client["client_id"], old_refresh=pair["refresh_token"])
    assert again and again["scope"] == "read"
    assert st.authenticate(again["access_token"])["scope"] == "read"
    # 服务端对缺 scope 的身份的兜底也是只读
    assert server_mod.SCOPE == "read"


def test_edit_and_model_are_granted_separately(tmp_path, monkeypatch):
    monkeypatch.setenv("LINK_BRAIN_HOME", str(tmp_path / "home"))
    st = AuthStore(tmp_path / "remote")
    seen = {}
    for edit, model in ((False, False), (True, False), (False, True), (True, True)):
        tok = st.new_personal(f"e{int(edit)}m{int(model)}", scope=granted_scope(edit, model))
        scope = st.authenticate(tok["token"])["scope"]
        tools = {t["name"]: t for t in mt.remote_tools(scope)}
        seen[(edit, model)] = ("ask" in tools, tools["topics"]["inputSchema"]["properties"]["action"].get("enum") != ["list", "get"])
    assert seen == {(False, False): (False, False), (True, False): (False, True), (False, True): (True, False), (True, True): (True, True)}
