# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Provider-neutral contact + recipient helpers (pure, no GTK).

Both REST clients return contacts in ONE normalized shape so the Contacts tab
and the recipient autocomplete are provider-agnostic::

    contact: {id, name, given_name, surname, emails: [{address, label}],
              phones: [{number, type}], company, job_title, department,
              notes, groups: [group ids], photo_url, etag}
    group:   {id, name, kind: "folder" | "group", count}

The recipient autocomplete works on *candidates*::

    candidate: {name, email, kind: "person" | "contact" | "directory" | "group",
                group_id?}

``kind == "group"`` is a contact group / Outlook distribution list that can be
expanded into its members when picked.

Everything here is pure so it is covered by the unit suite without a display.
"""

from __future__ import annotations

import re
from email.utils import getaddresses

# The phone types the editor offers (Graph has exactly these three slots;
# Google takes any free-form type, so the same three map 1:1).
PHONE_TYPES = ("mobile", "work", "home")


# -- recipients ------------------------------------------------------------
def split_recipients(text: str) -> list[str]:
    """Split a recipient field on ``,`` or ``;`` — but never inside a quoted
    display name (``"Peak, Ann" <ann@x>``) or an angle-bracket address. Empty
    segments are dropped; each segment is stripped."""
    out, buf, quoted, angle = [], [], False, False
    prev = ""
    for ch in text or "":
        if ch == '"' and prev != "\\":
            quoted = not quoted
        elif ch == "<" and not quoted:
            angle = True
        elif ch == ">" and not quoted:
            angle = False
        if ch in ",;" and not quoted and not angle:
            seg = "".join(buf).strip()
            if seg:
                out.append(seg)
            buf = []
        else:
            buf.append(ch)
        prev = ch
    seg = "".join(buf).strip()
    if seg:
        out.append(seg)
    return out


def parse_recipients(text: str) -> list[tuple[str, str]]:
    """``[(name, address)]`` for a recipient field that may use ``;`` as well
    as ``,`` (``email.utils.getaddresses`` only knows commas). Segments without
    an address are dropped."""
    out = []
    for seg in split_recipients(text):
        for name, addr in getaddresses([seg]):
            if addr:
                out.append((name, addr))
    return out


def recipient_addresses(text: str) -> list[str]:
    """Just the addresses of :func:`parse_recipients`, de-duplicated (case
    insensitive) in order."""
    seen, out = set(), []
    for _name, addr in parse_recipients(text):
        key = addr.lower()
        if key not in seen:
            seen.add(key)
            out.append(addr)
    return out


def current_token(text: str) -> str:
    """The segment being typed: everything after the last unquoted ``,``/``;``
    (stripped). Unlike :func:`split_recipients` a trailing separator yields
    ``""`` — the user finished that recipient."""
    head, _tail = split_head(text)
    return (text or "")[len(head):].strip()


def split_head(text: str) -> tuple[str, str]:
    """``(head, tail)`` where head ends with the last unquoted separator."""
    text = text or ""
    quoted = angle = False
    cut = 0
    prev = ""
    for i, ch in enumerate(text):
        if ch == '"' and prev != "\\":
            quoted = not quoted
        elif ch == "<" and not quoted:
            angle = True
        elif ch == ">" and not quoted:
            angle = False
        elif ch in ",;" and not quoted and not angle:
            cut = i + 1
        prev = ch
    return text[:cut], text[cut:]


def replace_token(text: str, labels) -> str:
    """Replace the segment being typed with ``labels`` (one label or a list),
    keeping the earlier recipients and leaving a trailing ``", "`` so the next
    name can be typed straight away."""
    if isinstance(labels, str):
        labels = [labels]
    head, _tail = split_head(text)
    head = head.rstrip()
    parts = ", ".join(lbl for lbl in labels if lbl)
    if not parts:
        return text
    return (f"{head} {parts}, " if head else f"{parts}, ")


def display_addr(name: str, addr: str) -> str:
    """``Name <addr>`` for an editable recipient field: the name quoted when it
    holds separators/specials, never RFC 2047-encoded."""
    name = (name or "").strip()
    if not name or name.lower() == (addr or "").lower():
        return addr or ""
    if any(ch in name for ch in ',;:<>@"()[]\\'):
        name = '"%s"' % name.replace("\\", "\\\\").replace('"', '\\"')
    return f"{name} <{addr}>"


def candidate_label(cand: dict) -> str:
    """What picking ``cand`` inserts into the field."""
    if cand.get("kind") == "group" and not cand.get("email"):
        return cand.get("name") or ""
    return display_addr(cand.get("name") or "", cand.get("email") or "")


def merge_candidates(*lists) -> list[dict]:
    """Concatenate candidate lists, dropping later duplicates (same address,
    case-insensitive; groups without an address by group id)."""
    seen, out = set(), []
    for items in lists:
        for c in items or []:
            if not isinstance(c, dict):
                continue
            email = (c.get("email") or "").strip().lower()
            key = ("e", email) if email else ("g", c.get("group_id") or c.get("name"))
            if (not email and c.get("kind") != "group") or key in seen:
                continue
            seen.add(key)
            out.append(c)
    return out


_WORD_RE = re.compile(r"[\s.\-_'@()]+")


def _score(cand: dict, q: str) -> int | None:
    name = (cand.get("name") or "").lower()
    email = (cand.get("email") or "").lower()
    if email.startswith(q):
        return 0
    if name.startswith(q):
        return 1
    if any(w.startswith(q) for w in _WORD_RE.split(name) if w):
        return 2
    if any(w.startswith(q) for w in _WORD_RE.split(email) if w):
        return 3
    if q in name or q in email:
        return 4
    return None


def rank_candidates(candidates, query: str, *, limit: int = 8,
                    exclude=()) -> list[dict]:
    """The best ``limit`` candidates for ``query``: address prefix, then name
    prefix, then a word prefix, then any substring. Ties keep the source order
    (the People API's relevance ranking leads the pool). Addresses in
    ``exclude`` (already in the field) are skipped."""
    q = (query or "").strip().lower()
    if not q:
        return []
    skip = {a.lower() for a in exclude or ()}
    scored = []
    for i, c in enumerate(candidates or []):
        email = (c.get("email") or "").lower()
        if email and email in skip:
            continue
        s = _score(c, q)
        if s is not None:
            scored.append((s, i, c))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [c for _s, _i, c in scored[:limit]]


def candidates_from_contacts(contacts, *, kind: str = "contact") -> list[dict]:
    """Every e-mail address of normalized contacts (or the legacy
    ``[{name, email}]`` autocomplete rows) as candidates."""
    out = []
    for c in contacts or []:
        if not isinstance(c, dict):
            continue
        if "email" in c and "emails" not in c:  # legacy autocomplete row
            if c.get("email") or c.get("kind") == "group":
                out.append({"name": c.get("name") or c.get("email") or "",
                            "email": c.get("email") or "",
                            "kind": c.get("kind") or kind,
                            **({"group_id": c["group_id"]} if c.get("group_id") else {})})
            continue
        name = contact_display_name(c)
        for e in c.get("emails") or []:
            addr = (e.get("address") if isinstance(e, dict) else e) or ""
            if addr:
                out.append({"name": name or addr, "email": addr, "kind": kind})
    return out


# -- contacts --------------------------------------------------------------
def contact_display_name(contact: dict) -> str:
    """Best human label: the display name, else given + surname, else company,
    else the first address."""
    name = (contact.get("name") or "").strip()
    if name:
        return name
    joined = " ".join(x for x in ((contact.get("given_name") or "").strip(),
                                  (contact.get("surname") or "").strip()) if x)
    if joined:
        return joined
    if contact.get("company"):
        return contact["company"].strip()
    emails = contact.get("emails") or []
    if emails:
        first = emails[0]
        return (first.get("address") if isinstance(first, dict) else first) or ""
    return ""


def primary_email(contact: dict) -> str:
    for e in contact.get("emails") or []:
        addr = (e.get("address") if isinstance(e, dict) else e) or ""
        if addr:
            return addr
    return ""


def contact_search_key(contact: dict) -> str:
    """Lower-cased haystack for the Contacts list's type-ahead filter."""
    bits = [contact_display_name(contact), contact.get("company") or "",
            contact.get("job_title") or ""]
    bits += [(e.get("address") if isinstance(e, dict) else e) or ""
             for e in contact.get("emails") or []]
    bits += [p.get("number", "") for p in contact.get("phones") or []]
    return " ".join(b for b in bits if b).lower()


def contact_sort_key(contact: dict) -> tuple:
    name = contact_display_name(contact).strip().lower()
    return (not name[:1].isalpha(), name)


def section_letter(contact: dict) -> str:
    """The A–Z section a contact sorts under ("#" for anything else)."""
    name = contact_display_name(contact).strip()
    first = name[:1].upper()
    return first if first.isalpha() else "#"


def clean_contact_fields(fields: dict) -> dict:
    """Normalize editor output before it goes to a client: strip strings,
    drop empty e-mail/phone rows, de-duplicate addresses, unknown phone types
    become "mobile"."""
    out = {}
    for key in ("given_name", "surname", "company", "job_title", "department",
                "notes"):
        out[key] = (fields.get(key) or "").strip()
    seen, emails = set(), []
    for e in fields.get("emails") or []:
        addr = ((e.get("address") if isinstance(e, dict) else e) or "").strip()
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            label = (e.get("label") if isinstance(e, dict) else "") or ""
            emails.append({"address": addr, "label": label})
    out["emails"] = emails
    phones = []
    for p in fields.get("phones") or []:
        number = (p.get("number") or "").strip()
        if number:
            ptype = p.get("type") if p.get("type") in PHONE_TYPES else "mobile"
            phones.append({"number": number, "type": ptype})
    out["phones"] = phones
    name = (fields.get("name") or "").strip()
    out["name"] = name or " ".join(x for x in (out["given_name"], out["surname"]) if x)
    return out


# -- Contacts window sources ----------------------------------------------
#: Where the Contacts window lists people from. "directory" = everyone in the
#: organisation (Graph /users, Google Workspace domain profiles); "frequent" =
#: Microsoft's relevance-ranked People list; "other" = Google's auto-saved
#: "other contacts" (people you've emailed); "mine" = the saved, editable
#: address book (with its folders/groups).
SOURCE_DIRECTORY = "directory"
SOURCE_FREQUENT = "frequent"
SOURCE_OTHER = "other"
SOURCE_MINE = "mine"

#: source -> (client page method, client search method). A client without
#: the page method doesn't offer that source.
SOURCE_METHODS = {
    SOURCE_DIRECTORY: ("list_directory_page", "search_directory_users"),
    SOURCE_FREQUENT: ("list_frequent_page", "search_frequent"),
    SOURCE_OTHER: ("list_other_contacts_page", "search_other_contacts"),
    SOURCE_MINE: ("list_contacts_page", "search_contacts"),
}


def contact_sources(provider: str, is_personal: bool) -> list[str]:
    """The sources an account offers, default first.

    Work/school and Workspace accounts open on the **Directory** (the
    people of the organisation — what users expect from "Contacts" at work;
    the personal Outlook contacts folder is empty for most of them).
    Consumer accounts have no directory: Google opens on **Other contacts**
    (everyone you've emailed), Microsoft on **Frequent** (the People
    relevance list). The saved address book is always last."""
    if provider == "microsoft":
        lead = [SOURCE_FREQUENT] if is_personal else [SOURCE_DIRECTORY, SOURCE_FREQUENT]
    elif provider == "google":
        lead = [SOURCE_OTHER] if is_personal else [SOURCE_DIRECTORY, SOURCE_OTHER]
    else:
        lead = []
    return [*lead, SOURCE_MINE]


def available_sources(provider: str, is_personal: bool, client) -> list[str]:
    """:func:`contact_sources` minus the ones ``client`` can't list (a
    client without the page method — e.g. a test fake — just doesn't offer
    them). Never empty: "mine" is the fallback."""
    out = [s for s in contact_sources(provider, is_personal)
           if client is None or hasattr(client, SOURCE_METHODS[s][0])]
    return out or [SOURCE_MINE]


def is_read_only(contact: dict) -> bool:
    """Directory / Frequent / Other entries can't be edited or deleted —
    only copied into the saved address book."""
    return bool(contact.get("read_only")) or contact.get("source") in (
        SOURCE_DIRECTORY, SOURCE_FREQUENT, SOURCE_OTHER)


def copy_fields(contact: dict) -> dict:
    """Editor/`create_contact` fields for saving a read-only (directory)
    entry into the address book: everything but its server identity."""
    out = {k: contact.get(k) for k in ("name", "given_name", "surname", "company",
                                       "job_title", "department", "notes")}
    out["emails"] = [dict(e) for e in contact.get("emails") or []
                     if isinstance(e, dict) and e.get("address")]
    out["phones"] = [dict(p) for p in contact.get("phones") or []
                     if isinstance(p, dict) and p.get("number")]
    return {k: v for k, v in out.items() if v not in (None, "")}
