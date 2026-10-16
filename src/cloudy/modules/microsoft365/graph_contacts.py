# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Contacts domain of the Graph client: Outlook contacts + contact folders
(the Contacts tab), the autocomplete pool, live directory search and
distribution-list expansion for the recipient field.

Scopes: ``Contacts.ReadWrite`` (in SCOPES_MAIL) for /me/contacts and
/me/contactFolders, ``People.Read`` for /me/people (relevance list + live
``$search`` + the Contacts window's **Frequent** source),
``User.ReadBasic.All`` (SCOPES_DIRECTORY) for the organisation directory
(``/users`` — the **Directory** source, server search and photos),
``Group.ReadWrite.All`` (SCOPES_GROUPS, already granted) to expand a
distribution list / Microsoft 365 group into its members.

Directory and Frequent entries come back in the normal contact shape with
``"source": "directory"`` / ``"frequent"`` and ``"read_only": True`` — the
view offers "Save to My Contacts" instead of Edit/Delete for them.

Outlook *personal* contact groups ("contact lists" made in Outlook desktop)
are NOT exposed by Graph v1.0 — only contact folders are — so the Contacts
tab's groups are folders on Microsoft.
"""

from __future__ import annotations

import urllib.parse
from gettext import gettext as _

from ...core.auth.msal_graph import (
    SCOPES_DIRECTORY,
    SCOPES_GROUPS,
    SCOPES_MAIL,
    SCOPES_PEOPLE,
)
from ...core.contacts import clean_contact_fields
from .graph_http import GraphError

_CONTACT_SELECT = ("displayName,givenName,surname,emailAddresses,businessPhones,"
                   "homePhones,mobilePhone,companyName,jobTitle,department,"
                   "personalNotes,parentFolderId")

# /users: the extended $select (department needs User.Read.All on some
# tenants) and the default property set User.ReadBasic.All always covers.
USER_SELECT = ("id,displayName,givenName,surname,mail,userPrincipalName,"
               "jobTitle,department,officeLocation,businessPhones,mobilePhone")
USER_SELECT_BASIC = ("id,displayName,givenName,surname,mail,userPrincipalName,"
                     "jobTitle,officeLocation,businessPhones,mobilePhone")
_PEOPLE_SELECT = ("id,displayName,givenName,surname,scoredEmailAddresses,"
                  "jobTitle,department,companyName,officeLocation,phones,"
                  "personType,userPrincipalName")


def _q(value: str) -> str:
    """An OData string literal's inside (single quotes doubled)."""
    return (value or "").replace("'", "''")


class GraphContactsMixin:
    # -- normalization ----------------------------------------------------
    @staticmethod
    def _contact_from_json(c: dict) -> dict:
        phones = []
        if c.get("mobilePhone"):
            phones.append({"number": c["mobilePhone"], "type": "mobile"})
        for n in c.get("businessPhones") or []:
            if n:
                phones.append({"number": n, "type": "work"})
        for n in c.get("homePhones") or []:
            if n:
                phones.append({"number": n, "type": "home"})
        return {
            "id": c.get("id", ""),
            "name": (c.get("displayName") or "").strip(),
            "given_name": c.get("givenName") or "",
            "surname": c.get("surname") or "",
            "emails": [{"address": e.get("address"), "label": e.get("name") or ""}
                       for e in c.get("emailAddresses") or [] if e.get("address")],
            "phones": phones,
            "company": c.get("companyName") or "",
            "job_title": c.get("jobTitle") or "",
            "department": c.get("department") or "",
            "notes": c.get("personalNotes") or "",
            "groups": [c["parentFolderId"]] if c.get("parentFolderId") else [],
            "photo_url": "",
            "etag": c.get("@odata.etag") or "",
        }

    @staticmethod
    def _contact_body(fields: dict) -> dict:
        """Graph contact JSON for create (POST) and update (PATCH). Every
        field is sent, so clearing one in the editor clears it server-side.
        Graph holds at most 3 e-mail addresses, one mobile, and lists of
        business/home numbers."""
        f = clean_contact_fields(fields)
        phones = f["phones"]
        mobile = next((p["number"] for p in phones if p["type"] == "mobile"), None)
        return {
            "givenName": f["given_name"],
            "surname": f["surname"],
            "displayName": f["name"],
            "companyName": f["company"],
            "jobTitle": f["job_title"],
            "department": f["department"],
            "personalNotes": f["notes"],
            "emailAddresses": [{"address": e["address"],
                                "name": e.get("label") or f["name"] or e["address"]}
                               for e in f["emails"][:3]],
            "mobilePhone": mobile,
            "businessPhones": [p["number"] for p in phones if p["type"] == "work"],
            "homePhones": [p["number"] for p in phones if p["type"] == "home"],
        }

    # -- browse -----------------------------------------------------------
    @staticmethod
    def _contacts_base(folder_id: str = "") -> str:
        return (f"/me/contactFolders/{folder_id}/contacts" if folder_id
                else "/me/contacts")

    def list_contacts_page(self, page_token: str | None = None, *,
                           folder_id: str = "", limit: int = 100):
        """``(contacts, next_token)`` — one page of saved contacts (default
        folder, or one contact folder), A–Z by display name."""
        url = page_token or (
            f"{self._contacts_base(folder_id)}?$top={limit}"
            f"&$select={_CONTACT_SELECT}&$orderby=displayName")
        data = self._get(url, SCOPES_MAIL)
        out = [self._contact_from_json(c) for c in data.get("value", [])
               if c.get("id")]
        return out, data.get("@odata.nextLink")

    def search_contacts(self, query: str, *, folder_id: str = "",
                        limit: int = 50) -> list[dict]:
        """Server-side contact search (name / company prefix). /me/contacts
        has no $search, so it's an OData ``startswith`` over the name parts."""
        q = _q(query.strip())
        if not q:
            return []
        flt = " or ".join(f"startswith({p},'{q}')" for p in
                          ("displayName", "givenName", "surname", "companyName"))
        url = (f"{self._contacts_base(folder_id)}?$top={limit}"
               f"&$select={_CONTACT_SELECT}"
               f"&$filter={urllib.parse.quote(flt)}")
        data = self._get(url, SCOPES_MAIL)
        return [self._contact_from_json(c) for c in data.get("value", [])
                if c.get("id")]

    def get_contact(self, contact_id: str) -> dict:
        data = self._get(f"/me/contacts/{contact_id}?$select={_CONTACT_SELECT}",
                         SCOPES_MAIL)
        return self._contact_from_json(data)

    def contact_photo(self, contact_id: str) -> bytes | None:
        """The contact's photo bytes, or ``None`` when it has none (404)."""
        try:
            return self._get_raw(f"/me/contacts/{contact_id}/photo/$value",
                                 SCOPES_MAIL, _("No photo."))
        except GraphError:
            return None

    # -- write ------------------------------------------------------------
    def create_contact(self, fields: dict, *, group_id: str = "") -> dict:
        data = self._post(self._contacts_base(group_id),
                          self._contact_body(fields), SCOPES_MAIL)
        return self._contact_from_json(data)

    def update_contact(self, contact_id: str, fields: dict) -> dict:
        data = self._patch(f"/me/contacts/{contact_id}",
                           self._contact_body(fields), SCOPES_MAIL)
        return self._contact_from_json(data) if data else {"id": contact_id}

    def delete_contact(self, contact_id: str) -> None:
        self._delete(f"/me/contacts/{contact_id}", SCOPES_MAIL)

    # -- folders (the "groups" of Outlook) -----------------------------------
    def list_contact_groups(self) -> list[dict]:
        folders = self._get_all("/me/contactFolders?$top=100"
                                "&$select=id,displayName", SCOPES_MAIL)
        return sorted(({"id": f["id"], "name": f.get("displayName") or "",
                        "kind": "folder", "count": None}
                       for f in folders if f.get("id")),
                      key=lambda g: g["name"].lower())

    def create_contact_group(self, name: str) -> dict:
        data = self._post("/me/contactFolders", {"displayName": name},
                          SCOPES_MAIL)
        return {"id": data.get("id", ""), "name": data.get("displayName", name),
                "kind": "folder", "count": 0}

    def delete_contact_group(self, group_id: str) -> None:
        self._delete(f"/me/contactFolders/{group_id}", SCOPES_MAIL)

    # -- organisation directory (Directory source) ----------------------------
    @staticmethod
    def _user_to_contact(u: dict) -> dict:
        """A /users entry in the contact shape (read-only)."""
        phones = []
        if u.get("mobilePhone"):
            phones.append({"number": u["mobilePhone"], "type": "mobile"})
        for n in u.get("businessPhones") or []:
            if n:
                phones.append({"number": n, "type": "work"})
        mail = u.get("mail") or ""
        upn = u.get("userPrincipalName") or ""
        emails = [{"address": mail, "label": ""}] if mail else []
        # A guest UPN ("ann_x.com#EXT#@tenant") is not an address anyone uses.
        if upn and "#EXT#" not in upn and upn.lower() != mail.lower():
            emails.append({"address": upn, "label": _("Sign-in name")})
        return {
            "id": u.get("id", ""),
            "name": (u.get("displayName") or "").strip(),
            "given_name": u.get("givenName") or "",
            "surname": u.get("surname") or "",
            "emails": emails,
            "phones": phones,
            "company": "",
            "job_title": u.get("jobTitle") or "",
            "department": u.get("department") or "",
            "office": u.get("officeLocation") or "",
            "notes": "",
            "groups": [],
            "photo_url": "",
            "etag": "",
            "source": "directory",
            "read_only": True,
        }

    def _users_get(self, url: str, headers: dict | None = None) -> dict:
        """GET a /users URL; when Graph refuses the extended ``$select`` (403
        — a property outside User.ReadBasic.All on this tenant) retry once
        with the default property set. A missing token (scope never granted)
        is NOT retried: it surfaces as a scope error for "Sign In Again"."""
        try:
            return self._get(url, SCOPES_DIRECTORY, headers)
        except GraphError as exc:
            if "Graph 403" not in str(exc) or USER_SELECT not in url:
                raise
            return self._get(url.replace(USER_SELECT, USER_SELECT_BASIC),
                             SCOPES_DIRECTORY, headers)

    def list_directory_page(self, page_token: str | None = None, *,
                            limit: int = 999):
        """``(contacts, next_token)`` — one page of everyone in the
        organisation, A–Z (``GET /users``, ``@odata.nextLink`` paging).
        Entries without a display name (rooms half-provisioned, system
        principals) are skipped."""
        url = page_token or (f"/users?$select={USER_SELECT}&$top={limit}"
                             "&$orderby=displayName")
        data = self._users_get(url)
        out = [self._user_to_contact(u) for u in data.get("value", [])
               if u.get("id") and (u.get("displayName") or "").strip()]
        return out, data.get("@odata.nextLink")

    def search_directory_users(self, query: str, *, limit: int = 50) -> list[dict]:
        """Server-side directory search: ``$search="displayName:q" OR
        "mail:q"`` (tokenized prefix match) — an advanced query, so it needs
        ``ConsistencyLevel: eventual`` and ``$count=true``."""
        q = query.strip().replace('"', "").replace("\\", "")
        if not q:
            return []
        search = urllib.parse.quote(f'"displayName:{q}" OR "mail:{q}"')
        url = (f"/users?$search={search}&$count=true&$top={limit}"
               f"&$select={USER_SELECT}&$orderby=displayName")
        data = self._users_get(url, {"ConsistencyLevel": "eventual"})
        return [self._user_to_contact(u) for u in data.get("value", [])
                if u.get("id")]

    def user_photo(self, user_id: str) -> bytes | None:
        """A directory user's photo bytes, or ``None`` (no photo / 404)."""
        try:
            return self._get_raw(f"/users/{user_id}/photo/$value",
                                 SCOPES_DIRECTORY, _("No photo."))
        except GraphError:
            return None

    # -- People relevance list (Frequent source) -----------------------------
    @staticmethod
    def _person_to_contact(p: dict) -> dict:
        phones = [{"number": ph["number"],
                   "type": {"mobile": "mobile", "home": "home"}.get(
                       (ph.get("type") or "").lower(), "work")}
                  for ph in p.get("phones") or [] if ph.get("number")]
        return {
            "id": p.get("id", ""),
            "name": (p.get("displayName") or "").strip(),
            "given_name": p.get("givenName") or "",
            "surname": p.get("surname") or "",
            "emails": [{"address": e["address"], "label": ""}
                       for e in p.get("scoredEmailAddresses") or []
                       if e.get("address")],
            "phones": phones,
            "company": p.get("companyName") or "",
            "job_title": p.get("jobTitle") or "",
            "department": p.get("department") or "",
            "office": p.get("officeLocation") or "",
            "notes": "",
            "groups": [],
            "photo_url": "",
            "etag": "",
            "source": "frequent",
            "read_only": True,
        }

    def list_frequent_page(self, page_token: str | None = None, *,
                           limit: int = 100):
        """``(contacts, next_token)`` — the people you work with most, by
        relevance (``/me/people``, People.Read). Groups/DLs are left to the
        recipient field; only persons are listed."""
        url = page_token or f"/me/people?$top={limit}&$select={_PEOPLE_SELECT}"
        data = self._get(url, SCOPES_PEOPLE)
        out = [self._person_to_contact(p) for p in data.get("value", [])
               if p.get("id") and (p.get("personType") or {}).get("class",
                                                                   "Person")
               == "Person"]
        return out, data.get("@odata.nextLink")

    def search_frequent(self, query: str, *, limit: int = 50) -> list[dict]:
        q = query.strip().replace('"', "")
        if not q:
            return []
        search = urllib.parse.quote(f'"{q}"')
        data = self._get(f"/me/people?$search={search}&$top={limit}"
                         f"&$select={_PEOPLE_SELECT}", SCOPES_PEOPLE)
        return [self._person_to_contact(p) for p in data.get("value", [])
                if p.get("id")]

    # -- recipients ---------------------------------------------------------
    @staticmethod
    def _person_candidates(people, kind: str) -> list[dict]:
        out = []
        for p in people or []:
            ptype = (p.get("personType") or {}).get("class", "")
            name = p.get("displayName", "")
            for ea in p.get("scoredEmailAddresses") or []:
                addr = ea.get("address")
                if addr:
                    out.append({"name": name or addr, "email": addr,
                                "kind": "group" if ptype == "Group" else kind})
        return out

    def search_directory(self, query: str, *, limit: int = 10) -> list[dict]:
        """Live "as you type" recipient search over the People API: the org
        directory (colleagues, distribution lists, M365 groups) plus everyone
        you've corresponded with. Works with People.Read alone."""
        q = query.strip().replace('"', "")
        if not q:
            return []
        search = urllib.parse.quote(f'"{q}"')
        data = self._get(
            f"/me/people?$search={search}&$top={limit}"
            "&$select=displayName,scoredEmailAddresses,personType", SCOPES_PEOPLE)
        out = self._person_candidates(data.get("value", []), "directory")
        if len(out) < limit:
            # The People API only knows people you're "relevant" to; the
            # directory (/users) finds every colleague. Best-effort: a token
            # without User.ReadBasic.All (or a personal account) just skips it.
            have = {c["email"].lower() for c in out}
            try:
                for user in self.search_directory_users(q, limit=limit):
                    addr = next((e["address"] for e in user["emails"]), "")
                    if addr and addr.lower() not in have:
                        have.add(addr.lower())
                        out.append({"name": user["name"] or addr, "email": addr,
                                    "kind": "directory"})
            except GraphError:
                pass
        return out[:limit]

    def expand_group(self, cand: dict) -> list[dict]:
        """Members of a distribution list / M365 group (by its address) or of
        a contact folder (by ``group_id``) as ``[{name, email}]``. Members
        without a mailbox are skipped; nested groups are flattened by
        ``transitiveMembers``."""
        if cand.get("group_id"):
            out, token = [], None
            for _ in range(20):
                page, token = self.list_contacts_page(
                    token, folder_id=cand["group_id"])
                for c in page:
                    for e in c.get("emails") or []:
                        out.append({"name": c.get("name") or e["address"],
                                    "email": e["address"]})
                        break
                if not token:
                    break
            return out
        addr = _q(cand.get("email") or "")
        if not addr:
            return []
        flt = urllib.parse.quote(f"mail eq '{addr}'")
        found = self._get(f"/groups?$filter={flt}&$select=id", SCOPES_GROUPS)
        groups = found.get("value") or []
        if not groups:
            return []
        members = self._get_all(
            f"/groups/{groups[0]['id']}/transitiveMembers?$top=200"
            "&$select=displayName,mail", SCOPES_GROUPS, max_pages=5)
        return [{"name": m.get("displayName") or m["mail"], "email": m["mail"]}
                for m in members if m.get("mail")
                and "group" not in (m.get("@odata.type") or "").lower()]

    def list_contacts(self, *, limit: int = 200) -> list[dict]:
        """The autocomplete pool as ``[{name, email, kind}]``: the People
        API's relevance list (colleagues + frequent contacts, incl. the org
        directory and distribution lists), then EVERY saved contact (all
        pages of the default folder and of each contact folder), then the
        contact folders themselves as expandable groups. Each source is
        best-effort so a missing scope on one doesn't wipe out the others."""
        out: list[dict] = []
        seen: set = set()

        def add(name: str, addr: str, kind: str) -> None:
            key = (addr or "").lower()
            if addr and key not in seen:
                seen.add(key)
                out.append({"name": name or addr, "email": addr, "kind": kind})

        try:
            people = self._get_all(
                f"/me/people?$select=displayName,scoredEmailAddresses,personType"
                f"&$top={limit}", SCOPES_PEOPLE, max_pages=2)
            for c in self._person_candidates(people, "person"):
                add(c["name"], c["email"], c["kind"])
        except GraphError:
            pass  # People.Read not granted yet (account predates the scope)

        folders = []
        try:
            folders = self.list_contact_groups()
        except GraphError:
            pass
        for fid in [""] + [f["id"] for f in folders]:
            try:
                for c in self._get_all(
                        f"{self._contacts_base(fid)}?$select=displayName,"
                        f"emailAddresses&$top={limit}", SCOPES_MAIL):
                    name = c.get("displayName", "")
                    for ea in c.get("emailAddresses", []) or []:
                        add(name or ea.get("name", ""), ea.get("address"), "contact")
            except GraphError:
                pass
        for f in folders:
            out.append({"name": f["name"], "email": "", "kind": "group",
                        "group_id": f["id"]})
        return out
