"""1218 第一批：归档的成功与失败要说实话。

- 索引：一篇的对象行 + 版本行一笔提交；旧代码留下的「有对象行、没版本行」下次入库就地补，不联网、不出新版本。
- reindex：缺 meta / 没有完整版本 / 当前版本缺 source.json / 有墓碑的不再安静跳过；旧版本坏了不连累当前版本；
  对账能找出「索引里有、正文没了」。
- 一张图写不进只记这张失败、正文照存；整库写不进停掉后续新增，已存的照算。
- 每日额度：按篇去重、跨午夜现取日期、写不进就停后续新增；0 不再是不限，最多 200。
- 正文已存但收尾失败：照「新收」计额度、出待办。
全程合成数据、假抓取、假 CDN，不联网、不碰号。
"""

from __future__ import annotations

import errno
import io
import json
import shutil
from pathlib import Path

import httpx
import pytest

from link_brain import ai_config, domain, index as index_mod, ingest, storage
from link_brain import favorites as fav_mod
from link_brain.adapters import xiaohongshu as xhs

from test_sync_truth_1011 import _fav, _objects, _setup_sync

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_raw_sanitized.json"
NOTE_ID = "0000000000000000deadbeef"
SRC = xhs.SOURCE
ITEM = domain.item_id(SRC, NOTE_ID)


def _fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv(storage.ENV_VAULT, str(tmp_path))
    monkeypatch.setattr(xhs, "parse_input", lambda text, client=None: {
        "source": SRC, "source_id": NOTE_ID, "note_id": NOTE_ID, "xsec_token": "FAKE",
        "canonical_url": xhs.CANONICAL_FMT.format(note_id=NOTE_ID), "input_url": text, "input_kind": "url",
        "resolved_url": text})
    calls = {"fetch": 0}

    def fetch(*a, **k):
        calls["fetch"] += 1
        return _fixture()

    monkeypatch.setattr(xhs, "fetch_detail", fetch)
    return tmp_path, calls


def _rows(sql, *args):
    conn = index_mod.connect()
    try:
        return [tuple(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 3), (200, 10, 10)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def fake_cdn(monkeypatch):
    """所有 httpx.Client 都走假传输：图片地址回一张真 PNG（不联网）。"""
    real = httpx.Client
    png = _png()

    def handler(request):
        return httpx.Response(200, headers={"content-type": "image/png"}, content=png)

    def factory(*a, **k):
        k.pop("transport", None)
        return real(*a, transport=httpx.MockTransport(handler), **k)

    monkeypatch.setattr(httpx, "Client", factory)


# ---------------------------------------------------------------- 索引一笔提交

def test_version_row_failure_rolls_back_object_row_and_next_run_repairs_in_place(vault, monkeypatch):
    tmp, calls = vault
    real = index_mod.add_source_version
    state = {"boom": True}

    def flaky(*a, **k):
        if state.pop("boom", False):
            raise OSError("模拟：写版本行时库文件被占用")
        return real(*a, **k)

    monkeypatch.setattr(index_mod, "add_source_version", flaky)
    with pytest.raises(OSError):
        ingest.ingest_url("https://example.invalid/share")
    assert _rows("SELECT item_id FROM objects") == [], "版本行没写上：对象行跟着回滚，不留半截"
    assert calls["fetch"] == 1

    out = ingest.ingest_url("https://example.invalid/share")   # 第二次：不手工删行，直接重跑
    assert calls["fetch"] == 1, "正文已在盘上：就地补索引，不重新开页"
    assert out.get("adopted") and out["version"] == 1
    assert _rows("SELECT item_id, version FROM sources") == [(ITEM, 1)]
    assert storage.existing_versions(SRC, NOTE_ID) == [1], "不出新副本"


def test_legacy_object_row_without_version_row_is_repaired_without_refetch(vault):
    tmp, calls = vault
    ingest.ingest_url("https://example.invalid/share")
    conn = index_mod.connect()
    conn.execute("DELETE FROM sources")   # 旧代码两次 commit 之间崩了留下的样子
    conn.commit()
    conn.close()
    out = ingest.ingest_url("https://example.invalid/share")
    assert calls["fetch"] == 1 and out.get("adopted")
    assert _rows("SELECT version FROM sources") == [(1,)]
    again = ingest.ingest_url("https://example.invalid/share", refresh=True)
    assert again.get("refreshed_unchanged"), "同内容 refresh 不再多出一版"
    assert storage.existing_versions(SRC, NOTE_ID) == [1]


# ---------------------------------------------------------------- reindex 不再安静跳过

def _clone(tmp, new_id):
    """把已入库的那篇复制成另一篇（改 meta 里的 id），造合成库。"""
    src = tmp / "_archive" / SRC / NOTE_ID
    dst = tmp / "_archive" / SRC / new_id
    shutil.copytree(src, dst)
    meta = storage.read_json(dst / "meta.json")
    meta.update(source_id=new_id, item_id=domain.item_id(SRC, new_id))
    storage.write_json(dst / "meta.json", meta)
    return dst


def test_reindex_reports_skips_and_ignores_plain_dirs(vault):
    tmp, _ = vault
    ingest.ingest_url("https://example.invalid/share")
    ok = "1" * 24
    _clone(tmp, ok)
    no_meta = _clone(tmp, "2" * 24)
    (no_meta / "meta.json").unlink()
    no_version = _clone(tmp, "3" * 24)
    shutil.rmtree(no_version / "raw")
    (no_version / "raw").mkdir()
    no_source = _clone(tmp, "4" * 24)
    (no_source / "raw" / "v0001" / "source.json").unlink()
    gone = _clone(tmp, "5" * 24)
    (tmp / "_archive" / SRC / "plain-folder").mkdir()          # 普通目录：不是一篇，不报
    (tmp / "_archive" / SRC / "plain-folder" / "x.txt").write_text("x", encoding="utf-8")
    conn = index_mod.connect()
    conn.execute("INSERT INTO tombstones (source, source_id, item_id, deleted_at, trash_dir) VALUES (?,?,?,?,?)",
                 (SRC, "5" * 24, domain.item_id(SRC, "5" * 24), "2026-12-18T00:00:00+11:00", "_trash/x"))
    conn.execute("DELETE FROM objects")
    conn.execute("DELETE FROM sources")
    conn.commit()
    done = index_mod.reindex_all(conn)
    conn.close()
    assert sorted(done) == sorted([ITEM, domain.item_id(SRC, ok)])
    codes = {x["item_id"]: x["code"] for x in done.skipped}
    assert codes == {domain.item_id(SRC, "2" * 24): "no_meta", domain.item_id(SRC, "3" * 24): "no_complete_version",
                     domain.item_id(SRC, "4" * 24): "no_current_source", domain.item_id(SRC, "5" * 24): "tombstoned"}
    assert {x["code"] for x in done.problems} == {"no_meta", "no_complete_version", "no_current_source"}
    assert done.failed == []
    assert _rows("SELECT item_id FROM objects WHERE item_id = ?", domain.item_id(SRC, "5" * 24)) == [], \
        "删到一半的那篇不回填（目录里不会再冒出来）"


def test_reindex_bad_old_version_keeps_current_and_commits_whole_item(vault):
    tmp, _ = vault
    ingest.ingest_url("https://example.invalid/share")
    obj = tmp / "_archive" / SRC / NOTE_ID
    shutil.copytree(obj / "raw" / "v0001", obj / "raw" / "v0002")
    meta = storage.read_json(obj / "meta.json")
    meta.update(current_version=2, versions=[1, 2])
    storage.write_json(obj / "meta.json", meta)
    (obj / "raw" / "v0001" / "source.json").write_text("{坏", encoding="utf-8")
    conn = index_mod.connect()
    conn.execute("DELETE FROM objects")
    conn.execute("DELETE FROM sources")
    conn.commit()
    done = index_mod.reindex_all(conn)
    conn.close()
    assert ITEM in done, "当前版本好就回填"
    assert done.failed and "v0001" in done.failed[0]["error"], "坏的旧版本照实报出"
    assert _rows("SELECT version FROM sources") == [(2,)]


def test_reindex_cli_lists_skips_and_does_not_claim_success(vault, capsys):
    tmp, _ = vault
    ingest.ingest_url("https://example.invalid/share")
    (_clone(tmp, "2" * 24) / "meta.json").unlink()
    from link_brain import cli
    code = cli.main(["reindex"])
    err = capsys.readouterr().err
    assert "没回填" in err and "没有 meta.json" in err
    assert code == cli.EXIT_PARTIAL


def test_reconcile_finds_object_missing_on_disk(vault):
    tmp, _ = vault
    ingest.ingest_url("https://example.invalid/share")
    shutil.rmtree(tmp / "_archive" / SRC / NOTE_ID)   # 文件意外丢了（不是删除：没有墓碑）
    conn = index_mod.connect()
    try:
        rep = index_mod.reconcile(conn)
    finally:
        conn.close()
    assert [x["item_id"] for x in rep["missing_on_disk"]] == [ITEM]
    assert rep["not_indexed"] == [] and rep["unusable"] == []


# ---------------------------------------------------------------- 一张图写不进

def test_one_image_write_failure_keeps_body_and_other_images(vault, fake_cdn, monkeypatch):
    tmp, calls = vault
    real_write = Path.write_bytes
    hit = {"n": 0}

    def write_bytes(self, data):
        if self.parent.name == "assets" and self.name.startswith("image") and hit["n"] == 0:
            hit["n"] += 1
            raise PermissionError(errno.EACCES, "模拟：杀毒软件占着这个文件", str(self))
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    out = ingest.ingest_url("https://example.invalid/share")
    assert out["version"] == 1, "正文照样发布"
    failed = [m for m in out["failed"] if m.get("write_error")]
    assert len(failed) == 1 and failed[0]["write_error"] == "other" and "写盘失败" in failed[0]["error"]
    manifest = storage.read_json(tmp / "_archive" / SRC / NOTE_ID / "raw" / "v0001" / "manifest.json")
    bad = [m for m in manifest["media"] if m.get("write_error")]
    assert len(bad) == 1 and bad[0]["download_status"] == "failed", "这张如实记失败（之后原地址补，不重开页）"
    assert all(m.get("download_status") == "ok" for m in manifest["media"] if m.get("role") == "image" and not m.get("write_error")), \
        "别的图照存"


def test_write_error_kind_and_archive_writable(vault, monkeypatch):
    assert storage.write_error_kind(OSError(errno.ENOSPC, "满了")) == "disk_full"
    assert storage.write_error_kind(OSError(errno.EROFS, "只读")) == "not_writable"
    assert storage.write_error_kind(PermissionError(errno.EACCES, "占用")) == "other"
    assert storage.archive_writable() == (True, "")

    def deny(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("builtins.open", deny)
    ok, why = storage.archive_writable()
    assert not ok and "磁盘满了" in why


# ---------------------------------------------------------------- 每日额度

def _limit(monkeypatch, n):
    monkeypatch.setattr("link_brain.ai_config.sync_options", lambda: {"dailyNewLimit": n})


def test_daily_limit_rule_zero_is_default_and_max_200():
    f = ai_config.daily_new_limit
    assert (f(None), f(""), f(0), f("0"), f(-3), f("x"), f(1), f(200), f(201), f(10**6)) == \
           (50, 50, 50, 50, 50, 50, 1, 200, 200, 200)
    assert ai_config.per_run_limit(0) == 0, "每次同步的 0 = 不限不变"


def test_quota_counts_each_note_once_and_rolls_over_at_midnight(vault, monkeypatch):
    _limit(monkeypatch, 3)
    day = {"d": "2026-12-18"}
    monkeypatch.setattr(fav_mod._Quota, "_today", staticmethod(lambda: day["d"]))
    q = fav_mod._Quota()
    assert q.add("a") and q.add("a") and q.add("b")
    assert q.count == 2, "同一天同一篇只记一次"
    other = fav_mod._Quota()   # 另一个入口（扩展队列 / 插件）读同一个文件
    assert other.count == 2 and other.add("c") and other.exhausted()
    day["d"] = "2026-12-19"     # 跨午夜：同一个对象不用重建
    assert q.count == 0 and not q.exhausted()
    assert q.add("d")
    data = storage.read_json(storage.archive_root() / "sync-quota.json")
    assert {k: data[k] for k in ("date", "new", "ids")} == {"date": "2026-12-19", "new": 1, "ids": ["d"]}


def test_quota_corrupt_file_pauses_instead_of_resetting(vault, monkeypatch):
    """1218 验收退回改：坏账本原样留着、不从 0 重计，停掉自动新增（以前挪成 .bad 再从 0 记）。"""
    _limit(monkeypatch, 50)
    path = storage.archive_root() / "sync-quota.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{坏", encoding="utf-8")
    q = fav_mod._Quota()
    assert q.broken and q.broken_code == "QUOTA_CORRUPT" and q.exhausted()
    assert path.read_text(encoding="utf-8") == "{坏" and not list(path.parent.glob("sync-quota.json.bad-*"))


def test_quota_write_failure_pauses_new(monkeypatch):
    favs = [_fav(f"q{i}") for i in range(4)]
    _setup_sync(monkeypatch, favs, archived=set())
    opened = []

    def fake_ingest(url, **kw):
        nid = url.split("/explore/")[1].split("?")[0]
        opened.append(nid)
        return {"hit": False, "note_id": nid, "item_id": f"xhs-{nid}", "title": nid}

    monkeypatch.setattr(fav_mod.ingest_mod, "ingest_url", fake_ingest)
    real = storage.write_json

    def write_json(path, data, *a, **k):
        if Path(path).name == "sync-quota.json":
            raise OSError(errno.EACCES, "模拟：额度文件被同步盘锁着")
        return real(path, data, *a, **k)

    monkeypatch.setattr(storage, "write_json", write_json)
    out = fav_mod.sync_favorites(limit=0)
    # 1218 验收退回：开抓前先在额度账本里占名额——账本写不进，第一篇就不开（更早停，已存的不受影响）
    assert opened == [], "额度记不上：一篇新的都不开"
    assert out["code"] == "QUOTA_UNAVAILABLE" and out["deferred"] == 4 and out["deferred_reason"] == "storage"
    assert fav_mod._exit_code(out) == 1


def test_vault_not_writable_stops_new_but_keeps_saved(monkeypatch):
    favs = [_fav(f"w{i}") for i in range(4)]
    _setup_sync(monkeypatch, favs, archived=set())
    opened = []

    def fake_ingest(url, **kw):
        nid = url.split("/explore/")[1].split("?")[0]
        opened.append(nid)
        failed = [{"role": "image", "download_status": "failed", "write_error": "disk_full", "error": "写盘失败"}] \
            if nid == "w1" else []
        return {"hit": False, "note_id": nid, "item_id": f"xhs-{nid}", "title": nid, "failed": failed}

    monkeypatch.setattr(fav_mod.ingest_mod, "ingest_url", fake_ingest)
    out = fav_mod.sync_favorites(limit=0)
    assert opened == ["w0", "w1"], "盘满了：已存的两篇照算，后面的不再开页"
    assert [x["status"] for x in out["items"]] == ["new", "new"]
    assert out["code"] == "VAULT_NOT_WRITABLE" and "磁盘满了" in out["storage_stop"]
    assert out["deferred"] == 2 and out["body_saved_count"] == 2 and out["opened_count"] == 2
    q = storage.read_json(storage.archive_root() / "sync-quota.json")
    assert q["new"] == 2 and q["ids"] == ["w0", "w1"]


def test_body_saved_then_later_step_fails_still_counts_once(monkeypatch):
    favs = [_fav("s0"), _fav("s1")]
    _setup_sync(monkeypatch, favs, archived=set())

    def fake_ingest(url, **kw):
        nid = url.split("/explore/")[1].split("?")[0]
        if nid == "s0":
            _objects(["s0"])                       # 正文已发布到盘上……
            raise OSError("模拟：写索引时库文件被占用")  # ……写索引那一步崩了
        return {"hit": False, "note_id": nid, "item_id": f"xhs-{nid}", "title": nid}

    monkeypatch.setattr(fav_mod.ingest_mod, "ingest_url", fake_ingest)
    out = fav_mod.sync_favorites(limit=0)
    s0 = out["items"][0]
    assert s0["status"] == "new" and s0.get("saved_after_error") and "写索引" in s0["error"]
    q = storage.read_json(storage.archive_root() / "sync-quota.json")
    assert q["ids"] == ["s0", "s1"]
    again = fav_mod._Quota()
    assert again.add("s0") and again.count == 2, "下次收编报一次新收也不重复计"


def test_payload_read_failure_after_save_is_still_new(monkeypatch):
    favs = [_fav("p0")]
    _setup_sync(monkeypatch, favs, archived=set())
    monkeypatch.setattr(fav_mod.ingest_mod, "ingest_url",
                        lambda url, **kw: {"hit": False, "note_id": "p0", "item_id": "xhs-p0", "title": "p0"})

    def boom(*a, **k):
        raise ValueError("模拟：读归档出错")

    monkeypatch.setattr(fav_mod.read_mod, "item_payload", boom)
    out = fav_mod.sync_favorites(limit=0)
    assert out["items"][0]["status"] == "new" and "读归档失败" in out["items"][0]["error"]
    assert storage.read_json(storage.archive_root() / "sync-quota.json")["ids"] == ["p0"]


def test_doctor_shows_reconcile_row_read_only(vault):
    tmp, _ = vault
    ingest.ingest_url("https://example.invalid/share")
    shutil.rmtree(tmp / "_archive" / SRC / NOTE_ID)
    from link_brain import doctor
    db = storage.index_db_path()
    before = db.stat().st_mtime_ns
    rows = {r["id"]: r for r in doctor.diagnose(only="local")["checks"]}
    assert rows["reconcile"]["state"] == "notice" and "1 篇索引里有、正文文件不在了" in rows["reconcile"]["message"]
    assert db.stat().st_mtime_ns == before, "对账只读，不动索引"
