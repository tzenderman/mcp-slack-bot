"""Self-hosted Slack bot MCP server.

A small, bot-token Slack MCP server exposing the handful of tools an AI agent needs
to operate in Slack: post messages (optionally under a custom display name), upload
files that never expire, read threads and DMs, and resolve users. Built on the
official `slack_sdk`, which handles the awkward parts (the files_upload_v2
external-upload flow, retries, pagination).

Example uses: an agent DMs a teammate a photo consult and reads the reply; an
assistant DMs a user status updates and polls for replies.
"""

import io
import mimetypes
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

import httpx
from fastmcp import FastMCP
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError


def _client() -> WebClient:
    """Build a Slack WebClient from the SLACK_BOT_TOKEN env var."""
    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        raise RuntimeError("SLACK_BOT_TOKEN is not set")
    # 120s (vs the 30s default) so multi-MB file uploads don't time out.
    return WebClient(token=token, timeout=120)


def _resolve_channel(client: WebClient, channel_id: str) -> str:
    """Resolve a user ID (U…) to its DM channel ID (D…); pass others through.

    Returns the concrete channel ID, which the read tools require.
    """
    if channel_id.startswith("U"):
        resp = client.conversations_open(users=channel_id)
        return resp["channel"]["id"]
    return channel_id


def _user_summary(u: dict) -> dict:
    prof = u.get("profile", {}) or {}
    return {
        "id": u.get("id"),
        "name": u.get("name"),
        "real_name": u.get("real_name") or prof.get("real_name"),
        "display_name": prof.get("display_name"),
        "email": prof.get("email"),
    }


def _message_summary(m: dict) -> dict:
    return {
        "user": m.get("user"),
        "bot_id": m.get("bot_id"),
        "username": m.get("username"),
        "text": m.get("text", ""),
        "ts": m.get("ts"),
    }


_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff")
_MAX_EDGE = 2048


def _compress_threshold() -> int:
    """Size above which a file is treated as awkward to send (default 8 MB).

    Below this, a file is passed through byte-exact. The old behaviour
    recompressed *any* image whenever the result happened to be smaller, which
    silently re-encoded artifacts nobody wanted touched — a 204 KB product photo
    came back as a different JPEG, and transparent PNGs came back opaque.
    """
    return int(os.environ.get("SLACK_UPLOAD_COMPRESS_THRESHOLD_BYTES", 8 * 1024 * 1024))


def _is_image(filename: str, content_type: str) -> bool:
    return (content_type or "").startswith("image/") or filename.lower().endswith(_IMAGE_EXTS)


@dataclass
class _Prepared:
    """A file resolved and ready to hand to Slack."""
    content: bytes
    filename: str
    content_type: str


@dataclass
class _Oversized:
    """A file too big to send comfortably, awaiting a human's yes to compress."""
    filename: str
    size_bytes: int


def _compress_image(content: bytes, filename: str) -> tuple[bytes, str]:
    """Shrink an image: long edge -> _MAX_EDGE, then re-encode.

    Transparency is preserved — an image with an alpha channel re-encodes as PNG,
    never JPEG. The previous `convert("RGB")` flattened alpha silently, which is
    exactly wrong for the transparent product assets the design work produces.

    Returns the original unchanged if PIL can't open it (e.g. HEIC without a
    plugin) or if re-encoding wouldn't actually save anything.
    """
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(content))
        img.thumbnail((_MAX_EDGE, _MAX_EDGE))
        out = io.BytesIO()
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img.save(out, format="PNG", optimize=True)
            new_name = re.sub(r"\.[^.]+$", "", filename) + ".png"
        else:
            img.convert("RGB").save(out, format="JPEG", quality=85, optimize=True)
            new_name = re.sub(r"\.[^.]+$", "", filename) + ".jpg"
        data = out.getvalue()
        if len(data) < len(content):
            return data, new_name
    except Exception:
        pass
    return content, filename


def _prepare_one(
    content: bytes, filename: str, content_type: str, compress: str
) -> tuple[Optional[_Prepared], Optional[_Oversized]]:
    """Decide what happens to one file. Returns (prepared, oversized) — exactly
    one is non-None.

    Nothing under the threshold is ever altered. Over it, an image is either
    offered up for consent ("ask", the default), compressed outright ("auto",
    for unattended flows like the technician photo consults), or sent as-is
    ("never"). A non-image is always sent as-is: there is nothing to compress,
    so asking would be a dead end.
    """
    if compress not in ("ask", "auto", "never"):
        raise ValueError(f"compress must be 'ask', 'auto' or 'never' — got {compress!r}")

    oversized = len(content) > _compress_threshold()
    if not oversized or not _is_image(filename, content_type) or compress == "never":
        return _Prepared(content, filename, content_type), None

    if compress == "ask":
        return None, _Oversized(filename, len(content))

    data, new_name = _compress_image(content, filename)
    return _Prepared(data, new_name, content_type), None


def _consent_message(oversized: list["_Oversized"]) -> str:
    """The line the agent relays to the human before anything is re-encoded."""
    names = ", ".join(f"{o.filename} ({o.size_bytes / (1024 * 1024):.1f} MB)" for o in oversized)
    plural = "these files are" if len(oversized) > 1 else "this file is"
    them = "them" if len(oversized) > 1 else "it"
    return (
        f"{names} — {plural} a bit too big for sending. "
        f"Can I compress {them} just for this message? "
        f"I'll still keep the original for later."
    )


_CREDENTIAL_NAMES = {".env", ".netrc", ".npmrc", ".pgpass", "credentials"}
_CREDENTIAL_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
_CREDENTIAL_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_CREDENTIAL_SUBSTRINGS = ("secret", "credential", "passwd", "password")


def _looks_like_a_credential(name: str) -> bool:
    low = name.lower()
    return (
        low in _CREDENTIAL_NAMES
        or low.endswith(_CREDENTIAL_SUFFIXES)
        or low.startswith(_CREDENTIAL_PREFIXES)
        or any(s in low for s in _CREDENTIAL_SUBSTRINGS)
    )


def _allowed_roots() -> list[Path]:
    """Directories a local upload may read from.

    Accepting `file_paths` turns this tool into "read a file and post it to
    Slack", so it is confined to where agents put artifacts. Override with
    SLACK_UPLOAD_ALLOWED_ROOTS (os.pathsep-separated).
    """
    raw = os.environ.get("SLACK_UPLOAD_ALLOWED_ROOTS", "")
    if raw:
        return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p]
    roots = [Path(tempfile.gettempdir()).resolve()]
    workspace = os.environ.get("WORKSPACE_ROOT")
    if workspace:
        team = Path(workspace).expanduser() / "team"
        roots += [(team / "runtime").resolve(), (team / "agents").resolve()]
    return roots


def _load_local_file(path: str) -> tuple[bytes, str, str]:
    """Read a local file for upload, refusing anything out of bounds.

    Resolves symlinks *before* the containment check, so a link inside an
    allowed root cannot smuggle out a path from outside it.
    """
    resolved = Path(path).expanduser().resolve()
    roots = _allowed_roots()
    if not any(resolved == r or r in resolved.parents for r in roots):
        raise ValueError(
            f"{path!r} is outside the allowed upload roots "
            f"({', '.join(str(r) for r in roots)})"
        )
    if _looks_like_a_credential(resolved.name):
        raise ValueError(f"{resolved.name!r} looks like a credential file — refusing to upload it")
    if not resolved.is_file():
        raise ValueError(f"{path!r} is not a readable file")

    content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    return resolved.read_bytes(), resolved.name, content_type


def _validate_sources(
    file_urls: Optional[list[str]], file_paths: Optional[list[str]]
) -> None:
    if not file_urls and not file_paths:
        raise ValueError("Provide at least one of file_urls or file_paths")


def _filename_from(url: str, resp: httpx.Response, index: int) -> str:
    """Derive a sensible filename for a downloaded file.

    Prefer the Content-Disposition filename, then the URL path basename, then a
    fallback with an extension guessed from the content type.
    """
    cd = resp.headers.get("content-disposition", "")
    # Prefer RFC 5987 filename*=UTF-8''..., then a plain quoted/bare filename=...,
    # taking only the token up to the next ';' or '"' (not the rest of the header).
    m = re.search(r"filename\*=(?:[\w-]+'[^']*')?([^;]+)", cd) or re.search(
        r'filename="?([^";]+)', cd
    )
    if m:
        name = unquote(m.group(1)).strip().strip('"')
        if name:
            return name
    base = os.path.basename(unquote(urlparse(url).path))
    if base and "." in base:
        return base
    ctype = resp.headers.get("content-type", "").split(";")[0].strip()
    ext = mimetypes.guess_extension(ctype) or ""
    if ext == ".jpe":
        ext = ".jpg"
    return f"{base or f'upload_{index}'}{ext}"


def create_mcp_server() -> FastMCP:
    """Create and configure the Slack bot FastMCP server."""
    mcp = FastMCP(
        name="Slack Bot MCP Server",
        instructions=(
            "Bot-token Slack actions for Jean Paul agents. Post messages as the bot "
            "(optionally overriding the display name per message), upload files that "
            "never expire, read threads and DMs, and resolve users by name or email. "
            "Anywhere a channel_id is accepted you may pass a user ID (U…) instead and "
            "it auto-resolves to that user's DM channel. Message text uses Slack mrkdwn "
            "(*bold*, _italic_, <url|label>), NOT standard markdown."
        ),
    )

    @mcp.tool()
    def slack_send_message(
        channel_id: str,
        text: str,
        thread_ts: Optional[str] = None,
        username: Optional[str] = None,
        icon_emoji: Optional[str] = None,
    ) -> dict:
        """Post a message to a channel or DM as the bot.

        Args:
            channel_id: Channel ID (C…), DM channel ID (D…), or a user ID (U…) to
                auto-resolve to that user's DM.
            text: Message text. Slack mrkdwn is supported (*bold*, _italic_,
                <url|label>). This is NOT standard markdown — use <url|label> for
                links, not [label](url).
            thread_ts: Optional parent message ts to reply inside a thread.
            username: Optional per-message display-name override (needs the
                chat:write.customize scope), e.g. "JP Support Agent".
            icon_emoji: Optional per-message icon override, e.g. ":wrench:".

        Returns the resolved channel ID and the posted message ts. Save both; the
        ts is needed to read replies later.
        """
        client = _client()
        channel = _resolve_channel(client, channel_id)
        kwargs = {"channel": channel, "text": text}
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        if username:
            kwargs["username"] = username
        if icon_emoji:
            kwargs["icon_emoji"] = icon_emoji
        resp = client.chat_postMessage(**kwargs)
        return {"channel": resp["channel"], "ts": resp["ts"]}

    @mcp.tool()
    def slack_upload_files(
        channel_id: str,
        file_urls: Optional[list[str]] = None,
        file_paths: Optional[list[str]] = None,
        thread_ts: Optional[str] = None,
        initial_comment: Optional[str] = None,
        compress: str = "ask",
    ) -> dict:
        """Upload files to Slack as real files, from URLs and/or local paths.

        Unlike posting URL links (which 403 once the source signed URL expires),
        files uploaded here are hosted by Slack and never expire.

        Use `file_paths` for an artifact you produced on this machine — it goes
        straight from disk to Slack, with no public URL or intermediate storage.

        Files are uploaded byte-exact. Nothing is ever re-encoded behind the
        user's back: if a file is too big to send comfortably, this returns
        `status="needs_consent"` and uploads NOTHING. Relay the returned
        `message` to the user; if they agree, call again with compress="auto".

        Args:
            channel_id: Channel/DM ID, or a user ID (U…) to upload into that DM.
            file_urls: Source URLs to download and re-upload.
            file_paths: Local file paths to upload. Restricted to the agent
                artifact roots and screened for credential-shaped filenames.
            thread_ts: Optional parent message ts to attach the files in a thread.
            initial_comment: Optional message posted alongside the files.
            compress: "ask" (default — never converts, asks first), "auto"
                (compress oversized images without asking; for unattended flows
                such as the technician photo consults), or "never" (always send
                as-is). Transparency is preserved in every mode.

        Returns either
            {"status": "uploaded", "channel": ..., "files": [...]}
        or
            {"status": "needs_consent", "message": ..., "files": [...]}
        """
        _validate_sources(file_urls, file_paths)
        client = _client()
        channel = _resolve_channel(client, channel_id)

        # Generous write timeout: multi-MB uploads on slow links need it, and the
        # byte transfer goes through httpx so it doesn't hit slack_sdk's urllib path.
        timeout = httpx.Timeout(connect=15.0, read=60.0, write=300.0, pool=15.0)
        prepared: list[_Prepared] = []
        pending: list[_Oversized] = []

        with httpx.Client(follow_redirects=True, timeout=timeout) as http:
            for i, url in enumerate(file_urls or []):
                r = http.get(url)
                r.raise_for_status()
                ok, big = _prepare_one(
                    r.content,
                    _filename_from(url, r, i),
                    r.headers.get("content-type", "").split(";")[0].strip(),
                    compress,
                )
                (prepared if ok else pending).append(ok or big)

            for path in file_paths or []:
                content, filename, ctype = _load_local_file(path)
                ok, big = _prepare_one(content, filename, ctype, compress)
                (prepared if ok else pending).append(ok or big)

            # All-or-nothing: uploading half now and half after the user answers
            # would scatter one delivery across two messages.
            if pending:
                return {
                    "status": "needs_consent",
                    "message": _consent_message(pending),
                    "files": [
                        {"name": o.filename, "size_bytes": o.size_bytes} for o in pending
                    ],
                }

            # Three-step external upload, done explicitly so the byte transfer goes
            # through httpx rather than slack_sdk's urllib uploader, which stalls and
            # times out on multi-MB files (real customer phone photos are 3-12 MB).
            completed = []
            for item in prepared:
                reserve = client.files_getUploadURLExternal(
                    filename=item.filename, length=len(item.content)
                )
                put = http.post(reserve["upload_url"], content=item.content)
                put.raise_for_status()
                completed.append({"id": reserve["file_id"], "title": item.filename})

        resp = client.files_completeUploadExternal(
            files=completed,
            channel_id=channel,
            initial_comment=initial_comment,
            thread_ts=thread_ts,
        )

        files = resp.get("files") or []
        return {
            "status": "uploaded",
            "channel": channel,
            "files": [
                {"id": f.get("id"), "name": f.get("name"), "permalink": f.get("permalink")}
                for f in files
            ],
        }

    @mcp.tool()
    def slack_read_thread(channel_id: str, thread_ts: str) -> list[dict]:
        """Read every message in a thread (the parent and all replies).

        Args:
            channel_id: The channel/DM ID where the thread lives (D… for DMs).
            thread_ts: The ts of the thread's parent message.

        Returns a list of messages, each with user, bot_id, username, text, ts.
        Find a reply by filtering for the expected user and a ts greater than when
        you posted.
        """
        client = _client()
        messages: list[dict] = []
        cursor = None
        while True:
            resp = client.conversations_replies(
                channel=channel_id, ts=thread_ts, cursor=cursor, limit=200
            )
            messages.extend(_message_summary(m) for m in resp.get("messages", []))
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return messages

    @mcp.tool()
    def slack_read_dm(
        channel_id: str,
        oldest: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict]:
        """Read recent messages from a DM (or any conversation), newest first.

        Use this for the personal assistant to poll Tim's DMs for new requests, or
        to read recent channel history.

        Args:
            channel_id: DM channel ID (D…), channel ID (C…), or a user ID (U…) to
                resolve to that user's DM.
            oldest: Optional Unix ts; only return messages after this time.
            limit: Max messages to return (default 50).

        Returns a list of messages with user, bot_id, username, text, ts.
        """
        client = _client()
        channel = _resolve_channel(client, channel_id)
        kwargs = {"channel": channel, "limit": limit}
        if oldest:
            kwargs["oldest"] = oldest
        resp = client.conversations_history(**kwargs)
        return [_message_summary(m) for m in resp.get("messages", [])]

    @mcp.tool()
    def slack_read_channel(
        channel_id: str,
        oldest: Optional[str] = None,
        latest: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict]:
        """Read a channel's message history, newest first — for deeper recall.

        Use this when you need MORE of a channel's discussion than the recent
        window you were seeded with — e.g. "the thing we talked about 5 days ago".
        Pass ``oldest`` (and optionally ``latest``) as Unix timestamps to page back
        in time; raise ``limit`` to pull more at once.

        Args:
            channel_id: Channel ID (C…), DM channel ID (D…), or a user ID (U…) to
                resolve to that user's DM.
            oldest: Optional Unix ts; only return messages at/after this time.
            latest: Optional Unix ts; only return messages at/before this time.
            limit: Max messages to return (default 100).

        Returns a list of messages (newest first) with user, bot_id, username,
        text, ts.
        """
        client = _client()
        channel = _resolve_channel(client, channel_id)
        kwargs = {"channel": channel, "limit": limit}
        if oldest:
            kwargs["oldest"] = oldest
        if latest:
            kwargs["latest"] = latest
        resp = client.conversations_history(**kwargs)
        return [_message_summary(m) for m in resp.get("messages", [])]

    @mcp.tool()
    def slack_search_users(query: str) -> list[dict]:
        """Find Slack users by email or name.

        If the query is an email it resolves directly via users.lookupByEmail.
        Otherwise it scans the workspace user list and matches the query
        (case-insensitive) against username, real name, and display name.

        Args:
            query: An email address, or a name / substring to match.

        Returns matches with id, name, real_name, display_name, email.
        """
        client = _client()
        if "@" in query:
            try:
                return [_user_summary(client.users_lookupByEmail(email=query)["user"])]
            except SlackApiError:
                return []

        q = query.lower()
        matches: list[dict] = []
        cursor = None
        while True:
            resp = client.users_list(cursor=cursor, limit=200)
            for u in resp.get("members", []):
                if u.get("deleted") or u.get("is_bot"):
                    continue
                prof = u.get("profile", {}) or {}
                haystack = " ".join(
                    filter(
                        None,
                        [
                            u.get("name"),
                            u.get("real_name"),
                            prof.get("real_name"),
                            prof.get("display_name"),
                        ],
                    )
                ).lower()
                if q in haystack:
                    matches.append(_user_summary(u))
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return matches

    return mcp
