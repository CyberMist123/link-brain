"""1221：新库的默认页面名被用户自己的笔记占着时，换个没人用的名字，绝不盖掉；已有的库照旧按页头标记认。"""
from link_brain import catalog


def test_own_note_with_the_default_name_is_never_taken(tmp_path):
    (tmp_path / catalog.CATALOG_NAME).write_text("# 我自己写的\n", encoding="utf-8")
    pages = catalog.library_pages(tmp_path)
    assert pages["catalog"] != catalog.CATALOG_NAME
    assert not (tmp_path / pages["catalog"]).exists()


def test_existing_library_keeps_its_old_name(tmp_path):
    (tmp_path / "小红书收藏目录.md").write_text("---\nlb-page: catalog\n---\n", encoding="utf-8")
    (tmp_path / catalog.CATALOG_NAME).write_text("# 我自己写的\n", encoding="utf-8")
    assert catalog.library_pages(tmp_path)["catalog"] == "小红书收藏目录.md"


def test_empty_vault_uses_the_defaults(tmp_path):
    assert catalog.library_pages(tmp_path)["catalog"] == catalog.CATALOG_NAME
