# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Google People API half of the Google client: saved contacts + contact
groups (the Contacts tab), the autocomplete pool, and live Workspace
directory search for the recipient field.

Scopes: ``contacts`` (read/write — reads still work on tokens that only carry
the older ``contacts.readonly``), ``contacts.other.readonly`` (auto-saved
"other contacts") and ``directory.readonly`` (Workspace directory; consumer
Gmail has none and the search simply returns nothing). Contact and group ids
are People API resource names (``people/c123``, ``contactGroups/abc``).

The Contacts window's server sources: **Directory** (Workspace domain
profiles, ``people:listDirectoryPeople`` / ``searchDirectoryPeople``) and
**Other contacts** (people you've emailed, ``otherContacts`` /
``otherContacts:search``). Both come back in the contact shape with
``"source"`` set and ``"read_only": True``.
"""

from __future__ import annotations

import urllib.parse

from ...core.auth.google_oauth import SCOPES_CONTACTS, SCOPES_DIRECTORY
from ...core.contacts import clean_contact_fields, primary_email

PEOPLE = "https://people.googleapis.com/v1"
_FIELDS = ("names,emailAddresses,phoneNumbers,organizations,biographies,"
           "memberships,photos,metadata")
_EDIT_FIELDS = "names,emailAddresses,phoneNumbers,organizations,biographies"
# Directory profiles: no biographies/memberships there.
DIRECTORY_MASK = "names,emailAddresses,phoneNumbers,organizations,photos"
DIRECTORY_SOURCE = "DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"
# otherContacts accepts only these person fields in its readMask.
OTHER_MASK = "names,emailAddresses,phoneNumbers,photos"
# System groups worth browsing; the rest (chatBuddies, all, blocked …) aren't.
_SYSTEM_GROUPS = {"contactGroups/starred"}


class GooglePeopleMixin:
    # -- normalization ----------------------------------------------------
    @staticmethod
    def _contact_from_person(p: dict) -> dict:
        names = p.get("names") or [{}]
        org = (p.get("organizations") or [{}])[0]
        bio = (p.get("biographies") or [{}])[0]
        photos = [ph for ph in p.get("photos") or [] if not ph.get("default")]
        phones = []
        for ph in p.get("phoneNumbers") or []:
            if ph.get("value"):
                kind = (ph.get("type") or "").lower()
                phones.append({"number": ph["value"],
                               "type": kind if kind in ("mobile", "work", "home")
                               else "mobile"})
        groups = [((m.get("contactGroupMembership") or {})
                   .get("contactGroupResourceName") or "")
                  for m in p.get("memberships") or []]
        return {
            "id": p.get("resourceName", ""),
            "name": (names[0].get("displayName") or "").strip(),
            "given_name": names[0].get("givenName") or "",
            "surname": names[0].get("familyName") or "",
            "emails": [{"address": e["value"],
                        "label": e.get("formattedType") or e.get("type") or ""}
                       for e in p.get("emailAddresses") or [] if e.get("value")],
            "phones": phones,
            "company": org.get("name") or "",
            "job_title": org.get("title") or "",
            "department": org.get("department") or "",
            "notes": bio.get("value") or "",
            "groups": [g for g in groups if g],
            "photo_url": photos[0].get("url", "") if photos else "",
            "etag": p.get("etag") or "",
        }

    @staticmethod
    def _person_body(fields: dict) -> dict:
        f = clean_contact_fields(fields)
        if f["given_name"] or f["surname"]:
            names = [{"givenName": f["given_name"], "familyName": f["surname"]}]
        elif f["name"]:
            names = [{"unstructuredName": f["name"]}]
        else:
            names = []
        body = {
            "names": names,
            "emailAddresses": [{"value": e["address"],
                                **({"type": e["label"]} if e.get("label") else {})}
                               for e in f["emails"]],
            "phoneNumbers": [{"value": p["number"], "type": p["type"]}
                             for p in f["phones"]],
            "organizations": ([{"name": f["company"], "title": f["job_title"],
                                "department": f["department"]}]
                              if (f["company"] or f["job_title"] or f["department"])
                              else []),
            "biographies": ([{"value": f["notes"], "contentType": "TEXT_PLAIN"}]
                            if f["notes"] else []),
        }
        if fields.get("etag"):
            body["etag"] = fields["etag"]
        return body

    # -- browse -----------------------------------------------------------
    def list_contacts_page(self, page_token: str | None = None, *,
                           folder_id: str = "", limit: int = 100):
        """``(contacts, next_token)`` — saved contacts A–Z, or the members of
        one contact group (``folder_id`` = its resource name; the token is
        then an offset into its member list)."""
        if folder_id:
            return self._group_page(folder_id, page_token, limit)
        url = (f"{PEOPLE}/people/me/connections?personFields={_FIELDS}"
               f"&pageSize={limit}&sortOrder=FIRST_NAME_ASCENDING")
        if page_token:
            url += f"&pageToken={urllib.parse.quote(page_token)}"
        data = self._get(url, SCOPES_CONTACTS)
        return ([self._contact_from_person(p) for p in data.get("connections", [])],
                data.get("nextPageToken"))

    def _group_page(self, group_id: str, page_token, limit: int):
        group = self._get(f"{PEOPLE}/{group_id}?maxMembers=10000", SCOPES_CONTACTS)
        names = group.get("memberResourceNames") or []
        start = int(page_token or 0)
        chunk = names[start:start + min(limit, 200)]
        people = self._batch_people(chunk)
        nxt = start + len(chunk)
        return people, (str(nxt) if nxt < len(names) else None)

    def _batch_people(self, resource_names) -> list[dict]:
        if not resource_names:
            return []
        query = "&".join(f"resourceNames={urllib.parse.quote(r, safe='/')}"
                         for r in resource_names)
        data = self._get(f"{PEOPLE}/people:batchGet?{query}&personFields={_FIELDS}",
                         SCOPES_CONTACTS)
        return [self._contact_from_person(r["person"])
                for r in data.get("responses", []) if r.get("person")]

    def search_contacts(self, query: str, *, folder_id: str = "",
                        limit: int = 30) -> list[dict]:
        q = query.strip()
        if not q:
            return []
        data = self._get(
            f"{PEOPLE}/people:searchContacts?query={urllib.parse.quote(q)}"
            f"&readMask={_FIELDS}&pageSize={min(limit, 30)}", SCOPES_CONTACTS)
        out = [self._contact_from_person(r["person"])
               for r in data.get("results", []) if r.get("person")]
        if folder_id:
            out = [c for c in out if folder_id in c["groups"]]
        return out

    def get_contact(self, contact_id: str) -> dict:
        return self._contact_from_person(
            self._get(f"{PEOPLE}/{contact_id}?personFields={_FIELDS}",
                      SCOPES_CONTACTS))

    def contact_photo(self, contact_id: str) -> bytes | None:
        """Google photo URLs are public CDN links carried in the contact
        (``photo_url``) — the view downloads those directly."""
        return None

    # -- write ------------------------------------------------------------
    def create_contact(self, fields: dict, *, group_id: str = "") -> dict:
        data = self._post(f"{PEOPLE}/people:createContact?personFields={_FIELDS}",
                          self._person_body(fields), SCOPES_CONTACTS)
        contact = self._contact_from_person(data)
        if group_id and group_id != "contactGroups/myContacts" and contact["id"]:
            self._post(f"{PEOPLE}/{group_id}/members:modify",
                       {"resourceNamesToAdd": [contact["id"]]}, SCOPES_CONTACTS)
            contact["groups"].append(group_id)
        return contact

    def update_contact(self, contact_id: str, fields: dict) -> dict:
        """PATCH ``updateContact``. The People API requires the contact's
        current ``etag`` (stale → 400 "failedPrecondition"): the editor passes
        the one it loaded, else it's fetched first."""
        if not fields.get("etag"):
            fields = dict(fields, etag=self.get_contact(contact_id)["etag"])
        data = self._patch(
            f"{PEOPLE}/{contact_id}:updateContact?updatePersonFields={_EDIT_FIELDS}"
            f"&personFields={_FIELDS}", self._person_body(fields), SCOPES_CONTACTS)
        return self._contact_from_person(data)

    def delete_contact(self, contact_id: str) -> None:
        self._delete(f"{PEOPLE}/{contact_id}:deleteContact", SCOPES_CONTACTS)

    # -- groups -------------------------------------------------------------
    def list_contact_groups(self) -> list[dict]:
        data = self._get(f"{PEOPLE}/contactGroups?pageSize=200"
                         "&groupFields=name,groupType,memberCount", SCOPES_CONTACTS)
        out = []
        for g in data.get("contactGroups", []):
            rid = g.get("resourceName", "")
            if g.get("groupType") == "USER_CONTACT_GROUP" or rid in _SYSTEM_GROUPS:
                out.append({"id": rid,
                            "name": g.get("formattedName") or g.get("name") or "",
                            "kind": "group", "count": g.get("memberCount", 0),
                            "system": g.get("groupType") != "USER_CONTACT_GROUP"})
        return sorted(out, key=lambda g: (not g.get("system"), g["name"].lower()))

    def create_contact_group(self, name: str) -> dict:
        data = self._post(f"{PEOPLE}/contactGroups",
                          {"contactGroup": {"name": name}}, SCOPES_CONTACTS)
        return {"id": data.get("resourceName", ""), "name": data.get("name", name),
                "kind": "group", "count": 0}

    def delete_contact_group(self, group_id: str) -> None:
        # deleteContacts=false: the members stay in "Contacts".
        self._delete(f"{PEOPLE}/{group_id}?deleteContacts=false", SCOPES_CONTACTS)

    # -- server sources (Directory / Other contacts) --------------------------
    def _read_only(self, people, source: str) -> list[dict]:
        out = []
        for p in people or []:
            c = self._contact_from_person(p)
            if not c["id"] or not (c["name"] or c["emails"]):
                continue
            c["source"] = source
            c["read_only"] = True
            out.append(c)
        return out

    def list_directory_page(self, page_token: str | None = None, *,
                            limit: int = 500):
        """``(contacts, next_token)`` — one page of the Workspace domain
        directory (``people:listDirectoryPeople``, directory.readonly).
        Consumer Gmail has no directory: the API answers 4xx, which the view
        shows as an explained empty state."""
        url = (f"{PEOPLE}/people:listDirectoryPeople?readMask={DIRECTORY_MASK}"
               f"&sources={DIRECTORY_SOURCE}&pageSize={min(limit, 1000)}")
        if page_token:
            url += f"&pageToken={urllib.parse.quote(page_token)}"
        data = self._get(url, SCOPES_DIRECTORY)
        items = self._read_only(data.get("people", []), "directory")
        items.sort(key=lambda c: (c["name"] or "").lower())
        return items, data.get("nextPageToken")

    def search_directory_users(self, query: str, *, limit: int = 50) -> list[dict]:
        q = query.strip()
        if not q:
            return []
        data = self._get(
            f"{PEOPLE}/people:searchDirectoryPeople?query={urllib.parse.quote(q)}"
            f"&readMask={DIRECTORY_MASK}&sources={DIRECTORY_SOURCE}"
            f"&pageSize={min(limit, 500)}", SCOPES_DIRECTORY)
        return self._read_only(data.get("people", []), "directory")

    def list_other_contacts_page(self, page_token: str | None = None, *,
                                 limit: int = 500):
        """``(contacts, next_token)`` — "other contacts": people you've
        emailed but not saved (contacts.other.readonly)."""
        url = (f"{PEOPLE}/otherContacts?readMask={OTHER_MASK}"
               f"&pageSize={min(limit, 1000)}")
        if page_token:
            url += f"&pageToken={urllib.parse.quote(page_token)}"
        data = self._get(url, SCOPES_CONTACTS)
        items = self._read_only(data.get("otherContacts", []), "other")
        items.sort(key=lambda c: (c["name"] or primary_email(c)).lower())
        return items, data.get("nextPageToken")

    def search_other_contacts(self, query: str, *, limit: int = 30) -> list[dict]:
        q = query.strip()
        if not q:
            return []
        data = self._get(
            f"{PEOPLE}/otherContacts:search?query={urllib.parse.quote(q)}"
            f"&readMask={OTHER_MASK}&pageSize={min(limit, 30)}", SCOPES_CONTACTS)
        return self._read_only([r.get("person") for r in data.get("results", [])
                                if r.get("person")], "other")

    # -- recipients ---------------------------------------------------------
    def search_directory(self, query: str, *, limit: int = 10) -> list[dict]:
        """Workspace directory search as you type. Consumer Gmail has no
        directory (the API answers 4xx): return ``[]`` — the composer then
        degrades silently to saved contacts."""
        q = query.strip()
        if not q:
            return []
        try:
            data = self._get(
                f"{PEOPLE}/people:searchDirectoryPeople?query={urllib.parse.quote(q)}"
                "&readMask=names,emailAddresses"
                "&sources=DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"
                "&sources=DIRECTORY_SOURCE_TYPE_DOMAIN_CONTACT"
                f"&pageSize={limit}", SCOPES_DIRECTORY)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", 0) in (400, 403, 404):
                return []
            raise
        out = []
        for p in data.get("people", []):
            names = p.get("names") or [{}]
            for e in p.get("emailAddresses") or []:
                if e.get("value"):
                    out.append({"name": names[0].get("displayName") or e["value"],
                                "email": e["value"], "kind": "directory"})
        return out

    def expand_group(self, cand: dict) -> list[dict]:
        """A contact group's members (first address each) as
        ``[{name, email}]``."""
        gid = cand.get("group_id")
        if not gid:
            return []
        out, token = [], None
        for _ in range(50):
            page, token = self._group_page(gid, token, 200)
            for c in page:
                if c["emails"]:
                    out.append({"name": c["name"] or c["emails"][0]["address"],
                                "email": c["emails"][0]["address"]})
            if not token:
                break
        return out

    def list_contacts(self, *, limit: int = 1000) -> list[dict]:
        """The autocomplete pool ``[{name, email, kind}]``: EVERY saved
        contact (all pages), auto-saved "other contacts", then the user's
        contact groups as expandable entries. Each source is best-effort."""
        out: list[dict] = []
        seen: set = set()

        def add(name: str, addr: str, kind: str) -> None:
            key = (addr or "").lower()
            if addr and key not in seen:
                seen.add(key)
                out.append({"name": name or addr, "email": addr, "kind": kind})

        def harvest(people, kind) -> None:
            for p in people or []:
                names = p.get("names") or []
                name = names[0].get("displayName", "") if names else ""
                for ea in p.get("emailAddresses", []) or []:
                    add(name, ea.get("value"), kind)

        for url, key, kind in (
                (f"{PEOPLE}/people/me/connections?personFields=names,emailAddresses"
                 f"&pageSize={limit}", "connections", "contact"),
                (f"{PEOPLE}/otherContacts?readMask=names,emailAddresses"
                 f"&pageSize={min(limit, 1000)}", "otherContacts", "person")):
            token = None
            try:
                for _ in range(10):
                    page = url + (f"&pageToken={urllib.parse.quote(token)}"
                                  if token else "")
                    data = self._get(page, SCOPES_CONTACTS)
                    harvest(data.get(key, []), kind)
                    token = data.get("nextPageToken")
                    if not token:
                        break
            except Exception:  # noqa: BLE001 - one missing scope must not
                pass           # wipe out the other source
        try:
            for g in self.list_contact_groups():
                if not g.get("system") and g.get("count"):
                    out.append({"name": g["name"], "email": "", "kind": "group",
                                "group_id": g["id"]})
        except Exception:  # noqa: BLE001
            pass
        return out
