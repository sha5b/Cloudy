# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Gmail + Google Calendar REST client.

Returns the same normalized dict shapes as the Microsoft GraphClient so the
Mail/Calendar views are provider-agnostic:

  message: {id, subject, from, received, preview, is_read}
  event:   {id, subject, start, end, location, all_day}

Tokens are supplied lazily by ``token_provider(scopes)`` (see
core.auth.google_oauth).
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from gettext import gettext as _
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

from ...core.auth.google_oauth import (
    SCOPES_BASE,
    SCOPES_CALENDAR,
    SCOPES_CHAT,
    SCOPES_MAIL,
    USERINFO,
)
from ...core.mailtools import parse_list_unsubscribe
from .google_people import GooglePeopleMixin
from .google_settings import GoogleSettingsMixin

GMAIL = "https://gmail.googleapis.com/gmail/v1"
# Media-upload twin of GMAIL: big messages (attachments over a few MB) are
# sent/drafted as message/rfc822 uploads instead of a JSON ``raw`` field.
GMAIL_UPLOAD = "https://gmail.googleapis.com/upload/gmail/v1"
CALENDAR = "https://www.googleapis.com/calendar/v3"
PEOPLE = "https://people.googleapis.com/v1"
CHAT = "https://chat.googleapis.com/v1"


# Google Calendar descriptions are plain text OR (when edited in the web UI)
# an HTML fragment. A real tag — ``<b>``, ``</a>``, ``<br/>``, ``<a href=…>`` —
# marks HTML; a bare "<" / ">" in prose ("x < y > z", "<- see") does not.
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^<>]*)?/?>")


def _looks_html(text: str) -> bool:
    return bool(_HTML_TAG_RE.search(text or ""))


def _text_to_html(text: str) -> str:
    """Plain composer text as an HTML fragment (newlines kept)."""
    return html.escape(text or "").replace("\n", "<br>")


def _reply_recipients(hdrs: dict, me: str, reply_all: bool):
    """``(to, cc)`` for a reply to a message with headers ``hdrs`` (lower-case
    keys), excluding ``me`` and deduping.

    The reply goes to ``Reply-To`` when set (mailing lists, no-reply senders),
    else ``From``. Replying to your OWN message (from Sent) goes to its
    original recipients instead — dropping yourself used to leave To empty and
    Gmail rejected the send. Reply-all adds the original To (To) and Cc (Cc)."""
    from email.utils import formataddr, getaddresses

    me = (me or "").lower()
    sender = [a for _n, a in getaddresses([hdrs.get("from", "")]) if a]
    from_me = bool(me) and any(a.lower() == me for a in sender)
    if from_me:
        primary = ["to"]
    else:
        primary = ["reply-to"] if hdrs.get("reply-to") else ["from"]
    if reply_all:
        primary = [*primary, "to"] if not from_me else primary
    seen = {me}
    to, cc = [], []
    for bucket, headers in ((to, primary), (cc, ["cc"] if reply_all else [])):
        for header in headers:
            for name, addr in getaddresses([hdrs.get(header, "")]):
                if addr and addr.lower() not in seen:
                    seen.add(addr.lower())
                    bucket.append(formataddr((name, addr)))
    return to, cc


class GoogleError(Exception):
    """A Google API failure. ``status`` carries the HTTP status code when the
    failure came from an HTTP response (0 otherwise, e.g. missing token), so
    callers can cheaply tell a per-item 404 from an auth/scope failure."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _local_zone():
    """The system's local IANA zone (DST-correct per instant), falling back to
    the current fixed offset when the key can't be resolved. Same detection as
    graph_calendar/eds_publish: the /etc/localtime symlink into zoneinfo."""
    key = os.environ.get("TZ", "")
    if "/" not in key:
        try:
            target = os.path.realpath("/etc/localtime")
            if "/zoneinfo/" in target:
                key = target.split("/zoneinfo/", 1)[1]
        except OSError:
            key = ""
    if "/" in key:
        try:
            return ZoneInfo(key)
        except Exception:  # noqa: BLE001 - unknown/broken key
            pass
    return datetime.now().astimezone().tzinfo


def _iso_local_naive(iso: str) -> str:
    """A UTC/offset ``dateTime`` as a naive LOCAL ISO string — the convention
    the Graph path produces (the app renders naive times as local wall-clock),
    so display, sorting and "Live now" agree across providers. Unparsable
    input is returned unchanged; naive input is formatted uniformly."""
    try:
        dt = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return iso or ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(_local_zone()).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _attendee_slot(a) -> dict | None:
    """One attendee entry — ``"a@b.c"`` (→ required) or ``{"email": …,
    "type": required|optional}`` — as Google's attendee JSON (``optional``
    bool), or ``None`` for an empty entry. Keeps an attendee's original
    type through an edit instead of clobbering everyone to required."""
    email, typ = a, "required"
    if isinstance(a, dict):
        email, typ = a.get("email", ""), a.get("type") or "required"
    return {"email": email, "optional": typ == "optional"} if email else None


def _decode_b64url(data: str, charset: str = "") -> str:
    """base64url → text. ``body.data`` holds the part's bytes in its ORIGINAL
    charset — decoding everything as UTF-8 turned ISO-8859-1 / windows-1252
    mail into mojibake, so honour the part's declared charset."""
    padded = data + "=" * (-len(data) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except Exception:  # noqa: BLE001
        return ""
    for cs in (charset, "utf-8"):
        if not cs:
            continue
        try:
            return raw.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _part_charset(payload: dict) -> str:
    """The charset= parameter of a part's Content-Type header, if declared."""
    for h in payload.get("headers", []) or []:
        if (h.get("name") or "").lower() != "content-type":
            continue
        m = re.search(r"charset\s*=\s*\"?([\w.:-]+)", h.get("value") or "",
                      re.IGNORECASE)
        return m.group(1) if m else ""
    return ""


def _extract_rich(payload: dict) -> tuple[str, bool]:
    """Walk a Gmail payload, preferring text/html. Returns (content, is_html).

    The reader renders HTML, so we surface the richest body we can find and
    fall back to text/plain only when there's no HTML alternative.
    """
    mime = payload.get("mimeType", "")
    data = payload.get("body", {}).get("data")
    if mime == "text/html" and data:
        return _decode_b64url(data, _part_charset(payload)), True
    if mime == "text/plain" and data:
        return _decode_b64url(data, _part_charset(payload)), False

    html_part = ""
    text_part = ""
    for part in payload.get("parts", []):
        content, is_html = _extract_rich(part)
        if not content:
            continue
        if is_html and not html_part:
            html_part = content
        elif not is_html and not text_part:
            text_part = content
    if html_part:
        return html_part, True
    return text_part, False


class GoogleClient(GooglePeopleMixin, GoogleSettingsMixin):
    def __init__(self, token_provider: Callable[[Sequence[str]], str | None]):
        self._token_provider = token_provider

    def _get(self, url: str, scopes: Sequence[str]) -> dict:
        token = self._token_provider(scopes)
        if not token:
            raise GoogleError("not signed in (no token for the requested scopes)")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raise GoogleError(f"Google {exc.code}: {exc.read().decode(errors='replace')}",
                              status=exc.code) from exc

    def _post(self, url: str, body: dict | None, scopes: Sequence[str]) -> dict:
        token = self._token_provider(scopes)
        if not token:
            raise GoogleError("not signed in (no token for the requested scopes)")
        data = json.dumps(body).encode() if body is not None else b""
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise GoogleError(f"Google {exc.code}: {exc.read().decode(errors='replace')}",
                              status=exc.code) from exc

    def _patch(self, url: str, body: dict, scopes: Sequence[str]) -> dict:
        token = self._token_provider(scopes)
        if not token:
            raise GoogleError("not signed in (no token for the requested scopes)")
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="PATCH",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise GoogleError(f"Google {exc.code}: {exc.read().decode(errors='replace')}",
                              status=exc.code) from exc

    def _put(self, url: str, body: dict, scopes: Sequence[str]) -> dict:
        token = self._token_provider(scopes)
        if not token:
            raise GoogleError("not signed in (no token for the requested scopes)")
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="PUT",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise GoogleError(f"Google {exc.code}: {exc.read().decode(errors='replace')}",
                              status=exc.code) from exc

    def _delete(self, url: str, scopes: Sequence[str]) -> None:
        token = self._token_provider(scopes)
        if not token:
            raise GoogleError("not signed in (no token for the requested scopes)")
        req = urllib.request.Request(
            url, method="DELETE", headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=30):
                return
        except urllib.error.HTTPError as exc:
            raise GoogleError(f"Google {exc.code}: {exc.read().decode(errors='replace')}",
                              status=exc.code) from exc

    # -- Mail (Gmail) -----------------------------------------------------
    # Friendly names + display order for Gmail's system labels; user-created
    # labels follow, alphabetically.
    _SYSTEM_LABELS = [
        ("INBOX", "Inbox"), ("STARRED", "Starred"), ("IMPORTANT", "Important"),
        ("SENT", "Sent"), ("DRAFT", "Drafts"), ("SPAM", "Spam"), ("TRASH", "Trash"),
    ]
    # System labels → the provider-neutral well-known names the Mail view
    # keys on (Graph's folder aliases): Drafts reopen into the composer,
    # Trash/Spam offer Restore, system folders can't be renamed/deleted.
    _WELL_KNOWN = {"INBOX": "inbox", "DRAFT": "drafts", "SENT": "sentitems",
                   "TRASH": "deleteditems", "SPAM": "junkemail"}

    def list_folders(self) -> list[dict]:
        """Provider-agnostic folder list: ``[{id, name, unread, well_known}]``
        (Gmail labels).

        Gmail's ``labels.list`` carries no unread counts; the Inbox's comes
        from one extra ``labels.get``. The curated system labels lead, then
        user labels alphabetically — nested ``Parent/Child`` labels shown as
        ``Parent / Child`` like Graph's nested folders.
        """
        data = self._get(f"{GMAIL}/users/me/labels", SCOPES_MAIL)
        by_id = {lab["id"]: lab for lab in data.get("labels", [])}
        out = []
        for lid, name in self._SYSTEM_LABELS:
            if lid in by_id:
                out.append({"id": lid, "name": name, "unread": 0,
                            "well_known": self._WELL_KNOWN.get(lid, ""),
                            "system": True})
        user = sorted(
            (lab for lab in data.get("labels", []) if lab.get("type") == "user"),
            key=lambda lab: lab.get("name", "").lower(),
        )
        for lab in user:
            out.append({"id": lab["id"],
                        "name": (lab.get("name", "") or "").replace("/", " / "),
                        "unread": 0, "well_known": ""})
        if "INBOX" in by_id:
            try:
                out[0]["unread"] = self.inbox_unread()
            except GoogleError:
                pass  # a count is a nicety; the folder list still renders
        return out

    def create_folder(self, name: str, parent_id: str | None = None) -> dict:
        """Create a Gmail label (nested under ``parent_id``'s label via the
        ``Parent/Child`` naming Gmail uses for sub-labels)."""
        full = name
        if parent_id:
            parent = self._get(f"{GMAIL}/users/me/labels/{parent_id}", SCOPES_MAIL)
            full = f"{parent.get('name', '')}/{name}"
        data = self._post(f"{GMAIL}/users/me/labels",
                          {"name": full, "labelListVisibility": "labelShow",
                           "messageListVisibility": "show"}, SCOPES_MAIL)
        return {"id": data.get("id", ""), "name": data.get("name", full)}

    def rename_folder(self, folder_id: str, name: str) -> None:
        """Rename a user label, keeping its parent path (``A/B`` → ``A/name``)."""
        cur = self._get(f"{GMAIL}/users/me/labels/{folder_id}", SCOPES_MAIL)
        parent, _sep, _leaf = (cur.get("name") or "").rpartition("/")
        full = f"{parent}/{name}" if parent else name
        self._patch(f"{GMAIL}/users/me/labels/{folder_id}", {"name": full},
                    SCOPES_MAIL)

    def delete_folder(self, folder_id: str) -> None:
        """Delete a user label (its messages keep their other labels)."""
        self._delete(f"{GMAIL}/users/me/labels/{folder_id}", SCOPES_MAIL)

    def inbox_unread(self) -> int:
        """Unread message count of the Inbox (Gmail's INBOX label carries it)."""
        data = self._get(f"{GMAIL}/users/me/labels/INBOX", SCOPES_MAIL)
        return int(data.get("messagesUnread", 0) or 0)

    def list_messages(self, folder_id: str = "INBOX", *, limit: int = 15) -> list[dict]:
        return self.list_messages_page(folder_id, limit=limit)[0]

    # The Mail view's All / Unread / Flagged / Attachments switch, as Gmail
    # search operators (combinable with any user query).
    _LIST_FILTERS = {"unread": "is:unread", "flagged": "is:starred",
                     "attachments": "has:attachment"}

    def list_messages_page(self, folder_id: str = "INBOX", *, limit: int = 15,
                           page_token: str | None = None, query: str = "",
                           filter_kind: str = "", sort: str = ""):
        """Like :meth:`list_messages` but returns ``(messages, next_token)``.
        ``sort`` is accepted for parity and ignored: the Gmail API only lists
        newest first (the Mail view hides the sort menu for Google).

        ``next_token`` is Gmail's ``nextPageToken`` or ``None``; pass it back as
        ``page_token`` to fetch the following page of older messages. When
        ``query`` is set it is passed as Gmail's ``q=`` (full Gmail search
        syntax), still scoped to ``folder_id`` via ``labelIds``.
        ``filter_kind`` (unread/flagged/attachments) narrows server-side."""
        url = (f"{GMAIL}/users/me/messages"
               f"?labelIds={folder_id}&maxResults={limit}")
        q = " ".join(x for x in (query, self._LIST_FILTERS.get(filter_kind, ""))
                     if x)
        if q:
            url += f"&q={urllib.parse.quote(q)}"
        if folder_id in ("TRASH", "SPAM"):
            # messages.list hides Trash/Spam unless asked to include them.
            url += "&includeSpamTrash=true"
        if page_token:
            url += f"&pageToken={urllib.parse.quote(page_token)}"
        listing = self._get(url, SCOPES_MAIL)
        refs = [r["id"] for r in listing.get("messages", []) if r.get("id")]
        return self._fetch_rows(refs), listing.get("nextPageToken")

    def _fetch_rows(self, refs) -> list[dict]:
        def fetch(mid):
            try:
                return self._get(
                    f"{GMAIL}/users/me/messages/{mid}"
                    f"?format=metadata&metadataHeaders=Subject&metadataHeaders=From",
                    SCOPES_MAIL,
                )
            except GoogleError as exc:
                # A message deleted between messages.list and messages.get
                # 404s — one vanished row must not sink the whole page (same
                # tolerance as an unreachable calendar in list_events).
                # Anything else (auth/scope 401/403, transient 5xx) affects
                # every row alike, so it still propagates.
                if exc.status == 404:
                    return None
                raise

        # Gmail has no batch listing endpoint, so each row is its own GET —
        # fetched in parallel (like the calendar sweep below); serially this
        # was N sequential round-trips per page and one slow response stalled
        # the whole folder.
        out = []
        if refs:
            with ThreadPoolExecutor(max_workers=min(8, len(refs))) as pool:
                out = [self._message_from_json(m)
                       for m in pool.map(fetch, refs) if m is not None]
        return out

    @staticmethod
    def _headers(payload: dict) -> dict:
        """Header name→value map, tolerating malformed entries (a single header
        without name/value must not sink the whole folder render)."""
        out: dict = {}
        for h in payload.get("headers", []) or []:
            name = (h.get("name") or "").lower()
            if name:
                out[name] = h.get("value", "") or ""
        return out

    @staticmethod
    def _received(msg: dict) -> str:
        """internalDate (ms since epoch) as an ISO string, "" when unparsable."""
        try:
            return datetime.fromtimestamp(
                int(msg.get("internalDate") or 0) / 1000, tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ") if msg.get("internalDate") else ""
        except (ValueError, TypeError, OSError, OverflowError):
            return ""

    @classmethod
    def _message_from_json(cls, msg: dict) -> dict:
        payload = msg.get("payload", {}) or {}
        headers = cls._headers(payload)
        received = cls._received(msg)
        labels = msg.get("labelIds", []) or []
        # Gmail's snippet (and occasionally header values) are HTML-escaped
        # ('&amp;', '&#39;', …); decode so plain Gtk.Labels read naturally.
        return {
            "id": msg.get("id", ""),
            "subject": html.unescape(headers.get("subject", "(no subject)")),
            "from": html.unescape(headers.get("from", "")),
            "received": received,
            "preview": html.unescape(msg.get("snippet", "")),
            "is_read": "UNREAD" not in labels,
            "important": "IMPORTANT" in labels,
            "starred": "STARRED" in labels,
            # metadata format still reports the top-level MIME type; a
            # multipart/mixed message is one carrying file attachments.
            "has_attachments": (payload.get("mimeType") or "").lower()
            == "multipart/mixed",
            "label_ids": [lab for lab in labels if lab.startswith("Label_")],
            "conversation_id": msg.get("threadId", "") or "",
        }

    def get_message(self, message_id: str) -> dict:
        data = self._get(f"{GMAIL}/users/me/messages/{message_id}?format=full", SCOPES_MAIL)
        payload = data.get("payload", {})
        headers = self._headers(payload)
        received = self._received(data)
        content, is_html = _extract_rich(payload)
        if not content:
            content, is_html = html.unescape(data.get("snippet", "")), False
        labels = data.get("labelIds", []) or []
        return {
            "id": data.get("id", message_id),
            "subject": html.unescape(headers.get("subject", "(no subject)")),
            "from": html.unescape(headers.get("from", "")),
            "to": html.unescape(headers.get("to", "")),
            "cc": html.unescape(headers.get("cc", "")),
            "bcc": html.unescape(headers.get("bcc", "")),
            "reply_to": html.unescape(headers.get("reply-to", "")),
            "received": received,
            "body": content,
            "body_html": is_html,
            "is_read": "UNREAD" not in labels,
            "starred": "STARRED" in labels,
            "important": "IMPORTANT" in labels,
            "label_ids": [lab for lab in labels if lab.startswith("Label_")],
            "conversation_id": data.get("threadId", "") or "",
            "attachments": self._collect_attachments(payload),
            "inline_images": self._inline_images(message_id, payload, content),
            # RFC 2369/8058 unsubscribe links (the reader's Unsubscribe).
            "unsubscribe": parse_list_unsubscribe(
                headers.get("list-unsubscribe", ""),
                headers.get("list-unsubscribe-post", "")),
        }

    def get_conversation(self, message_id: str, conversation_id: str = "",
                         *, limit: int = 50) -> list[dict]:
        """Every message of the Gmail thread, oldest first, as list rows."""
        if not conversation_id:
            conversation_id = self._get(
                f"{GMAIL}/users/me/messages/{message_id}?format=minimal",
                SCOPES_MAIL).get("threadId", "")
        if not conversation_id:
            return []
        data = self._get(
            f"{GMAIL}/users/me/threads/{conversation_id}"
            f"?format=metadata&metadataHeaders=Subject&metadataHeaders=From",
            SCOPES_MAIL)
        rows = [self._message_from_json(m)
                for m in (data.get("messages") or [])[:limit] if m.get("id")]
        rows.sort(key=lambda r: r.get("received", ""))
        return rows

    def fetch_message_mime(self, message_id: str) -> bytes:
        """The whole message as RFC 822 bytes (``Save as .eml``)."""
        data = self._get(f"{GMAIL}/users/me/messages/{message_id}?format=raw",
                         SCOPES_MAIL)
        raw = data.get("raw", "")
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)) if raw else b""

    def _inline_images(self, message_id: str, payload: dict,
                       content: str) -> list[dict]:
        """Inline parts referenced by ``cid:`` in the HTML body, in the same
        shape the Graph client returns: ``[{content_id, content_type,
        content_bytes(base64)}]``. Without this, Gmail messages with pasted
        images rendered with the images stripped (an image-only mail showed a
        blank page)."""
        if "cid:" not in (content or "").lower():
            return []
        refs: list[tuple] = []  # (cid, attachment_id, content_type)

        def walk(part) -> None:
            body = part.get("body", {}) or {}
            headers = self._headers(part)
            cid = (headers.get("content-id")
                   or headers.get("x-attachment-id") or "").strip()
            if cid and body.get("attachmentId"):
                refs.append((cid.strip("<>"), body["attachmentId"],
                             part.get("mimeType", "") or "image/png"))
            for sub in part.get("parts", []) or []:
                walk(sub)

        walk(payload or {})
        out = []
        for cid, att_id, ctype in refs[:8]:  # bounded so huge mails stay fast
            try:
                raw = self.fetch_mail_attachment(message_id, att_id)
            except Exception:  # noqa: BLE001 - a missing image must not sink the body
                continue
            out.append({
                "content_id": cid,
                "content_type": ctype,
                "content_bytes": base64.b64encode(raw).decode(),
            })
        return out

    @classmethod
    def _inline_part_ids(cls, payload) -> set:
        """attachmentIds of parts carrying a Content-ID (inline images)."""
        out: set = set()

        def walk(part) -> None:
            body = part.get("body", {}) or {}
            if body.get("attachmentId") and cls._headers(part).get("content-id"):
                out.add(body["attachmentId"])
            for sub in part.get("parts", []) or []:
                walk(sub)

        walk(payload or {})
        return out

    @staticmethod
    def _collect_attachments(payload) -> list[dict]:
        """Named attachment parts as ``[{id, name, content_type, size}]`` (bytes
        fetched on demand by :meth:`fetch_mail_attachment`)."""
        out: list[dict] = []

        def walk(part) -> None:
            body = part.get("body", {}) or {}
            filename = part.get("filename") or ""
            if filename and body.get("attachmentId"):
                out.append({
                    "id": body["attachmentId"],
                    "name": filename,
                    "content_type": part.get("mimeType", "") or "",
                    "size": body.get("size", 0) or 0,
                })
            for sub in part.get("parts", []) or []:
                walk(sub)

        walk(payload or {})
        return out

    def fetch_mail_attachment(self, message_id: str, attachment_id: str) -> bytes:
        """Download one Gmail attachment's bytes (base64url-decoded)."""
        data = self._get(
            f"{GMAIL}/users/me/messages/{message_id}/attachments/{attachment_id}",
            SCOPES_MAIL)
        raw = data.get("data", "")
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)) if raw else b""

    def _modify(self, message_id: str, add=(), remove=()) -> None:
        body: dict = {}
        if add:
            body["addLabelIds"] = list(add)
        if remove:
            body["removeLabelIds"] = list(remove)
        self._post(f"{GMAIL}/users/me/messages/{message_id}/modify", body,
                   SCOPES_MAIL)

    def mark_read(self, message_id: str, read: bool = True) -> None:
        """Mark a message read/unread by toggling the UNREAD label (gmail.modify)."""
        body = {"removeLabelIds": ["UNREAD"]} if read else {"addLabelIds": ["UNREAD"]}
        self._post(f"{GMAIL}/users/me/messages/{message_id}/modify", body, SCOPES_MAIL)

    def delete_message(self, message_id: str, *, permanent: bool = False) -> str:
        """Move a message to Trash (recoverable; needs gmail.modify) and return
        its id (Gmail ids are stable across label changes). Permanent deletion
        needs the full ``https://mail.google.com/`` scope, which isn't
        requested — Gmail empties Trash itself after 30 days."""
        if permanent:
            raise GoogleError(_("Gmail deletes Trash automatically after 30 days; "
                                "permanent delete needs full mailbox access."))
        self._post(f"{GMAIL}/users/me/messages/{message_id}/trash", None, SCOPES_MAIL)
        return message_id

    def move_message(self, message_id: str, folder_id: str, *,
                     from_folder: str | None = None) -> str:
        """Move a message between folders. Gmail folders are labels, so a move
        adds the destination label and drops the source one (gmail.modify).
        Leaving Trash goes through ``untrash`` (TRASH isn't a plain label).
        Returns the (unchanged) message id."""
        if from_folder == "TRASH" and folder_id != "TRASH":
            self._post(f"{GMAIL}/users/me/messages/{message_id}/untrash", None,
                       SCOPES_MAIL)
            from_folder = None
        if folder_id == "TRASH":
            return self.delete_message(message_id)
        body: dict = {"addLabelIds": [folder_id]}
        if from_folder and from_folder != folder_id:
            body["removeLabelIds"] = [from_folder]
        self._post(f"{GMAIL}/users/me/messages/{message_id}/modify", body,
                   SCOPES_MAIL)
        return message_id

    def archive_message(self, message_id: str) -> str:
        """Gmail's Archive: drop the INBOX label (stays in All Mail)."""
        self._modify(message_id, remove=["INBOX"])
        return message_id

    def set_junk(self, message_id: str, junk: bool = True) -> str:
        """Report spam / Not spam — the same SPAM label flip the web UI does."""
        if junk:
            self._modify(message_id, add=["SPAM"], remove=["INBOX"])
        else:
            self._modify(message_id, add=["INBOX"], remove=["SPAM"])
        return message_id

    def set_labels(self, message_id: str, add=(), remove=()) -> None:
        """Apply/remove user labels (Gmail's equivalent of Outlook categories)."""
        self._modify(message_id, add=add, remove=remove)

    def set_flag(self, message_id: str, flagged: bool = True) -> None:
        """Star/unstar a message — Gmail's equivalent of Outlook's follow-up
        flag (gmail.modify)."""
        body = ({"addLabelIds": ["STARRED"]} if flagged
                else {"removeLabelIds": ["STARRED"]})
        self._post(f"{GMAIL}/users/me/messages/{message_id}/modify", body,
                   SCOPES_MAIL)

    # -- compose / reply --------------------------------------------------
    @staticmethod
    def _mime_message(to, subject: str, body: str, *, cc=None, bcc=None,
                      html: bool = False, headers: dict | None = None,
                      attachments=None, importance: str | None = None) -> bytes:
        """Build an RFC-2822 message as bytes.

        ``attachments`` are ``[{name, content_type, data, inline?, content_id?}]``;
        inline images are attached as ``related`` parts of the HTML body and
        referenced by ``cid:``."""
        from email.message import EmailMessage

        msg = EmailMessage()
        msg["To"] = ", ".join(a for a in (to or []) if a)
        if cc:
            msg["Cc"] = ", ".join(a for a in cc if a)
        if bcc:
            msg["Bcc"] = ", ".join(a for a in bcc if a)
        msg["Subject"] = subject
        if importance and importance != "normal":
            # X-Priority 1 = High, 5 = Low; Importance header for good measure.
            msg["X-Priority"] = "1" if importance == "high" else "5"
            msg["Importance"] = "high" if importance == "high" else "low"
        for name, value in (headers or {}).items():
            if value:
                msg[name] = value
        inline = [a for a in (attachments or []) if a.get("inline")]
        files = [a for a in (attachments or []) if not a.get("inline")]
        if html:
            msg.set_content("(This message is in HTML.)")
            msg.add_alternative(body, subtype="html")
            html_part = msg.get_payload()[-1]  # the HTML alternative
            for a in inline:
                maintype, _, subtype = (
                    a.get("content_type") or "image/png").partition("/")
                html_part.add_related(
                    a["data"], maintype, subtype or "png",
                    cid=f"<{a.get('content_id', '')}>")
        else:
            msg.set_content(body)
        for a in files:
            ctype = (a.get("content_type") or "application/octet-stream")
            ctype = ctype.split(";", 1)[0].strip() or "application/octet-stream"
            maintype, _, subtype = ctype.partition("/")
            if maintype == "message" or maintype == "multipart":
                # EmailMessage refuses raw bytes for message/* — an attached
                # .eml travels as an opaque file (clients still open it).
                maintype, subtype = "application", "octet-stream"
            msg.add_attachment(a["data"], maintype=maintype,
                               subtype=subtype or "octet-stream",
                               filename=a.get("name") or "attachment")
        return msg.as_bytes()

    @classmethod
    def _raw_message(cls, to, subject: str, body: str, **kwargs) -> str:
        """:meth:`_mime_message`, base64url-encoded for Gmail's ``raw`` field."""
        return base64.urlsafe_b64encode(
            cls._mime_message(to, subject, body, **kwargs)).decode()

    # Gmail's JSON ``raw`` path is meant for small messages; anything bigger
    # goes through the media-upload endpoint (35 MB API cap; Gmail itself
    # rejects outgoing mail over 25 MB).
    _RAW_JSON_LIMIT = 4_000_000

    def _deliver(self, kind: str, mime: bytes, *, thread_id: str = "",
                 draft_res: str = "") -> dict:
        """Send (``kind='send'``) or create/update a draft (``'draft'``) from
        RFC 822 bytes — JSON ``raw`` for small messages, multipart media
        upload for big ones (attachments of any size up to Gmail's limit)."""
        message: dict = {}
        if thread_id:
            message["threadId"] = thread_id
        if kind == "send":
            path, method, meta = "/users/me/messages/send", "POST", message
        elif draft_res:
            path, method = f"/users/me/drafts/{draft_res}", "PUT"
            meta = {"message": message}
        else:
            path, method, meta = "/users/me/drafts", "POST", {"message": message}
        if len(mime) * 4 // 3 <= self._RAW_JSON_LIMIT:
            raw = base64.urlsafe_b64encode(mime).decode()
            if kind == "send":
                payload = {"raw": raw, **message}
            else:
                payload = {"message": {"raw": raw, **message}}
            if method == "PUT":
                return self._put(f"{GMAIL}{path}", payload, SCOPES_MAIL)
            return self._post(f"{GMAIL}{path}", payload, SCOPES_MAIL)
        return self._upload_multipart(path, method, meta, mime)

    def _upload_multipart(self, path: str, method: str, meta: dict,
                          mime: bytes) -> dict:
        token = self._token_provider(SCOPES_MAIL)
        if not token:
            raise GoogleError("not signed in (no token for the requested scopes)")
        boundary = uuid.uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8"
            f"\r\n\r\n{json.dumps(meta)}\r\n--{boundary}\r\n"
            f"Content-Type: message/rfc822\r\n\r\n").encode() + mime + \
            f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{GMAIL_UPLOAD}{path}?uploadType=multipart", data=body,
            method=method,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": f'multipart/related; boundary="{boundary}"'})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise GoogleError(f"Google {exc.code}: {exc.read().decode(errors='replace')}",
                              status=exc.code) from exc

    def _receipt_headers(self, read_receipt: bool) -> dict:
        """RFC 8098 read-receipt request. Gmail's own UI only offers receipts
        on Workspace, but the header is standard: Outlook/Thunderbird/Apple
        Mail recipients are asked to send the notification."""
        me = self._my_address() if read_receipt else ""
        return {"Disposition-Notification-To": me} if me else {}

    def send_mail(self, *, to, subject: str, body: str, source: str = "me",
                  address: str | None = None, cc=None, bcc=None, html: bool = False,
                  attachments=None, importance: str | None = None,
                  read_receipt: bool = False, send_at: str | None = None) -> None:
        """Send a new message. ``send_at`` is refused: the Gmail API has no
        scheduled send (the web UI's schedule isn't exposed)."""
        if send_at:
            raise GoogleError(_("Scheduled send isn't available for Gmail accounts."))
        mime = self._mime_message(to, subject, body, cc=cc, bcc=bcc, html=html,
                                  attachments=attachments, importance=importance,
                                  headers=self._receipt_headers(read_receipt))
        self._deliver("send", mime)

    def save_draft(self, to=None, subject: str = "", body: str = "", *,
                   cc=None, bcc=None, html: bool = False, attachments=None,
                   source: str = "me", address: str | None = None,
                   draft_id: str | None = None,
                   importance: str | None = None,
                   send_at: str | None = None) -> dict:
        """Save an unfinished message into Gmail's Drafts so it can be resumed
        here or in any other client. ``source``/``address`` accepted for API
        parity with the Graph client. Returns ``{"id": <draft id>}``.

        ``draft_id`` (a previous draft's id, e.g. ``drafts/<id>``'s id part)
        UPDATES that draft in place instead of duplicating it: PUT
        ``/drafts/{id}`` with the rebuilt raw message — keeping the draft's
        thread and In-Reply-To/References so a resumed REPLY draft still
        threads."""
        if send_at:
            raise GoogleError(_("Scheduled send isn't available for Gmail accounts."))
        resource = self._draft_resource_id(draft_id) if draft_id else ""
        headers, thread_id = {}, ""
        if resource:
            try:
                cur = self._get(
                    f"{GMAIL}/users/me/drafts/{resource}?format=metadata",
                    SCOPES_MAIL)
            except GoogleError:
                cur = {}
            msg = cur.get("message") or {}
            thread_id = msg.get("threadId", "") or ""
            old = self._headers(msg.get("payload") or {})
            headers = {"In-Reply-To": old.get("in-reply-to", ""),
                       "References": old.get("references", "")}
        mime = self._mime_message(to, subject, body, cc=cc, bcc=bcc, html=html,
                                  attachments=attachments, importance=importance,
                                  headers=headers)
        data = self._deliver("draft", mime, thread_id=thread_id,
                             draft_res=resource)
        return {"id": (data or {}).get("id", "") or resource}

    def delete_draft(self, draft_id: str) -> None:
        """Discard a draft (``drafts.delete``; gmail.modify suffices)."""
        resource = self._draft_resource_id(draft_id)
        if resource:
            self._delete(f"{GMAIL}/users/me/drafts/{resource}", SCOPES_MAIL)

    def send_draft(self, draft_id: str) -> None:
        """Send an existing draft (``drafts.send``) — keeps its thread."""
        resource = self._draft_resource_id(draft_id)
        if not resource:
            raise GoogleError(_("That draft no longer exists."), status=404)
        self._post(f"{GMAIL}/users/me/drafts/send", {"id": resource}, SCOPES_MAIL)

    def _draft_resource_id(self, some_id: str) -> str:
        """The drafts.* resource id for ``some_id`` — which, from the UI, is
        usually the draft's MESSAGE id (the Drafts folder is listed through
        users.messages). drafts.update needs the draft id (``r…``); PUTting a
        message id 404'd, so every resumed-draft save failed. ``""`` when no
        draft matches (sent/deleted meanwhile) — the caller then creates one."""
        token = None
        while True:
            url = f"{GMAIL}/users/me/drafts?maxResults=500"
            if token:
                url += "&pageToken=" + urllib.parse.quote(token)
            data = self._get(url, SCOPES_MAIL)
            for d in data.get("drafts", []) or []:
                if some_id in (d.get("id"), (d.get("message") or {}).get("id")):
                    return d.get("id", "")
            token = data.get("nextPageToken")
            if not token:
                return ""

    def _original(self, message_id: str) -> tuple[dict, dict]:
        """``(full message json, lower-case headers)`` of the message being
        replied to / forwarded."""
        data = self._get(f"{GMAIL}/users/me/messages/{message_id}?format=full",
                         SCOPES_MAIL)
        return data, self._headers(data.get("payload", {}) or {})

    def _quoted_original(self, message_id: str, data: dict, hdrs: dict,
                         *, forward: bool):
        """``(html block, inline images)`` quoting the original underneath a
        reply/forward the way Gmail's web client does (``gmail_quote``), so
        the recipient keeps the conversation. Inline (cid:) images of the
        original travel along as related parts."""
        payload = data.get("payload", {}) or {}
        content, is_html = _extract_rich(payload)
        original = content if is_html else \
            html.escape(content or "").replace("\n", "<br>")
        inline = []
        if is_html:
            for img in self._inline_images(message_id, payload, content):
                try:
                    raw = base64.b64decode(img["content_bytes"])
                except Exception:  # noqa: BLE001
                    continue
                inline.append({"name": img["content_id"], "data": raw,
                               "content_type": img["content_type"],
                               "inline": True, "content_id": img["content_id"]})
        esc = html.escape
        if forward:
            head = ("---------- Forwarded message ---------<br>"
                    f"From: {esc(hdrs.get('from', ''))}<br>"
                    f"Date: {esc(hdrs.get('date', ''))}<br>"
                    f"Subject: {esc(hdrs.get('subject', ''))}<br>"
                    f"To: {esc(hdrs.get('to', ''))}<br>")
            if hdrs.get("cc"):
                head += f"Cc: {esc(hdrs['cc'])}<br>"
            block = (f'<br><div class="gmail_quote">{head}<br>'
                     f"{original}</div>")
        else:
            block = (
                f'<br><div class="gmail_quote"><div>On {esc(hdrs.get("date", ""))}, '
                f'{esc(hdrs.get("from", ""))} wrote:</div>'
                '<blockquote class="gmail_quote" style="margin:0 0 0 .8ex;'
                'border-left:1px #ccc solid;padding-left:1ex">'
                f"{original}</blockquote></div>")
        return block, inline

    def reply_mail(self, message_id: str, body: str, *, reply_all: bool = False,
                   html: bool = False, attachments=None,
                   read_receipt: bool = False, to=None, cc=None, bcc=None,
                   subject: str | None = None, importance: str | None = None,
                   send_at: str | None = None) -> None:
        """Reply on the original thread (subject ``Re: …``), quoting the
        original underneath like Gmail's web client. A plain reply goes to the
        original sender; ``reply_all`` also carries the original To recipients
        and Cc (minus your own address), like Outlook/Gmail's Reply all.
        ``to``/``cc``/``bcc``/``subject`` are the composer's (possibly edited)
        fields and win over the computed defaults when given."""
        if send_at:
            raise GoogleError(_("Scheduled send isn't available for Gmail accounts."))
        meta, hdrs = self._original(message_id)
        if subject is None:
            subject = hdrs.get("subject", "")
            if not subject.lower().startswith("re:"):
                subject = f"Re: {subject}"
        msg_id = hdrs.get("message-id", "")
        references = " ".join(x for x in (hdrs.get("references", ""), msg_id) if x)

        # Build recipients, deduping and dropping our own address so reply-all
        # doesn't loop back to us. To = sender (+ original To on reply-all);
        # Cc = original Cc on reply-all.
        if to is None or cc is None:
            me = self._my_address()
            d_to, d_cc = _reply_recipients(hdrs, me, reply_all)
            to = d_to if to is None else to
            cc = d_cc if cc is None else cc
        quote, inline = self._quoted_original(message_id, meta, hdrs,
                                              forward=False)
        if not html:
            body, html = _text_to_html(body), True
        raw = self._mime_message(
            to, subject, body + quote, cc=cc or None, bcc=bcc or None, html=html,
            attachments=list(attachments or []) + inline, importance=importance,
            headers={"In-Reply-To": msg_id, "References": references,
                     **self._receipt_headers(read_receipt)},
        )
        self._deliver("send", raw, thread_id=meta.get("threadId", "") or "")

    def forward_mail(self, message_id: str, to, comment: str = "", *,
                     html: bool = False, cc=None, bcc=None, attachments=None,
                     subject: str | None = None, importance: str | None = None,
                     read_receipt: bool = False,
                     send_at: str | None = None) -> None:
        """Forward with the original HTML body quoted under ``comment`` (the
        Gmail-web "Forwarded message" block), its inline images and every
        original file attachment re-attached server-side — the composer only
        holds the new text. ``attachments`` are extra files added while
        forwarding. Stays on the original thread."""
        if send_at:
            raise GoogleError(_("Scheduled send isn't available for Gmail accounts."))
        meta, hdrs = self._original(message_id)
        if subject is None:
            subject = hdrs.get("subject", "")
            if not subject.lower().startswith(("fwd:", "fw:")):
                subject = f"Fwd: {subject}"
        quote, inline = self._quoted_original(message_id, meta, hdrs,
                                              forward=True)
        payload = meta.get("payload", {}) or {}
        # Inline parts already travel as related images; skip their file twin.
        skip = self._inline_part_ids(payload) if inline else set()
        files = []
        for a in self._collect_attachments(payload):
            if a["id"] in skip:
                continue
            files.append({"name": a["name"], "content_type": a["content_type"],
                          "data": self.fetch_mail_attachment(message_id, a["id"])})
        if not html:
            comment, html = _text_to_html(comment), True
        msg_id = hdrs.get("message-id", "")
        references = " ".join(x for x in (hdrs.get("references", ""), msg_id) if x)
        raw = self._mime_message(
            to, subject, comment + quote, cc=cc or None, bcc=bcc or None,
            html=html, attachments=list(attachments or []) + files + inline,
            importance=importance,
            headers={"References": references,
                     **self._receipt_headers(read_receipt)})
        self._deliver("send", raw, thread_id=meta.get("threadId", "") or "")

    def _my_address(self) -> str:
        """The signed-in user's own email (cached) — used to exclude self from
        reply-all recipients. Empty string if the profile can't be fetched."""
        if not hasattr(self, "_email"):
            try:
                self._email = (self._get(f"{GMAIL}/users/me/profile", SCOPES_MAIL)
                               .get("emailAddress", "") or "").lower()
            except GoogleError:
                self._email = ""
        return self._email

    # -- Calendar ---------------------------------------------------------
    # Google accounts (unlike a personal Microsoft mailbox) routinely have many
    # calendars — a primary, plus birthdays, holidays, subscribed and secondary
    # ones. We aggregate events from every *shown* calendar (mirroring what the
    # user sees in Google Calendar) into one agenda, the way Microsoft merges its
    # Me/Teams/Shared sources. Each non-primary event id is wrapped
    # ``gcal\x1f<calendarId>\x1f<eventId>`` so detail/edit/delete route back to the
    # owning calendar (the same id-prefix trick Graph uses for group:/shared:).
    _CAL_SEP = "\x1f"

    @classmethod
    def _wrap_event_id(cls, calendar_id: str, raw_id: str) -> str:
        if calendar_id and calendar_id != "primary":
            return f"gcal{cls._CAL_SEP}{calendar_id}{cls._CAL_SEP}{raw_id}"
        return raw_id

    @classmethod
    def _unwrap_event_id(cls, event_id: str) -> tuple[str, str]:
        """``(calendar_id, raw_event_id)`` — 'primary' for an unwrapped id."""
        prefix = f"gcal{cls._CAL_SEP}"
        if event_id.startswith(prefix):
            _, calendar_id, raw_id = event_id.split(cls._CAL_SEP, 2)
            return calendar_id, raw_id
        return "primary", event_id

    @staticmethod
    def _cal_path(calendar_id: str) -> str:
        return urllib.parse.quote(calendar_id or "primary", safe="")

    def list_calendars(self) -> list[dict]:
        """The user's calendar list: ``[{id, name, primary, selected, color,
        writable}]`` (needs calendar.events / calendarlist read)."""
        url = (f"{CALENDAR}/users/me/calendarList?maxResults=250&fields="
               "items(id,summary,summaryOverride,primary,selected,"
               "backgroundColor,accessRole)")
        data = self._get(url, SCOPES_CALENDAR)
        out = []
        for c in data.get("items", []):
            out.append({
                "id": c.get("id", ""),
                "name": c.get("summaryOverride") or c.get("summary", ""),
                "primary": bool(c.get("primary")),
                "selected": bool(c.get("selected")),
                "color": c.get("backgroundColor", ""),
                "writable": c.get("accessRole") in ("owner", "writer"),
            })
        return out

    def _shown_calendars(self) -> list[dict]:
        """The calendars the agenda aggregates (Google's own "selected" set,
        plus the primary); just 'primary' when the list can't be fetched
        (older token / transient error)."""
        try:
            calendars = [c for c in self.list_calendars()
                         if c["selected"] or c["primary"]]
        except GoogleError:
            calendars = []
        return calendars or [{"id": "primary", "name": "", "primary": True,
                              "color": "", "writable": True}]

    def list_events(self, start_iso: str, end_iso: str, *, limit: int = 50) -> list[dict]:
        calendars = self._shown_calendars()
        params = urllib.parse.urlencode({
            "timeMin": start_iso,
            "timeMax": end_iso,
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": str(limit),
        })
        return self._fetch_calendars(calendars, params, max_pages=10)

    def _fetch_calendars(self, calendars: list[dict], params: str, *,
                         max_pages: int) -> list[dict]:
        def fetch(cal: dict) -> list[dict]:
            evs: list[dict] = []
            base_url = (f"{CALENDAR}/calendars/{self._cal_path(cal['id'])}"
                        f"/events?{params}")
            token = ""
            # Follow nextPageToken (bounded): a single page capped at
            # ``limit`` silently truncated busy months.
            for _page in range(max_pages):
                url = base_url + (
                    f"&pageToken={urllib.parse.quote(token)}" if token else "")
                try:
                    data = self._get(url, SCOPES_CALENDAR)
                except GoogleError:
                    break  # one unreachable calendar must not sink the agenda
                for e in data.get("items", []):
                    evs.append(self._tag_event(self._event_from_json(e), cal))
                token = data.get("nextPageToken", "")
                if not token:
                    break
            return evs

        out: list[dict] = []
        with ThreadPoolExecutor(max_workers=min(8, len(calendars))) as pool:
            for evs in pool.map(fetch, calendars):
                out.extend(evs)
        out.sort(key=lambda e: e.get("start", ""))
        return out

    def _tag_event(self, ev: dict, cal: dict) -> dict:
        """Route a normalized event back to its calendar and colour it (the
        event's own colorId wins over the calendar colour, as in Google)."""
        from ...widgets.event_time import GOOGLE_EVENT_COLORS

        cal_id = cal.get("id", "") or "primary"
        ev["id"] = self._wrap_event_id(cal_id, ev["id"])
        if ev.get("series_id"):
            ev["series_id"] = self._wrap_event_id(cal_id, ev["series_id"])
        ev["calendar_id"] = cal_id
        ev["calendar"] = cal.get("name", "")
        own = GOOGLE_EVENT_COLORS.get(ev.get("color_id") or "")
        ev["color"] = own[1] if own else cal.get("color", "")
        writable = cal.get("writable", True)
        if not writable:
            # Holidays/birthdays/subscribed: Google reports the calendar itself
            # as organizer (self=true), yet nothing on it is editable.
            ev["is_organizer"] = False
            ev["read_only"] = True
        return ev

    @staticmethod
    def _event_from_json(e: dict) -> dict:
        start = e.get("start", {})
        end = e.get("end", {})
        # The current user's own attendee entry is flagged ``self: true``; its
        # responseStatus (needsAction|declined|tentative|accepted) drives the
        # greyed "unanswered invite" styling in the agenda.
        response = ""
        for a in e.get("attendees", []) or []:
            if a.get("self"):
                response = a.get("responseStatus", "")
                break
        all_day = "date" in start
        start_value = start.get("dateTime") or start.get("date", "")
        end_value = end.get("dateTime") or end.get("date", "")
        if all_day and end_value:
            # Google returns all-day end dates as exclusive; normalize to the
            # last day the event actually occurs, matching the Graph convention.
            from datetime import timedelta
            try:
                end_value = (datetime.fromisoformat(end_value) - timedelta(days=1)).date().isoformat()
            except ValueError:
                pass
        elif end_value:
            # Timed events: normalize the UTC/offset dateTime to a naive LOCAL
            # string, the same shape Graph's Prefer header yields — the agenda,
            # grid and live markers all treat naive times as local wall-clock.
            end_value = _iso_local_naive(end_value)
        organizer = e.get("organizer") or {}
        return {
            "id": e.get("id", ""),
            "subject": e.get("summary", "(no title)"),
            "start": start_value if all_day else _iso_local_naive(start_value),
            "end": end_value,
            "location": e.get("location", ""),
            "all_day": all_day,
            "response": response,
            "online_url": GoogleClient._conference_url(e),
            # organizer.self = "this copy is on the organizer's calendar":
            # your own events (and meetings you organize) — draggable/editable.
            "is_organizer": bool(organizer.get("self")),
            # transparency=transparent is Google's "Free"; opaque = Busy.
            "show_as": "free" if e.get("transparency") == "transparent" else "busy",
            "private": e.get("visibility") in ("private", "confidential"),
            "categories": [],
            "color_id": e.get("colorId", "") or "",
            "recurring": bool(e.get("recurringEventId") or e.get("recurrence")),
            "series_id": e.get("recurringEventId")
            or (e.get("id", "") if e.get("recurrence") else ""),
            "cancelled": e.get("status") == "cancelled",
        }

    @staticmethod
    def _conference_url(e: dict) -> str:
        """The join link: Meet's ``hangoutLink``, else the video entry point
        of any conference (Zoom/Teams add-ons fill only ``conferenceData``)."""
        if e.get("hangoutLink"):
            return e["hangoutLink"]
        for ep in (e.get("conferenceData") or {}).get("entryPoints", []) or []:
            if ep.get("entryPointType") == "video" and ep.get("uri"):
                return ep["uri"]
        return ""

    @staticmethod
    def _event_slot(iso: str, all_day: bool, time_zone: str | None = None) -> dict:
        """A Google start/end slot: all-day events use a bare ``date``; timed
        events use the full ``dateTime`` plus the IANA ``timeZone`` it was
        picked in (required for recurring events — Google expands the series
        in that zone, so without it a weekly 09:00 drifted across DST)."""
        if all_day:
            return {"date": iso[:10]}
        from ...widgets.event_time import local_tz_key, valid_zone

        zone = time_zone if valid_zone(time_zone) else local_tz_key()
        slot = {"dateTime": iso}
        if zone:
            slot["timeZone"] = zone
        return slot

    @classmethod
    def _apply_options(cls, event: dict, start_iso: str, all_day: bool, *,
                       recurrence=None, reminder=None, show_as=None,
                       private=None, color_id=None, time_zone=None) -> None:
        """Optional fields shared by create/update; ``None`` = leave as is."""
        from ...widgets.event_time import recurrence_to_rrule, utc_iso_in_zone

        if recurrence:
            if all_day:
                start_day = datetime.fromisoformat(start_iso[:10]).date()
            else:
                zone = event.get("start", {}).get("timeZone") or time_zone
                start_day = (utc_iso_in_zone(start_iso, zone)
                             or datetime.fromisoformat(start_iso[:10])).date()
            event["recurrence"] = recurrence_to_rrule(
                recurrence, start_day, all_day=all_day)
        if reminder is not None:
            event["reminders"] = {
                "useDefault": False,
                "overrides": ([{"method": "popup", "minutes": int(reminder)}]
                              if reminder >= 0 else []),
            }
        if show_as:
            event["transparency"] = "transparent" if show_as == "free" else "opaque"
        if private is not None:
            event["visibility"] = "private" if private else "default"
        if color_id:
            event["colorId"] = str(color_id)

    def create_event(self, *, subject: str, start_iso: str, end_iso: str,
                     location: str = "", body: str = "", attendees=None,
                     all_day: bool = False, source: str = "me",
                     address: str | None = None, html: bool = False,
                     online: bool = False, recurrence: dict | None = None,
                     reminder: int | None = None, show_as: str | None = None,
                     private: bool | None = None, categories=None,
                     time_zone: str | None = None, calendar_id: str | None = None,
                     attachments=None, color_id: str | None = None) -> dict:
        """Create an event on ``calendar_id`` (default: the primary calendar;
        needs calendar.events).

        All-day events use a ``date`` (the calendar day from the ISO string);
        timed events use the full ``dateTime``. ``online=True`` requests a Google
        Meet link — Google fills ``hangoutLink`` (and ``conferenceData``) on the
        returned event (``conferenceDataVersion=1`` is required for that).
        ``categories`` and ``attachments`` are Outlook concepts and ignored
        (Google attachments are Drive links, which this app holds no scope
        for)."""
        event = {"summary": subject,
                 "start": self._event_slot(start_iso, all_day, time_zone),
                 "end": self._event_slot(end_iso, all_day, time_zone)}
        if location:
            event["location"] = location
        if body:
            event["description"] = body
        if attendees:
            event["attendees"] = [
                slot for slot in map(_attendee_slot, attendees) if slot]
        self._apply_options(event, start_iso, all_day, recurrence=recurrence,
                            reminder=reminder, show_as=show_as, private=private,
                            color_id=color_id, time_zone=time_zone)
        # sendUpdates=all: Google defaults to NONE, so attendees were never
        # emailed the invitation (Graph auto-sends; this restores parity).
        url = (f"{CALENDAR}/calendars/{self._cal_path(calendar_id or 'primary')}"
               "/events?sendUpdates=all")
        if online:
            event["conferenceData"] = {"createRequest": {
                "requestId": uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
            url += "&conferenceDataVersion=1"
        created = self._post(url, event, SCOPES_CALENDAR)
        if created.get("id") and calendar_id and calendar_id != "primary":
            created["id"] = self._wrap_event_id(calendar_id, created["id"])
        return created

    def update_event(self, event_id: str, *, subject: str, start_iso: str,
                     end_iso: str, location: str = "", body: str = "",
                     attendees=None, all_day: bool = False, source: str = "me",
                     address: str | None = None, html: bool = False,
                     online: bool | None = None, recurrence: dict | None = None,
                     reminder: int | None = None, show_as: str | None = None,
                     private: bool | None = None, categories=None,
                     time_zone: str | None = None, attachments=None,
                     calendar_id: str | None = None,
                     color_id: str | None = None) -> dict:
        """Edit an existing event in its calendar (PATCH). Read-only calendars
        (holidays/birthdays) return a Google 403, surfaced as a toast. A
        series id (``series_id`` from :meth:`get_event`) edits the whole
        recurring series; an instance id just that occurrence. ``online=True``
        adds a Meet link to an event that has none."""
        cal, raw = self._unwrap_event_id(event_id)
        event: dict = {"summary": subject,
                       "start": self._event_slot(start_iso, all_day, time_zone),
                       "end": self._event_slot(end_iso, all_day, time_zone)}
        # PATCH: omit empty body/location so they're left unchanged on the server.
        if location:
            event["location"] = location
        if body:
            event["description"] = body
        # attendees: ``None`` = leave untouched; a list (even empty) = set it, so
        # removing every attendee in the editor actually clears them server-side.
        # Entries are emails or ``{"email":…, "type": required|optional}`` dicts.
        if attendees is not None:
            event["attendees"] = [
                slot for slot in map(_attendee_slot, attendees) if slot]
        self._apply_options(event, start_iso, all_day, recurrence=recurrence,
                            reminder=reminder, show_as=show_as, private=private,
                            color_id=color_id, time_zone=time_zone)
        url = (f"{CALENDAR}/calendars/{self._cal_path(cal)}/events/{raw}"
               "?sendUpdates=all")  # notify attendees of the change (default: none)
        if online:
            event["conferenceData"] = {"createRequest": {
                "requestId": uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
            url += "&conferenceDataVersion=1"
        return self._patch(url, event, SCOPES_CALENDAR)

    def delete_event(self, event_id: str) -> None:
        """Delete an event from its calendar (needs calendar.events).
        ``sendUpdates=all``: deleting a meeting you organize emails attendees
        the cancellation, as Outlook does (Google's default sent nothing, so
        guests kept a ghost meeting). A series id deletes the whole series."""
        cal, raw = self._unwrap_event_id(event_id)
        self._delete(
            f"{CALENDAR}/calendars/{self._cal_path(cal)}/events/{raw}"
            "?sendUpdates=all", SCOPES_CALENDAR)

    def get_event(self, event_id: str) -> dict:
        """Full event detail for the reading pane."""
        cal, raw = self._unwrap_event_id(event_id)
        data = self._get(
            f"{CALENDAR}/calendars/{self._cal_path(cal)}/events/{raw}", SCOPES_CALENDAR)
        base = self._event_from_json(data)
        base["id"] = event_id  # keep the wrapped id so edit/delete route correctly
        organizer = data.get("organizer") or {}
        # {name, email, response, type}; Google response:
        # needsAction|declined|tentative|accepted. email lets the inline editor
        # re-send the full desired attendee list when one is removed; ``type``
        # (from Google's ``optional`` bool) survives an edit instead of every
        # attendee being clobbered back to required.
        attendees = [{"name": a.get("displayName") or a.get("email", ""),
                      "email": a.get("email", ""),
                      "response": a.get("responseStatus", "needsAction"),
                      # Rooms stay in the list (an edit re-sends the full
                      # list — dropping them would un-book the room).
                      "type": "resource" if a.get("resource") else (
                          "optional" if a.get("optional") else "required")}
                     for a in data.get("attendees", []) or []]
        description = data.get("description", "") or ""
        # The user can RSVP when they are an attendee and not the organizer.
        is_attendee = any(a.get("self") for a in data.get("attendees", []) or [])
        is_organizer = bool(organizer.get("self"))
        from ...widgets.event_time import recurrence_from_rrule

        recurrence = None
        series_id = ""
        if data.get("recurrence"):
            recurrence = recurrence_from_rrule(data.get("recurrence"))
            series_id = event_id
        elif data.get("recurringEventId"):
            series_id = self._wrap_event_id(cal, data["recurringEventId"])
            try:  # the RRULE lives on the series master only
                master = self._get(
                    f"{CALENDAR}/calendars/{self._cal_path(cal)}/events/"
                    f"{urllib.parse.quote(data['recurringEventId'], safe='')}",
                    SCOPES_CALENDAR)
                recurrence = recurrence_from_rrule(master.get("recurrence"))
            except GoogleError:
                recurrence = None
        reminders = data.get("reminders") or {}
        reminder = None
        if reminders and not reminders.get("useDefault", True):
            popups = [o.get("minutes") for o in reminders.get("overrides") or []
                      if isinstance(o.get("minutes"), int)]
            reminder = min(popups) if popups else -1
        attachments = [{
            "id": a.get("fileId", "") or a.get("fileUrl", ""),
            "name": a.get("title", "") or a.get("fileUrl", ""),
            "content_type": a.get("mimeType", ""),
            "url": a.get("fileUrl", ""),
            "size": 0,
            "downloadable": False,  # Drive links: opened in the browser
        } for a in data.get("attachments", []) or [] if a.get("fileUrl")]
        base.update({
            "organizer": organizer.get("displayName") or organizer.get("email", ""),
            "organizer_email": organizer.get("email", ""),
            "attendees": attendees,
            "body": description,
            "body_html": _looks_html(description),
            "is_online": bool(base.get("online_url")),
            "web_link": data.get("htmlLink", ""),
            # _event_from_json already pulled the self-attendee responseStatus.
            "can_respond": is_attendee and not is_organizer,
            "is_organizer": is_organizer,
            "series_id": series_id,
            "series_master": bool(data.get("recurrence")),
            "recurrence": recurrence,
            "reminder": reminder,
            "time_zone": (data.get("start") or {}).get("timeZone", ""),
            "attachments": attachments,
            # Google: deleting as organizer (sendUpdates=all) IS the cancel.
            "can_cancel": False,
            "can_forward": False,
            "can_propose": False,
            "provider": "google",
        })
        return base

    def find_event_by_uid(self, uid: str) -> str:
        """The primary-calendar event id matching an iMIP UID, or ``""``.
        Google stages emailed invites on the calendar keyed by their iCalUID,
        so the Mail view can reconcile an RSVP with that copy."""
        if not uid:
            return ""
        params = urllib.parse.urlencode({"iCalUID": uid, "maxResults": "1"})
        data = self._get(f"{CALENDAR}/calendars/primary/events?{params}",
                         SCOPES_CALENDAR)
        items = data.get("items", [])
        return items[0].get("id", "") if items else ""

    def respond_event(self, event_id: str, action: str,
                      comment: str = "", send: bool = True, *,
                      proposed_start_iso: str = "",
                      proposed_end_iso: str = "") -> None:
        """RSVP to a Google event (action: accept | tentativelyAccept | decline).

        Google has no dedicated accept endpoint: we fetch the event, flip the
        current user's attendee responseStatus, and PATCH the full attendee list
        back (a bare PATCH of ``attendees`` replaces the list, so the others must
        be preserved). ``sendUpdates`` notifies the organizer like Outlook's
        "send response". ``comment`` rides on your attendee entry (Google's
        RSVP note). Proposing a new time has no Calendar API — it raises.
        Needs the calendar.events (write) scope."""
        status = {"accept": "accepted", "tentativelyAccept": "tentative",
                  "decline": "declined"}.get(action)
        if status is None:
            raise GoogleError(f"unknown RSVP action: {action}")
        if proposed_start_iso or proposed_end_iso:
            raise GoogleError(_("Google Calendar's API can't propose a new time."))
        cal, raw = self._unwrap_event_id(event_id)
        data = self._get(
            f"{CALENDAR}/calendars/{self._cal_path(cal)}/events/{raw}", SCOPES_CALENDAR)
        attendees = data.get("attendees", []) or []
        found = False
        for a in attendees:
            if a.get("self"):
                a["responseStatus"] = status
                if comment:
                    a["comment"] = comment
                found = True
        if not found:
            raise GoogleError(_("You are not an attendee of this event."))
        self._patch(
            f"{CALENDAR}/calendars/{self._cal_path(cal)}/events/{raw}"
            f"?sendUpdates={'all' if send else 'none'}",
            {"attendees": attendees}, SCOPES_CALENDAR)

    def search_events(self, query: str, *, limit: int = 25) -> list[dict]:
        """Free-text event search (Google's ``q``: title, description,
        location, attendees) over every shown calendar, a year either side of
        today (recurring series expanded to their instances)."""
        query = (query or "").strip()
        if not query:
            return []
        from datetime import timedelta

        now = datetime.now(timezone.utc)
        params = urllib.parse.urlencode({
            "q": query,
            "timeMin": (now - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "timeMax": (now + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": str(limit),
        })
        return self._fetch_calendars(self._shown_calendars(), params, max_pages=1)

    # -- Chat (Google Chat — Workspace only) ------------------------------
    def list_chats(self, *, limit: int = 50) -> list[dict]:
        """The user's Chat spaces (DMs + rooms)."""
        return self.list_chats_page(limit=limit)[0]

    def list_chats_page(self, *, limit: int = 50, page_token: str | None = None):
        """A page of spaces, returning ``(chats, next_token)`` for "load more"."""
        url = f"{CHAT}/spaces?pageSize={limit}"
        if page_token:
            url += f"&pageToken={urllib.parse.quote(page_token)}"
        data = self._get(url, SCOPES_CHAT)
        out = []
        for s in data.get("spaces", []):
            stype = s.get("spaceType") or s.get("type", "")
            name = s.get("displayName") or (
                "Direct message" if stype == "DIRECT_MESSAGE" else "Space")
            out.append({
                "id": s.get("name", ""),  # "spaces/AAA"
                "name": html.unescape(name),
                "kind": stype,
                "preview": "",
                # lastActiveTime (time of the space's latest message) comes
                # back on the default spaces.list Space resource — it feeds
                # the notifier's change detection, which keys on last_at.
                "last_at": s.get("lastActiveTime", ""),
                "unread": False,  # Chat API has no simple per-space unread flag
                "from_me": False,
            })
        return out, data.get("nextPageToken")

    def start_chat(self, recipient: str, text: str = "") -> str:
        raise GoogleError(
            "Starting new chats isn't supported for Google Chat yet.")

    def list_chat_messages(self, chat_id: str, *, limit: int = 30) -> list[dict]:
        return self.list_chat_messages_page(chat_id, limit=limit)[0]

    def list_chat_messages_page(self, chat_id: str, *, limit: int = 30,
                                page_token: str | None = None):
        """A page of a space's messages, oldest-first within the page.

        Returns ``(messages, next_token)``; ``next_token`` fetches the *older*
        page above the current one."""
        query = {"pageSize": limit, "orderBy": "createTime desc"}
        if page_token:
            query["pageToken"] = page_token
        params = urllib.parse.urlencode(query)
        data = self._get(f"{CHAT}/{chat_id}/messages?{params}", SCOPES_CHAT)
        out = [self._chat_message_row(m) for m in data.get("messages", [])]
        out.reverse()
        return out, data.get("nextPageToken")

    def _my_chat_user(self) -> str:
        """Our own Chat user resource name (``users/<sub>``). The OIDC ``sub``
        claim from the userinfo endpoint is the same id the Chat API puts in
        ``sender.name``, so this is how own messages are recognized (they used
        to be hard-coded not-mine, which drew them on the wrong side and
        hid edit/delete). Cached; empty when unavailable."""
        if not hasattr(self, "_chat_me"):
            try:
                sub = self._get(USERINFO, SCOPES_BASE).get("sub", "")
                self._chat_me = f"users/{sub}" if sub else ""
            except GoogleError:
                self._chat_me = ""
        return self._chat_me

    def _chat_message_row(self, m: dict) -> dict:
        sender = m.get("sender") or {}
        me = self._my_chat_user()
        attachments = [self._chat_attachment_row(a)
                       for a in (m.get("attachments") or m.get("attachment") or [])]
        return {
            "id": m.get("name", ""),
            "text": m.get("text", "") or m.get("formattedText", ""),
            "from": html.unescape(sender.get("displayName", "") or ""),
            "sent": m.get("createTime", ""),
            "is_mine": bool(me) and sender.get("name") == me,
            "attachments": attachments,
        }

    @staticmethod
    def _chat_attachment_row(a: dict) -> dict:
        """A Chat attachment as a view row. ``downloadUri`` is a browser URL
        (needs a Google web session, so a bearer GET returns a login page);
        uploaded content downloads through the media API instead, and Drive
        files open in the browser."""
        name = a.get("contentName") or "attachment"
        ctype = a.get("contentType", "") or ""
        ref = (a.get("attachmentDataRef") or {}).get("resourceName", "")
        drive_id = (a.get("driveDataRef") or {}).get("driveFileId", "")
        if ref:
            url = f"{CHAT}/media/{urllib.parse.quote(ref, safe='/')}?alt=media"
        elif drive_id:
            url = ""
        else:
            url = a.get("thumbnailUri") or ""
        open_url = (f"https://drive.google.com/open?id={drive_id}" if drive_id
                    else a.get("downloadUri") or "")
        kind = "image" if ctype.startswith("image/") and url else "file"
        return {"kind": kind, "name": name, "url": url, "open_url": open_url,
                "content_type": ctype}

    def send_chat_message(self, chat_id: str, text: str) -> dict:
        return self._post(f"{CHAT}/{chat_id}/messages", {"text": text}, SCOPES_CHAT)

    def fetch_bytes(self, url: str) -> bytes:
        """Download an attachment (with the bearer token) for inline display."""
        headers = {}
        # Only Google's API hosts get the bearer token — a thumbnail on a
        # content CDN doesn't need it and must not receive it.
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host.endswith("googleapis.com"):
            token = self._token_provider(SCOPES_CHAT)
            if not token:
                raise GoogleError("not signed in (no token for the requested scopes)")
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()

    def delete_chat_message(self, chat_id: str, message_id: str) -> None:
        self._delete(f"{CHAT}/{message_id}", SCOPES_CHAT)

    def edit_chat_message(self, chat_id: str, message_id: str, text: str,
                          content_html: str | None = None,
                          mentions=None) -> None:
        # updateMask is REQUIRED by spaces.messages.update — without it the
        # PATCH is a guaranteed 400 and editing never worked.
        self._patch(f"{CHAT}/{message_id}?updateMask=text",
                    {"text": text}, SCOPES_CHAT)

    def list_chat_members(self, chat_id: str) -> list[dict]:
        return []  # Google Chat @mentions aren't wired yet

    # The chat view calls these with the Graph signatures. A missing method or
    # a narrower signature surfaced as a raw AttributeError/TypeError toast
    # instead of this clear "not supported" message.
    def send_chat_html(self, chat_id: str, content_html: str,
                      mentions=None, images=None, file_attachments=None,
                      reply_to=None) -> dict:
        raise GoogleError("Images and rich messages aren't supported for Google Chat yet.")

    def upload_chat_file(self, filename: str, data,
                         content_type: str = "", chat_id: str = "",
                         progress=None) -> dict:
        raise GoogleError("Sending files isn't supported for Google Chat yet.")

    def search_messages(self, query: str, *, limit: int = 25) -> list[dict]:
        return []  # no cross-space message search wired for Google Chat

    def set_reaction(self, chat_id: str, message_id: str, emoji: str) -> None:
        raise GoogleError("Reactions aren't supported for Google Chat yet.")

    def unset_reaction(self, chat_id: str, message_id: str, emoji: str) -> None:
        raise GoogleError("Reactions aren't supported for Google Chat yet.")

    # -- presence / read state / group management -------------------------
    # Google Chat exposes none of these to the user-auth REST API in a way that
    # maps onto the Teams model, so they degrade quietly (the view treats an
    # empty presence map as "unknown" and hides the group-management UI).
    def get_presences(self, user_ids) -> dict:
        return {}

    def mark_chat_read(self, chat_id: str) -> None:
        return None  # no-op; Chat API has no per-space read marker we can set

    def start_group_chat(self, recipients, topic: str = "",
                         text: str = "") -> str:
        raise GoogleError("Starting group chats isn't supported for Google Chat yet.")

    def add_chat_member(self, chat_id: str, recipient: str,
                        share_history: bool = True) -> None:
        raise GoogleError("Managing members isn't supported for Google Chat yet.")

    def remove_chat_member(self, chat_id: str, membership_id: str) -> None:
        raise GoogleError("Managing members isn't supported for Google Chat yet.")

    def rename_chat(self, chat_id: str, topic: str) -> None:
        raise GoogleError("Renaming chats isn't supported for Google Chat yet.")
