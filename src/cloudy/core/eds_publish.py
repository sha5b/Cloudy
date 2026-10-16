# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Mirror Cloudy events into a local Evolution Data Server (EDS) calendar.

GNOME Shell's top-bar calendar reads from EDS, so to make Cloudy events show
there we keep a dedicated local calendar named "Cloudy" and create/update/remove
VEVENT components in it from the normalized event dicts the views already load.

This is **best-effort and fully guarded**: EDS (libecal/libedataserver via GI)
may be missing or unreachable (e.g. inside a sandbox). Any failure disables the
feature for the session rather than disturbing the app. Honours the
``eds-publish-enabled`` GSetting (off by default).

The mirror is kept in sync per account + month. When a published month is
refetched and an event is missing (deleted server-side, or the month now has no
events), the corresponding VEVENT is removed from EDS so GNOME Calendar does not
show stale data.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_CAL_NAME = "Cloudy"
_PRODID = "-//Shahab Nedaei//Cloudy//EN"

# Serializes every load-index → publish → save-index critical section (and the
# lazy ECal client init). Publishers run concurrently on worker threads — the
# calendar view, the per-account background sync, and the enable-backfill — and
# the whole-file read/rewrite of eds_uids.json would otherwise clobber each
# other's bucket updates, leaving stale events in GNOME Calendar. Reentrant
# because publish_events calls _get_client while already holding it. All
# callers are background threads, so a coarse lock is fine.
_eds_lock = threading.RLock()

# Bumped whenever the mirror format changes (timezone handling, UID format,
# source parent, etc.) so stale/wrong events are wiped and rebuilt instead of
# left behind. v3: fall back to the local zone (not UTC) for unresolvable
# Windows zone names, fixing events written with a local-offset shift.
# v4: the source's parent is EDS's builtin "local-stub" ("On This Computer");
# the old "local" parent named no existing source.
_EDS_INDEX_VERSION = 4


def _log(msg: str) -> None:
    print(f"[eds] {msg}")


def _cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "cloudy"


def _uid_index_path() -> Path:
    return _cache_dir() / "eds_uids.json"


def _load_uid_index() -> dict:
    path = _uid_index_path()
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("_version") == _EDS_INDEX_VERSION:
                return data
    except (OSError, ValueError):
        pass
    return {"_version": _EDS_INDEX_VERSION}


def _stored_index_version():
    """The ``_version`` recorded in the on-disk index, or ``None`` when there
    is no (readable) index yet. Unlike ``_load_uid_index`` this does not
    substitute the current version, so a format bump is detectable."""
    try:
        data = json.loads(_uid_index_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("_version") if isinstance(data, dict) else None


def _save_uid_index(index: dict) -> None:
    path = _uid_index_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        index["_version"] = _EDS_INDEX_VERSION
        path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def _reset_eds_calendar(app) -> bool:
    """Delete and recreate the Cloudy calendar source under the right parent.

    Used when the mirror format/version changes so old/wrong events don't linger
    in GNOME Calendar. After a reset the cached ECal client is dropped so the
    next publish reconnects to the fresh source.
    """
    try:
        from .gi_compat import require

        if require("EDataServer", ("1.2", "1.3")) is None or \
                require("ECal", ("2.0", "3.0")) is None:
            return False
        from gi.repository import EDataServer

        registry = EDataServer.SourceRegistry.new_sync(None)
        ext = EDataServer.SOURCE_EXTENSION_CALENDAR
        for source in registry.list_sources(ext):
            if source.get_display_name() == _CAL_NAME:
                try:
                    registry.remove_source_sync(source, None)
                except Exception as exc:  # noqa: BLE001
                    _log(f"could not remove old source: {exc}")
        _new_source(EDataServer, registry)
        # Drop the cached client so the next publish reconnects to the new source.
        app._eds_client = None
        app._eds_disabled = False
        _save_uid_index({})
        _log("calendar reset (format changed); rebuilding from current data")
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"calendar reset failed: {exc}")
        return False


def _ensure_fresh_calendar(app) -> bool:
    """Reset the calendar once when the stored index version is stale.

    (``_load_uid_index`` always reports the current version, so checking its
    result here could never trigger a reset — the raw stored version is read.)
    No index yet = nothing published by an older format; nothing to reset."""
    version = _stored_index_version()
    if version is None or version == _EDS_INDEX_VERSION:
        return True
    return _reset_eds_calendar(app)


def _month_of(ev: dict) -> str | None:
    start = ev.get("start", "") or ""
    if len(start) >= 7:
        return start[:7]
    return None


def _parse_naive(value: str) -> datetime | None:
    if not value or "T" not in value:
        return None
    txt = value.strip()
    # Graph returns up to 7 fractional digits; fromisoformat handles them.
    try:
        return datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        try:
            return datetime.fromisoformat(txt.split(".", 1)[0])
        except ValueError:
            return None


def _utc_datetime(value: str, tz_name: str | None) -> datetime | None:
    """Convert a Graph/Google wall-clock datetime to UTC.

    Graph calendarView returns ``dateTime`` in the requested IANA timezone
    (without a Z suffix). Interpreting it as UTC would shift the event by the
    timezone offset, so we attach the timezone from ``timeZone`` and convert.
    Google returns a UTC ``Z`` suffix, in which case the timezone name is
    ignored. Missing/broken timezone falls back to UTC.
    """
    dt = _parse_naive(value)
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    tz = _resolve_tz(tz_name)
    if tz is None:
        tz = timezone.utc
    return dt.replace(tzinfo=tz).astimezone(timezone.utc)


def _resolve_tz(tz_name: str | None) -> ZoneInfo | timezone | None:
    if not tz_name or tz_name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        pass
    # Graph often echoes a *Windows* zone name ("W. Europe Standard Time") that
    # ZoneInfo can't parse. But the wall-clock we got back was converted to the
    # zone we asked for in the Prefer header — the system's local zone — so that
    # is the correct interpretation. Falling back to UTC here would shift every
    # event by the local offset (a 15:00 event showing as 17:00 in GNOME).
    return _local_zone()


def _local_zone() -> ZoneInfo | timezone:
    """The system's local IANA zone as a ZoneInfo (DST-correct per date), or UTC
    if it can't be determined. Mirrors graph_calendar's local-tz detection: the
    reliable source on Linux is the /etc/localtime symlink into the zoneinfo db."""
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
        except Exception:  # noqa: BLE001
            pass
    return timezone.utc


def _esc(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace(";", "\\;") \
        .replace(",", "\\,").replace("\n", "\\n")


def _date_only(value: str) -> str | None:
    if value and len(value) >= 10:
        return value[:10].replace("-", "")
    return None


def _all_day_last_day(raw_end: str, start_compact: str) -> str:
    """The last covered (inclusive) day of an all-day event's end value.

    Bare dates (Google, normalized inclusive by google_client) pass through.
    Graph all-day ends at the midnight AFTER the last day (``…T00:00:00``,
    exclusive) — those step back one day so both providers speak the same
    "inclusive last day" convention here."""
    day = _date_only(raw_end)
    if day is None:
        return start_compact
    time_part = raw_end.partition("T")[2].split(".")[0]
    if time_part == "00:00:00" and day > start_compact:
        return (datetime.strptime(day, "%Y%m%d").date()
                - timedelta(days=1)).strftime("%Y%m%d")
    return day


def _vevent(uid: str, ev: dict) -> str | None:
    """Build a VEVENT block for one normalized event, or None if untimed/bad."""
    summary = ev.get("subject") or "(no title)"
    if ev.get("all_day"):
        start = _date_only(ev.get("start", ""))
        if start is None:
            return None
        # iCal DTEND;VALUE=DATE is EXCLUSIVE, while our internal convention is
        # an inclusive last day — emit the day AFTER the last covered day
        # (Google ends used to publish one day short in GNOME Calendar).
        last = _all_day_last_day(ev.get("end", ""), start)
        try:
            dtend = (datetime.strptime(last, "%Y%m%d").date()
                     + timedelta(days=1)).strftime("%Y%m%d")
        except ValueError:
            dtend = last
        dt_lines = f"DTSTART;VALUE=DATE:{start}\r\nDTEND;VALUE=DATE:{dtend}"
    else:
        start = _utc_datetime(ev.get("start", ""), ev.get("start_tz"))
        end = _utc_datetime(ev.get("end", ""), ev.get("end_tz"))
        if start is None:
            return None
        if end is None:
            end = start + timedelta(hours=1)
        dt_lines = (f"DTSTART:{start.strftime('%Y%m%dT%H%M%SZ')}\r\n"
                    f"DTEND:{end.strftime('%Y%m%dT%H%M%SZ')}")
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        # DTSTAMP is REQUIRED in a VEVENT (RFC 5545 §3.6.1).
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"SUMMARY:{_esc(summary)}",
        dt_lines,
    ]
    if ev.get("location"):
        lines.append(f"LOCATION:{_esc(ev['location'])}")
    lines.append("END:VEVENT")
    return "\r\n".join(lines)


def _event_uid(account, ev: dict) -> str:
    return f"cloudy-{account.id}-{ev.get('id', '')}@cloudy"


def publish_events(app, account, events, month: str | None = None) -> None:
    """Sync the given events into the local 'Cloudy' EDS calendar.

    ``month`` is the ``YYYY-MM`` these events belong to (used to scope deletions
    so switching months doesn't wipe other months). When omitted it is inferred
    from the first event; callers should pass it explicitly.

    Safe to call from a worker thread (EDS sync calls block). No-ops when the
    setting is off or EDS is unavailable; never raises.
    """
    try:
        if not app.settings.get_boolean("eds-publish-enabled"):
            return
    except Exception:  # noqa: BLE001
        return
    if getattr(app, "_eds_disabled", False):
        return
    with _eds_lock:
        if not _ensure_fresh_calendar(app):
            return
        client = _get_client(app)
        if client is None:
            return

        from .gi_compat import require

        if require("ECal", ("2.0", "3.0")) is None or \
                require("ICalGLib", ("3.0", "4.0")) is None:
            return  # EDS not available on this runtime
        from gi.repository import ECal, ICalGLib

        # Normalize input and determine the month bucket.
        events = events or []
        if month is None and events:
            month = _month_of(events[0])
        if month is None:
            month = "unknown"
        # Keep only THIS month's events in this bucket: callers pass spans that
        # spill into adjacent months (the calendar's 6-week grid), and letting the
        # spill-over into this bucket while the background publisher owns those
        # events in their own month's bucket made the two deletion-diffs fight —
        # events churned/vanished from GNOME's calendar.
        if month != "unknown":
            events = [ev for ev in events if _month_of(ev) == month]

        desired: dict[str, dict] = {}
        for ev in events:
            uid = _event_uid(account, ev)
            block = _vevent(uid, ev)
            if block is None:
                continue
            desired[uid] = block

        index = _load_uid_index()
        bucket = f"{account.id}:{month}"
        previous = set(index.get(bucket, []))
        current = set(desired.keys())

        # Remove events that disappeared from this month.
        for uid in previous - current:
            try:
                client.remove_object_sync(
                    uid, None, ECal.ObjModType.ALL, ECal.OperationFlags.NONE, None)
            except Exception:  # noqa: BLE001 - may not exist
                pass

        # Create or update the rest.
        for uid, block in desired.items():
            try:
                icomp = ICalGLib.Component.new_from_string(block)
                if icomp is None:
                    continue
                existing = None
                try:
                    existing = client.get_object_sync(uid, None, None)
                except Exception:  # noqa: BLE001 - not present yet
                    existing = None
                if existing is not None:
                    client.modify_object_sync(
                        icomp, ECal.ObjModType.ALL, ECal.OperationFlags.NONE, None)
                else:
                    client.create_object_sync(icomp, ECal.OperationFlags.NONE, None)
            except Exception as exc:  # noqa: BLE001 - one bad event shouldn't abort
                _log(f"skip event: {exc}")

        index[bucket] = list(current)
        _save_uid_index(index)


def remove_account_events(app, account_id: str) -> None:
    """Best-effort remove every EDS event previously published for ``account_id``.

    Called when an account is removed/signed out so stale events don't linger in
    GNOME Calendar.
    """
    if getattr(app, "_eds_disabled", False):
        return
    with _eds_lock:
        client = _get_client(app)
        if client is None:
            return
        from .gi_compat import require
        if require("ECal", ("2.0", "3.0")) is None:
            return
        from gi.repository import ECal

        index = _load_uid_index()
        prefix = f"{account_id}:"
        buckets = [k for k in list(index.keys()) if k.startswith(prefix)]
        removed_any = False
        for bucket in buckets:
            for uid in index.pop(bucket, []):
                try:
                    client.remove_object_sync(
                        uid, None, ECal.ObjModType.ALL, ECal.OperationFlags.NONE, None)
                    removed_any = True
                except Exception:  # noqa: BLE001
                    pass
        if removed_any or buckets:
            _save_uid_index(index)
    _eds_publish_throttle.pop(account_id, None)


def remove_account_events_async(app, account_id: str) -> None:
    """Off-thread variant of ``remove_account_events`` (EDS calls can block)."""
    def work():
        try:
            remove_account_events(app, account_id)
        except Exception:  # noqa: BLE001 - EDS cleanup is best-effort
            pass

    threading.Thread(target=work, daemon=True).start()


def clear_all_events(app) -> None:
    """Remove every event from the Cloudy EDS calendar and reset the index.

    Called when the user disables the EDS mirror so GNOME Calendar doesn't keep
    showing stale Cloudy events.
    """
    with _eds_lock:
        if not getattr(app, "_eds_disabled", False):
            client = _get_client(app)
            if client is not None:
                from .gi_compat import require
                if require("ECal", ("2.0", "3.0")) is not None:
                    from gi.repository import ECal
                    index = _load_uid_index()
                    for bucket, uids in list(index.items()):
                        if bucket.startswith("_"):
                            continue
                        for uid in uids:
                            try:
                                client.remove_object_sync(
                                    uid, None, ECal.ObjModType.ALL,
                                    ECal.OperationFlags.NONE, None)
                            except Exception:  # noqa: BLE001
                                pass
        _save_uid_index({})
    _eds_publish_throttle.clear()


def clear_all_events_async(app) -> None:
    """Off-thread variant of ``clear_all_events`` (EDS calls can block)."""
    def work():
        try:
            clear_all_events(app)
        except Exception:  # noqa: BLE001 - EDS cleanup is best-effort
            pass

    threading.Thread(target=work, daemon=True).start()


def publish_all_cached_events(app) -> None:
    """Backfill EDS from whatever events are already cached.

    Called when the user turns on the EDS setting, so GNOME Calendar updates
    immediately without waiting for a fresh fetch.
    """
    if getattr(app, "_eds_disabled", False):
        return
    if not _ensure_fresh_calendar(app):
        return
    cache = getattr(app, "cache", None)
    if cache is None:
        return
    registry = getattr(app, "registry", None)
    if registry is None:
        return

    for account in registry.accounts():
        # Only mirror the user's own calendar, matching the view's rule.
        for key, events in cache.items():
            if not key.startswith(f"{account.id}:events:me:"):
                continue
            month = key.split(":")[-1]
            if len(month) == 7:  # YYYY-MM
                try:
                    publish_events(app, account, events, month=month)
                except Exception:  # noqa: BLE001 - EDS mirroring never affects UI
                    pass


def publish_all_cached_events_async(app) -> None:
    """Off-thread variant of ``publish_all_cached_events`` (EDS calls block)."""
    def work():
        try:
            publish_all_cached_events(app)
        except Exception:  # noqa: BLE001 - EDS mirroring never affects UI
            pass

    threading.Thread(target=work, daemon=True).start()


# Throttle background full-month EDS sync so a busy notification poll doesn't
# hammer the calendar API. Keyed by account id; value is monotonic timestamp.
_eds_publish_throttle: dict[str, float] = {}
# Re-mirror the current month roughly once per notification poll so edits/deletes
# made elsewhere stop showing stale in GNOME quickly. publish_events diffs and
# only writes what actually changed, so the cost is one calendarView fetch.
_EDS_BACKGROUND_INTERVAL_S = 110  # just under the 120 s notification poll


def publish_account_current_month_async(app, account) -> None:
    """Fetch this account's own calendar for the current month and mirror it.

    Used by the background notifier so GNOME Calendar stays up to date even
    when the Calendar view is not visible. Throttled to avoid polling the API
    too aggressively.
    """
    if getattr(app, "_eds_disabled", False):
        return
    try:
        if not app.settings.get_boolean("eds-publish-enabled"):
            return
    except Exception:  # noqa: BLE001
        return

    now = datetime.now(timezone.utc)
    last = _eds_publish_throttle.get(account.id, 0)
    if now.timestamp() - last < _EDS_BACKGROUND_INTERVAL_S:
        return
    _eds_publish_throttle[account.id] = now.timestamp()

    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    start_iso = month_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = next_month.strftime("%Y-%m-%dT%H:%M:%SZ")
    month = month_start.strftime("%Y-%m")

    def work():
        try:
            from ..widgets.clients import build_account_client

            client = build_account_client(app, account)
            events = client.list_events(start_iso, end_iso)
            publish_events(app, account, events, month=month)
        except Exception:  # noqa: BLE001 - EDS mirroring never affects UI
            pass

    threading.Thread(target=work, daemon=True).start()


def _get_client(app):
    """Lazily build (and cache) the ECal client for the Cloudy calendar.

    Guarded by ``_eds_lock`` so two worker threads racing the lazy init don't
    each connect their own client (the loser's connection would leak).
    """
    with _eds_lock:
        return _get_client_locked(app)


def _get_client_locked(app):
    client = getattr(app, "_eds_client", None)
    if client is not None:
        return client
    try:
        from .gi_compat import require

        if require("EDataServer", ("1.2", "1.3")) is None or \
                require("ECal", ("2.0", "3.0")) is None:
            raise RuntimeError("EDS namespaces unavailable")
        from gi.repository import EDataServer, ECal

        registry = EDataServer.SourceRegistry.new_sync(None)
        source = _find_or_create_source(EDataServer, registry)
        client = ECal.Client.connect_sync(
            source, ECal.ClientSourceType.EVENTS, 30, None)
        app._eds_client = client
        return client
    except Exception as exc:  # noqa: BLE001 - disable for the session
        _log(f"unavailable, disabling: {exc}")
        app._eds_disabled = True
        return None


def _find_or_create_source(EDataServer, registry):
    ext = EDataServer.SOURCE_EXTENSION_CALENDAR
    for source in registry.list_sources(ext):
        if source.get_display_name() == _CAL_NAME:
            return source
    return _new_source(EDataServer, registry)


def _new_source(EDataServer, registry):
    """Create + commit the "Cloudy" local calendar source.

    The parent must be an existing source UID: "local-stub" is EDS's builtin
    "On This Computer" collection (the stock "Personal" calendar's parent).
    """
    source = EDataServer.Source.new(None, None)
    source.set_parent("local-stub")
    source.set_display_name(_CAL_NAME)
    backend = source.get_extension(EDataServer.SOURCE_EXTENSION_CALENDAR)
    backend.set_backend_name("local")
    registry.commit_source_sync(source, None)
    return source
