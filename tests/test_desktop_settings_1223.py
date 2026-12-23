"""Desktop settings regression tests. No network or live credentials."""
from link_brain import ai_config, ask, pricing, providers, usage, text_stream, semantic

def models():
    return {"textAI": {"mode": "http", "endpoint": "https://generativelanguage.googleapis.com/v1", "keyPool": "gemini"},
            "models": [{"name": "D", "mode": "http", "endpoint": "https://api.deepseek.com/chat/completions",
                        "apiKey": "fake-a", "model": "deepseek-chat"}]}

def test_selected_entry_does_not_borrow_pool_or_free_status():
    s = models()
    for endpoint in (s["models"][0]["endpoint"], s["textAI"]["endpoint"]):
        s["models"][0]["endpoint"] = endpoint
        cfg = ai_config.with_model(s, "D")["textAI"]
        assert not cfg.get("keyPool")
        assert pricing.is_paid(cfg)
        assert s["textAI"]["keyPool"] == "gemini"

def test_failed_dropdown_keeps_identity_until_same_entry_succeeds(monkeypatch):
    s = ai_config.with_model(models(), "D")
    monkeypatch.setattr(text_stream, "call", lambda *a, **k: {"status":"failed","code":"NEEDS_HUMAN.AUTH_FAILED","api_error":True})
    ask.call_text("a","b",s)
    assert usage.key_status()["deepseek"]["entry"] == "D"
    monkeypatch.setattr(text_stream, "call", lambda *a, **k: {"status":"ok"})
    ask.call_text("a","b",{"textAI":{"mode":"cli"}})
    assert "deepseek" in usage.key_status()
    ask.call_text("a","b",s)
    assert not usage.key_status()

def test_provider_display_names():
    assert usage.provider_key_of_name("Google Gemini") == "google"
    assert usage.provider_key_of_name("OpenAI") == "openai"

def test_pool_is_identifiable(monkeypatch):
    monkeypatch.setattr(providers, "pool_alive", lambda name: ["fake-pool"])
    cfg, _ = providers.finalize("textAI", {**models()["textAI"], "model":"gemini-test"})
    assert "gemini" in cfg["keySource"]

def test_cache_tracks_model(monkeypatch):
    monkeypatch.setattr(semantic, "_QUERY_VEC_CACHE", semantic._QUERY_VEC_CACHE.copy())
    semantic._QUERY_VEC_CACHE.clear()
    cfg = {"model":"first", "query_timeout_sec":1}
    monkeypatch.setattr(semantic, "load_config", lambda:cfg)
    monkeypatch.setattr(semantic, "_post_embeddings", lambda q,c,timeout: [[1,0] if c["model"]=="first" else [0,1]])
    assert semantic.query_vector("sample")[0] == 1
    cfg["model"]="second"
    assert semantic.query_vector("sample")[1] == 1


def test_bom_preserves_remote_settings(tmp_path):
    from link_brain.remote import config
    path = tmp_path / "data.json"
    path.write_text('{"remote":{"enabled":true,"folders":[]}}', encoding="utf-8-sig")
    loaded, _ = config.load(path)
    assert loaded["enabled"] and loaded["folders"] == []
