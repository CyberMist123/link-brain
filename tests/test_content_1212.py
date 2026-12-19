"""1212 内容保全（任务书 Step 6）的单元用例：媒体合并不抹旧、评论签名按普通字段比、音频真容器校验、正文 id 核对、
「重新扫码」只给真掉登录、正文到手后不再用登录号补看附件。全部离线、假服务。"""

from __future__ import annotations

import httpx
import pytest

from link_brain import ingest
from link_brain.adapters import xiaohongshu as xhs

from test_render import NOTE_ID, load_fixture, setup_env


def _c(cid, text="t", *, images=(), audio=None):
    out = {"comment_id": cid, "text": text, "author": {"user_id": "u1"}, "created_at": "2026-12-01T00:00:00+11:00",
           "images": [{"index": i, "url": u, "original_url": u} for i, u in enumerate(images, start=1)]}
    if audio is not None:
        out["audio"] = audio
    return out


def _audio(asr="", url="https://example.invalid/sigA/voice-1.m4a", audio_id="a1"):
    return {"audio_id": audio_id, "url": url, "duration_ms": 3000, "asr_text": asr, "tag": ""}


# ---------------------------------------------------------------- 合并不抹旧媒体


def test_keep_media_new_response_missing_media_keeps_old():
    old = _c("c1", images=["https://example.invalid/s1/p1"], audio=_audio("老转写"))
    new = _c("c1", "文字改了")   # 这次网页只给文字（软限流 / 折叠）
    out = xhs.keep_media(new, old)
    assert out["text"] == "文字改了"
    assert out["images"] == old["images"] and out["audio"] == old["audio"]


def test_keep_media_same_id_new_media_wins_and_empty_asr_backfilled():
    old = _c("c1", images=["https://example.invalid/s1/p1"], audio=_audio("老转写"))
    new = _c("c1", images=["https://example.invalid/s2/p1", "https://example.invalid/s2/p2"], audio=_audio(""))
    out = xhs.keep_media(new, old)
    assert [i["url"] for i in out["images"]] == ["https://example.invalid/s2/p1", "https://example.invalid/s2/p2"]
    assert out["audio"]["asr_text"] == "老转写"
    new2 = _c("c1", audio=_audio("新转写"))
    assert xhs.keep_media(new2, old)["audio"]["asr_text"] == "新转写"


def test_union_replies_keeps_old_reply_media():
    prev = [_c("r1", images=["https://example.invalid/s1/q1"], audio=_audio("转写"))]
    cur = [_c("r1"), _c("r2")]
    out = xhs._union_replies(prev, cur)
    assert [r["comment_id"] for r in out] == ["r1", "r2"]
    assert out[0]["images"] and out[0]["audio"]["asr_text"] == "转写"


# ---------------------------------------------------------------- 签名：普通字段比


def _floor(*, images=(), audio=None, subs=()):
    c = _c("c1", images=images, audio=audio)
    c["sub_comment_count"] = len(subs)
    c["sub_comments"] = list(subs)
    return c


def test_signature_sees_same_id_new_image_and_transcript():
    base = xhs.comments_signature([_floor()])
    assert xhs.comments_signature([_floor(images=["https://example.invalid/s1/p1"])]) != base
    assert xhs.comments_signature([_floor(audio=_audio(""))]) != base
    assert xhs.comments_signature([_floor(audio=_audio("转写到了"))]) != xhs.comments_signature([_floor(audio=_audio(""))])
    sub_new = _floor(subs=[_c("r1", images=["https://example.invalid/s1/q1"])])
    assert xhs.comments_signature([sub_new]) != xhs.comments_signature([_floor(subs=[_c("r1")])])


def test_signature_ignores_cdn_signature_segment():
    a = xhs.comments_signature([_floor(images=["https://example.invalid/sigAAA/p1!nd_dft_wlteh_webp_3"])])
    b = xhs.comments_signature([_floor(images=["https://example.invalid/sigBBB/p1?x=1"])])
    assert a == b
    assert isinstance(a, (list, tuple))   # 普通字段，不是摘要串


# ---------------------------------------------------------------- 音频真容器


M4A = b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + b"\x00" * 32
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 32
ADTS = b"\xff\xf1\x50\x80\x00\x1f\xfc" + b"\x00" * 32
HTML = b"<!DOCTYPE html><html><body>403 Forbidden</body></html>"


@pytest.mark.parametrize("data,kind", [(M4A, "mp4"), (MP3, "mp3"), (ADTS, "aac"), (b"OggS\x00\x02" + b"\x00" * 10, "ogg"),
                                       (HTML, None), (b'{"code":403}', None), (b"", None)])
def test_audio_container(data, kind):
    assert ingest.audio_container(data) == kind


def _client(body: bytes, ctype: str, status: int = 200) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(status, headers={"content-type": ctype}, content=body)))


def test_comment_audio_html_error_page_is_failed(tmp_path):
    entry = ingest._download_comment_audio({"url": "https://example.invalid/v.m4a"}, "c1", tmp_path / "assets",
                                           "raw/v0001", _client(HTML, "text/html"))
    assert entry["download_status"] == "failed" and entry["file"] is None
    assert "不是音频" in entry["error"] and not (tmp_path / "assets").exists()


def test_comment_audio_real_container_names_file_by_container(tmp_path):
    ok = ingest._download_comment_audio({"url": "https://example.invalid/v"}, "c1", tmp_path / "assets", "raw/v0001",
                                        _client(M4A, "application/octet-stream"))
    assert ok["download_status"] == "ok" and ok["file"].endswith("comment-c1-audio.m4a") and ok["container"] == "mp4"
    mp3 = ingest._download_comment_audio({"url": "https://example.invalid/w"}, "c2", tmp_path / "assets", "raw/v0001",
                                         _client(MP3, "audio/mpeg"))
    assert mp3["file"].endswith("comment-c2-audio.mp3")
    assert (tmp_path / "assets" / "comment-c1-audio.m4a").read_bytes() == M4A


# ---------------------------------------------------------------- 正文 id 核对 / 空壳


def _parsed(note_id):
    return {"source": xhs.SOURCE, "source_id": note_id, "note_id": note_id, "xsec_token": "T",
            "canonical_url": xhs.CANONICAL_FMT.format(note_id=note_id), "input_url": "https://example.invalid/s",
            "input_kind": "url", "resolved_url": "https://example.invalid/s"}


@pytest.mark.strict_identity
def test_normalize_rejects_other_note():
    raw = load_fixture()
    with pytest.raises(xhs.AdapterError, match="不是这篇"):
        xhs.normalize(raw, _parsed("ffffffffffffffffffffffff"), captured_at="2026-12-12T00:00:00+11:00", web_probe=None)
    doc = xhs.normalize(raw, _parsed(NOTE_ID), captured_at="2026-12-12T00:00:00+11:00", web_probe=None)
    assert doc["source_id"] == NOTE_ID


@pytest.mark.strict_identity
def test_normalize_rejects_empty_shell():
    raw = load_fixture()
    raw["data"]["note"] = {"noteId": NOTE_ID}
    with pytest.raises(xhs.AdapterError):
        xhs.normalize(raw, _parsed(NOTE_ID), captured_at="2026-12-12T00:00:00+11:00", web_probe=None)


@pytest.mark.strict_identity
def test_wrong_note_never_reaches_archive(tmp_path, monkeypatch):
    setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(xhs, "parse_input", lambda text, client=None: _parsed("ffffffffffffffffffffffff"))
    with pytest.raises(xhs.AdapterError):
        ingest.ingest_url("https://example.invalid/s")
    assert not (tmp_path / "_archive" / xhs.SOURCE / "ffffffffffffffffffffffff").exists()


# ---------------------------------------------------------------- 只有真掉登录才说「重新扫码」


@pytest.mark.parametrize("code,rescan", [   # 读取组件报错的原样写法：[标记] 说明
    ("[NOT_LOGGED_IN] 登录已失效", True), ("[RISK_HOLD] 熔断中（NOT_LOGGED_IN，等扫码）", True),
    ("[XHS_RATE_LIMITED] 冷却到 12:30", False), ("[RISK_HOLD] 冷却中（XHS_RATE_LIMITED，/website-login/error）", False),
    ("[CAPTCHA_REQUIRED] 要过验证", False), ("[RISK_HOLD] 熔断中（CAPTCHA_REQUIRED）", False),
    ("[ACCOUNT_RISK] 账号异常", False), ("跳到了 /website-login/error", False)])
def test_only_not_logged_in_says_rescan(code, rescan):
    msg = xhs.blocked_message(code)
    assert ("重新扫码" in msg) is rescan
    assert code in msg   # 原话带着，便于排查


# ---------------------------------------------------------------- 正文到手后不再用登录号补看附件


def test_web_probe_failure_never_opens_logged_in_page(tmp_path, monkeypatch):
    from link_brain.sources.xiaohongshu import attachments as xa
    setup_env(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise AssertionError("正文到手后不该再用登录号开页补看附件")
    monkeypatch.setattr(xa, "_probe_logged_in", boom)
    monkeypatch.setattr(xhs, "fetch_related_file", lambda note_id, token, **kw: {
        "ok": False, "blocked": True, "related_file": None, "url": "u", "error": "验证码"})
    out = ingest.ingest_url("https://example.invalid/share")
    assert out["version"] == 1
    from link_brain import storage
    web = storage.read_json(out["raw_dir"] / "web_raw.json")
    assert web["ok"] is False and web.get("pending") == "attachments_recheck"
