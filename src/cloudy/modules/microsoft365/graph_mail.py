# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Mail domain of the Graph client: folders, messages, attachments,
compose/reply, and contacts for autocomplete."""

from __future__ import annotations

import base64
import html
import urllib.error
import urllib.parse
import urllib.request
from gettext import gettext as _

from .graph_http import BASE_URL, GraphError, _split_id, _StripAuthOnRedirect

from ...core.mailtools import (
    DEFAULT_SORT,
    graph_list_query,
    header_value,
    parse_list_unsubscribe,
)
from ...core.auth.msal_graph import (
    SCOPES_GROUPS,
    SCOPES_MAIL,
    SCOPES_MAIL_SHARED,
)


def _ical_dt(dt, all_day: bool = False) -> str:
    """Graph start/end value → iCal basic format (UTC gets a ``Z``).

    Accepts BOTH shapes an eventMessage exposes: the expanded event's
    ``dateTimeTimeZone`` dict (``{"dateTime", "timeZone"}``) and the bare
    ``Edm.DateTimeOffset`` string of ``startDateTime``/``endDateTime`` — the
    latter is a plain ``str`` (not a dict), which used to raise
    ``AttributeError`` in the invite-card builder. ``None``/empty → ``""``."""
    raw, utc = "", False
    if isinstance(dt, str):
        raw, utc = dt, dt.rstrip().endswith("Z")
    elif dt:
        raw = dt.get("dateTime") or ""
        utc = dt.get("timeZone") == "UTC"
    val = (raw or "")[:19]
    if not val:
        return ""
    if all_day:
        # An all-day invite is a DATE, not an instant: emitting the expanded
        # event's UTC midnight as ``…T000000Z`` showed it on the PREVIOUS day
        # for anyone west of UTC once converted to local time.
        return val[:10].replace("-", "")
    compact = val.replace("-", "").replace(":", "")
    return compact + ("Z" if utc else "")


def display_addr(name: str, addr: str) -> str:
    """``Name <addr>`` for an editable recipient field — the display name
    quoted when it holds list separators/specials, but NOT RFC 2047-encoded
    (``email.utils.formataddr`` turns "Zoë" into ``=?utf-8?b?…?=``)."""
    name = (name or "").strip()
    if not name or name.lower() == (addr or "").lower():
        return addr
    if any(ch in name for ch in ',;:<>@"()[]\\'):
        name = '"%s"' % name.replace("\\", "\\\\").replace('"', '\\"')
    return f"{name} <{addr}>"


class GraphMailMixin:
    # -- Mail -------------------------------------------------------------
    # Surface the everyday folders first; everything else falls in alphabetically.
    _FOLDER_PRIORITY = {
        "Inbox": 0, "Drafts": 1, "Sent Items": 2, "Archive": 3,
        "Deleted Items": 4, "Junk Email": 5, "Outbox": 6,
    }

    def list_folders(self) -> list[dict]:
        """Personal mail folders: ``[{id, name, unread}]``, inbox first.

        M365 group mailboxes are surfaced separately via :meth:`list_groups`
        (the Mail view shows them under a dedicated "Groups" tab)."""
        folders = self.list_mail_folders()
        folders.sort(
            key=lambda f: (self._FOLDER_PRIORITY.get(f["name"], 99), f["name"].lower())
        )
        return folders

    def list_groups(self) -> list[dict]:
        """M365 (Unified) groups the user belongs to: ``[{id, name}]``.

        These have a shared mailbox (conversations) and a group calendar.
        Needs Group.Read.All (usually admin-consented).
        """
        groups = self._get_all(
            "/me/memberOf?$select=id,displayName,groupTypes,mailEnabled&$top=100",
            SCOPES_GROUPS,
        )
        out = []
        for g in groups:
            if g.get("@odata.type") != "#microsoft.graph.group":
                continue
            if "Unified" not in (g.get("groupTypes") or []):
                continue  # only M365 groups have a mailbox + calendar
            out.append({"id": g["id"], "name": g.get("displayName", "")})
        out.sort(key=lambda g: g["name"].lower())
        return out

    def list_mail_folders(self) -> list[dict]:
        return self._mail_folders("/me/mailFolders", SCOPES_MAIL)

    def list_shared_folders(self, address: str) -> list[dict]:
        """Folders of a shared/other mailbox you have delegated access to.
        Folder ids are prefixed ``shared:<address>:`` (needs Mail.ReadWrite.Shared)."""
        folders = self._mail_folders(f"/users/{address}/mailFolders", SCOPES_MAIL_SHARED)
        for f in folders:
            f["id"] = f"shared:{address}:{f['id']}"
        folders.sort(
            key=lambda f: (self._FOLDER_PRIORITY.get(f["name"], 99), f["name"].lower())
        )
        return folders

    # How deep to walk nested mail folders (Inbox / Projects / 2026 / …).
    _MAX_FOLDER_DEPTH = 4

    # Locale-independent well-known folder aliases the Mail view keys on: the
    # Graph id is opaque and the display name is localized ("Posteingang").
    # Drafts reopens into the composer; Deleted Items / Junk get "Restore";
    # system folders can't be renamed/deleted.
    _WELL_KNOWN = ("inbox", "drafts", "sentitems", "deleteditems",
                   "junkemail", "archive", "outbox")

    def _mail_folders(self, base: str, scopes) -> list[dict]:
        from concurrent.futures import ThreadPoolExecutor

        folders = self._folder_tree(base, scopes)

        def resolve(alias):
            try:
                return alias, self._get(f"{base}/{alias}?$select=id",
                                        scopes).get("id")
            except GraphError:
                return alias, None  # e.g. no Archive folder provisioned yet

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = dict(pool.map(resolve, self._WELL_KNOWN))
        by_id = {wk_id: alias for alias, wk_id in ids.items() if wk_id}
        for f in folders:
            alias = by_id.get(f["id"])
            if alias:
                f["well_known"] = alias
        return folders

    # -- folder management (create / rename / delete) ---------------------
    @staticmethod
    def _folder_scope(folder_id: str):
        """(api base, raw folder id, scopes) for a personal/shared folder id."""
        if folder_id.startswith("shared:"):
            _, address, raw = _split_id(folder_id, 3)
            return f"/users/{address}", raw, SCOPES_MAIL_SHARED
        return "/me", folder_id, SCOPES_MAIL

    def create_folder(self, name: str, parent_id: str | None = None) -> dict:
        """Create a mail folder (top-level, or under ``parent_id``)."""
        if parent_id:
            base, raw, scopes = self._folder_scope(parent_id)
            path = f"{base}/mailFolders/{raw}/childFolders"
        else:
            base, scopes = "/me", SCOPES_MAIL
            path = f"{base}/mailFolders"
        data = self._post(path, {"displayName": name}, scopes)
        return {"id": data.get("id", ""), "name": data.get("displayName", name)}

    def rename_folder(self, folder_id: str, name: str) -> None:
        base, raw, scopes = self._folder_scope(folder_id)
        self._patch(f"{base}/mailFolders/{raw}", {"displayName": name}, scopes)

    def delete_folder(self, folder_id: str) -> None:
        """Delete a folder — Exchange moves it (and its mail) to Deleted Items."""
        base, raw, scopes = self._folder_scope(folder_id)
        self._delete(f"{base}/mailFolders/{raw}", scopes)

    def _folder_tree(self, base: str, scopes, *, prefix: str = "",
                     depth: int = 0, url: str | None = None) -> list[dict]:
        """Flatten the folder hierarchy into "Parent / Child" entries.
        ``/mailFolders`` returns TOP-LEVEL folders only, so anything filed
        under a subfolder (everyday Outlook practice) used to be invisible.
        Recurses only into folders that report children, bounded by depth."""
        sel = "$select=id,displayName,unreadItemCount,childFolderCount"
        items = self._get_all(f"{url or base}?$top=50&{sel}", scopes)
        out = []
        for f in items:
            name = f"{prefix}{f.get('displayName', '')}"
            out.append({"id": f["id"], "name": name,
                        "unread": f.get("unreadItemCount", 0),
                        "well_known": ""})
            if f.get("childFolderCount") and depth < self._MAX_FOLDER_DEPTH:
                out.extend(self._folder_tree(
                    base, scopes, prefix=f"{name} / ", depth=depth + 1,
                    url=f"{base}/{f['id']}/childFolders"))
        return out

    def inbox_unread(self) -> int:
        """Unread message count of the personal Inbox (cheap single call)."""
        data = self._get(
            "/me/mailFolders/inbox?$select=unreadItemCount", SCOPES_MAIL)
        return int(data.get("unreadItemCount", 0) or 0)

    def list_messages(self, folder_id: str = "inbox", *, limit: int = 25) -> list[dict]:
        return self.list_messages_page(folder_id, limit=limit)[0]

    # Server-side list filters (the Mail view's All / Unread / Flagged /
    # Attachments switch). Graph requires the $orderby property to lead the
    # $filter, hence the always-true receivedDateTime clause in front.
    _LIST_FILTERS = {
        "unread": "isRead eq false",
        "flagged": "flag/flagStatus eq 'flagged'",
        "attachments": "hasAttachments eq true",
        # Focused Inbox: Exchange's own classification of each message.
        "focused": "inferenceClassification eq 'focused'",
        "other": "inferenceClassification eq 'other'",
    }

    def list_messages_page(self, folder_id: str = "inbox", *, limit: int = 25,
                           page_token: str | None = None, query: str = "",
                           filter_kind: str = "", sort: str = ""):
        """Return ``(messages, next_token)`` for a mail folder page.
        ``filter_kind`` is ``""``/``unread``/``flagged``/``attachments``/
        ``focused``/``other``; ``sort`` a ``core.mailtools.GRAPH_SORTS`` key
        (date / date_asc / from / subject / importance). A page token is the
        full nextLink, so later pages keep the first page's order."""
        if folder_id.startswith("group:"):
            return self._list_group_threads(
                folder_id.split(":", 1)[1], limit, page_token)
        if folder_id.startswith("shared:"):
            _, address, fid = _split_id(folder_id, 3)
            return self._list_folder_messages(
                f"/users/{address}", fid, limit, id_prefix=f"shared:{address}:",
                scopes=SCOPES_MAIL_SHARED, url=page_token, query=query,
                filter_kind=filter_kind, sort=sort)
        return self._list_folder_messages("/me", folder_id, limit, url=page_token,
                                          query=query, filter_kind=filter_kind,
                                          sort=sort)

    _LIST_SELECT = ("subject,from,receivedDateTime,bodyPreview,isRead,importance,"
                    "flag,hasAttachments,categories,conversationId,"
                    "inferenceClassification")

    def _list_folder_messages(self, scope_base: str, folder_id: str, limit: int,
                              *, id_prefix: str = "", scopes=SCOPES_MAIL,
                              url: str | None = None, query: str = "",
                              filter_kind: str = "", sort: str = ""):
        # A page_token is a full @odata.nextLink (absolute URL); otherwise build
        # page 1. Keep $/commas literal (Graph-friendly); only values with spaces
        # (the orderby direction, the search string) need encoding — a raw space
        # makes urllib reject the URL.
        if url is None:
            select = self._LIST_SELECT
            if query:
                # $search ranks by relevance and cannot be combined with
                # $orderby (nor $filter); the KQL value must be double-quoted
                # and encoded. Property restrictions (from:, subject:,
                # hasattachments:true, received>=…) work inside the quotes.
                # An embedded '"' would end the KQL phrase early (Graph 400);
                # backslash-escape it inside the quoted value.
                kql = query
                if filter_kind == "attachments":
                    kql = f"{kql} hasattachments:true"
                kql = kql.replace("\\", "\\\\").replace('"', '\\"')
                search = urllib.parse.quote(f'"{kql}"')
                url = (
                    f"{scope_base}/mailFolders/{folder_id}/messages"
                    f"?$top={limit}&$select={select}&$search={search}"
                )
            else:
                url = self._sorted_list_url(scope_base, folder_id, limit,
                                            sort, filter_kind)
        try:
            data = self._get(url, scopes)
        except GraphError as exc:
            # A non-date sort combined with a filter can be refused by
            # Exchange ("restriction or sort order is too complex"): fall back
            # to the newest-first listing rather than an empty folder.
            if (not query and url and not url.startswith("http")
                    and sort not in ("", DEFAULT_SORT)
                    and str(exc).startswith("Graph 400")):
                url = self._sorted_list_url(scope_base, folder_id, limit,
                                            DEFAULT_SORT, filter_kind)
                data = self._get(url, scopes)
            else:
                raise
        out = []
        for m in data.get("value", []):
            if not m.get("id"):
                continue  # a malformed item must not sink the whole page
            row = self._message_row(m)
            row["id"] = f"{id_prefix}{m['id']}"
            out.append(row)
        if query and filter_kind in ("unread", "flagged"):
            # $search can't carry these, so narrow the result page locally.
            key = "is_read" if filter_kind == "unread" else "starred"
            want = filter_kind == "flagged"
            out = [r for r in out if bool(r.get(key)) == want]
        elif query and filter_kind in ("focused", "other"):
            out = [r for r in out if r.get("focused") == filter_kind]
        return out, data.get("@odata.nextLink")

    def _sorted_list_url(self, scope_base: str, folder_id: str, limit: int,
                         sort: str, filter_kind: str) -> str:
        """Page-1 URL of a folder listing in ``sort`` order, narrowed by the
        list filter. Graph wants the $orderby property to lead the $filter,
        hence ``graph_list_query``'s always-true lead clause."""
        params = graph_list_query(sort or DEFAULT_SORT,
                                  self._LIST_FILTERS.get(filter_kind, ""))
        url = (f"{scope_base}/mailFolders/{folder_id}/messages"
               f"?$top={limit}&$select={self._LIST_SELECT}"
               f"&$orderby={urllib.parse.quote(params['$orderby'], safe='/,')}")
        if "$filter" in params:
            url += f"&$filter={urllib.parse.quote(params['$filter'])}"
        return url

    @staticmethod
    def _message_row(m: dict) -> dict:
        sender = m.get("from", {}).get("emailAddress", {}) if m.get("from") else {}
        return {
            "id": m.get("id", ""),
            # `or`, not a .get default: Graph sends "subject": null, and
            # html.unescape(None) raised — losing the whole page.
            "subject": html.unescape(m.get("subject") or "(no subject)"),
            "from": html.unescape(sender.get("name") or sender.get("address", "")),
            "received": m.get("receivedDateTime", ""),
            "preview": html.unescape(m.get("bodyPreview") or ""),
            "is_read": m.get("isRead", True),
            "important": m.get("importance") == "high",
            "starred": (m.get("flag") or {}).get("flagStatus") == "flagged",
            "has_attachments": bool(m.get("hasAttachments")),
            "categories": [c for c in (m.get("categories") or []) if c],
            "conversation_id": m.get("conversationId") or "",
            "focused": m.get("inferenceClassification") or "",
            # Derived-type marker: meeting invites/updates/cancellations come
            # back as microsoft.graph.eventMessage* — even under $select the
            # OData type annotation is present for derived types, so the list
            # can show a calendar marker without extra requests.
            "meeting": "eventmessage" in (m.get("@odata.type") or "").lower(),
        }

    def _list_group_threads(self, group_id: str, limit: int,
                            page_token: str | None = None):
        """A group mailbox's conversation threads, shaped like messages."""
        url = page_token or f"/groups/{group_id}/threads?$top={limit}"
        data = self._get(url, SCOPES_GROUPS)
        out = []
        for t in data.get("value", []):
            if not t.get("id"):
                continue
            senders = t.get("uniqueSenders") or []
            out.append({
                "id": f"group:{group_id}:{t['id']}",
                "subject": html.unescape(t.get("topic", "") or "(no subject)"),
                "from": html.unescape(senders[-1] if senders else ""),
                "received": t.get("lastDeliveredDateTime", ""),
                "preview": html.unescape(t.get("preview") or ""),
                "is_read": True,  # group conversations have no per-user read state
                "important": False,
                "starred": False,
            })
        # Threads aren't reliably ordered server-side; newest first locally.
        out.sort(key=lambda m: m.get("received", ""), reverse=True)
        return out, data.get("@odata.nextLink")

    def _get_group_thread(self, message_id: str) -> dict:
        """Render a whole group conversation thread (all posts) as one message."""
        _, group_id, thread_id = _split_id(message_id, 3)
        data = self._get(
            f"/groups/{group_id}/threads/{thread_id}?$expand=posts", SCOPES_GROUPS
        )
        posts = data.get("posts", []) or []
        parts, first_from = [], ""
        for p in posts:
            sender = (p.get("from") or {}).get("emailAddress", {})
            name = sender.get("name") or sender.get("address", "")
            first_from = first_from or name
            when = p.get("receivedDateTime", "")
            body = (p.get("body") or {}).get("content", "")
            parts.append(
                "<div style='margin:0 0 22px'>"
                "<div style='color:#5e5c64;font-size:13px;margin-bottom:6px'>"
                f"<b>{html.escape(name)}</b> · {html.escape(when)}</div>"
                f"{body}</div>"
            )
        return {
            "id": message_id,
            "subject": html.unescape(data.get("topic", "") or "(no subject)"),
            "from": html.unescape(first_from),
            "to": "",
            "received": posts[0].get("receivedDateTime", "") if posts else "",
            "body": "<hr style='border:none;border-top:1px solid #e0e0e0'>".join(parts),
            "body_html": True,
        }

    def get_message(self, message_id: str) -> dict:
        """Full message; ``body`` is the original HTML when available.

        We deliberately do *not* ask Graph for a text body anymore — the reader
        renders the real HTML, so we keep the formatting/links/images intact.
        """
        if message_id.startswith("group:"):
            return self._get_group_thread(message_id)
        scope_base, raw_id, scopes = self._message_scope(message_id)
        data = self._get(
            f"{scope_base}/messages/{raw_id}"
            f"?$select=subject,from,toRecipients,ccRecipients,bccRecipients,"
            f"replyTo,receivedDateTime,body,bodyPreview,hasAttachments,"
            f"isRead,flag,importance,categories,conversationId,"
            f"inferenceClassification,internetMessageHeaders",
            scopes,
        )
        sender = (data.get("from") or {}).get("emailAddress", {})
        # Keep the sender's address alongside the name (RFC 5322 "Name <addr>",
        # matching the Gmail client) so the reader can reveal the real address on
        # hover — a name-only ``from`` hid who actually sent it, and also left
        # Reply with no address to send to. ``sender_name()`` still strips this
        # back to just the name for list/title display.
        sname = (sender.get("name") or "").strip()
        saddr = (sender.get("address") or "").strip()
        if sname and saddr and sname != saddr:
            from_disp = f"{sname} <{saddr}>"
        else:
            from_disp = sname or saddr
        def _addrs(recipients) -> str:
            # "Name <addr>" (quoted as needed) so a reply-all prefill keeps
            # display names; getaddresses() splits it back.
            out = []
            for r in recipients or []:
                ea = r.get("emailAddress") or {}
                addr = (ea.get("address") or "").strip()
                if addr:
                    out.append(display_addr(ea.get("name") or "", addr))
            return ", ".join(out)

        to = _addrs(data.get("toRecipients"))
        cc = _addrs(data.get("ccRecipients"))
        bcc = _addrs(data.get("bccRecipients"))
        reply_to = _addrs(data.get("replyTo"))
        body = data.get("body") or {}
        content = body.get("content", "")
        # meetingMessageType can't be $select-ed on the base /messages endpoint
        # (400), but derived types still carry their @odata.type annotation — so
        # when this message is an eventMessage, fetch the invite details (and
        # the calendar event Exchange auto-staged) with the documented
        # $expand=microsoft.graph.eventMessage/event follow-up. Personal
        # mailbox only: RSVP on a shared mailbox isn't offered from here.
        meeting_response = ""
        invite = None
        if scope_base == "/me" and \
                "eventmessage" in (data.get("@odata.type") or "").lower():
            invite = self._meeting_invite(raw_id)
        return {
            **({"invite": invite} if invite else {}),
            "id": message_id,
            "subject": html.unescape(data.get("subject") or "(no subject)"),
            "from": html.unescape(from_disp),
            "to": html.unescape(to),
            "cc": html.unescape(cc),
            "bcc": html.unescape(bcc),
            "reply_to": html.unescape(reply_to),
            "received": data.get("receivedDateTime", ""),
            "is_read": data.get("isRead", True),
            "starred": (data.get("flag") or {}).get("flagStatus") == "flagged",
            "important": data.get("importance") == "high",
            "categories": [c for c in (data.get("categories") or []) if c],
            "conversation_id": data.get("conversationId") or "",
            "body": content,
            "body_html": body.get("contentType") == "html",
            # Inline (cid:) images so the reader can render them as data URIs
            # instead of dropping them — only fetched when the body references
            # one, and server-filtered to inline so big file attachments aren't
            # downloaded just to read the message.
            "inline_images": self._inline_images(scope_base, raw_id, content, scopes),
            # Non-inline file attachments (metadata only — bytes fetched on click
            # via fetch_mail_attachment) so the reader can show openable chips.
            "attachments": self._file_attachments(
                scope_base, raw_id, data.get("hasAttachments"), scopes),
            # Server-rendered text preview — used as a fallback when the body is
            # empty (e.g. meeting acceptance/decline notifications carry no body).
            "preview": html.unescape(data.get("bodyPreview") or ""),
            "meeting_response": meeting_response,
            "focused": data.get("inferenceClassification") or "",
            # RFC 2369/8058 unsubscribe links (the reader's Unsubscribe).
            "unsubscribe": parse_list_unsubscribe(
                header_value(data.get("internetMessageHeaders"),
                             "List-Unsubscribe"),
                header_value(data.get("internetMessageHeaders"),
                             "List-Unsubscribe-Post")),
        }

    def _meeting_invite(self, raw_id: str) -> dict | None:
        """Meeting-invite details for an eventMessage, shaped like the parsed
        iMIP dict from ``core.ics`` so the reader's invite card and RSVP bar
        render it exactly like a Gmail ``.ics`` invite. Includes ``event_id``
        (the copy Exchange auto-staged on the user's calendar) so the RSVP can
        go through the proper ``/me/events/{id}/accept`` action instead of a
        hand-built iMIP mail. Best-effort: ``None`` just means no invite card."""
        try:
            data = self._get(
                f"/me/messages/{raw_id}"
                f"?$expand=microsoft.graph.eventMessage/event",
                SCOPES_MAIL)
        except Exception:  # noqa: BLE001 - the message still renders without it
            return None
        method = {"meetingRequest": "REQUEST",
                  "meetingCancelled": "CANCEL"}.get(
            data.get("meetingMessageType", ""))
        if method is None:
            return None  # accepted/declined notifications aren't actionable
        event = data.get("event") or {}

        organizer = ((event.get("organizer") or {}).get("emailAddress")
                     or (data.get("from") or {}).get("emailAddress") or {})
        # Prefer the expanded event's dateTimeTimeZone dicts; the eventMessage's
        # startDateTime/endDateTime strings (Edm.DateTimeOffset) are the fallback.
        start = event.get("start") or data.get("startDateTime")
        end = event.get("end") or data.get("endDateTime")
        location = ((data.get("location") or {}).get("displayName")
                    or (event.get("location") or {}).get("displayName") or "")
        all_day = bool(event.get("isAllDay") or data.get("isAllDay"))
        return {
            "method": method,
            "status": "CANCELLED" if method == "CANCEL" else "",
            "summary": html.unescape(event.get("subject")
                                     or data.get("subject", "") or ""),
            "dtstart": _ical_dt(start, all_day),
            "dtend": _ical_dt(end, all_day),
            "all_day": all_day,
            "location": html.unescape(location),
            "organizer_email": organizer.get("address", ""),
            "uid": event.get("iCalUId", ""),
            "join_url": (event.get("onlineMeeting") or {}).get("joinUrl", ""),
            # Graph vocabulary (notResponded/accepted/…) — the RSVP bar's
            # normalizer understands it alongside the iCal PARTSTAT one.
            "my_response": (event.get("responseStatus") or {}).get("response", ""),
            "event_id": event.get("id", ""),
        }

    def _file_attachments(self, scope_base: str, raw_id: str, has: bool,
                          scopes) -> list[dict]:
        """Non-inline attachments as ``[{id, name, content_type, size}]`` — just
        metadata (no contentBytes), so opening a message with a big attachment
        stays cheap; the bytes are fetched on demand by fetch_mail_attachment."""
        if not has:
            return []
        flt = urllib.parse.quote("isInline eq false")
        try:
            data = self._get(
                f"{scope_base}/messages/{raw_id}/attachments"
                f"?$filter={flt}&$select=id,name,contentType,size", scopes)
        except GraphError:
            return []
        out = []
        for a in data.get("value", []):
            if not a.get("id"):
                continue
            name = a.get("name") or "attachment"
            ctype = a.get("contentType", "") or ""
            kind = (a.get("@odata.type") or "").lower()
            if kind.endswith("itemattachment"):
                # An attached e-mail/event (Outlook "attach item"): $value
                # returns its MIME, so it opens/saves as an .eml.
                ctype = "message/rfc822"
                if not name.lower().endswith(".eml"):
                    name = f"{name}.eml"
            elif kind.endswith("referenceattachment"):
                continue  # a OneDrive link, not bytes — nothing to download
            out.append({
                "id": a["id"],
                "name": name,
                "content_type": ctype,
                "size": a.get("size", 0) or 0,
            })
        return out

    def _get_raw(self, path: str, scopes, what: str) -> bytes:
        """GET raw bytes (``$value`` endpoints), dropping the bearer token
        on a cross-host redirect to pre-authenticated storage. ``what`` is
        the (translated) sentence raised on an HTTP failure."""
        token = self._token_provider(scopes)
        if not token:
            raise GraphError("not signed in (no token for the requested scopes)")
        opener = urllib.request.build_opener(_StripAuthOnRedirect())
        req = urllib.request.Request(f"{BASE_URL}{path}",
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            with opener.open(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise GraphError(f"{exc.code}: {what}") from exc

    def fetch_mail_attachment(self, message_id: str, attachment_id: str) -> bytes:
        """Download one mail attachment's bytes (for opening/saving)."""
        scope_base, raw_id, scopes = self._message_scope(message_id)
        return self._get_raw(f"{scope_base}/messages/{raw_id}"
                             f"/attachments/{attachment_id}/$value",
                             scopes, _("Couldn't fetch the attachment."))

    def fetch_message_mime(self, message_id: str) -> bytes:
        """The whole message as RFC 822 MIME (``Save as .eml``)."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be exported."))
        scope_base, raw_id, scopes = self._message_scope(message_id)
        return self._get_raw(f"{scope_base}/messages/{raw_id}/$value",
                             scopes, _("Couldn't fetch the message."))

    def get_conversation(self, message_id: str, conversation_id: str = "",
                         *, limit: int = 50) -> list[dict]:
        """Every message of ``message_id``'s conversation across the mailbox
        (Inbox, Sent, Archive…), oldest first, as list rows — the reader's
        thread view. ``conversation_id`` saves a lookup when already known."""
        if message_id.startswith("group:"):
            return []
        base, raw_id, scopes = self._message_scope(message_id)
        prefix = message_id[:-len(raw_id)] if message_id.endswith(raw_id) else ""
        if not conversation_id:
            conversation_id = self._get(
                f"{base}/messages/{raw_id}?$select=conversationId",
                scopes).get("conversationId") or ""
        if not conversation_id:
            return []
        # Graph rejects conversationId $filter combined with $orderby
        # (InefficientFilter), so sort locally.
        flt = urllib.parse.quote(
            "conversationId eq '%s'" % conversation_id.replace("'", "''"))
        data = self._get(f"{base}/messages?$filter={flt}&$top={limit}"
                         f"&$select={self._LIST_SELECT}", scopes)
        out = []
        for m in data.get("value", []):
            if m.get("id"):
                row = self._message_row(m)
                row["id"] = f"{prefix}{m['id']}"
                out.append(row)
        out.sort(key=lambda r: r.get("received", ""))
        return out

    def _inline_images(self, scope_base: str, raw_id: str, content: str,
                       scopes) -> list[dict]:
        """Inline attachments referenced by ``cid:`` in ``content``, as
        ``[{content_id, content_type, content_bytes(base64)}]``."""
        if "cid:" not in (content or "").lower():
            return []
        # $filter has spaces — urllib rejects unencoded spaces in a URL, so
        # percent-encode the clause (see the "Graph query URLs" gotcha).
        flt = urllib.parse.quote("isInline eq true")
        try:
            data = self._get(
                f"{scope_base}/messages/{raw_id}/attachments?$filter={flt}",
                scopes)
        except GraphError:
            return []
        out = []
        for a in data.get("value", []):
            cid, b64 = a.get("contentId"), a.get("contentBytes")
            if cid and b64:
                out.append({
                    "content_id": cid,
                    "content_type": a.get("contentType", "image/png"),
                    "content_bytes": b64,
                })
        return out

    @staticmethod
    def _message_scope(message_id: str):
        """Return (api base, raw message id, scopes) for a personal/shared message."""
        if message_id.startswith("shared:"):
            _, address, raw_id = _split_id(message_id, 3)
            return f"/users/{address}", raw_id, SCOPES_MAIL_SHARED
        return "/me", message_id, SCOPES_MAIL

    def mark_read(self, message_id: str, read: bool = True) -> None:
        """Set the read/unread state of a message (needs Mail.ReadWrite[.Shared])."""
        if message_id.startswith("group:"):
            return  # group conversations have no per-user read state
        base, raw_id, scopes = self._message_scope(message_id)
        self._patch(f"{base}/messages/{raw_id}", {"isRead": read}, scopes)

    def delete_message(self, message_id: str, *, permanent: bool = False) -> str:
        """Move a message to Deleted Items and return its NEW id (a Graph
        move re-keys the item; the id is what an Undo moves back).

        ``permanent`` (deleting from Deleted Items, like Outlook) issues a
        DELETE instead — Exchange then keeps it in Recoverable Items."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be deleted from here."))
        base, raw_id, scopes = self._message_scope(message_id)
        if permanent:
            self._delete(f"{base}/messages/{raw_id}", scopes)
            return ""
        return self._move_raw(message_id, "deleteditems")

    def move_message(self, message_id: str, folder_id: str, *,
                     from_folder: str | None = None) -> str:
        """Move a message to another folder (Graph ``move`` action) and return
        its new id. The destination may carry the ``shared:`` prefix like the
        folder list does, or be a well-known alias (``inbox``, ``archive``…);
        ``from_folder`` is accepted for API parity with the Gmail client."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be moved."))
        dest = folder_id
        if dest.startswith("shared:"):
            dest = _split_id(dest, 3)[2]
        return self._move_raw(message_id, dest)

    def _move_raw(self, message_id: str, dest: str) -> str:
        base, raw_id, scopes = self._message_scope(message_id)
        moved = self._post(f"{base}/messages/{raw_id}/move",
                           {"destinationId": dest}, scopes) or {}
        new_raw = moved.get("id") or raw_id
        prefix = message_id[:-len(raw_id)] if message_id.endswith(raw_id) else ""
        return f"{prefix}{new_raw}"

    def archive_message(self, message_id: str) -> str:
        """Outlook's Archive: move to the well-known Archive folder."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be archived."))
        return self._move_raw(message_id, "archive")

    def set_junk(self, message_id: str, junk: bool = True) -> str:
        """Junk → the Junk Email folder; Not junk → back to the Inbox."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be moved."))
        return self._move_raw(message_id, "junkemail" if junk else "inbox")

    def set_categories(self, message_id: str, categories) -> None:
        """Replace a message's Outlook categories (colour labels). The
        mailbox's master category list (colours) needs MailboxSettings.Read,
        which isn't requested — any name works; Outlook shows unknown ones
        uncoloured until added to the master list."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be categorized."))
        base, raw_id, scopes = self._message_scope(message_id)
        self._patch(f"{base}/messages/{raw_id}",
                    {"categories": [c for c in categories if c]}, scopes)

    def set_flag(self, message_id: str, flagged: bool = True) -> None:
        """Flag/unflag a message for follow-up (Outlook's red flag)."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be flagged."))
        base, raw_id, scopes = self._message_scope(message_id)
        status = "flagged" if flagged else "notFlagged"
        self._patch(f"{base}/messages/{raw_id}",
                    {"flag": {"flagStatus": status}}, scopes)

    # -- compose / reply --------------------------------------------------
    @staticmethod
    def _recipients(addresses) -> list[dict]:
        return [{"emailAddress": {"address": a}} for a in addresses if a]

    # Graph rejects any single request over ~4 MB, and attachments from ~3 MB
    # up must go through an upload session (createUploadSession + chunked
    # PUTs). The budget is on the base64-encoded size, and it's cumulative, so
    # several mid-size files can't push one JSON payload over the cap together.
    _INLINE_ATTACH_BUDGET = 2_500_000
    _UPLOAD_CHUNK = 12 * 327_680  # session chunks must be 320 KiB multiples

    @classmethod
    def _split_attachments(cls, attachments) -> tuple[list, list]:
        """(inline-able, needs-upload-session) split of raw attachment dicts."""
        small, big = [], []
        budget = cls._INLINE_ATTACH_BUDGET
        for a in attachments or []:
            cost = (len(a.get("data") or b"") * 4) // 3  # base64 size
            if cost <= budget:
                budget -= cost
                small.append(a)
            else:
                big.append(a)
        return small, big

    def _upload_attachment(self, base: str, message_id: str, a: dict,
                           scopes) -> None:
        """Attach one large file to a draft via an upload session."""
        data = a.get("data") or b""
        item = {
            "attachmentType": "file",
            "name": a.get("name") or "attachment",
            "contentType": a.get("content_type") or "application/octet-stream",
            "size": len(data),
        }
        if a.get("inline"):
            item["isInline"] = True
        if a.get("content_id"):
            item["contentId"] = a["content_id"]
        sess = self._post(
            f"{base}/messages/{message_id}/attachments/createUploadSession",
            {"AttachmentItem": item}, scopes)
        url = sess.get("uploadUrl")
        if not url:
            raise GraphError(_("The upload couldn't start: the server returned no upload URL."))
        for off in range(0, len(data), self._UPLOAD_CHUNK):
            self._put_chunk(url, data[off:off + self._UPLOAD_CHUNK],
                            off, len(data))

    def _draft_with_attachments(self, base: str, message: dict, attachments,
                                scopes) -> dict:
        """Create a draft carrying attachments of any size — small ones inline
        in the create, large ones via upload sessions. Returns the draft."""
        small, big = self._split_attachments(attachments)
        if small:
            message["attachments"] = self._build_attachments(small)
        draft = self._post(f"{base}/messages", message, scopes)
        for a in big:
            self._upload_attachment(base, draft["id"], a, scopes)
        return draft

    @staticmethod
    def _build_attachments(attachments) -> list[dict]:
        """Graph fileAttachment objects from ``[{name, content_type, data,
        inline?, content_id?}]``. Inline images carry ``isInline`` + a
        ``contentId`` matching a ``cid:`` reference in an HTML body."""
        out = []
        for a in attachments or []:
            obj = {
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": a.get("name") or "attachment",
                "contentType": a.get("content_type") or "application/octet-stream",
                "contentBytes": base64.b64encode(a["data"]).decode(),
            }
            if a.get("inline"):
                obj["isInline"] = True
            if a.get("content_id"):
                obj["contentId"] = a["content_id"]
            out.append(obj)
        return out

    # PidTagDeferredSendTime: Exchange holds a message carrying it in the
    # Outbox and delivers it at that (UTC) time — Outlook's "Schedule send".
    _DEFERRED_SEND_PROP = "SystemTime 0x3FEF"

    def _message_fields(self, *, to=None, cc=None, bcc=None, subject=None,
                        importance=None, read_receipt: bool = False,
                        send_at: str | None = None) -> dict:
        """Writeable message properties for a send/draft/PATCH. ``None``
        leaves a property alone; an EMPTY recipient list is sent as ``[]``
        so clearing Cc on a reply-all really clears it."""
        out: dict = {}
        if to is not None:
            out["toRecipients"] = self._recipients(to)
        if cc is not None:
            out["ccRecipients"] = self._recipients(cc)
        if bcc is not None:
            out["bccRecipients"] = self._recipients(bcc)
        if subject is not None:
            out["subject"] = subject
        if importance:
            out["importance"] = importance
        if read_receipt:
            out["isReadReceiptRequested"] = True
        if send_at:
            out["singleValueExtendedProperties"] = [
                {"id": self._DEFERRED_SEND_PROP, "value": send_at}]
        return out

    def send_mail(self, *, to, subject: str, body: str, source: str = "me",
                  address: str | None = None, cc=None, bcc=None, html: bool = False,
                  attachments=None, importance: str | None = None,
                  read_receipt: bool = False, send_at: str | None = None) -> None:
        """Send a new message *as the current source*.

        ``source='me'`` sends from the signed-in user (``/me/sendMail``);
        ``source='shared'`` sends as a shared mailbox you have Send-As on
        (``/users/{address}/sendMail`` + Mail.Send.Shared). M365 groups have no
        plain sendMail identity, so the Mail view falls back to ``'me'`` for new
        messages (group replies go through :meth:`reply_mail`). ``attachments``
        are ``[{name, content_type, data, inline?, content_id?}]``; ``importance``
        is ``"low" | "normal" | "high"``. ``read_receipt`` asks the recipient's
        client for a read notification (Graph ``isReadReceiptRequested``).
        ``send_at`` (UTC ISO ``…Z``) schedules delivery (deferred send)."""
        message = {
            "body": {"contentType": "HTML" if html else "Text", "content": body},
            **self._message_fields(to=to, cc=cc or None, bcc=bcc or None,
                                   subject=subject, importance=importance,
                                   read_receipt=read_receipt, send_at=send_at),
        }
        if source == "shared" and address:
            base, scopes = f"/users/{address}", SCOPES_MAIL_SHARED
        else:
            base, scopes = "/me", SCOPES_MAIL
        _small, big = self._split_attachments(attachments)
        if big:
            # Too large for a single sendMail request (Graph caps at ~4 MB):
            # stage a draft, stream the big files up in chunks, then send it.
            draft = self._draft_with_attachments(base, message, attachments,
                                                 scopes)
            self._post(f"{base}/messages/{draft['id']}/send", None, scopes)
            return
        if attachments:
            message["attachments"] = self._build_attachments(attachments)
        self._post(f"{base}/sendMail",
                   {"message": message, "saveToSentItems": True}, scopes)

    @staticmethod
    def _draft_base(draft_id: str, source: str = "me",
                    address: str | None = None):
        """(api base, raw draft id, scopes) — a resumed shared-mailbox draft's
        UI id carries the ``shared:<addr>:`` routing prefix Graph rejects."""
        if draft_id and draft_id.startswith("shared:"):
            _, addr, raw = _split_id(draft_id, 3)
            return f"/users/{addr}", raw, SCOPES_MAIL_SHARED
        if source == "shared" and address:
            return f"/users/{address}", draft_id, SCOPES_MAIL_SHARED
        return "/me", draft_id, SCOPES_MAIL

    def save_draft(self, *, to, subject: str, body: str, cc=None, bcc=None,
                   html: bool = False, attachments=None, source: str = "me",
                   address: str | None = None, draft_id: str | None = None,
                   importance: str | None = None,
                   send_at: str | None = None) -> dict:
        """Save an unfinished message into Drafts (POST creates a draft, unlike
        ``sendMail``) so it can be resumed here or in Outlook. Passing the id
        of an already-open draft PATCHes that draft in place instead of
        POSTing a duplicate copy on every save, and SYNCS its attachments to
        ``attachments`` (adds new ones, drops removed ones) — re-saving used to
        re-attach every file again. Returns ``{"id": …}`` (UI id form)."""
        message = {
            "body": {"contentType": "HTML" if html else "Text", "content": body},
            **self._message_fields(to=to, cc=cc or [], bcc=bcc or [],
                                   subject=subject, importance=importance,
                                   send_at=send_at),
        }
        base, raw_id, scopes = self._draft_base(draft_id or "", source, address)
        if draft_id:
            self._patch(f"{base}/messages/{raw_id}", message, scopes)
            self._sync_draft_attachments(base, raw_id, attachments, scopes)
            return {"id": draft_id}
        if not cc:
            message.pop("ccRecipients", None)
        if not bcc:
            message.pop("bccRecipients", None)
        draft = self._draft_with_attachments(base, message, attachments, scopes)
        prefix = f"shared:{address}:" if base.startswith("/users/") else ""
        return {**draft, "id": f"{prefix}{draft.get('id', '')}"}

    def _sync_draft_attachments(self, base: str, did: str, attachments,
                                scopes) -> None:
        """Make the draft's attachments match ``attachments``: keep the ones
        already there (matched by name + inline flag — inline images carry a
        content-hash name from the composer), upload the missing ones, delete
        the ones the user removed."""
        existing = self._get_all(
            f"{base}/messages/{did}/attachments?$select=id,name,isInline",
            scopes)
        have: dict = {}
        for a in existing:
            key = (a.get("name") or "", bool(a.get("isInline")))
            have.setdefault(key, []).append(a)
        missing = []
        for a in attachments or []:
            key = (a.get("name") or "attachment", bool(a.get("inline")))
            if have.get(key):
                have[key].pop(0)  # already on the draft
            else:
                missing.append(a)
        for stale in have.values():
            for a in stale:
                if a.get("id"):
                    self._delete(f"{base}/messages/{did}/attachments/{a['id']}",
                                 scopes)
        self._add_attachments(base, did, missing, scopes)

    def _add_attachments(self, base: str, did: str, attachments, scopes) -> None:
        """Attach files to an existing draft: small ones as single POSTs
        (each well under Graph's 4 MB request cap), big ones via upload
        sessions."""
        for a in attachments or []:
            cost = (len(a.get("data") or b"") * 4) // 3
            if cost <= self._INLINE_ATTACH_BUDGET:
                self._post(f"{base}/messages/{did}/attachments",
                           self._build_attachments([a])[0], scopes)
            else:
                self._upload_attachment(base, did, a, scopes)

    def delete_draft(self, draft_id: str) -> None:
        """Discard a draft (an autosave the user threw away)."""
        base, raw_id, scopes = self._draft_base(draft_id)
        self._delete(f"{base}/messages/{raw_id}", scopes)

    def send_draft(self, draft_id: str) -> None:
        """Send an existing draft as-is (keeps its thread linkage, original
        attachments and inline images)."""
        base, raw_id, scopes = self._draft_base(draft_id)
        self._post(f"{base}/messages/{raw_id}/send", None, scopes)

    def reply_mail(self, message_id: str, body: str, *, reply_all: bool = False,
                   html: bool = False, attachments=None,
                   read_receipt: bool = False, to=None, cc=None, bcc=None,
                   subject: str | None = None, importance: str | None = None,
                   send_at: str | None = None) -> None:
        """Reply to a message, keeping it on its thread.

        Personal/shared messages use Graph's ``reply``/``replyAll`` action; a
        group conversation thread is answered with a new post on the thread.
        ``to``/``cc``/``bcc``/``subject`` carry the composer's (possibly
        edited) fields: when given, the reply goes through
        ``createReply[All]`` → PATCH → send so the edits are honoured (the
        plain action only knows the original recipients) while Exchange still
        builds the quoted conversation from the ``comment``."""
        comment = {"contentType": "HTML" if html else "Text", "content": body}
        if message_id.startswith("group:"):
            _, gid, tid = _split_id(message_id, 3)
            post = {"body": comment}
            if attachments:
                post["attachments"] = self._build_attachments(attachments)
            self._post(f"/groups/{gid}/threads/{tid}/reply",
                       {"post": post}, SCOPES_GROUPS)
            return
        base, raw_id, scopes = self._message_scope(message_id)
        action = "replyAll" if reply_all else "reply"
        edited = any(v is not None for v in (to, cc, bcc, subject)) or send_at
        _small, big = self._split_attachments(attachments)
        if big or edited:
            create = "createReplyAll" if reply_all else "createReply"
            fields = self._message_fields(
                to=to, cc=cc, bcc=bcc, subject=subject, importance=importance,
                read_receipt=read_receipt, send_at=send_at)
            self._respond_via_draft(base, raw_id, create,
                                    {"comment": self._comment_html(body, html)},
                                    fields, attachments, scopes)
            return
        # Send the new text as the action's "comment": Exchange builds the
        # reply draft itself and keeps the quoted conversation underneath.
        # Setting message.body instead REPLACES that draft body — which is why
        # replies used to arrive with no conversation history at all.
        payload: dict = {"comment": self._comment_html(body, html)}
        msg = self._message_fields(importance=importance,
                                   read_receipt=read_receipt)
        if attachments:
            msg["attachments"] = self._build_attachments(attachments)
        if msg:
            payload["message"] = msg
        self._post(f"{base}/messages/{raw_id}/{action}", payload, scopes)

    @staticmethod
    def _comment_html(body: str, is_html: bool) -> str:
        """The reply text as HTML (Exchange folds the comment into an HTML
        reply draft; plain text needs its newlines preserved)."""
        if is_html:
            return body
        return html.escape(body).replace("\n", "<br>")

    def _respond_via_draft(self, base: str, raw_id: str, create: str,
                           create_body: dict, fields: dict, attachments,
                           scopes) -> None:
        """Reply/forward through a draft: ``create`` (createReply /
        createReplyAll / createForward) lets Exchange build the draft with the
        quoted original folded under the ``comment``; then the composer's
        edits (recipients, subject, importance, read receipt, schedule) are
        PATCHed on, attachments of any size added, and the draft sent. A
        failure after the draft exists deletes it so no orphan reply is left
        behind in Drafts."""
        draft = self._post(f"{base}/messages/{raw_id}/{create}",
                           create_body, scopes)
        did = draft["id"]
        try:
            if fields:
                self._patch(f"{base}/messages/{did}", fields, scopes)
            self._add_attachments(base, did, attachments, scopes)
            self._post(f"{base}/messages/{did}/send", None, scopes)
        except Exception:
            try:
                self._delete(f"{base}/messages/{did}", scopes)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
            raise

    def forward_mail(self, message_id: str, to, comment: str = "", *,
                     html: bool = False, cc=None, bcc=None, attachments=None,
                     subject: str | None = None, importance: str | None = None,
                     read_receipt: bool = False,
                     send_at: str | None = None) -> None:
        """Forward through Graph's native action: Exchange rebuilds the
        message itself, keeping the original HTML body, inline (cid:) images
        and every original attachment — the old client-built forward flattened
        the body to plain text and dropped inline images. ``attachments`` are
        *extra* files the user added while forwarding. An edited subject, Bcc,
        importance, read receipt, schedule or large files go through
        ``createForward`` → PATCH → send instead (the bare action can't carry
        them)."""
        if message_id.startswith("group:"):
            raise GraphError(_("Group conversations can't be forwarded."))
        base, raw_id, scopes = self._message_scope(message_id)
        _small, big = self._split_attachments(attachments)
        if big or bcc or subject is not None or read_receipt or send_at \
                or (importance and importance != "normal"):
            fields = self._message_fields(
                cc=cc or None, bcc=bcc or None, subject=subject,
                importance=importance, read_receipt=read_receipt,
                send_at=send_at)
            self._respond_via_draft(
                base, raw_id, "createForward",
                {"comment": self._comment_html(comment, html),
                 "toRecipients": self._recipients(to)},
                fields, attachments, scopes)
            return
        payload: dict = {
            "toRecipients": self._recipients(to),
            "comment": self._comment_html(comment, html),
        }
        msg = {}
        if cc:
            msg["ccRecipients"] = self._recipients(cc)
        if attachments:
            msg["attachments"] = self._build_attachments(attachments)
        if msg:
            payload["message"] = msg
        self._post(f"{base}/messages/{raw_id}/forward", payload, scopes)
