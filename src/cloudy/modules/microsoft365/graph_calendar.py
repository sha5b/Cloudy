# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Calendar domain of the Graph client: calendars, events (own/shared/group),
RSVP (with comment / proposed new time), event CRUD with recurrence,
reminders, show-as, sensitivity, categories and time zones, meeting
cancellation/forwarding, event attachments, free/busy (``getSchedule``) and
event search.

The provider-neutral recurrence model and zone math live in the GTK-free
``widgets/event_time`` module (imported lazily — no GI is pulled in)."""

from __future__ import annotations

import base64
import html
import urllib.parse
from datetime import datetime, timezone
from gettext import gettext as _

from .graph_http import GraphError, _split_id

from ...core.auth.msal_graph import (
    SCOPES_GROUPS,
    SCOPES_MAIL,
    SCOPES_MAIL_SHARED,
)

# Graph event `type` values that belong to a recurring series.
_SERIES_TYPES = ("occurrence", "exception", "seriesMaster")
# fileAttachment POSTs are capped (~4 MB request); larger files go through an
# upload session in 320 KiB-multiple chunks.
_INLINE_ATTACH_MAX = 3_000_000
_UPLOAD_CHUNK = 12 * 327_680


class GraphCalendarMixin:
    # -- Calendar ---------------------------------------------------------
    def list_calendars(self) -> list[dict]:
        """``[{id, name, default, color, writable, owner}]`` — ``color`` is the
        calendar's hex colour as set in Outlook ("" when it's on "auto")."""
        out = []
        for c in self._get_all(
                "/me/calendars?$select=id,name,isDefaultCalendar,hexColor,"
                "canEdit,owner&$top=50", SCOPES_MAIL):
            if not c.get("id"):
                continue
            out.append({
                "id": c["id"], "name": c.get("name", ""),
                "default": bool(c.get("isDefaultCalendar")),
                "color": c.get("hexColor") or "",
                # canEdit is absent on some tenants' default calendar — your
                # own calendar is always writable.
                "writable": bool(c.get("canEdit", True)),
                "owner": ((c.get("owner") or {}).get("address") or ""),
            })
        return out

    def list_events(self, start_iso: str, end_iso: str, *,
                    calendar_id: str | None = None, limit: int = 50) -> list[dict]:
        """Calendar view between two ISO-8601 UTC timestamps.

        ``calendar_id`` selects a specific calendar:
        * ``None`` or empty — the user's default calendar (`/me/calendarView`).
        * ``"me:<id>"`` or just ``"<id>"`` — a specific owned calendar.
        * ``"shared:<address>:<id>"`` — a delegated/shared calendar.
        * ``"group:<group_id>"`` — a group/team calendar.
        """
        headers = self._calendar_headers()
        if not calendar_id:
            return self._all_my_events(start_iso, end_iso, limit, headers)
        path = self._calendar_view_path(calendar_id, start_iso, end_iso, limit)
        scope = self._calendar_scope(calendar_id)
        items = self._get_all(path, scope, headers)
        events = self._events_from_json({"value": items})
        if calendar_id and calendar_id.startswith("group:"):
            _, gid = calendar_id.split(":", 1)
            self._prefix_events(events, f"group:{gid}:")
        elif calendar_id and calendar_id.startswith("shared:"):
            parts = calendar_id.split(":", 2)
            if len(parts) >= 2:
                self._prefix_events(events, f"shared:{parts[1]}:")
        return events

    @staticmethod
    def _prefix_events(events: list[dict], prefix: str) -> None:
        """Route ids (and the series id) back to a shared/group calendar."""
        for e in events:
            e["id"] = f"{prefix}{e['id']}"
            if e.get("series_id"):
                e["series_id"] = f"{prefix}{e['series_id']}"

    def _all_my_events(self, start_iso: str, end_iso: str, limit: int,
                       headers) -> list[dict]:
        """The "Me" source: default calendarView merged with every other owned
        or shared-in calendar. ``/me/calendarView`` alone covers ONLY the
        default calendar, which silently hid secondary calendars (custom,
        holidays, calendars shared into the mailbox). Extra calendars are
        best-effort so one broken share can't blank the whole month.

        Every event is tagged with its ``calendar_id``/``calendar`` name/
        ``color`` so the view can colour it and toggle calendars on/off."""
        params = self._calview_params(start_iso, end_iso, limit)
        items = self._get_all(f"/me/calendarView?{params}", SCOPES_MAIL, headers)
        events = self._events_from_json({"value": items})
        try:
            calendars = self.list_calendars()
        except GraphError:
            calendars = []
        default = next((c for c in calendars if c.get("default")), None)
        if default is not None:
            for e in events:
                self._tag_calendar(e, default)
        seen = {e["id"] for e in events}
        extras = [c for c in calendars if not c.get("default")]
        for cal in extras[:10]:  # bound the fan-out on calendar-hoarder accounts
            try:
                more = self._get_all(
                    f"/me/calendars/{cal['id']}/calendarView?{params}",
                    SCOPES_MAIL, headers)
            except GraphError:
                continue
            for e in self._events_from_json({"value": more}):
                if e["id"] not in seen:
                    seen.add(e["id"])
                    self._tag_calendar(e, cal)
                    events.append(e)
        events.sort(key=lambda e: (e.get("start", ""), e.get("subject", "")))
        return events

    @staticmethod
    def _tag_calendar(ev: dict, cal: dict) -> None:
        ev["calendar_id"] = cal.get("id", "")
        ev["calendar"] = cal.get("name", "")
        ev["color"] = cal.get("color", "")
        if not cal.get("writable", True):
            # A read-only shared-in calendar: nothing on it is yours to move.
            ev["is_organizer"] = False
            ev["read_only"] = True

    def _calendar_view_path(self, calendar_id: str | None,
                            start_iso: str, end_iso: str, limit: int) -> str:
        params = self._calview_params(start_iso, end_iso, limit)
        if not calendar_id:
            return f"/me/calendarView?{params}"
        if calendar_id.startswith("group:"):
            _, gid = calendar_id.split(":", 1)
            return f"/groups/{gid}/calendarView?{params}"
        if calendar_id.startswith("shared:"):
            parts = calendar_id.split(":", 2)
            address = parts[1] if len(parts) > 1 else ""
            cal = parts[2] if len(parts) > 2 else ""
            if cal:
                return f"/users/{address}/calendars/{cal}/calendarView?{params}"
            return f"/users/{address}/calendarView?{params}"
        if calendar_id.startswith("me:"):
            calendar_id = calendar_id.split(":", 1)[1]
        return f"/me/calendars/{calendar_id}/calendarView?{params}"

    def _calendar_scope(self, calendar_id: str | None) -> list[str]:
        if calendar_id and calendar_id.startswith("shared:"):
            return SCOPES_MAIL_SHARED
        if calendar_id and calendar_id.startswith("group:"):
            return SCOPES_GROUPS
        return SCOPES_MAIL

    def list_group_events(self, group_id: str, start_iso: str, end_iso: str,
                          *, limit: int = 50) -> list[dict]:
        """A group/team calendar view (needs Group.Read.All). Event ids are
        prefixed ``group:<groupId>:`` so detail/RSVP know the group context."""
        headers = self._calendar_headers()
        items = self._get_all(
            f"/groups/{group_id}/calendarView?"
            f"{self._calview_params(start_iso, end_iso, limit)}",
            SCOPES_GROUPS, headers,
        )
        events = self._events_from_json({"value": items})
        self._prefix_events(events, f"group:{group_id}:")
        for e in events:
            e["is_organizer"] = False  # group calendars are read-only here
        return events

    def list_shared_events(self, address: str, start_iso: str, end_iso: str,
                           *, limit: int = 50) -> list[dict]:
        """A shared/other mailbox's calendar view (needs Mail.ReadWrite.Shared,
        i.e. delegated calendar access). Event ids are prefixed
        ``shared:<address>:`` so detail routes back to that mailbox."""
        headers = self._calendar_headers()
        items = self._get_all(
            f"/users/{address}/calendarView?"
            f"{self._calview_params(start_iso, end_iso, limit)}",
            SCOPES_MAIL_SHARED, headers,
        )
        events = self._events_from_json({"value": items})
        self._prefix_events(events, f"shared:{address}:")
        return events

    # -- id routing ---------------------------------------------------------
    @staticmethod
    def _event_base(event_id: str) -> tuple[str, str, list[str], str]:
        """``(base path, raw id, scopes, id prefix)`` for a (prefixed) event id."""
        if event_id.startswith("group:"):
            _, gid, eid = _split_id(event_id, 3)
            return f"/groups/{gid}", eid, SCOPES_GROUPS, f"group:{gid}:"
        if event_id.startswith("shared:"):
            _, address, eid = _split_id(event_id, 3)
            return f"/users/{address}", eid, SCOPES_MAIL_SHARED, f"shared:{address}:"
        return "/me", event_id, SCOPES_MAIL, ""

    _DETAIL_SELECT = (
        "subject,start,end,location,body,organizer,attendees,isAllDay,"
        "isOnlineMeeting,onlineMeeting,webLink,responseStatus,type,"
        "seriesMasterId,recurrence,showAs,sensitivity,categories,isReminderOn,"
        "reminderMinutesBeforeStart,originalStartTimeZone,hasAttachments,"
        "isCancelled,isOrganizer,allowNewTimeProposals")

    def get_event(self, event_id: str) -> dict:
        """Full event detail for the reading pane."""
        # Same Prefer: outlook.timezone header as list_events — without it
        # Graph returns start/end in UTC while the rest of the app treats
        # naive times as local, so the detail pane showed (and every re-save
        # silently SHIFTED) the event by the local UTC offset.
        headers = self._calendar_headers()
        base, eid, scopes, prefix = self._event_base(event_id)
        data = self._get(f"{base}/events/{eid}?$select={self._DETAIL_SELECT}",
                         scopes, headers)
        # RSVP only on your own calendar: a group calendar's events aren't
        # your invitations, and delegated RSVP isn't offered from here.
        can_respond = not event_id.startswith(("group:", "shared:"))
        organizer = ((data.get("organizer") or {}).get("emailAddress") or {})
        attendees = []
        for a in data.get("attendees", []) or []:
            ea = a.get("emailAddress") or {}
            attendees.append({
                "name": html.unescape(ea.get("name") or ea.get("address", "")),
                # email is needed by the inline editor: removing an attendee
                # re-sends the *full* desired list (PATCH keeps attendees if omitted).
                "email": ea.get("address", ""),
                # none|organizer|tentativelyAccepted|accepted|declined|notResponded
                "response": (a.get("status") or {}).get("response", "none"),
                # required|optional|resource — carried so a re-save doesn't
                # clobber optional attendees back to required.
                "type": a.get("type") or "required",
            })
        body = data.get("body") or {}
        response = (data.get("responseStatus") or {}).get("response", "none")
        etype = data.get("type") or "singleInstance"
        series_id = ""
        recurrence = None
        from ...widgets.event_time import recurrence_from_graph

        if etype == "seriesMaster":
            series_id = event_id
            recurrence = recurrence_from_graph(data.get("recurrence"))
        elif data.get("seriesMasterId"):
            series_id = prefix + data["seriesMasterId"]
            try:  # best-effort: the pattern lives on the master only
                master = self._get(
                    f"{base}/events/{data['seriesMasterId']}?$select=recurrence",
                    scopes, headers)
                recurrence = recurrence_from_graph(master.get("recurrence"))
            except GraphError:
                recurrence = None
        attachments: list[dict] = []
        if data.get("hasAttachments"):
            try:
                for a in self._get_all(
                        f"{base}/events/{eid}/attachments?"
                        "$select=id,name,size,contentType,isInline", scopes):
                    if a.get("isInline"):
                        continue
                    attachments.append({
                        "id": a.get("id", ""), "name": a.get("name", ""),
                        "size": a.get("size") or 0,
                        "content_type": a.get("contentType") or "",
                        # itemAttachment/referenceAttachment have no $value.
                        "downloadable": "fileAttachment" in (
                            a.get("@odata.type") or "#microsoft.graph.fileAttachment"),
                    })
            except GraphError:
                attachments = []
        is_organizer = bool(data.get("isOrganizer", response == "organizer"))
        reminder = None
        if "isReminderOn" in data:
            reminder = (int(data.get("reminderMinutesBeforeStart") or 0)
                        if data.get("isReminderOn") else -1)
        return {
            "id": event_id,
            "subject": html.unescape(data.get("subject", "") or "(no title)"),
            "start": (data.get("start") or {}).get("dateTime", ""),
            "end": (data.get("end") or {}).get("dateTime", ""),
            "all_day": data.get("isAllDay", False),
            "location": html.unescape((data.get("location") or {}).get("displayName") or ""),
            "organizer": html.unescape(organizer.get("name") or organizer.get("address", "")),
            "organizer_email": organizer.get("address", ""),
            "attendees": attendees,
            "body": body.get("content", ""),
            "body_html": (body.get("contentType") or "").lower() == "html",
            "online_url": (data.get("onlineMeeting") or {}).get("joinUrl", "")
            if data.get("isOnlineMeeting") else "",
            "is_online": bool(data.get("isOnlineMeeting")),
            "web_link": data.get("webLink", ""),
            "response": response,
            # Can RSVP only to invites you haven't organized.
            "can_respond": can_respond and not is_organizer
            and response not in ("organizer",),
            "is_organizer": is_organizer,
            "recurring": etype in _SERIES_TYPES,
            "series_master": etype == "seriesMaster",
            "series_id": series_id,
            "recurrence": recurrence,
            "show_as": data.get("showAs") or "",
            "private": (data.get("sensitivity") or "normal") in ("private", "confidential"),
            "categories": list(data.get("categories") or []),
            "reminder": reminder,
            "time_zone": data.get("originalStartTimeZone") or "",
            "attachments": attachments,
            "cancelled": bool(data.get("isCancelled")),
            "can_propose": bool(data.get("allowNewTimeProposals", True)),
            "can_cancel": is_organizer and bool(attendees)
            and not event_id.startswith("group:"),
            "can_forward": not event_id.startswith("group:"),
            "provider": "microsoft",
        }

    def respond_event(self, event_id: str, action: str,
                      comment: str = "", send: bool = True, *,
                      proposed_start_iso: str = "",
                      proposed_end_iso: str = "") -> None:
        """RSVP to a meeting (action: accept | tentativelyAccept | decline).
        Needs Calendars.ReadWrite. Not applicable to group events. A
        ``shared:<address>:`` id answers on that delegated calendar (needs the
        shared scopes) — previously it built a malformed ``/me`` path.

        ``proposed_*_iso`` (UTC) proposes a new time with a Tentative/Decline
        reply (Graph ``proposedNewTime``; the organizer must allow proposals,
        and the response must be sent)."""
        if event_id.startswith("group:"):
            raise GraphError(_("Group events can't be answered from here."))
        if action not in ("accept", "tentativelyAccept", "decline"):
            raise GraphError(f"unknown RSVP action: {action}")
        body: dict = {"sendResponse": send, "comment": comment}
        if proposed_start_iso and proposed_end_iso:
            if action == "accept":
                raise GraphError(_("A new time can only be proposed with "
                                   "Tentative or Decline."))
            body["sendResponse"] = True
            body["proposedNewTime"] = {
                "start": self._event_slot(proposed_start_iso, False, self._local_tz()),
                "end": self._event_slot(proposed_end_iso, False, self._local_tz()),
            }
        base, eid, scopes, _prefix = self._event_base(event_id)
        self._post(f"{base}/events/{eid}/{action}", body, scopes)

    def cancel_event(self, event_id: str, comment: str = "") -> None:
        """Organizer-only: cancel a meeting and send the cancellation (with an
        optional message) to every attendee."""
        if event_id.startswith("group:"):
            raise GraphError(_("Group events can't be canceled from here."))
        base, eid, scopes, _prefix = self._event_base(event_id)
        self._post(f"{base}/events/{eid}/cancel", {"comment": comment}, scopes)

    def forward_event(self, event_id: str, to, comment: str = "") -> None:
        """Forward a meeting invitation to more people (organizer is told)."""
        if event_id.startswith("group:"):
            raise GraphError(_("Group events can't be forwarded from here."))
        recipients = [{"emailAddress": {"address": a}} for a in to if a]
        if not recipients:
            raise GraphError(_("No recipients to forward to."))
        base, eid, scopes, _prefix = self._event_base(event_id)
        self._post(f"{base}/events/{eid}/forward",
                   {"toRecipients": recipients, "comment": comment}, scopes)

    def fetch_event_attachment(self, event_id: str, attachment_id: str) -> bytes:
        """Download one event attachment's bytes (for opening/saving)."""
        base, eid, scopes, _prefix = self._event_base(event_id)
        return self._get_raw(f"{base}/events/{eid}/attachments/{attachment_id}/$value",
                             scopes, _("Couldn't fetch the attachment."))

    def add_event_attachments(self, event_id: str, attachments) -> None:
        """Attach files ``[{name, content_type, data}]`` to an existing event —
        small ones as one fileAttachment POST each, large ones through an
        upload session."""
        if event_id.startswith("group:"):
            raise GraphError(_("Group events can't be edited from here."))
        base, eid, scopes, _prefix = self._event_base(event_id)
        for a in attachments or []:
            data = a.get("data") or b""
            name = a.get("name") or "attachment"
            ctype = a.get("content_type") or "application/octet-stream"
            if len(data) <= _INLINE_ATTACH_MAX:
                self._post(f"{base}/events/{eid}/attachments", {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": name, "contentType": ctype,
                    "contentBytes": base64.b64encode(data).decode(),
                }, scopes)
                continue
            sess = self._post(
                f"{base}/events/{eid}/attachments/createUploadSession",
                {"AttachmentItem": {"attachmentType": "file", "name": name,
                                    "contentType": ctype, "size": len(data)}},
                scopes)
            url = sess.get("uploadUrl")
            if not url:
                raise GraphError(_("The upload couldn't start: the server returned no upload URL."))
            for off in range(0, len(data), _UPLOAD_CHUNK):
                self._put_chunk(url, data[off:off + _UPLOAD_CHUNK], off, len(data))

    def delete_event_attachment(self, event_id: str, attachment_id: str) -> None:
        base, eid, scopes, _prefix = self._event_base(event_id)
        self._delete(f"{base}/events/{eid}/attachments/{attachment_id}", scopes)

    def get_schedule(self, emails, start_local: str, end_local: str,
                     interval: int = 30) -> dict:
        """Free/busy for people (Scheduling Assistant): ``{email_lower:
        {"view": availabilityView, "error": str}}``. ``start_local``/
        ``end_local`` are naive local ``YYYY-MM-DDTHH:MM:SS`` — each char of
        ``view`` covers ``interval`` minutes from ``start_local``:
        0 free · 1 tentative · 2 busy · 3 away (OOF) · 4 working elsewhere."""
        emails = [e for e in emails if e]
        if not emails:
            return {}
        tz = self._local_tz()
        data = self._post("/me/calendar/getSchedule", {
            "schedules": emails,
            "startTime": {"dateTime": start_local, "timeZone": tz},
            "endTime": {"dateTime": end_local, "timeZone": tz},
            "availabilityViewInterval": int(interval),
        }, SCOPES_MAIL)
        out = {}
        for item in data.get("value", []):
            sid = (item.get("scheduleId") or "").lower()
            if sid:
                out[sid] = {"view": item.get("availabilityView") or "",
                            "error": (item.get("error") or {}).get("message", "")}
        return out

    def search_events(self, query: str, *, limit: int = 25) -> list[dict]:
        """Server-side event search across all time (Microsoft Search API,
        ``entityTypes: ["event"]``); falls back to a subject filter on
        ``/me/events`` when the Search API isn't available on the tenant."""
        query = (query or "").strip()
        if not query:
            return []
        try:
            data = self._post("/search/query", {"requests": [{
                "entityTypes": ["event"],
                "query": {"queryString": query},
                "from": 0, "size": limit,
            }]}, SCOPES_MAIL)
            out = []
            for resp in data.get("value", []):
                for container in resp.get("hitsContainers", []):
                    for hit in container.get("hits", []):
                        r = hit.get("resource") or {}
                        eid = hit.get("hitId") or r.get("id") or ""
                        if not eid:
                            continue
                        out.append({
                            "id": eid,
                            "subject": html.unescape(r.get("subject") or "(no title)"),
                            "start": _search_time(r.get("start")),
                            "end": _search_time(r.get("end")),
                            "location": ((r.get("location") or {}).get("displayName")
                                         or ""),
                            "all_day": bool(r.get("isAllDay")),
                        })
            return out
        except GraphError:
            pass
        odata = query.replace("'", "''")
        flt = urllib.parse.quote(f"contains(subject,'{odata}')")
        data = self._get(
            f"/me/events?$filter={flt}&$top={int(limit)}&$select=subject,start,"
            "end,location,isAllDay,responseStatus,isOnlineMeeting,onlineMeeting",
            SCOPES_MAIL, self._calendar_headers())
        return self._events_from_json(data)

    def find_event_by_uid(self, uid: str) -> str:
        """The id of the /me event whose iCalUId matches an iMIP UID, or ``""``.
        Lets the Mail view reconcile an emailed invite with the copy Exchange
        auto-staged on the user's calendar."""
        if not uid:
            return ""
        odata_uid = uid.replace("'", "''")  # OData string-literal escaping
        flt = urllib.parse.quote(f"iCalUId eq '{odata_uid}'")
        data = self._get(f"/me/events?$filter={flt}&$select=id&$top=1", SCOPES_MAIL)
        values = data.get("value", [])
        return values[0].get("id", "") if values else ""

    def create_event(self, *, subject: str, start_iso: str, end_iso: str,
                     source: str = "me", address: str | None = None,
                     location: str = "", body: str = "", attendees=None,
                     all_day: bool = False, html: bool = False,
                     online: bool = False, recurrence: dict | None = None,
                     reminder: int | None = None, show_as: str | None = None,
                     private: bool | None = None, categories=None,
                     time_zone: str | None = None, calendar_id: str | None = None,
                     attachments=None, color_id: str | None = None) -> dict:
        """Create an event on the current source's calendar.

        ``me`` → ``/me/events`` (or ``/me/calendars/{calendar_id}/events``);
        ``shared`` → ``/users/{address}/events`` (needs
        Calendars.ReadWrite.Shared). ``online=True`` makes it a Teams meeting —
        Graph provisions the meeting and fills ``onlineMeeting.joinUrl`` on the
        returned event. Group/team calendars are read-only here (the Calendar
        view doesn't offer New there).

        ``recurrence`` is the normalized dict from ``event_time``;
        ``reminder`` minutes (-1 = off, None = Outlook default); ``time_zone``
        an IANA key the start/end wall clock is stored in (default: local).
        ``attachments`` ``[{name, content_type, data}]`` are uploaded after
        the event exists. ``color_id`` is Google-only and ignored here."""
        event = {
            "subject": subject,
            "start": self._event_slot(start_iso, all_day, time_zone),
            "end": self._event_slot(end_iso, all_day, time_zone),
            "isAllDay": all_day,
        }
        if online:
            event["isOnlineMeeting"] = True
            event["onlineMeetingProvider"] = "teamsForBusiness"
        if location:
            event["location"] = {"displayName": location}
        if body:
            event["body"] = {"contentType": "HTML" if html else "Text", "content": body}
        if attendees:
            event["attendees"] = [
                slot for slot in map(self._attendee_slot, attendees) if slot]
        self._apply_options(event, start_iso, all_day, time_zone,
                            recurrence=recurrence, reminder=reminder,
                            show_as=show_as, private=private, categories=categories)
        if source == "shared" and address:
            path = (f"/users/{address}/calendars/{calendar_id}/events" if calendar_id
                    else f"/users/{address}/events")
            created = self._post(path, event, SCOPES_MAIL_SHARED)
            prefix = f"shared:{address}:"
        else:
            path = f"/me/calendars/{calendar_id}/events" if calendar_id else "/me/events"
            created = self._post(path, event, SCOPES_MAIL)
            prefix = ""
        if attachments and created.get("id"):
            self.add_event_attachments(prefix + created["id"], attachments)
        return created

    def _apply_options(self, event: dict, start_iso: str, all_day: bool,
                       time_zone: str | None, *, recurrence=None, reminder=None,
                       show_as=None, private=None, categories=None) -> None:
        """The optional fields shared by create/update — each ``None`` means
        "leave it to the server" (create: default; update: untouched)."""
        from ...widgets.event_time import recurrence_to_graph, utc_iso_in_zone

        if recurrence:
            if all_day:
                start_day = datetime.fromisoformat(start_iso[:10]).date()
            else:
                start_day = (utc_iso_in_zone(start_iso, self._zone(time_zone))
                             or datetime.fromisoformat(start_iso[:10])).date()
            event["recurrence"] = recurrence_to_graph(
                recurrence, start_day, self._zone(time_zone))
        if reminder is not None:
            event["isReminderOn"] = reminder >= 0
            if reminder >= 0:
                event["reminderMinutesBeforeStart"] = int(reminder)
        if show_as:
            event["showAs"] = show_as
        if private is not None:
            event["sensitivity"] = "private" if private else "normal"
        if categories is not None:
            event["categories"] = [c for c in categories if c]

    @staticmethod
    def _attendee_slot(a) -> dict | None:
        """One attendee entry — ``"a@b.c"`` (→ required) or ``{"email": …,
        "type": required|optional|resource}`` — as the Graph attendee JSON,
        or ``None`` for an empty entry."""
        email, typ = a, "required"
        if isinstance(a, dict):
            email, typ = a.get("email", ""), a.get("type") or "required"
        return {"emailAddress": {"address": email}, "type": typ} if email else None

    def update_event(self, event_id: str, *, subject: str, start_iso: str,
                     end_iso: str, location: str = "", body: str = "",
                     attendees=None, all_day: bool = False, html: bool = False,
                     online: bool | None = None, recurrence: dict | None = None,
                     reminder: int | None = None, show_as: str | None = None,
                     private: bool | None = None, categories=None,
                     time_zone: str | None = None, attachments=None,
                     source: str = "me", address: str | None = None,
                     calendar_id: str | None = None,
                     color_id: str | None = None) -> dict:
        """Edit an existing event (PATCH). Group/team events are read-only.

        Pass a series id (``series_id`` from :meth:`get_event`) to edit the
        whole series; an occurrence id edits just that occurrence. Optional
        fields left ``None`` stay untouched server-side; ``online=True`` turns
        an event into a Teams meeting (Graph can't turn one back)."""
        if event_id.startswith("group:"):
            raise GraphError(_("Group events can't be edited from here."))
        event: dict = {
            "subject": subject,
            "start": self._event_slot(start_iso, all_day, time_zone),
            "end": self._event_slot(end_iso, all_day, time_zone),
            "isAllDay": all_day,
        }
        # PATCH leaves omitted fields untouched — so an empty body/location keeps
        # the server's (don't wipe a meeting's body when only the time changed).
        if location:
            event["location"] = {"displayName": location}
        if body:
            event["body"] = {"contentType": "HTML" if html else "Text", "content": body}
        # attendees: ``None`` = leave untouched; a list (even empty) = set it, so
        # removing every attendee in the editor actually clears them server-side.
        # Entries are emails or ``{"email":…, "type": required|optional|resource}``
        # dicts (the editor preserves each attendee's original type).
        if attendees is not None:
            event["attendees"] = [
                slot for slot in map(self._attendee_slot, attendees) if slot]
        if online:
            event["isOnlineMeeting"] = True
            event["onlineMeetingProvider"] = "teamsForBusiness"
        self._apply_options(event, start_iso, all_day, time_zone,
                            recurrence=recurrence, reminder=reminder,
                            show_as=show_as, private=private, categories=categories)
        base, eid, scopes, _prefix = self._event_base(event_id)
        result = self._patch(f"{base}/events/{eid}", event, scopes)
        if attachments:
            self.add_event_attachments(event_id, attachments)
        return result

    def delete_event(self, event_id: str) -> None:
        """Delete an event from its calendar (group/team events are read-only).
        Deleting a meeting you organize sends attendees the cancellation;
        a series id deletes the whole series."""
        if event_id.startswith("group:"):
            raise GraphError(_("Group events can't be deleted from here."))
        if event_id.startswith("shared:"):
            _, address, eid = _split_id(event_id, 3)
            self._delete(f"/users/{address}/events/{eid}", SCOPES_MAIL_SHARED)
            return
        self._delete(f"/me/events/{event_id}", SCOPES_MAIL)

    @classmethod
    def _zone(cls, time_zone: str | None) -> str:
        """The IANA zone to write in: the requested one when it resolves,
        else the local zone."""
        from ...widgets.event_time import valid_zone

        return time_zone if valid_zone(time_zone) else cls._local_tz()

    @classmethod
    def _event_slot(cls, iso: str, all_day: bool, time_zone: str | None = None) -> dict:
        """A Graph start/end slot — the editor sends a UTC ISO, but Graph
        stores wall-clock time + IANA tz (shared by create/update)."""
        if all_day:
            # The editor encodes the picked DATE as UTC midnight (see
            # local_to_utc_iso); take that date verbatim. Converting to local
            # time first landed the event on the PREVIOUS day for every zone
            # west of UTC (UTC midnight is the prior evening there).
            return {"dateTime": f"{iso[:10]}T00:00:00",
                    "timeZone": cls._zone(time_zone)}
        if time_zone:
            from ...widgets.event_time import utc_iso_in_zone

            zone = cls._zone(time_zone)
            wall = utc_iso_in_zone(iso, zone)
            if wall is not None:
                return {"dateTime": wall.strftime("%Y-%m-%dT%H:%M:%S"),
                        "timeZone": zone}
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        return {"dateTime": dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": cls._local_tz()}

    @staticmethod
    def _calview_params(start_iso: str, end_iso: str, limit: int) -> str:
        return urllib.parse.urlencode({
            "startDateTime": start_iso,
            "endDateTime": end_iso,
            "$orderby": "start/dateTime",
            "$top": str(limit),
            "$select": ("subject,start,end,location,isAllDay,responseStatus,"
                        "isOnlineMeeting,onlineMeeting,isOrganizer,showAs,"
                        "sensitivity,categories,type,seriesMasterId,isCancelled"),
        })

    @staticmethod
    def _local_tz() -> str:
        """Best-effort local IANA timezone name for Graph Prefer headers.

        Graph rejects abbreviations ("CEST" → TimeZoneNotSupportedException),
        so only ever return a zoneinfo key (has a "/", or "UTC"). The reliable
        source on Linux is the /etc/localtime symlink into the zoneinfo db —
        datetime.now().astimezone().tzinfo is a fixed-offset timezone, not a
        ZoneInfo, so it can't provide the key."""
        import os

        tz = os.environ.get("TZ", "")
        if "/" in tz:  # a real IANA name, not an abbreviation
            return tz
        try:
            target = os.path.realpath("/etc/localtime")
            if "/zoneinfo/" in target:
                return target.split("/zoneinfo/", 1)[1]
        except OSError:
            pass
        try:
            from zoneinfo import ZoneInfo
            tzinfo = datetime.now().astimezone().tzinfo
            if isinstance(tzinfo, ZoneInfo):
                return tzinfo.key
        except Exception:  # noqa: BLE001
            pass
        return "UTC"  # always valid; times still render correctly, just in UTC

    @classmethod
    def _calendar_headers(cls) -> dict:
        return {"Prefer": f'outlook.timezone="{cls._local_tz()}"'}

    @staticmethod
    def _events_from_json(data: dict) -> list[dict]:
        out = []
        for e in data.get("value", []):
            if not e.get("id"):
                continue  # a malformed item must not sink the whole month
            start = e.get("start") or {}
            end = e.get("end") or {}
            etype = e.get("type") or ""
            response = (e.get("responseStatus") or {}).get("response", "")
            out.append({
                "id": e["id"],
                # `or`: a null subject must not reach the (str-only) sort key.
                "subject": e.get("subject") or "(no title)",
                "start": start.get("dateTime") or "",
                "end": end.get("dateTime") or "",
                "start_tz": start.get("timeZone", ""),
                "end_tz": end.get("timeZone", ""),
                "location": (e.get("location") or {}).get("displayName") or "",
                "all_day": e.get("isAllDay", False),
                # none|organizer|tentativelyAccepted|accepted|declined|notResponded
                # Drives the greyed "unanswered invite" styling in the agenda.
                "response": response,
                "online_url": (e.get("onlineMeeting") or {}).get("joinUrl", "")
                if e.get("isOnlineMeeting") else "",
                "is_organizer": bool(e.get("isOrganizer", response == "organizer")),
                "show_as": e.get("showAs") or "",
                "private": (e.get("sensitivity") or "normal") in ("private",
                                                                  "confidential"),
                "categories": list(e.get("categories") or []),
                "recurring": etype in _SERIES_TYPES,
                "series_id": e.get("seriesMasterId") or (
                    e["id"] if etype == "seriesMaster" else ""),
                "cancelled": bool(e.get("isCancelled")),
            })
        return out


def _search_time(slot) -> str:
    """A Search-API event start/end as the naive LOCAL string the views use
    (search hits come back in UTC, unlike the Prefer-header'd calendar view)."""
    if isinstance(slot, str):
        value, tz = slot, "UTC"
    else:
        slot = slot or {}
        value, tz = slot.get("dateTime") or "", slot.get("timeZone") or "UTC"
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if dt.tzinfo is None:
        if tz.upper() not in ("UTC", "Z", ""):
            return dt.strftime("%Y-%m-%dT%H:%M:%S")  # already a wall clock
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")
