"""Upload preparation: local paths, path safety, and compression consent.

Two rules drive these tests.

**Never convert a file without being asked.** The server used to recompress any
image whenever the result happened to be smaller — so a 204 KB 1280x1280 product
photo came out the other side as a re-encoded JPEG nobody asked for, and a
transparent PNG came out opaque. Files below the size threshold are now passed
through byte-exact in every mode, and an oversized one is offered for
compression rather than silently converted.

**A local path is not a licence to read anything.** Accepting `file_paths` turns
this tool into "read a file and post it to Slack", so the path is constrained to
an allow-list of roots and screened for credential-shaped names.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from PIL import Image

from slack_bot_server import server as srv


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _png(size=(64, 64), *, alpha=False, colour=(200, 30, 30)) -> bytes:
    mode = "RGBA" if alpha else "RGB"
    px = (*colour, 128) if alpha else colour
    out = io.BytesIO()
    Image.new(mode, size, px).save(out, format="PNG")
    return out.getvalue()


def _big_jpeg(size=(4000, 4000)) -> bytes:
    """A JPEG comfortably over the test threshold. Noise, so it will not
    compress down to nothing and stays a realistic 'big photo'."""
    out = io.BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(
        out, format="JPEG", quality=95
    )
    return out.getvalue()


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    """An allowed root, plus a sibling that is deliberately NOT allowed."""
    allowed = tmp_path / "runs"
    allowed.mkdir()
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setenv("SLACK_UPLOAD_ALLOWED_ROOTS", str(allowed))
    return tmp_path, allowed


# ---------------------------------------------------------------------------
# path safety
# ---------------------------------------------------------------------------

def test_a_file_inside_an_allowed_root_loads(roots):
    _, allowed = roots
    f = allowed / "report.csv"
    f.write_bytes(b"a,b\n1,2\n")

    content, filename, ctype = srv._load_local_file(str(f))

    assert content == b"a,b\n1,2\n"
    assert filename == "report.csv"
    assert ctype == "text/csv"


def test_a_file_outside_every_allowed_root_is_refused(roots):
    tmp, _ = roots
    stray = tmp / "elsewhere" / "notes.txt"
    stray.write_bytes(b"x")

    with pytest.raises(ValueError, match="outside the allowed upload roots"):
        srv._load_local_file(str(stray))


def test_traversal_out_of_an_allowed_root_is_refused(roots):
    tmp, allowed = roots
    (tmp / "elsewhere" / "secret.txt").write_bytes(b"x")

    with pytest.raises(ValueError, match="outside the allowed upload roots"):
        srv._load_local_file(str(allowed / ".." / "elsewhere" / "secret.txt"))


def test_a_symlink_escaping_an_allowed_root_is_refused(roots):
    """The check resolves before comparing, so a link cannot smuggle a path out."""
    tmp, allowed = roots
    target = tmp / "elsewhere" / "secret.txt"
    target.write_bytes(b"x")
    link = allowed / "innocent.txt"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="outside the allowed upload roots"):
        srv._load_local_file(str(link))


@pytest.mark.parametrize(
    "name",
    [".env", "shared.env", "runner.env", "id_ed25519", "server.key",
     "cert.pem", "credentials.json", ".netrc"],
)
def test_credential_shaped_files_are_refused_even_inside_an_allowed_root(roots, name):
    """Defence in depth: the roots are meant to hold artifacts, but an agent
    globbing a directory must not be one typo away from posting secrets."""
    _, allowed = roots
    f = allowed / name
    f.write_bytes(b"SECRET=1")

    with pytest.raises(ValueError, match="looks like a credential"):
        srv._load_local_file(str(f))


def test_a_missing_file_is_refused(roots):
    _, allowed = roots
    with pytest.raises(ValueError, match="not a readable file"):
        srv._load_local_file(str(allowed / "nope.txt"))


def test_a_directory_is_refused(roots):
    _, allowed = roots
    (allowed / "subdir").mkdir()
    with pytest.raises(ValueError, match="not a readable file"):
        srv._load_local_file(str(allowed / "subdir"))


# ---------------------------------------------------------------------------
# the core rule: no conversion without consent
# ---------------------------------------------------------------------------

def test_a_small_image_is_never_touched_even_in_auto(monkeypatch):
    """THE REGRESSION. A 1280x1280 product photo is not 'too big to send', so
    there is no reason to re-encode it — in any mode."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", str(8 * 1024 * 1024))
    original = _png((1280, 1280))

    for mode in ("ask", "auto", "never"):
        prepared, pending = srv._prepare_one(original, "photo.png", "image/png", mode)
        assert pending is None, f"{mode} wanted consent for a small file"
        assert prepared.content == original, f"{mode} altered a small file"
        assert prepared.filename == "photo.png"


def test_an_oversized_image_asks_instead_of_converting(monkeypatch):
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    original = _big_jpeg()

    prepared, pending = srv._prepare_one(original, "huge.jpg", "image/jpeg", "ask")

    assert prepared is None                    # nothing is uploaded yet
    assert pending is not None
    assert pending.filename == "huge.jpg"
    assert pending.size_bytes == len(original)


def test_the_consent_message_says_what_it_wants_and_promises_the_original():
    msg = srv._consent_message([srv._Oversized("huge.jpg", 12 * 1024 * 1024)])

    assert "huge.jpg" in msg
    assert "compress" in msg.lower()
    assert "original" in msg.lower()           # the reassurance Tim asked for


def test_consent_names_every_file_when_several_are_oversized():
    msg = srv._consent_message([
        srv._Oversized("one.jpg", 9 * 1024 * 1024),
        srv._Oversized("two.png", 11 * 1024 * 1024),
    ])
    assert "one.jpg" in msg and "two.png" in msg


def test_auto_compresses_an_oversized_image(monkeypatch):
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    original = _big_jpeg()

    prepared, pending = srv._prepare_one(original, "huge.jpg", "image/jpeg", "auto")

    assert pending is None
    assert len(prepared.content) < len(original)


def test_never_sends_an_oversized_image_untouched(monkeypatch):
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    original = _big_jpeg()

    prepared, pending = srv._prepare_one(original, "huge.jpg", "image/jpeg", "never")

    assert pending is None
    assert prepared.content == original


def test_an_oversized_non_image_is_sent_as_is_not_offered_for_compression(monkeypatch):
    """There is nothing to compress in a CSV, so asking would be a dead end."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    blob = b"x" * 4096

    prepared, pending = srv._prepare_one(blob, "big.csv", "text/csv", "ask")

    assert pending is None
    assert prepared.content == blob


def test_an_unknown_compress_mode_is_rejected():
    with pytest.raises(ValueError, match="compress must be"):
        srv._prepare_one(b"x", "a.txt", "text/plain", "sometimes")


# ---------------------------------------------------------------------------
# transparency
# ---------------------------------------------------------------------------

def test_compressing_a_transparent_image_keeps_its_alpha(monkeypatch):
    """`convert("RGB").save(JPEG)` silently flattened transparency — exactly the
    thing the graphic-designer's specs_image work must not lose."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    original = _png((3000, 3000), alpha=True)

    prepared, pending = srv._prepare_one(original, "badge.png", "image/png", "auto")

    assert pending is None
    out = Image.open(io.BytesIO(prepared.content))
    assert out.mode in ("RGBA", "LA", "P"), f"alpha lost, got {out.mode}"
    assert out.has_transparency_data
    assert prepared.filename.endswith(".png")   # never renamed to .jpg


def test_compressing_an_opaque_image_may_use_jpeg(monkeypatch):
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    prepared, _ = srv._prepare_one(_big_jpeg(), "shot.jpg", "image/jpeg", "auto")
    assert Image.open(io.BytesIO(prepared.content)).mode == "RGB"


def test_compression_that_would_not_shrink_leaves_the_file_alone(monkeypatch):
    """Re-encoding a tiny-but-noisy image can make it bigger. Keep the original."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1")
    original = _png((8, 8))

    prepared, _ = srv._prepare_one(original, "tiny.png", "image/png", "auto")

    assert len(prepared.content) <= len(original)


# ---------------------------------------------------------------------------
# source resolution
# ---------------------------------------------------------------------------

def test_at_least_one_source_is_required():
    with pytest.raises(ValueError, match="file_urls or file_paths"):
        srv._validate_sources(None, None)


def test_urls_and_paths_may_be_combined():
    srv._validate_sources(["https://example.com/a.png"], ["/tmp/b.png"])


# ---------------------------------------------------------------------------
# the tool end to end
# ---------------------------------------------------------------------------

import asyncio
from unittest.mock import MagicMock, patch


def _tool():
    from slack_bot_server.server import create_mcp_server
    return asyncio.run(create_mcp_server().get_tool("slack_upload_files")).fn


@pytest.fixture()
def slack():
    """Mocked Slack client + httpx, wired so uploads can be observed."""
    client = MagicMock()
    client.files_getUploadURLExternal.return_value = {
        "upload_url": "https://files.slack.test/put", "file_id": "F1"
    }
    client.files_completeUploadExternal.return_value = {
        "files": [{"id": "F1", "name": "x", "permalink": "https://slack/x"}]
    }
    http = MagicMock()
    http.__enter__.return_value = http
    http.post.return_value = MagicMock(raise_for_status=lambda: None)

    with patch("slack_bot_server.server._client", return_value=client), \
         patch("slack_bot_server.server.httpx.Client", return_value=http):
        yield client, http


def test_a_local_artifact_goes_from_disk_to_slack(roots, slack, monkeypatch):
    """The whole point: no relay, no public URL, no intermediate storage."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", str(8 * 1024 * 1024))
    client, http = slack
    _, allowed = roots
    art = allowed / "rigotti-1280.png"
    art.write_bytes(_png((1280, 1280)))

    result = _tool()(channel_id="C123", file_paths=[str(art)])

    assert result["status"] == "uploaded"
    http.get.assert_not_called()                       # nothing was fetched over HTTP
    sent = client.files_getUploadURLExternal.call_args.kwargs
    assert sent["filename"] == "rigotti-1280.png"
    assert sent["length"] == art.stat().st_size        # byte-exact, unconverted
    assert http.post.call_args.kwargs["content"] == art.read_bytes()


def test_needing_consent_uploads_absolutely_nothing(roots, slack, monkeypatch):
    """The safety property. An 'are you sure?' that has already uploaded the
    file is not a question."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    client, http = slack
    _, allowed = roots
    big = allowed / "huge.jpg"
    big.write_bytes(_big_jpeg())

    result = _tool()(channel_id="C123", file_paths=[str(big)])

    assert result["status"] == "needs_consent"
    assert "huge.jpg" in result["message"]
    assert "original" in result["message"].lower()
    client.files_getUploadURLExternal.assert_not_called()
    client.files_completeUploadExternal.assert_not_called()
    http.post.assert_not_called()


def test_consent_is_all_or_nothing_across_a_batch(roots, slack, monkeypatch):
    """One delivery should not arrive split across two messages minutes apart."""
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    client, _ = slack
    _, allowed = roots
    (allowed / "small.png").write_bytes(_png((16, 16)))
    (allowed / "huge.jpg").write_bytes(_big_jpeg())

    result = _tool()(
        channel_id="C123",
        file_paths=[str(allowed / "small.png"), str(allowed / "huge.jpg")],
    )

    assert result["status"] == "needs_consent"
    client.files_getUploadURLExternal.assert_not_called()   # the small one waits too


def test_consent_granted_then_uploads(roots, slack, monkeypatch):
    monkeypatch.setenv("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", "1024")
    client, _ = slack
    _, allowed = roots
    big = allowed / "huge.jpg"
    big.write_bytes(_big_jpeg())

    result = _tool()(channel_id="C123", file_paths=[str(big)], compress="auto")

    assert result["status"] == "uploaded"
    assert client.files_getUploadURLExternal.call_args.kwargs["length"] < big.stat().st_size


def test_a_refused_path_uploads_nothing(roots, slack):
    tmp, _ = roots
    stray = tmp / "elsewhere" / "secret.txt"
    stray.write_bytes(b"x")
    client, _ = slack

    with pytest.raises(ValueError, match="outside the allowed upload roots"):
        _tool()(channel_id="C123", file_paths=[str(stray)])
    client.files_completeUploadExternal.assert_not_called()


def test_calling_with_no_sources_is_an_error(slack):
    with pytest.raises(ValueError, match="file_urls or file_paths"):
        _tool()(channel_id="C123")
