"""1218 第二批：公开版可选功能开关（新装默认关；作者用过的照开；写明了就按写的）。"""

from __future__ import annotations

import json

from link_brain import ai_config, storage


def _data(tmp_path, monkeypatch, obj):
    p = tmp_path / "data.json"
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ai_config, "data_json_path", lambda: p)


def test_fresh_install_has_everything_off(tmp_path, monkeypatch):
    _data(tmp_path, monkeypatch, {})
    assert ai_config.features() == {"bilibili": False, "personalWiki": False, "categoryWiki": False, "arrange": False}


def test_author_library_keeps_what_it_already_uses(tmp_path, monkeypatch):
    _data(tmp_path, monkeypatch, {"catalogLayout": {"modules": ["title"]}})
    vault = storage.vault_root()
    (vault / "PersonalWiki").mkdir(parents=True)
    (vault / "wiki").mkdir()
    (vault / "wiki" / "食谱.md").write_text("x", encoding="utf-8")
    (storage.archive_root() / "bilibili").mkdir(parents=True)
    assert ai_config.features() == {"bilibili": True, "personalWiki": True, "categoryWiki": True, "arrange": True}


def test_explicit_setting_wins(tmp_path, monkeypatch):
    (storage.vault_root() / "PersonalWiki").mkdir(parents=True)
    _data(tmp_path, monkeypatch, {"features": {"personalWiki": False, "bilibili": True}})
    f = ai_config.features()
    assert f["personalWiki"] is False and f["bilibili"] is True


def test_new_library_without_personal_wiki_gets_no_wiki_page_but_existing_one_is_kept(tmp_path, monkeypatch):
    from link_brain import catalog
    from test_catalog import _make_object
    vault = tmp_path / "v"
    monkeypatch.setenv(storage.ENV_VAULT, str(vault))
    _data(tmp_path, monkeypatch, {})
    _make_object(vault, "a1", title="一篇", tags=["x"], summary="s", stem="一篇")
    catalog.build()
    assert not (vault / "Wiki.md").exists(), "新库、个人 Wiki 没开：不建 Wiki.md"
    (vault / "Wiki.md").write_text("---\nlb-page: wiki\n---\nZZOLDPAGEZZ", encoding="utf-8")
    catalog.build()
    assert "lb-page: wiki" in (vault / "Wiki.md").read_text(encoding="utf-8") and "ZZOLDPAGEZZ" not in (vault / "Wiki.md").read_text(encoding="utf-8"), \
        "已有的 Wiki 页照常更新（作者已有的不丢）"


def test_manual_sync_refreshes_catalog_before_ai_extract(monkeypatch):
    """1218：手动同步带 --extract：抓完先刷目录（新卡马上能看），再做识图 / 概要。"""
    from types import SimpleNamespace
    from link_brain import favorites as fav_mod
    order = []
    monkeypatch.setattr(fav_mod, "_fetch_locked", lambda args, deadline, wait_s: (0, {"items": [], "fetched_new": ["n1"]}))
    monkeypatch.setattr(fav_mod, "_catalog_refresh_now", lambda: order.append("catalog") or "built")
    monkeypatch.setattr("link_brain.enrich.enrich_items", lambda *a, **k: order.append("enrich") or {"total": 1})
    fav_mod._run(SimpleNamespace(budget_min=0, wait_lock_min=0, extract=True))
    assert order[:2] == ["catalog", "enrich"]
