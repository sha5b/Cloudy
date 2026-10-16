# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Pure mail helpers shared by both clients and the Mail view (no GTK):
List-Unsubscribe parsing (RFC 2369 / RFC 8058), conversation grouping for the
threaded message list, Graph sort orders, and the normalized rule shape.

Normalized shapes (both providers)::

    auto_reply: {enabled, scheduled, start, end, message, external_message,
                 external_audience ("none"|"contactsOnly"|"all"), subject,
                 contacts_only, domain_only}
    rule:       {id, name, enabled, from: [addr], subject: str,
                 action: "move"|"junk"|"delete"|"read"|"archive"|"other",
                 folder_id, description}
"""

from __future__ import annotations

import re
import urllib.parse

# -- List-Unsubscribe ------------------------------------------------------
_ANGLE_RE = re.compile(r"<\s*([^>]+?)\s*>")


def parse_list_unsubscribe(header: str, post: str = "") -> dict | None:
    """``{"mailto", "https", "one_click"}`` from a ``List-Unsubscribe`` header
    (``<mailto:…>, <https://…>``) and its ``List-Unsubscribe-Post`` partner.
    ``one_click`` is RFC 8058: the POST header says
    ``List-Unsubscribe=One-Click`` AND there is an https URI. Plain ``http:``
    is ignored (unencrypted). ``None`` when nothing usable is present."""
    if not header:
        return None
    mailto = https = ""
    for uri in _ANGLE_RE.findall(header):
        uri = uri.strip()
        low = uri.lower()
        if low.startswith("mailto:") and not mailto:
            mailto = uri
        elif low.startswith("https://") and not https:
            https = uri
    if not (mailto or https):
        return None
    one_click = bool(https) and "list-unsubscribe=one-click" in (post or "").lower()
    return {"mailto": mailto, "https": https, "one_click": one_click}


def header_value(headers, name: str) -> str:
    """A header from Graph's ``internetMessageHeaders`` list
    (``[{name, value}]``) or a plain dict, case-insensitive."""
    want = name.lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == want:
                return v or ""
        return ""
    for h in headers or []:
        if (h.get("name") or "").lower() == want:
            return h.get("value") or ""
    return ""


def mailto_parts(uri: str) -> tuple[str, str, str]:
    """``(to, subject, body)`` of a ``mailto:`` URI (RFC 6068)."""
    parsed = urllib.parse.urlparse(uri or "")
    to = urllib.parse.unquote(parsed.path or "")
    query = urllib.parse.parse_qs(parsed.query)
    extra_to = query.get("to", [""])[0]
    if extra_to:
        to = ", ".join(x for x in (to, extra_to) if x)
    return (to, query.get("subject", [""])[0], query.get("body", [""])[0])


ONE_CLICK_BODY = b"List-Unsubscribe=One-Click"


# -- threaded list ----------------------------------------------------------
def group_threads(messages, expanded=()) -> list[dict]:
    """Group a newest-first message list by ``conversation_id`` for the
    threaded list. Returns display items in list order::

        {"kind": "single", "key": mid, "msg": m}
        {"kind": "head", "key": "thread:<cid>", "msg": newest, "count": n,
         "mids": [all ids, newest first], "unread": any unread,
         "expanded": bool}
        {"kind": "child", "key": mid, "msg": m, "thread": cid}

    A thread sits where its newest loaded message sits; children (the older
    loaded messages) follow their head only when the thread id is in
    ``expanded``. Messages without a conversation id are always singles."""
    order: list = []
    buckets: dict = {}
    for m in messages or []:
        cid = m.get("conversation_id") or ""
        key = cid or ("\x00" + str(m.get("id")))
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(m)
    out = []
    expanded = set(expanded or ())
    for key in order:
        msgs = buckets[key]
        if len(msgs) == 1 or key.startswith("\x00"):
            for m in msgs:
                out.append({"kind": "single", "key": m["id"], "msg": m})
            continue
        is_open = key in expanded
        out.append({
            "kind": "head", "key": f"thread:{key}", "msg": msgs[0],
            "count": len(msgs), "mids": [m["id"] for m in msgs],
            "unread": any(not m.get("is_read", True) for m in msgs),
            "flagged": any(m.get("starred") for m in msgs),
            "expanded": is_open, "thread": key,
        })
        if is_open:
            for m in msgs[1:]:
                out.append({"kind": "child", "key": m["id"], "msg": m,
                            "thread": key})
    return out


# -- sorting (Graph) ---------------------------------------------------------
#: sort key -> ($orderby, the always-true $filter lead that lets the same
#: property front a combined $filter — Graph requires the $orderby property to
#: appear first in $filter). Gmail's API can't sort: it lists newest first.
GRAPH_SORTS = {
    "date": ("receivedDateTime desc",
             "receivedDateTime ge 1900-01-01T00:00:00Z"),
    "date_asc": ("receivedDateTime asc",
                 "receivedDateTime ge 1900-01-01T00:00:00Z"),
    "from": ("from/emailAddress/name asc,receivedDateTime desc",
             "from/emailAddress/name ne 'zz-cloudy-none'"),
    "subject": ("subject asc,receivedDateTime desc",
                "subject ne 'zz-cloudy-none'"),
    "importance": ("importance desc,receivedDateTime desc",
                   "importance ne 'zz-cloudy-none'"),
}
DEFAULT_SORT = "date"


def graph_list_query(sort: str, clause: str = "") -> dict:
    """``{"$orderby": …, "$filter"?: …}`` (raw, not yet URL-encoded) for a
    Graph message listing sorted by ``sort`` and narrowed by ``clause``."""
    orderby, lead = GRAPH_SORTS.get(sort) or GRAPH_SORTS[DEFAULT_SORT]
    out = {"$orderby": orderby}
    if clause:
        out["$filter"] = f"{lead} and {clause}"
    return out


# -- rules --------------------------------------------------------------------
RULE_ACTIONS = ("move", "junk", "delete", "read", "archive")


def rule_matches_sender(rule: dict, address: str) -> bool:
    addr = (address or "").lower()
    return any(addr == (a or "").lower() for a in rule.get("from") or [])


def one_click_unsubscribe(url: str, *, opener=None, timeout: int = 20) -> int:
    """RFC 8058 one-click unsubscribe: POST ``List-Unsubscribe=One-Click`` to
    the https URI (no cookies, no credentials). Returns the HTTP status. The
    caller confirms with the user first. Worker thread only."""
    import urllib.request

    if not (url or "").lower().startswith("https://"):
        raise ValueError("one-click unsubscribe needs an https URI")
    req = urllib.request.Request(
        url, data=ONE_CLICK_BODY, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "Cloudy/1.0"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        return getattr(resp, "status", 200)


# -- view preferences ---------------------------------------------------------
def mail_view_prefs_path() -> str:
    import os

    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "cloudy", "mail-view.json")


def load_mail_view_prefs(path: str | None = None) -> dict:
    """``{"threaded": bool, "sort": {account_id: key}}`` — UI state kept out
    of GSettings (no schema change), like ``calendar-view.json``."""
    import json

    try:
        with open(path or mail_view_prefs_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def store_mail_view_prefs(prefs: dict, path: str | None = None) -> None:
    import json
    import os

    path = path or mail_view_prefs_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(prefs, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # UI state only
