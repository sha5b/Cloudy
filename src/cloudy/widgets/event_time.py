# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Shared date/time helpers for the calendar surfaces (GTK-free, unit-tested).

Both the new-event editor (``event_compose``) and the inline event editor
(``event_window``) collect a naive wall-clock pick (a date + ``HH:MM`` entries)
in the local — or an explicitly chosen — time zone and must convert it to the
UTC ISO-8601 slot the Graph and Google clients send. Keep that conversion in
one place.

Also home to the provider-neutral calendar logic the widgets share:

* **recurrence** — one normalized dict (``freq``/``interval``/``days``/end)
  converted to and from Graph's ``patternedRecurrence`` and Google's RFC 5545
  ``RRULE`` lines, plus a human description;
* **reminders / show-as** choice tables;
* **time-grid layout** — per-day segments of timed events and the overlap
  lanes the week/day view draws them in;
* **rescheduling** — the new start/end of a dragged event;
* **availability** — the first common free slot in Graph ``getSchedule``
  availability views.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from gettext import gettext as _
from gettext import ngettext


def local_tz_key() -> str:
    """Best-effort local IANA timezone key (``""`` when unresolvable).

    Same detection graph_calendar/eds_publish use: the reliable source on Linux
    is the /etc/localtime symlink into the zoneinfo db. A key (not an offset)
    is what DST-correct conversions need."""
    tz = os.environ.get("TZ", "")
    if "/" in tz:  # a real IANA name, not an abbreviation
        return tz
    try:
        target = os.path.realpath("/etc/localtime")
        if "/zoneinfo/" in target:
            return target.split("/zoneinfo/", 1)[1]
    except OSError:
        pass
    return ""


def _local_tzinfo():
    """A tzinfo for the local zone — a ``ZoneInfo`` when the key resolves
    (so the offset is computed for the TARGET date, DST included), else today's
    fixed offset as a graceful fallback."""
    key = local_tz_key()
    if key:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(key)
        except Exception:  # noqa: BLE001 - unresolvable key → fixed offset
            pass
    return datetime.now().astimezone().tzinfo


def iso_to_local_naive(iso: str) -> datetime | None:
    """Parse an ISO start/end to a naive local datetime for editor prefill
    (the editors treat their fields as local wall-clock)."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.replace(tzinfo=None)


def parse_hhmm(text: str, fallback: tuple[int, int]) -> tuple[int, int]:
    """Parse an ``HH:MM`` entry, falling back on anything malformed."""
    try:
        h, _sep, m = text.strip().partition(":")
        hh, mm = int(h), int(m or 0)
        if 0 <= hh < 24 and 0 <= mm < 60:
            return hh, mm
    except (ValueError, TypeError):
        pass
    return fallback


def zone_for(key: str | None):
    """A tzinfo for an IANA ``key``; the local zone for ``None``/``""``/an
    unknown key (an unresolvable Windows zone name from Graph, say)."""
    if key:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(key)
        except Exception:  # noqa: BLE001 - unknown key → local zone
            pass
    return _local_tzinfo()


def valid_zone(key: str | None) -> bool:
    """True when ``key`` is an IANA zone this system can resolve."""
    if not key or ("/" not in key and key != "UTC"):
        return False
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(key)
        return True
    except Exception:  # noqa: BLE001
        return False


_ZONES: list[str] | None = None


def all_time_zones() -> list[str]:
    """Sorted IANA zone keys for the editor's time-zone picker (``Area/City``
    plus ``UTC``; the legacy ``posix/``/``right/``/``Etc/`` aliases dropped)."""
    global _ZONES
    if _ZONES is None:
        try:
            from zoneinfo import available_timezones

            zones = {z for z in available_timezones()
                     if "/" in z and not z.startswith(("posix/", "right/", "Etc/",
                                                       "SystemV/", "US/"))}
        except Exception:  # noqa: BLE001 - no tzdata: offer just UTC
            zones = set()
        local = local_tz_key()
        if local:
            zones.add(local)
        _ZONES = ["UTC"] + sorted(zones)
    return _ZONES


def local_to_utc_iso(dt: datetime, *, all_day: bool, tz: str | None = None) -> str:
    """Naive wall-clock → UTC ISO-8601 (trailing ``Z``).

    The wall clock is read in the IANA zone ``tz`` (the editor's time-zone
    picker), defaulting to the local zone.

    All-day events are returned as the picked calendar date at UTC midnight;
    callers slice ``[:10]`` to obtain the date. Using the local midnight with a
    ``Z`` suffix shifted events east of UTC to the previous calendar day.
    """
    if all_day:
        return datetime(dt.year, dt.month, dt.day, 0, 0,
                        tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # NOT datetime.now().astimezone().tzinfo: that is a fixed offset for TODAY,
    # which drifted every save made for a date in the other DST half-year.
    # The resolved IANA zone computes the offset for the target date.
    zone = zone_for(tz) if tz else _local_tzinfo()
    return (dt.replace(tzinfo=zone).astimezone(timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"))


def utc_iso_in_zone(iso: str, tz: str | None) -> datetime | None:
    """A UTC/offset ISO instant as the naive wall clock of zone ``tz`` (the
    clients use this to write the event in its chosen zone)."""
    try:
        dt = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(zone_for(tz)).replace(tzinfo=None)


def local_naive_to_zone(dt: datetime, tz: str | None) -> datetime:
    """Re-express a naive LOCAL wall clock in zone ``tz`` (editor prefill of
    an event whose original zone differs from the local one)."""
    return (dt.replace(tzinfo=_local_tzinfo()).astimezone(zone_for(tz))
            .replace(tzinfo=None))


def parse_naive(value: str) -> datetime | None:
    """The normalized event ``start``/``end`` string (naive local
    ``YYYY-MM-DDTHH:MM:SS`` or a bare ``YYYY-MM-DD`` date) as a datetime."""
    v = (value or "").strip()
    if not v:
        return None
    try:
        if "T" not in v:
            return datetime.combine(date.fromisoformat(v[:10]), datetime.min.time())
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.replace(microsecond=0)


# -- recurrence ------------------------------------------------------------
# The normalized shape both editors and both clients share:
#   {"freq": none|daily|weekdays|weekly|monthly|yearly|custom,
#    "interval": int ≥ 1, "days": ["monday", …] (weekly only),
#    "end": never|date|count, "until": "YYYY-MM-DD", "count": int,
#    "extra": [EXDATE/RDATE lines kept verbatim for Google], "text": str}
# "custom" = a provider pattern this editor can't express (relative monthly
# "2nd Tuesday", multi-rule RRULEs, …). It is displayed but never rewritten.

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday")
_RRULE_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
FREQS = ("none", "daily", "weekdays", "weekly", "monthly", "yearly")


def make_recurrence(freq: str, start: date, *, interval: int = 1,
                    end: str = "never", until: date | None = None,
                    count: int = 0) -> dict | None:
    """Editor choices → the normalized dict (``None`` for "does not repeat")."""
    if freq not in FREQS or freq == "none":
        return None
    rec: dict = {"freq": freq, "interval": max(1, int(interval or 1)),
                 "end": end if end in ("never", "date", "count") else "never",
                 "until": until.isoformat() if until else "",
                 "count": max(0, int(count or 0))}
    if freq == "weekly":
        rec["days"] = [WEEKDAYS[start.weekday()]]
    if rec["end"] == "date" and not rec["until"]:
        rec["end"] = "never"
    if rec["end"] == "count" and rec["count"] < 1:
        rec["end"] = "never"
    # Only the chosen end carries a value, so an untouched series compares
    # equal to the pattern it was loaded from.
    if rec["end"] != "date":
        rec["until"] = ""
    if rec["end"] != "count":
        rec["count"] = 0
    return rec


def recurrence_to_graph(rec: dict, start: date, tz: str = "") -> dict:
    """Normalized → Graph ``patternedRecurrence``."""
    freq = rec.get("freq")
    interval = max(1, int(rec.get("interval") or 1))
    if freq == "daily":
        pattern = {"type": "daily", "interval": interval}
    elif freq == "weekdays":
        pattern = {"type": "weekly", "interval": interval,
                   "daysOfWeek": list(WEEKDAYS[:5]), "firstDayOfWeek": "monday"}
    elif freq == "weekly":
        days = [d for d in (rec.get("days") or []) if d in WEEKDAYS] \
            or [WEEKDAYS[start.weekday()]]
        pattern = {"type": "weekly", "interval": interval,
                   "daysOfWeek": days, "firstDayOfWeek": "monday"}
    elif freq == "monthly":
        pattern = {"type": "absoluteMonthly", "interval": interval,
                   "dayOfMonth": start.day}
    elif freq == "yearly":
        pattern = {"type": "absoluteYearly", "interval": interval,
                   "dayOfMonth": start.day, "month": start.month}
    else:
        raise ValueError(f"unsupported recurrence: {freq}")
    rng: dict = {"type": "noEnd", "startDate": start.isoformat()}
    if rec.get("end") == "date" and rec.get("until"):
        rng = {"type": "endDate", "startDate": start.isoformat(),
               "endDate": rec["until"]}
    elif rec.get("end") == "count" and int(rec.get("count") or 0) > 0:
        rng = {"type": "numbered", "startDate": start.isoformat(),
               "numberOfOccurrences": int(rec["count"])}
    if tz:
        rng["recurrenceTimeZone"] = tz
    return {"pattern": pattern, "range": rng}


def recurrence_from_graph(data: dict | None) -> dict | None:
    """Graph ``patternedRecurrence`` → normalized (``None`` when absent)."""
    if not data or not isinstance(data, dict):
        return None
    pattern = data.get("pattern") or {}
    rng = data.get("range") or {}
    ptype = pattern.get("type") or ""
    days = [d.lower() for d in (pattern.get("daysOfWeek") or [])
            if str(d).lower() in WEEKDAYS]
    if ptype == "daily":
        freq = "daily"
    elif ptype == "weekly":
        freq = ("weekdays" if sorted(days, key=WEEKDAYS.index) == list(WEEKDAYS[:5])
                else "weekly")
    elif ptype == "absoluteMonthly":
        freq = "monthly"
    elif ptype == "absoluteYearly":
        freq = "yearly"
    elif ptype:
        freq = "custom"
    else:
        return None
    rec: dict = {"freq": freq, "interval": int(pattern.get("interval") or 1),
                 "end": "never", "until": "", "count": 0}
    if freq == "weekly":
        rec["days"] = days
    rtype = rng.get("type")
    if rtype == "endDate" and rng.get("endDate"):
        rec.update(end="date", until=str(rng["endDate"])[:10])
    elif rtype == "numbered" and int(rng.get("numberOfOccurrences") or 0) > 0:
        rec.update(end="count", count=int(rng["numberOfOccurrences"]))
    if freq == "custom":
        rec["text"] = _graph_custom_text(pattern)
    return rec


def _graph_custom_text(pattern: dict) -> str:
    ptype = pattern.get("type", "")
    index = (pattern.get("index") or "").lower()
    days = ", ".join(d.capitalize() for d in pattern.get("daysOfWeek") or [])
    if ptype == "relativeMonthly" and index and days:
        return _("Monthly on the %(index)s %(days)s") % {"index": index, "days": days}
    if ptype == "relativeYearly" and index and days:
        return _("Yearly on the %(index)s %(days)s") % {"index": index, "days": days}
    return _("Custom repeat")


def recurrence_to_rrule(rec: dict, start: date, *, all_day: bool) -> list[str]:
    """Normalized → Google's ``recurrence`` list (one RRULE + kept extras)."""
    freq = rec.get("freq")
    interval = max(1, int(rec.get("interval") or 1))
    parts: list[str]
    if freq == "daily":
        parts = ["FREQ=DAILY"]
    elif freq == "weekdays":
        parts = ["FREQ=WEEKLY", "BYDAY=" + ",".join(_RRULE_DAYS[:5])]
    elif freq == "weekly":
        days = [d for d in (rec.get("days") or []) if d in WEEKDAYS] \
            or [WEEKDAYS[start.weekday()]]
        parts = ["FREQ=WEEKLY",
                 "BYDAY=" + ",".join(_RRULE_DAYS[WEEKDAYS.index(d)] for d in days)]
    elif freq == "monthly":
        parts = ["FREQ=MONTHLY", f"BYMONTHDAY={start.day}"]
    elif freq == "yearly":
        parts = ["FREQ=YEARLY", f"BYMONTH={start.month}", f"BYMONTHDAY={start.day}"]
    else:
        raise ValueError(f"unsupported recurrence: {freq}")
    if interval > 1:
        parts.insert(1, f"INTERVAL={interval}")
    if rec.get("end") == "date" and rec.get("until"):
        until = rec["until"].replace("-", "")
        # RFC 5545: UNTIL must match DTSTART's value type — a DATE for
        # all-day series, a UTC date-time (end of that day) for timed ones.
        parts.append(f"UNTIL={until}" if all_day else f"UNTIL={until}T235959Z")
    elif rec.get("end") == "count" and int(rec.get("count") or 0) > 0:
        parts.append(f"COUNT={int(rec['count'])}")
    return ["RRULE:" + ";".join(parts)] + list(rec.get("extra") or [])


def recurrence_from_rrule(lines) -> dict | None:
    """Google ``recurrence`` lines → normalized (``None`` when absent)."""
    rules = [ln for ln in (lines or []) if str(ln).upper().startswith("RRULE:")]
    extra = [ln for ln in (lines or []) if not str(ln).upper().startswith("RRULE:")]
    if not rules:
        return None
    props: dict = {}
    for item in rules[0].split(":", 1)[1].split(";"):
        key, _sep, val = item.partition("=")
        props[key.strip().upper()] = val.strip().upper()
    freq_raw = props.get("FREQ", "")
    byday = [d for d in props.get("BYDAY", "").split(",") if d]
    plain_days = all(d in _RRULE_DAYS for d in byday)
    interval = props.get("INTERVAL", "1")
    rec: dict = {"interval": int(interval) if interval.isdigit() else 1,
                 "end": "never", "until": "", "count": 0, "extra": extra}
    if len(rules) > 1 or not plain_days or "BYSETPOS" in props:
        freq = "custom"
    elif freq_raw == "DAILY" and not byday:
        freq = "daily"
    elif freq_raw == "WEEKLY":
        days = [WEEKDAYS[_RRULE_DAYS.index(d)] for d in byday]
        if sorted(days, key=WEEKDAYS.index) == list(WEEKDAYS[:5]):
            freq = "weekdays"
        else:
            freq = "weekly"
            rec["days"] = days
    elif freq_raw == "MONTHLY" and not byday:
        freq = "monthly"
    elif freq_raw == "YEARLY" and not byday:
        freq = "yearly"
    else:
        freq = "custom"
    rec["freq"] = freq
    until = props.get("UNTIL", "")
    if len(until) >= 8 and until[:8].isdigit():
        rec.update(end="date", until=f"{until[:4]}-{until[4:6]}-{until[6:8]}")
    elif props.get("COUNT", "").isdigit():
        rec.update(end="count", count=int(props["COUNT"]))
    if freq == "custom":
        rec["text"] = _("Custom repeat")
    return rec


def describe_recurrence(rec: dict | None) -> str:
    """'Every 2 weeks on Monday, until 31 Dec 2026' — the detail-pane line."""
    if not rec:
        return ""
    if rec.get("freq") == "custom":
        base = rec.get("text") or _("Custom repeat")
    else:
        n = max(1, int(rec.get("interval") or 1))
        freq = rec.get("freq")
        if freq == "daily":
            base = _("Daily") if n == 1 else ngettext("Every %d day", "Every %d days", n) % n
        elif freq == "weekdays":
            base = _("Every weekday") if n == 1 else ngettext("Every %d week on weekdays",
                                                          "Every %d weeks on weekdays", n) % n
        elif freq == "weekly":
            days = ", ".join(_day_name(d) for d in rec.get("days") or [])
            base = _("Weekly") if n == 1 else ngettext("Every %d week", "Every %d weeks", n) % n
            if days:
                base = _("%(base)s on %(days)s") % {"base": base, "days": days}
        elif freq == "monthly":
            base = _("Monthly") if n == 1 else ngettext("Every %d month", "Every %d months", n) % n
        elif freq == "yearly":
            base = _("Yearly") if n == 1 else ngettext("Every %d year", "Every %d years", n) % n
        else:
            return ""
    if rec.get("end") == "date" and rec.get("until"):
        try:
            until = date.fromisoformat(rec["until"]).strftime("%-d %b %Y")
        except ValueError:
            until = rec["until"]
        return _("%(rule)s, until %(until)s") % {"rule": base, "until": until}
    if rec.get("end") == "count" and rec.get("count"):
        return ngettext("%(rule)s, %(count)d time", "%(rule)s, %(count)d times",
                        int(rec["count"])) % {"rule": base, "count": rec["count"]}
    return base


def _day_name(day: str) -> str:
    names = {"monday": _("Monday"), "tuesday": _("Tuesday"),
             "wednesday": _("Wednesday"), "thursday": _("Thursday"),
             "friday": _("Friday"), "saturday": _("Saturday"),
             "sunday": _("Sunday")}
    return names.get(day, day.capitalize())


# -- reminders / show-as ---------------------------------------------------
# Minutes before start. ``None`` = leave the provider default untouched;
# ``-1`` = no reminder.
REMINDERS = (None, -1, 0, 5, 10, 15, 30, 60, 120, 1440, 2880, 10080)


def reminder_label(minutes) -> str:
    if minutes is None:
        return _("Default")
    if minutes < 0:
        return _("None")
    if minutes == 0:
        return _("At start time")
    if minutes < 60:
        return ngettext("%d minute before", "%d minutes before", minutes) % minutes
    if minutes < 1440:
        hours = minutes // 60
        return _("1 hour before") if hours == 1 else ngettext("%d hour before", "%d hours before", hours) % hours
    if minutes % 10080 == 0:
        weeks = minutes // 10080
        return _("1 week before") if weeks == 1 else ngettext("%d week before", "%d weeks before", weeks) % weeks
    days = minutes // 1440
    return _("1 day before") if days == 1 else ngettext("%d day before", "%d days before", days) % days


# Graph showAs values (Google only distinguishes busy/free via transparency).
SHOW_AS = ("free", "tentative", "busy", "oof", "workingElsewhere")


def show_as_label(value: str) -> str:
    return {"free": _("Free"), "tentative": _("Tentative"), "busy": _("Busy"),
            "oof": _("Away"), "workingElsewhere": _("Working elsewhere"),
            }.get(value or "", value or "")


# -- time-grid layout ------------------------------------------------------
MIN_SLOT = 15  # minutes; also the drag snap and the minimum drawn height


def is_long(ev: dict) -> bool:
    """True when an event belongs in the time grid's all-day strip: all-day
    events and timed events lasting 24 h or more (Outlook's rule)."""
    if ev.get("all_day"):
        return True
    start, end = parse_naive(ev.get("start", "")), parse_naive(ev.get("end", ""))
    if start is None:
        return True
    if "T" not in (ev.get("start") or ""):
        return True
    return end is not None and end - start >= timedelta(hours=24)


def day_segments(events, day: date) -> list[tuple]:
    """``[(ev, start_min, end_min)]`` — the part of each timed event that falls
    on ``day``, in minutes from midnight (end clipped to 1440). Events for the
    all-day strip (:func:`is_long`) are skipped."""
    lo = datetime.combine(day, datetime.min.time())
    hi = lo + timedelta(days=1)
    out = []
    for ev in events:
        if is_long(ev):
            continue
        start = parse_naive(ev.get("start", ""))
        end = parse_naive(ev.get("end", "")) or start
        if start is None:
            continue
        if end < start:
            end = start
        if end == start:  # zero-length: still draw it, at the minimum height
            if not lo <= start < hi:
                continue
            s = int((start - lo).total_seconds() // 60)
            out.append((ev, s, min(1440, s + MIN_SLOT)))
            continue
        seg_s, seg_e = max(start, lo), min(end, hi)
        if seg_e <= seg_s:
            continue
        out.append((ev, int((seg_s - lo).total_seconds() // 60),
                    int((seg_e - lo).total_seconds() // 60)))
    return out


def assign_lanes(segments) -> list[tuple]:
    """Side-by-side columns for overlapping segments.

    Returns ``[(ev, start_min, end_min, lane, lanes)]``: each cluster of
    transitively overlapping events shares ``lanes`` columns, and every event
    takes the first free ``lane`` (greedy, by start then longest first). The
    drawn height is at least :data:`MIN_SLOT`, so the overlap test uses it too
    (two back-to-back 5-minute events would otherwise draw on top of each
    other)."""
    segs = sorted(segments, key=lambda s: (s[1], -(s[2] - s[1])))
    out: list[tuple] = []
    cluster: list[list] = []
    cluster_end = -1

    def flush():
        lanes = max((c[3] for c in cluster), default=-1) + 1
        out.extend((c[0], c[1], c[2], c[3], lanes) for c in cluster)

    lane_ends: list[int] = []
    for ev, s, e in segs:
        vis_e = max(e, s + MIN_SLOT)
        if cluster and s >= cluster_end:
            flush()
            cluster, lane_ends = [], []
            cluster_end = -1
        for lane, lane_end in enumerate(lane_ends):
            if lane_end <= s:
                lane_ends[lane] = vis_e
                break
        else:
            lane = len(lane_ends)
            lane_ends.append(vis_e)
        cluster.append([ev, s, e, lane])
        cluster_end = max(cluster_end, vis_e)
    if cluster:
        flush()
    return out


# -- rescheduling ----------------------------------------------------------
def reschedule(ev: dict, *, days: int = 0, minutes: int = 0,
               end_minutes: int = 0) -> tuple | None:
    """New ``(start, end, all_day)`` naive local datetimes for a dragged event.

    ``days``/``minutes`` move the whole event; ``end_minutes`` moves only its
    end (a resize). All-day ends come back EXCLUSIVE (midnight after the last
    day) whatever the provider convention of the input — Google's normalized
    end is the inclusive last date, Graph's is already the exclusive midnight
    — because that's what ``update_event`` writes. ``None`` when the stamps
    don't parse."""
    start = parse_naive(ev.get("start", ""))
    if start is None:
        return None
    raw_end = ev.get("end", "") or ""
    end = parse_naive(raw_end) or start
    all_day = bool(ev.get("all_day")) or "T" not in (ev.get("start") or "")
    if all_day:
        if "T" not in raw_end:  # inclusive date → exclusive midnight
            end = end + timedelta(days=1)
        if end <= start:
            end = start + timedelta(days=1)
        shift = timedelta(days=days)
        return start + shift, end + shift, True
    shift = timedelta(days=days, minutes=minutes)
    new_start = start + shift
    new_end = end + shift + timedelta(minutes=end_minutes)
    if new_end - new_start < timedelta(minutes=MIN_SLOT):
        new_end = new_start + timedelta(minutes=MIN_SLOT)
    return new_start, new_end, False


def can_reschedule(ev: dict) -> bool:
    """Only the organizer's own, editable copy may be dragged: moving an
    invitation (or a group/read-only calendar's event) would either fail or
    fork it from the organizer's meeting."""
    eid = str(ev.get("id") or "")
    if not eid or eid.startswith("group:") or ev.get("cancelled"):
        return False
    return bool(ev.get("is_organizer"))


# -- availability (Graph getSchedule) --------------------------------------
def first_common_free(views, start_index: int, need: int) -> int | None:
    """Index of the first run of ``need`` slots from ``start_index`` on that is
    free ('0') in EVERY availability view, or ``None``. Positions past the end
    of a view are unknown and treated as not free."""
    views = [v or "" for v in views]
    if not views or need < 1:
        return None
    length = min(len(v) for v in views)
    run = 0
    for i in range(max(0, start_index), length):
        if all(v[i] == "0" for v in views):
            run += 1
            if run >= need:
                return i - need + 1
        else:
            run = 0
    return None


# -- Google event colours --------------------------------------------------
# Google Calendar's fixed per-event palette (``colorId`` "1".."11"), with the
# names and hex values its current UI shows.
GOOGLE_EVENT_COLORS = {
    "1": (_("Lavender"), "#7986cb"), "2": (_("Sage"), "#33b679"),
    "3": (_("Grape"), "#8e24aa"), "4": (_("Flamingo"), "#e67c73"),
    "5": (_("Banana"), "#f6bf26"), "6": (_("Tangerine"), "#f4511e"),
    "7": (_("Peacock"), "#039be5"), "8": (_("Graphite"), "#616161"),
    "9": (_("Blueberry"), "#3f51b5"), "10": (_("Basil"), "#0b8043"),
    "11": (_("Tomato"), "#d50000"),
}
