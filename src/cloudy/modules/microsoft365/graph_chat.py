# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Chat (Teams) domain of the Graph client: chats, messages, members,
presence, reactions, group management, hosted-content images and search."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import html
import json
import mimetypes
import os
import re
import urllib.parse
from datetime import datetime, timezone

from .graph_http import _REACTIONS, BASE_URL, GraphError

from .graph_markup import (
    html_to_pango,
    split_attachments,
    strip_html,
    strip_reply_placeholder,
)

from ...core.auth.msal_graph import (
    SCOPES_CHAT,
    SCOPES_FILES,
    SCOPES_PRESENCE,
    SCOPES_PRESENCE_WRITE,
)


def graph_utc(stamp: str) -> str:
    """Normalize an ISO stamp to the unquoted UTC form Graph's ``$filter``
    takes on DateTimeOffset (``2026-10-16T09:30:00.123Z``). An offset like
    ``+02:00`` would put a raw ``+`` (= space) in the query, so convert.
    Returns "" for an unparsable stamp."""
    raw = (stamp or "").strip()
    if not raw:
        return ""
    try:
        txt = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        # Graph sends 7 fractional digits; fromisoformat takes at most 6.
        txt = re.sub(r"(\.\d{6})\d+", r"\1", txt)
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def modified_since_url(chat_id: str, since: str, limit: int = 50) -> str:
    """``GET /chats/{id}/messages`` ordered by ``lastModifiedDateTime desc``
    and filtered ``lastModifiedDateTime gt {since}`` — the combination Graph
    documents for chat messages (the filter is only accepted together with
    that orderby). Spaces are %20-encoded (urllib rejects raw spaces); the
    datetime stays unquoted ISO-Z."""
    stamp = graph_utc(since)
    return (f"/chats/{chat_id}/messages?$top={int(limit)}"
            "&$orderby=lastModifiedDateTime%20desc"
            f"&$filter=lastModifiedDateTime%20gt%20{stamp}")


def _user_bind(user: str) -> str:
    """``user@odata.bind`` URL for a user id/UPN. The key sits inside OData
    single quotes, so an embedded apostrophe (o'brien@…) must be doubled per
    OData quoting or Graph rejects the whole request."""
    quoted = user.replace("'", "''")
    return f"{BASE_URL}/users('{quoted}')"


def _shared_history_suffix(visible_from: str, created: str) -> str:
    """Teams-style suffix for member-added events describing how much history
    the new member can see. Graph marks "all history" with a year-0001
    timestamp; otherwise the window is visibleHistoryStartDateTime→now."""
    if not visible_from:
        return ""
    if visible_from.startswith("0001"):
        return " and shared all chat history"
    try:
        fmt = "%Y-%m-%dT%H:%M:%S"
        days = (datetime.strptime(created[:19], fmt)
                - datetime.strptime(visible_from[:19], fmt)).days
    except ValueError:
        return " and shared chat history"
    if days <= 0:
        return ""
    return f" and shared chat history from the past {days} days"


def _share_id(url: str) -> str:
    """Graph ``/shares/{id}`` key for a SharePoint/OneDrive URL: ``u!`` +
    unpadded base64url of the URL. Lets a reference attachment (a link into
    someone's OneDrive) be downloaded/inspected with the Graph token — a plain
    GET of the SharePoint URL needs a SharePoint cookie/token we don't hold."""
    enc = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii")
    return "u!" + enc.rstrip("=")


def _json_obj(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


# Characters OneDrive refuses in a file name (Teams swaps them the same way).
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|#%]')

# Teams emoji arrive as <img itemtype=".../Emoji" alt="😄"> (older) or
# <emoji alt="😄"> (newer); both must collapse to the character, or the emoji
# vanishes from the text and renders as a stray thumbnail instead.
_EMOJI_IMG = re.compile(
    r"""(?is)<img\b(?=[^>]*itemtype=["'][^"']*/Emoji["'])[^>]*?\balt=["']([^"']*)["'][^>]*>""")
_EMOJI_TAG = re.compile(
    r"""(?is)<emoji\b[^>]*?\balt=["']([^"']*)["'][^>]*>(?:\s*</emoji>)?""")


def _inline_emoji(content: str) -> str:
    content = _EMOJI_IMG.sub(lambda m: html.escape(html.unescape(m.group(1))), content)
    return _EMOJI_TAG.sub(lambda m: html.escape(html.unescape(m.group(1))), content)


def _card_text(value) -> str:
    """Plain text from a card string (Adaptive Cards allow light markdown)."""
    text = strip_html(str(value or ""))
    return re.sub(r"(\*\*|__)(.+?)\1", r"\2", text).strip()


def _adaptive_walk(node, texts: list, facts: list, buttons: list) -> None:
    if isinstance(node, list):
        for item in node:
            _adaptive_walk(item, texts, facts, buttons)
        return
    if not isinstance(node, dict):
        return
    ntype = node.get("type", "")
    if ntype in ("TextBlock", "RichTextBlock"):
        if ntype == "TextBlock":
            t = _card_text(node.get("text"))
        else:
            t = "".join(_card_text(i.get("text")) if isinstance(i, dict) else str(i)
                        for i in node.get("inlines") or [])
        if t:
            texts.append(t)
    elif ntype == "FactSet":
        for f in node.get("facts") or []:
            if isinstance(f, dict):
                facts.append((_card_text(f.get("title")), _card_text(f.get("value"))))
    elif ntype == "Action.OpenUrl" and node.get("url"):
        buttons.append({"title": _card_text(node.get("title")) or node["url"],
                        "url": node["url"]})
    # Containers (Container/ColumnSet/Column/ActionSet/ShowCard) nest more
    # elements under these keys.
    for key in ("body", "items", "columns", "actions", "card"):
        if key in node:
            _adaptive_walk(node[key], texts, facts, buttons)


def card_summary(content_type: str, content) -> dict | None:
    """A readable fallback for a Teams card attachment (Adaptive, hero,
    thumbnail, O365 connector…): ``{title, text, facts, buttons}``. Cards are
    interactive in Teams; a delegated client can't post their actions back
    (those go to the bot), so we render their text and open-URL buttons."""
    data = _json_obj(content)
    if not data:
        return None
    texts: list = []
    facts: list = []
    buttons: list = []
    title = ""
    if content_type.endswith("card.adaptive"):
        _adaptive_walk(data.get("body") or [], texts, facts, buttons)
        _adaptive_walk(data.get("actions") or [], texts, facts, buttons)
        if texts:
            title, texts = texts[0], texts[1:]
    elif content_type.endswith("o365connector"):
        title = _card_text(data.get("title") or data.get("summary"))
        if data.get("text"):
            texts.append(_card_text(data["text"]))
        for sec in data.get("sections") or []:
            for key in ("activityTitle", "activitySubtitle", "activityText", "text"):
                if sec.get(key):
                    texts.append(_card_text(sec[key]))
            for f in sec.get("facts") or []:
                facts.append((_card_text(f.get("name")), _card_text(f.get("value"))))
        for act in data.get("potentialAction") or []:
            for tgt in act.get("targets") or []:
                if tgt.get("uri"):
                    buttons.append({"title": _card_text(act.get("name")) or tgt["uri"],
                                    "url": tgt["uri"]})
    else:  # hero / thumbnail / signin / receipt / media cards
        title = _card_text(data.get("title"))
        for key in ("subtitle", "text"):
            if data.get(key):
                texts.append(_card_text(data[key]))
        for b in data.get("buttons") or []:
            val = b.get("value")
            if isinstance(val, str) and val.startswith("http"):
                buttons.append({"title": _card_text(b.get("title")) or val, "url": val})
    texts = [t for t in texts if t]
    if not (title or texts or facts or buttons):
        return None
    return {"title": title, "text": "\n".join(texts), "facts": facts,
            "buttons": buttons[:6]}


_CARD_TYPES = ("application/vnd.microsoft.card.",
               "application/vnd.microsoft.teams.card.")


def chat_attachment_rows(m: dict) -> list[dict]:
    """A message's file-ish attachments as view rows (reply/forward
    references are handled separately by ``split_attachments``).

    ``kind`` is one of ``file`` (a OneDrive/SharePoint ``reference`` — opened in
    the browser, downloaded via ``/shares``), ``image``, ``code`` (a Teams code
    snippet, fetched from its hosted content) or ``card`` (readable fallback of
    an Adaptive/hero/connector card). Unknown attachments with neither a name
    nor a URL are dropped instead of rendering as an empty "attachment" chip."""
    out: list[dict] = []
    for a in m.get("attachments") or []:
        ctype = a.get("contentType") or ""
        if ctype in ("messageReference", "forwardedMessageReference"):
            continue
        name = html.unescape(a.get("name") or "")
        url = a.get("contentUrl") or ""
        if ctype == "reference":
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            out.append({"kind": "file", "name": name or "file", "url": url,
                        "open_url": url, "content_type": mime, "ref": True})
        elif ctype.endswith("card.codesnippet"):
            data = _json_obj(a.get("content"))
            out.append({"kind": "code", "name": name or "Code snippet",
                        "url": data.get("codeSnippetUrl", "") or "",
                        "language": data.get("language", "") or "",
                        "content_type": ctype})
        elif ctype.startswith(_CARD_TYPES):
            card = card_summary(ctype, a.get("content"))
            if card is not None:
                out.append({"kind": "card", "name": card["title"] or name,
                            "url": "", "content_type": ctype, "card": card})
        elif ctype.startswith("image/") and url:
            out.append({"kind": "image", "name": name or "Image", "url": url,
                        "content_type": ctype})
        elif url or name:
            mime = ctype if "/" in ctype else (
                mimetypes.guess_type(name)[0] or "application/octet-stream")
            out.append({"kind": "file", "name": name or "attachment", "url": url,
                        "open_url": url if url.startswith("http") else "",
                        "content_type": mime})
    return out


class GraphChatMixin:
    # -- Chat (Teams) -----------------------------------------------------
    def list_chats(self, *, limit: int = 50) -> list[dict]:
        """The user's Teams chats (1:1 + group), most-recent first.

        ``[{id, name, kind, preview, last_at}]``. Needs ``Chat.ReadWrite`` —
        work/school accounts only (consumer Microsoft accounts have no chats)."""
        chats = self.list_chats_page(limit=limit)[0]
        chats.sort(key=lambda c: c.get("last_at", ""), reverse=True)
        return chats

    def list_chats_page(self, *, limit: int = 50, page_token: str | None = None):
        """A page of chats, returning ``(chats, next_token)`` for "load more".
        Pages aren't reliably ordered server-side; the caller re-sorts the
        merged list by ``last_at``."""
        # Without $orderby Graph makes no ordering promise for /me/chats, so a
        # recently-active chat can fall outside the first page entirely and
        # never show up as "newest". Order by last activity server-side (the
        # space must be %-encoded or urllib rejects the URL).
        url = page_token or (
            f"/me/chats?$top={limit}&$expand=members,lastMessagePreview"
            "&$orderby=lastMessagePreview/createdDateTime%20desc")
        data = self._get(url, SCOPES_CHAT)
        me = self._me_id()
        chats = [self._chat_row(c, me) for c in data.get("value", [])]
        return chats, data.get("@odata.nextLink")

    def start_chat(self, recipient: str, text: str = "") -> str:
        """Create (or reuse) a 1:1 chat with ``recipient`` (UPN/email) and send
        ``text``. Returns the new chat id. Needs ``Chat.ReadWrite``."""
        me = self._me_id()
        body = {
            "chatType": "oneOnOne",
            "members": [
                {"@odata.type": "#microsoft.graph.aadUserConversationMember",
                 "roles": ["owner"],
                 "user@odata.bind": _user_bind(me)},
                {"@odata.type": "#microsoft.graph.aadUserConversationMember",
                 "roles": ["owner"],
                 "user@odata.bind": _user_bind(recipient)},
            ],
        }
        chat = self._post("/chats", body, SCOPES_CHAT)
        chat_id = chat.get("id", "")
        if chat_id and text:
            self.send_chat_message(chat_id, text)
        return chat_id

    @staticmethod
    def _chat_row(c: dict, me_id: str) -> dict:
        topic = c.get("topic")
        members = c.get("members") or []
        others = [m.get("displayName", "") for m in members
                  if m.get("userId") != me_id and m.get("displayName")]
        # AAD ids of the *other* participants — the view batches these into one
        # presence lookup (skip self; presence of your own account is implicit).
        other_ids = [m["userId"] for m in members
                     if m.get("userId") and m.get("userId") != me_id]
        ctype = c.get("chatType", "")  # oneOnOne | group | meeting
        if topic:
            name = topic
        elif others:
            name = ", ".join(others)
        else:
            name = "Chat"
        lmp = c.get("lastMessagePreview") or {}
        preview = strip_html((lmp.get("body") or {}).get("content", ""))
        last_at = lmp.get("createdDateTime", "")
        # Unread only when we have a read marker AND the last message is newer
        # than it (compared at second precision to dodge fractional-second
        # mismatches). A missing read marker means "read" so chats don't all
        # show bold — the red sidebar badge still flags genuinely new ones.
        read_at = (c.get("viewpoint") or {}).get("lastMessageReadDateTime", "")
        last_user = (lmp.get("from") or {}).get("user") or {}
        from_me = bool(last_user.get("id")) and last_user.get("id") == me_id
        # Unread only when the last message is someone else's AND newer than our
        # read marker. Your own last message (or a missing marker) → read.
        unread = (not from_me and bool(read_at)
                  and (last_at or "")[:19] > (read_at or "")[:19])
        return {
            "id": c.get("id", ""),
            "name": html.unescape(name),
            "kind": ctype,  # oneOnOne | group | meeting
            "preview": preview,
            "last_at": last_at,
            "unread": unread,
            "from_me": from_me,
            "member_ids": other_ids,
            "member_count": len([m for m in members if m.get("userId")]),
            # a meeting chat's "Join" button (web_url is kept for deep links).
            "web_url": c.get("webUrl", "") or "",
            "join_url": (c.get("onlineMeetingInfo") or {}).get("joinWebUrl", "") or "",
        }

    def list_chat_messages(self, chat_id: str, *, limit: int = 30) -> list[dict]:
        return self.list_chat_messages_page(chat_id, limit=limit)[0]

    def list_chat_messages_page(self, chat_id: str, *, limit: int = 30,
                                page_token: str | None = None):
        """A page of a chat's messages, oldest-first within the page.

        Returns ``(messages, next_token)``; ``next_token`` (the Graph
        ``@odata.nextLink``) fetches the *older* page above the current one.

        Ordered by ``createdDateTime``: Graph's default for this listing is
        ``lastModifiedDateTime desc``, under which a reaction or edit on an old
        message pulled it into the newest page and the thread rendered it at
        the bottom, out of order (and paging skipped/duplicated around it)."""
        url = page_token or (f"/me/chats/{chat_id}/messages?$top={limit}"
                             "&$orderby=createdDateTime%20desc")
        data = self._get(url, SCOPES_CHAT)
        out = self._chat_rows(data.get("value", []), self._me_id(), chat_id)
        out.reverse()
        # Belt and braces: the view treats page[0] as the window start, so
        # guarantee chronological order (stable — same-second ties keep the
        # server's order).
        out.sort(key=lambda r: r.get("sent", "") or "")
        return out, data.get("@odata.nextLink")

    def _chat_rows(self, values, me: str, chat_id: str) -> list[dict]:
        """Graph chatMessage dicts -> view rows (server order kept). Each row
        also carries ``modified`` (lastModifiedDateTime), the watermark the
        modified-since poll advances on."""
        out = []
        for m in values:
            mtype = m.get("messageType")
            if mtype == "systemEventMessage":
                # Membership changes, renames, calls — Teams shows these as
                # centered status lines; dropping them hid who was added or
                # removed and when.
                row = self._system_event_row(m)
            elif mtype != "message":
                row = None
            elif m.get("deletedDateTime"):
                # Keep a placeholder instead of silently vanishing the bubble.
                user = (m.get("from") or {}).get("user") or {}
                row = {
                    "id": m.get("id", ""), "text": "", "markup": "",
                    "from": html.unescape(user.get("displayName", "") or ""),
                    "sent": m.get("createdDateTime", ""),
                    "is_mine": bool(user.get("id")) and user.get("id") == me,
                    "attachments": [], "reactions": [], "web_url": "",
                    "reply_to": None, "forward": None, "deleted": True,
                }
            else:
                row = self._chat_message_row(m, me, chat_id)
            if row is not None:
                row["modified"] = m.get("lastModifiedDateTime", "") or ""
                out.append(row)
        return out

    @staticmethod
    def _system_event_row(m: dict) -> dict | None:
        """A systemEventMessage as a centered status row ``{system: True,
        text}`` — member added/removed/left, chat renamed, call started/ended.
        Unknown event kinds return ``None`` (hidden) rather than noise."""
        detail = m.get("eventDetail") or {}
        dtype = (detail.get("@odata.type") or "").rsplit(".", 1)[-1]
        initiator = ((detail.get("initiator") or {}).get("user") or {})
        who = html.unescape(initiator.get("displayName") or "") or "Someone"

        def names() -> list[str]:
            return [html.unescape(u.get("displayName") or "") or "Someone"
                    for u in (detail.get("members") or [])]

        member_ids = [u.get("id") for u in (detail.get("members") or [])]
        text = None
        if dtype == "membersAddedEventMessageDetail":
            text = f"{who} added {', '.join(names())}"
            text += _shared_history_suffix(
                detail.get("visibleHistoryStartDateTime", ""),
                m.get("createdDateTime", ""))
        elif dtype == "membersDeletedEventMessageDetail":
            if member_ids and initiator.get("id") in member_ids:
                text = f"{names()[0]} left the chat"
            else:
                text = f"{who} removed {', '.join(names())}"
        elif dtype == "membersLeftEventMessageDetail":
            text = f"{', '.join(names())} left the chat"
        elif dtype == "chatRenamedEventMessageDetail":
            new_name = html.unescape(detail.get("chatDisplayName") or "")
            text = f"{who} renamed the chat to “{new_name}”"
        elif dtype == "callStartedEventMessageDetail":
            text = "Call started"
        elif dtype == "callEndedEventMessageDetail":
            text = "Call ended"
        if text is None:
            return None
        return {
            "id": m.get("id", ""), "text": text, "markup": "", "from": "",
            "sent": m.get("createdDateTime", ""), "is_mine": False,
            "attachments": [], "reactions": [], "web_url": "",
            "reply_to": None, "forward": None, "system": True,
        }

    def recent_chat_activity(self, *, max_chats: int = 8,
                             per_chat: int = 15) -> list[dict]:
        """A bounded scan of your most-recent chats for activity that targets
        *you*: reactions on your own messages and @mentions of you. Powers the
        Activity feed's Teams-style "X reacted to your message" / "X mentioned
        you" rows. Returns ``[{kind, chat_id, who, emoji, text, when}]`` newest
        first. Bounded to ``max_chats`` conversations (a handful of parallel
        calls) so it stays cheap enough to run on every feed load."""
        try:
            chats = self.list_chats(limit=max_chats)
        except GraphError:
            return []
        me = self._me_id()

        def scan(chat: dict) -> list[dict]:
            cid = chat.get("id", "")
            try:
                data = self._get(f"/me/chats/{cid}/messages?$top={per_chat}", SCOPES_CHAT)
            except GraphError:
                return []
            items: list[dict] = []
            for m in data.get("value", []):
                if m.get("messageType") != "message" or m.get("deletedDateTime"):
                    continue
                user = (m.get("from") or {}).get("user") or {}
                mine = bool(user.get("id")) and user.get("id") == me
                body = m.get("body") or {}
                text = (strip_html(body.get("content", ""))
                        if body.get("contentType") == "html"
                        else body.get("content", "")).strip()
                when = m.get("createdDateTime", "")
                if mine:
                    for r in m.get("reactions") or []:
                        ru = (r.get("user") or {}).get("user") or {}
                        if not ru.get("displayName") or ru.get("id") == me:
                            continue  # skip my own reactions / unnamed
                        rt = r.get("reactionType", "") or ""
                        items.append({
                            "kind": "reaction", "chat_id": cid,
                            "who": html.unescape(ru.get("displayName", "")),
                            "emoji": _REACTIONS.get(rt, rt),
                            "text": text[:90],
                            "when": r.get("createdDateTime", "") or when,
                        })
                for men in m.get("mentions") or []:
                    mu = (men.get("mentioned") or {}).get("user") or {}
                    if mu.get("id") == me:
                        items.append({
                            "kind": "mention", "chat_id": cid,
                            "who": html.unescape(user.get("displayName", "")),
                            "emoji": "", "text": text[:90], "when": when,
                        })
                        break
            return items

        out: list[dict] = []
        workers = min(6, max(1, len(chats)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(scan, chats):
                out.extend(res)
        out.sort(key=lambda i: i.get("when") or "", reverse=True)
        return out

    @staticmethod
    def _chat_message_row(m: dict, me_id: str, chat_id: str = "") -> dict:
        user = (m.get("from") or {}).get("user") or {}
        body = m.get("body") or {}
        content = body.get("content", "")
        is_html = body.get("contentType") == "html"
        reply_to, forward, _legacy = split_attachments(m)
        # Richer per-kind rows (file references, code snippets, cards) than
        # split_attachments' generic {name, url, content_type}.
        attachments = chat_attachment_rows(m)
        # Diagnostic: when a forwarded/embedded message isn't recognized it
        # collapses to a bare "attachment" chip. Set CLOUDY_DEBUG_CHAT=1 to dump
        # the raw attachment shapes so the parser can be taught the exact schema.
        if os.environ.get("CLOUDY_DEBUG_CHAT") and forward is None \
                and m.get("attachments"):
            try:
                print("[chat-debug] attachments:",
                      json.dumps(m.get("attachments"), indent=2)[:2000])
            except Exception:  # noqa: BLE001 - debug only
                pass
        # Strip the reply placeholder so the quoted text doesn't pollute the body
        # (we render the quote separately from ``reply_to``).
        if is_html:
            content = strip_reply_placeholder(content)
            content = _inline_emoji(content)
        text = strip_html(content) if is_html else content
        # Inline images (pasted screenshots, GIFs) live as <img> in the HTML body
        # via hosted contents. Resolve relative src= to the absolute, auth-gated
        # hosted-content URL so we can fetch + thumbnail them.
        if is_html and "<img" in content.lower():
            cid = m.get("chatId") or chat_id
            for tag in re.findall(r"(?is)<img\b[^>]*>", content):
                src = re.search(r"""src=["']([^"']+)["']""", tag, re.IGNORECASE)
                if not src:
                    continue
                url = html.unescape(src.group(1))
                if not url.lower().startswith("http"):
                    hc = re.search(r"hostedContents/([^/\"']+)", url)
                    if hc and cid and m.get("id"):
                        url = (f"{BASE_URL}/chats/{cid}/messages/{m['id']}"
                               f"/hostedContents/{hc.group(1)}/$value")
                gif = ("giphy" in tag.lower()
                       or urllib.parse.urlsplit(url).path.lower().endswith(".gif"))
                attachments.append({
                    "kind": "image", "name": "GIF" if gif else "Image", "url": url,
                    "content_type": "image/gif" if gif else "image"})
        # Reactions, collapsed to {emoji, count, mine, users}: ``mine`` drives
        # the toggle (click again = unsetReaction) and ``users`` the tooltip.
        reactions: dict = {}
        for r in m.get("reactions") or []:
            rt = r.get("reactionType", "") or ""
            emoji = _REACTIONS.get(rt, rt)
            if not emoji:
                continue
            ru = (r.get("user") or {}).get("user") or {}
            entry = reactions.setdefault(
                emoji, {"emoji": emoji, "count": 0, "mine": False, "users": [],
                        "reactors": []})
            entry["count"] += 1
            if ru.get("id") and ru.get("id") == me_id:
                entry["mine"] = True  # "You" — kept out of ``users``
                continue
            who = html.unescape(r.get("displayName") or ru.get("displayName") or "")
            entry["users"].append(who or ru.get("id", ""))
            # Per-person identity + time, for "X reacted to your message"
            # notifications (dedupe key = message/emoji/user; only reactions
            # created after the poll watermark notify).
            entry["reactors"].append({"id": ru.get("id", "") or "", "name": who,
                                      "at": r.get("createdDateTime", "") or ""})
        return {
            "id": m.get("id", ""),
            "text": text,
            "markup": html_to_pango(content) if is_html else "",
            "from": html.unescape(user.get("displayName", "") or ""),
            # Sender id: a quoted reply's messageReference names its author.
            "from_id": user.get("id", "") or "",
            "sent": m.get("createdDateTime", ""),
            # lastEditedDateTime is set when the sender edited the message —
            # the view renders a dim "(edited)" marker next to the timestamp.
            "edited": bool(m.get("lastEditedDateTime")),
            "is_mine": bool(user.get("id")) and user.get("id") == me_id,
            "importance": m.get("importance", "") or "normal",
            "attachments": attachments,
            "reactions": list(reactions.values()),
            "web_url": m.get("webUrl", "") or "",
            "reply_to": reply_to,
            "forward": forward,
        }

    def send_chat_message(self, chat_id: str, text: str) -> dict:
        return self._post(
            f"/me/chats/{chat_id}/messages",
            {"body": {"contentType": "text", "content": text}},
            SCOPES_CHAT,
        )

    def delete_chat_message(self, chat_id: str, message_id: str) -> None:
        """Soft-delete one of your own chat messages (Teams' delete)."""
        self._post(
            f"/me/chats/{chat_id}/messages/{message_id}/softDelete", None, SCOPES_CHAT)

    def edit_chat_message(self, chat_id: str, message_id: str, text: str,
                          content_html: str | None = None,
                          mentions=None) -> None:
        """Edit one of your own chat messages (PATCH, delegated). Pass
        ``content_html`` (+ ``mentions``) to keep formatting/@mentions — a
        plain-text PATCH flattens a formatted message."""
        if content_html is not None:
            body = {"body": {"contentType": "html", "content": content_html}}
            if mentions:
                body["mentions"] = mentions
        else:
            body = {"body": {"contentType": "text", "content": text}}
        self._patch(f"/me/chats/{chat_id}/messages/{message_id}", body, SCOPES_CHAT)

    def set_reaction(self, chat_id: str, message_id: str, emoji: str) -> None:
        """Add a Unicode emoji reaction to a chat message."""
        self._post(f"/chats/{chat_id}/messages/{message_id}/setReaction",
                   {"reactionType": emoji}, SCOPES_CHAT)

    def unset_reaction(self, chat_id: str, message_id: str, emoji: str) -> None:
        """Remove one of YOUR emoji reactions from a chat message (the toggle
        partner of :meth:`set_reaction` — same request shape, unsetReaction)."""
        self._post(f"/chats/{chat_id}/messages/{message_id}/unsetReaction",
                   {"reactionType": emoji}, SCOPES_CHAT)

    def list_chat_members(self, chat_id: str) -> list[dict]:
        """Members of a chat as ``[{id, name, membership_id, email}]``.

        Source for @mentions, presence and the people roster; ``membership_id``
        (the conversationMember id, distinct from the AAD user id) is what
        :meth:`remove_chat_member` deletes."""
        data = self._get_all(f"/me/chats/{chat_id}/members", SCOPES_CHAT)
        out = []
        for m in data:
            uid, name = m.get("userId"), m.get("displayName", "")
            if uid and name:
                out.append({
                    "id": uid,
                    "name": html.unescape(name),
                    "membership_id": m.get("id", ""),
                    "email": m.get("email", "") or "",
                })
        return out

    # -- presence ---------------------------------------------------------
    def get_presences(self, user_ids) -> dict:
        """Batch-fetch presence for ``user_ids`` (AAD object ids).

        Returns ``{user_id: {"availability": str, "activity": str}}``. Needs
        ``Presence.Read.All`` (the only delegated option). Up to 650 ids per
        call — the view passes the handful of people in the visible chats."""
        ids = [u for u in dict.fromkeys(user_ids) if u]  # dedupe, drop blanks
        if not ids:
            return {}
        data = self._post("/communications/getPresencesByUserId",
                           {"ids": ids}, SCOPES_PRESENCE)
        out = {}
        for p in data.get("value", []):
            pid = p.get("id")
            if pid:
                out[pid] = {
                    "availability": p.get("availability", "") or "",
                    "activity": p.get("activity", "") or "",
                }
        return out

    # -- own presence (publish) ----------------------------------------
    # Two independent Graph layers, aggregated server-side by Teams:
    # * the app's *presence session* (setPresence/clearPresence, keyed by
    #   sessionId = our Azure client id) — what makes a Cloudy-only user show
    #   Available/Away instead of decaying to Offline;
    # * the user's *preferred presence* (setUserPreferredPresence) — the manual
    #   status picker; it overrides every session until it expires or is reset.
    def get_my_presence(self) -> dict:
        """The signed-in user's aggregated presence ``{availability,
        activity}`` (``Presence.Read`` — covered by Presence.Read.All)."""
        data = self._get("/me/presence", SCOPES_PRESENCE)
        return {"availability": data.get("availability", "") or "",
                "activity": data.get("activity", "") or ""}

    def set_session_presence(self, session_id: str, availability: str,
                             activity: str, expiration: str = "PT10M") -> None:
        """Publish this app's presence session. Valid pairs for setPresence:
        Available/Available, Away/Away, Busy/InACall, Busy/InAConferenceCall,
        DoNotDisturb/Presenting. ``expiration`` is an ISO-8601 duration
        (Graph allows 5–240 min); the caller refreshes before it lapses."""
        self._post("/me/presence/setPresence", {
            "sessionId": session_id, "availability": availability,
            "activity": activity, "expirationDuration": expiration,
        }, SCOPES_PRESENCE_WRITE)

    def clear_session_presence(self, session_id: str) -> None:
        """End this app's presence session (on quit)."""
        self._post("/me/presence/clearPresence", {"sessionId": session_id},
                   SCOPES_PRESENCE_WRITE)

    # availability -> the activity Graph requires with it.
    PREFERRED_ACTIVITY = {
        "Available": "Available", "Busy": "Busy",
        "DoNotDisturb": "DoNotDisturb", "BeRightBack": "BeRightBack",
        "Away": "Away", "Offline": "OffWork",
    }

    def set_preferred_presence(self, availability: str,
                               expiration: str | None = None) -> None:
        """Manual status ("Appear offline" = Offline/OffWork). ``expiration``
        is an ISO-8601 duration; ``None`` leaves Graph's own default (1 day
        for Busy/DoNotDisturb, 7 days for the rest)."""
        body = {"availability": availability,
                "activity": self.PREFERRED_ACTIVITY.get(availability, availability)}
        if expiration:
            body["expirationDuration"] = expiration
        self._post("/me/presence/setUserPreferredPresence", body,
                   SCOPES_PRESENCE_WRITE)

    def clear_preferred_presence(self) -> None:
        """Drop the manual status (back to the automatic, session-driven one)."""
        self._post("/me/presence/clearUserPreferredPresence", None,
                   SCOPES_PRESENCE_WRITE)

    # -- modified-since (live reactions / edits / deletes) ---------------
    def chat_messages_modified_since(self, chat_id: str, since: str, *,
                                     limit: int = 50):
        """Messages of ``chat_id`` modified after ``since`` (reactions, edits,
        soft-deletes and new posts all bump lastModifiedDateTime), newest
        change first. Returns ``(rows, newest_modified)``; ``newest_modified``
        is the next watermark ("" when nothing changed). Rows use the same
        shape as :meth:`list_chat_messages_page`. A 400 means the tenant/API
        rejected the filter — callers fall back to page-only polling."""
        data = self._get(modified_since_url(chat_id, since, limit), SCOPES_CHAT)
        rows = self._chat_rows(data.get("value", []), self._me_id(), chat_id)
        newest = max((r.get("modified", "") or "" for r in rows), default="")
        return rows, newest

    # -- read state -------------------------------------------------------
    def _tenant_id(self) -> str:
        """The signed-in user's tenant id, decoded from the access token's
        ``tid`` claim (cached). Needed for the markChatReadForUser identity."""
        cached = getattr(self, "_cached_tenant_id", None)
        if cached is not None:  # "" is a valid (resolved-but-empty) result
            return cached
        token = self._token_provider(SCOPES_CHAT) or ""
        tid = ""
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)  # pad base64
            claims = json.loads(base64.urlsafe_b64decode(payload))
            tid = claims.get("tid", "") or ""
        except Exception:  # noqa: BLE001 - best-effort; same-tenant works w/o it
            tid = ""
        self._cached_tenant_id = tid
        return tid

    def mark_chat_read(self, chat_id: str) -> None:
        """Mark a chat read for the signed-in user (clears unread across all
        their devices, not just this one)."""
        user = {"id": self._me_id()}
        tid = self._tenant_id()
        if tid:
            user["tenantId"] = tid
        self._post(f"/chats/{chat_id}/markChatReadForUser", {"user": user},
                   SCOPES_CHAT)

    # -- group chats ------------------------------------------------------
    def start_group_chat(self, recipients, topic: str = "",
                         text: str = "") -> str:
        """Create a group chat with ``recipients`` (UPNs/emails) and an optional
        ``topic``, then send ``text``. Returns the new chat id."""
        me = self._me_id()
        members = [
            {"@odata.type": "#microsoft.graph.aadUserConversationMember",
             "roles": ["owner"],
             "user@odata.bind": _user_bind(me)},
        ]
        for r in recipients:
            members.append(
                {"@odata.type": "#microsoft.graph.aadUserConversationMember",
                 "roles": ["owner"],
                 "user@odata.bind": _user_bind(r)})
        body = {"chatType": "group", "members": members}
        if topic:
            body["topic"] = topic
        chat = self._post("/chats", body, SCOPES_CHAT)
        chat_id = chat.get("id", "")
        if chat_id and text:
            self.send_chat_message(chat_id, text)
        return chat_id

    def add_chat_member(self, chat_id: str, recipient: str,
                        share_history: bool = True) -> None:
        """Add a user (UPN/email) to a group chat. ``share_history`` controls
        whether they can see messages sent before they joined."""
        body = {
            "@odata.type": "#microsoft.graph.aadUserConversationMember",
            "roles": ["owner"],
            "user@odata.bind": _user_bind(recipient),
        }
        if share_history:
            body["visibleHistoryStartDateTime"] = "0001-01-01T00:00:00Z"
        self._post(f"/chats/{chat_id}/members", body, SCOPES_CHAT)

    def remove_chat_member(self, chat_id: str, membership_id: str) -> None:
        """Remove a member (by conversationMember id) from a group chat."""
        self._delete(f"/chats/{chat_id}/members/{membership_id}", SCOPES_CHAT)

    def rename_chat(self, chat_id: str, topic: str) -> None:
        """Set a group chat's topic (its display name)."""
        self._patch(f"/chats/{chat_id}", {"topic": topic}, SCOPES_CHAT)

    def send_chat_html(self, chat_id: str, content_html: str,
                      mentions=None, images=None, file_attachments=None,
                      reply_to=None) -> dict:
        """Send an HTML message (carries @mentions, inline images, file
        attachments and/or a quoted reply).

        ``content_html`` already contains the escaped text + any ``<at>`` tags;
        ``mentions`` is the Graph mentions array; ``images`` is ``[(bytes, ctype)]``
        (rendered inline as hosted contents); ``file_attachments`` is a list of
        ``{id, name, contentUrl}`` reference attachments (already uploaded to the
        user's OneDrive via :meth:`upload_chat_file`). ``reply_to`` is the
        message being answered (``{id, text, from, from_id}``) — sent as a
        Teams ``messageReference`` so it renders as a real reply quote."""
        attachments = []
        if reply_to and reply_to.get("id"):
            rid = str(reply_to["id"])
            sender = {"userIdentityType": "aadUser",
                      "displayName": reply_to.get("from") or ""}
            if reply_to.get("from_id"):
                sender["id"] = reply_to["from_id"]
            attachments.append({
                "id": rid, "contentType": "messageReference",
                "contentUrl": None, "name": None, "thumbnailUrl": None,
                "content": json.dumps({
                    "messageId": rid,
                    "messagePreview": (reply_to.get("text") or "")[:200],
                    "messageSender": {"user": sender},
                }),
            })
            # The quote placeholder leads the body, like Teams' own replies.
            content_html = f'<attachment id="{rid}"></attachment>' + content_html
        for i, (data, ctype) in enumerate(images or [], start=1):
            content_html += (
                f'<img src="../hostedContents/{i}/$value" style="max-width:400px">')
        # Each reference attachment needs an <attachment> placeholder in the body
        # whose id matches its entry, or Graph rejects the message.
        for att in file_attachments or []:
            content_html += f'<attachment id="{att["id"]}"></attachment>'
        body = {"body": {"contentType": "html", "content": content_html}}
        if mentions:
            body["mentions"] = mentions
        if images:
            body["hostedContents"] = [{
                "@microsoft.graph.temporaryId": str(i),
                "contentBytes": base64.b64encode(data).decode(),
                "contentType": ctype or "image/png",
            } for i, (data, ctype) in enumerate(images, start=1)]
        attachments += [{
            "id": att["id"], "contentType": "reference",
            "contentUrl": att["contentUrl"], "name": att["name"],
        } for att in file_attachments or []]
        if attachments:
            body["attachments"] = attachments
        return self._post(f"/me/chats/{chat_id}/messages", body, SCOPES_CHAT)

    # Teams stores chat attachments in this OneDrive folder; we do the same so the
    # files show up alongside the ones Teams itself uploads.
    _CHAT_FILES_FOLDER = "Microsoft Teams Chat Files"
    # Up to this size a file goes up in one PUT; bigger files use an upload
    # session (chunked, resumable per chunk, progress-reporting). Graph's
    # simple upload is documented for small files, so stay conservative.
    _SIMPLE_UPLOAD_MAX = 4 * 1024 * 1024
    _CHAT_UPLOAD_CHUNK = 10 * 327_680  # session chunks must be 320 KiB multiples

    @staticmethod
    def _safe_upload_name(filename: str) -> str:
        name = os.path.basename(filename or "") or "file"
        name = _BAD_NAME_CHARS.sub("_", name).strip(" .") or "file"
        return name

    def upload_chat_file(self, filename: str, data, content_type: str = "",
                         chat_id: str = "", progress=None) -> dict:
        """Upload a file to the user's OneDrive 'Microsoft Teams Chat Files'
        folder and return a reference-attachment dict ``{id, name, contentUrl}``
        for :meth:`send_chat_html`. This is how non-image files are sent to a
        chat (images go inline via hosted contents instead). Pass ``chat_id``
        so the chat's members are granted access to the file — a reference
        attachment is just a link into *your* OneDrive, and without an explicit
        permission grant every recipient gets a 403 when opening it (Teams
        itself does this grant when you attach a file).

        ``data`` is the file's bytes OR a local path (streamed in chunks, so a
        multi-GB file never sits in memory). ``progress(sent, total)`` is
        called from this (worker) thread after each chunk."""
        name = self._safe_upload_name(filename)
        safe = urllib.parse.quote(name)
        folder = urllib.parse.quote(self._CHAT_FILES_FOLDER)
        with contextlib.ExitStack() as stack:
            if isinstance(data, (bytes, bytearray, memoryview)):
                blob = bytes(data)
                size = len(blob)

                def read(off, n):
                    return blob[off:off + n]
            else:
                path = os.fspath(data)
                size = os.path.getsize(path)
                fh = stack.enter_context(open(path, "rb"))

                def read(off, n):
                    fh.seek(off)
                    return fh.read(n)
            if size <= self._SIMPLE_UPLOAD_MAX:
                item = self._put_bytes(
                    f"/me/drive/root:/{folder}/{safe}:/content"
                    "?@microsoft.graph.conflictBehavior=rename",
                    read(0, size), content_type or "application/octet-stream",
                    SCOPES_FILES)
                if progress is not None:
                    progress(size, size)
            else:
                item = self._upload_session(folder, safe, name, size, read,
                                            progress)
        if chat_id and item.get("id"):
            self._grant_chat_file_access(item["id"], chat_id)
        # Teams keys the <attachment> placeholder on the driveItem eTag's GUID;
        # fall back to the item id if the eTag isn't in the expected shape.
        etag = item.get("eTag", "") or ""
        m = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}", etag)
        att_id = m.group(0) if m else item.get("id", "")
        return {
            "id": att_id,
            "name": item.get("name", name),
            "contentUrl": item.get("webUrl", ""),
        }

    def _upload_session(self, folder: str, safe: str, name: str, size: int,
                        read, progress) -> dict:
        """Chunked OneDrive upload (createUploadSession + Content-Range PUTs).
        The last chunk's response is the created driveItem."""
        sess = self._post(
            f"/me/drive/root:/{folder}/{safe}:/createUploadSession",
            {"item": {"@microsoft.graph.conflictBehavior": "rename",
                      "name": name}}, SCOPES_FILES)
        url = sess.get("uploadUrl")
        if not url:
            raise GraphError("upload session came back without an uploadUrl")
        item: dict = {}
        off = 0
        while off < size:
            part = read(off, self._CHAT_UPLOAD_CHUNK)
            if not part:
                raise GraphError("file shrank while uploading")
            item = self._put_chunk(url, part, off, size)
            off += len(part)
            if progress is not None:
                progress(off, size)
        if not item.get("id"):
            raise GraphError("upload finished without a file item")
        return item

    def _grant_chat_file_access(self, item_id: str, chat_id: str) -> None:
        """Give a chat's members permission on a just-uploaded file. Prefer a
        per-member invite (mirrors what Teams grants); fall back to an
        organization-scope view link when that fails (guest members, tenants
        that block direct sharing). Best-effort — the message still sends."""
        try:
            me = self._me_id()
            recipients = [
                {"email": m["email"]}
                for m in self.list_chat_members(chat_id)
                if m.get("email") and m.get("id") != me
            ]
        except GraphError:
            recipients = []
        invite = {"requireSignIn": True, "sendInvitation": False,
                  "roles": ["write"]}
        if recipients:
            try:
                self._post(f"/me/drive/items/{item_id}/invite",
                           {**invite, "recipients": recipients}, SCOPES_FILES)
                return
            except GraphError:
                pass
            # One unshareable member (an external guest, a blocked domain)
            # fails the whole batch — grant the others one by one.
            granted = 0
            for r in recipients:
                try:
                    self._post(f"/me/drive/items/{item_id}/invite",
                               {**invite, "recipients": [r]}, SCOPES_FILES)
                    granted += 1
                except GraphError:
                    pass
            if granted == len(recipients):
                return
        try:
            self._post(f"/me/drive/items/{item_id}/createLink",
                       {"type": "view", "scope": "organization"}, SCOPES_FILES)
        except GraphError:
            pass

    # -- received file attachments (reference links) ----------------------
    def download_chat_file(self, url: str) -> bytes:
        """Download a reference attachment (a SharePoint/OneDrive link) through
        Graph's ``/shares`` API — the URL itself needs a SharePoint session."""
        return self.fetch_bytes(
            f"{BASE_URL}/shares/{_share_id(url)}/driveItem/content", SCOPES_FILES)

    def chat_file_thumbnail(self, url: str) -> bytes:
        """A large preview thumbnail of a reference attachment (images, PDFs,
        Office docs) — far cheaper than downloading a full-size photo."""
        return self.fetch_bytes(
            f"{BASE_URL}/shares/{_share_id(url)}/driveItem/thumbnails/0/large/content",
            SCOPES_FILES)

    def chat_file_info(self, url: str) -> dict:
        """``{name, size, web_url}`` of a reference attachment."""
        data = self._get(f"/shares/{_share_id(url)}/driveItem"
                         "?$select=name,size,webUrl", SCOPES_FILES)
        return {"name": data.get("name", "") or "",
                "size": int(data.get("size") or 0),
                "web_url": data.get("webUrl", "") or ""}

    # -- pinned messages ---------------------------------------------------
    def list_pinned_messages(self, chat_id: str) -> list[dict]:
        """The chat's pinned messages as ``[{pin_id, message}]`` (message =
        the same row shape as the thread), newest pin first."""
        data = self._get(f"/chats/{chat_id}/pinnedMessages?$expand=message",
                         SCOPES_CHAT)
        me = self._me_id()
        out = []
        for p in data.get("value", []):
            msg = p.get("message") or {}
            if not msg or msg.get("deletedDateTime"):
                continue
            out.append({"pin_id": p.get("id", ""),
                        "message": self._chat_message_row(msg, me, chat_id)})
        return out

    def pin_chat_message(self, chat_id: str, message_id: str) -> dict:
        return self._post(f"/chats/{chat_id}/pinnedMessages", {
            "message@odata.bind":
                f"{BASE_URL}/chats/{chat_id}/messages/{message_id}"}, SCOPES_CHAT)

    def unpin_chat_message(self, chat_id: str, pin_id: str) -> None:
        self._delete(f"/chats/{chat_id}/pinnedMessages/{pin_id}", SCOPES_CHAT)

    # -- leave / hide ------------------------------------------------------
    def leave_chat(self, chat_id: str) -> None:
        """Leave a group chat (delete your own conversationMember)."""
        me = self._me_id()
        mid = next((m.get("membership_id") for m in self.list_chat_members(chat_id)
                    if m.get("id") == me), None)
        if not mid:
            raise GraphError("You're not a member of this chat.")
        self.remove_chat_member(chat_id, mid)

    def hide_chat(self, chat_id: str) -> None:
        """Hide a chat from your list (Teams' "Hide"; a new message unhides)."""
        user = {"id": self._me_id()}
        tid = self._tenant_id()
        if tid:
            user["tenantId"] = tid
        self._post(f"/chats/{chat_id}/hideForUser", {"user": user}, SCOPES_CHAT)

    def search_messages(self, query: str, *, limit: int = 25) -> list[dict]:
        """Server-side search across the user's chat messages (Microsoft Search).

        Returns ``[{chat_id, message_id, from, snippet, sent}]``."""
        body = {"requests": [{
            "entityTypes": ["chatMessage"],
            "query": {"queryString": query},
            "from": 0, "size": limit,
        }]}
        data = self._post("/search/query", body, SCOPES_CHAT)
        out = []
        for resp in data.get("value", []):
            for container in resp.get("hitsContainers", []):
                for hit in container.get("hits", []):
                    r = hit.get("resource", {})
                    sender = ((r.get("from") or {}).get("user") or {})
                    summary = hit.get("summary") or strip_html(
                        (r.get("body") or {}).get("content", ""))
                    out.append({
                        "chat_id": r.get("chatId", ""),
                        "message_id": r.get("id", ""),
                        "from": html.unescape(sender.get("displayName", "") or ""),
                        "snippet": strip_html(summary),
                        "sent": r.get("createdDateTime", ""),
                    })
        return out
