# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Contacts from the server: the Directory / Frequent / Other contacts
sources (request shapes for Graph ``/users`` + ``/me/people`` and Google
``listDirectoryPeople`` / ``otherContacts``), the per-account source model,
read-only entries, and the recipient pool drawing on the cached Directory."""

import unittest
import urllib.parse

from cloudy.core.cache import MemoryCache
from cloudy.core.contacts import (
    SOURCE_DIRECTORY,
    SOURCE_FREQUENT,
    SOURCE_MINE,
    SOURCE_OTHER,
    available_sources,
    contact_sources,
    copy_fields,
    is_read_only,
)
from cloudy.modules.gmail.google_client import GoogleClient

try:
    from cloudy.modules.microsoft365.graph import GraphClient, GraphError
    from cloudy.modules.microsoft365.graph_contacts import (
        USER_SELECT,
        USER_SELECT_BASIC,
    )
    _MS = True
except ImportError:  # msal missing in a minimal build chroot
    _MS = False

_skip_ms = unittest.skipUnless(_MS, "msal not installed (graph import unavailable)")


class GetRecorder:
    """Stub ``_get`` on a client, keeping the URL *and* headers of every
    call; answers from ``routes`` (first substring match)."""

    def __init__(self, client, routes=None, *, with_headers=True):
        self.calls = []
        self.routes = list((routes or {}).items())

        def get(path, scopes, headers=None):
            self.calls.append((path, list(scopes), dict(headers or {})))
            for frag, value in self.routes:
                if frag in path:
                    if callable(value):
                        value = value(path)
                    if isinstance(value, Exception):
                        raise value
                    return value
            return {}

        client._get = get if with_headers else (lambda url, scopes: get(url, scopes))


USER = {"id": "U1", "displayName": "Ann Peak", "givenName": "Ann", "surname": "Peak",
        "mail": "ann@contoso.com", "userPrincipalName": "ann@contoso.com",
        "jobTitle": "CTO", "department": "R&D", "officeLocation": "B2",
        "businessPhones": ["+1 work"], "mobilePhone": "+1 mob"}


@_skip_ms
class TestGraphDirectory(unittest.TestCase):
    def setUp(self):
        self.client = GraphClient.__new__(GraphClient)

    def test_list_page_url_select_and_paging(self):
        nxt = "https://graph.microsoft.com/v1.0/users?$skiptoken=X"
        rec = GetRecorder(self.client, {"/users": {
            "value": [USER, {"id": "U2", "displayName": ""}],
            "@odata.nextLink": nxt}})
        items, token = self.client.list_directory_page()
        path, scopes, _h = rec.calls[0]
        self.assertTrue(path.startswith("/users?"))
        self.assertIn(f"$select={USER_SELECT}", path)
        self.assertIn("$top=999", path)
        self.assertIn("$orderby=displayName", path)
        self.assertEqual(scopes, ["User.ReadBasic.All"])
        self.assertEqual(token, nxt)
        self.assertEqual([c["id"] for c in items], ["U1"])  # nameless skipped
        ann = items[0]
        self.assertEqual(ann["source"], "directory")
        self.assertTrue(ann["read_only"])
        self.assertEqual(ann["emails"], [{"address": "ann@contoso.com", "label": ""}])
        self.assertEqual(ann["job_title"], "CTO")
        self.assertEqual(ann["office"], "B2")
        self.assertEqual(ann["phones"], [{"number": "+1 mob", "type": "mobile"},
                                         {"number": "+1 work", "type": "work"}])
        # The next page follows the nextLink verbatim.
        self.client.list_directory_page(nxt)
        self.assertEqual(rec.calls[1][0], nxt)

    def test_extended_select_403_retries_with_basic_set(self):
        def answer(path):
            if "department" in path:
                return GraphError('Graph 403: {"error":{"code":"Authorization_RequestDenied"}}')
            return {"value": [USER]}

        rec = GetRecorder(self.client, {"/users": answer})
        items, _t = self.client.list_directory_page()
        self.assertEqual(len(rec.calls), 2)
        self.assertIn(f"$select={USER_SELECT_BASIC}", rec.calls[1][0])
        self.assertEqual(items[0]["id"], "U1")

    def test_missing_scope_is_not_retried(self):
        rec = GetRecorder(self.client, {"/users": GraphError(
            "not signed in (no token for the requested scopes)")})
        with self.assertRaises(GraphError):
            self.client.list_directory_page()
        self.assertEqual(len(rec.calls), 1)

    def test_server_search_url_and_consistency_header(self):
        rec = GetRecorder(self.client, {"/users": {"value": [USER]}})
        out = self.client.search_directory_users('an"n')
        path, scopes, headers = rec.calls[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        self.assertEqual(query["$search"], ['"displayName:ann" OR "mail:ann"'])
        self.assertEqual(query["$count"], ["true"])
        self.assertEqual(headers, {"ConsistencyLevel": "eventual"})
        self.assertEqual(scopes, ["User.ReadBasic.All"])
        self.assertNotIn(" ", path)  # urllib rejects raw spaces
        self.assertEqual(out[0]["name"], "Ann Peak")
        self.assertEqual(self.client.search_directory_users("  "), [])

    def test_guest_upn_is_not_offered_as_an_address(self):
        guest = dict(USER, mail="", userPrincipalName="bob_x.com#EXT#@contoso.com")
        self.assertEqual(GraphClient._user_to_contact(guest)["emails"], [])

    def test_frequent_lists_persons_only(self):
        rec = GetRecorder(self.client, {"/me/people": {"value": [
            {"id": "P1", "displayName": "Bob", "personType": {"class": "Person"},
             "scoredEmailAddresses": [{"address": "bob@x.com"}],
             "phones": [{"type": "mobile", "number": "1"}]},
            {"id": "G1", "displayName": "All staff", "personType": {"class": "Group"},
             "scoredEmailAddresses": [{"address": "all@x.com"}]}]}})
        items, token = self.client.list_frequent_page()
        self.assertIn("$top=100", rec.calls[0][0])
        self.assertEqual(rec.calls[0][1], ["People.Read"])
        self.assertEqual([c["id"] for c in items], ["P1"])
        self.assertEqual(items[0]["source"], "frequent")
        self.assertEqual(items[0]["phones"], [{"number": "1", "type": "mobile"}])
        self.assertIsNone(token)

    def test_recipient_search_adds_directory_users(self):
        rec = GetRecorder(self.client, {
            "/me/people": {"value": [{"displayName": "Ann", "personType": {
                "class": "Person"}, "scoredEmailAddresses": [{"address": "ann@contoso.com"}]}]},
            "/users": {"value": [USER, dict(USER, id="U3", displayName="Annika",
                                            mail="annika@contoso.com",
                                            userPrincipalName="annika@contoso.com")]}})
        out = self.client.search_directory("ann")
        self.assertEqual([c["email"] for c in out],
                         ["ann@contoso.com", "annika@contoso.com"])
        self.assertTrue(any("/users?" in c[0] for c in rec.calls))

    def test_recipient_search_survives_missing_directory_scope(self):
        GetRecorder(self.client, {
            "/me/people": {"value": []},
            "/users": GraphError("not signed in (no token for the requested scopes)")})
        self.assertEqual(self.client.search_directory("ann"), [])

    def test_user_photo_none_on_404(self):
        def raw(*_a, **_k):
            raise GraphError("Graph 404")

        self.client._get_raw = raw
        self.assertIsNone(self.client.user_photo("U1"))


PERSON = {"resourceName": "people/123", "names": [{"displayName": "Ann Peak"}],
          "emailAddresses": [{"value": "ann@corp.example"}],
          "organizations": [{"title": "CTO", "department": "R&D"}]}


class TestGoogleSources(unittest.TestCase):
    def setUp(self):
        self.client = GoogleClient.__new__(GoogleClient)

    def test_list_directory_people_request(self):
        rec = GetRecorder(self.client, {"listDirectoryPeople": {
            "people": [PERSON, {"resourceName": "people/9"}],
            "nextPageToken": "N/2"}}, with_headers=False)
        items, token = self.client.list_directory_page("T 1")
        url, scopes, _h = rec.calls[0]
        parts = urllib.parse.urlsplit(url)
        self.assertTrue(parts.path.endswith("/people:listDirectoryPeople"))
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual(query["sources"], ["DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"])
        self.assertIn("emailAddresses", query["readMask"][0])
        self.assertEqual(query["pageToken"], ["T 1"])
        self.assertEqual(scopes, ["https://www.googleapis.com/auth/directory.readonly"])
        self.assertEqual(token, "N/2")
        self.assertEqual([c["id"] for c in items], ["people/123"])  # empty one dropped
        self.assertTrue(items[0]["read_only"])
        self.assertEqual(items[0]["source"], "directory")
        self.assertEqual(items[0]["job_title"], "CTO")

    def test_directory_search_request(self):
        rec = GetRecorder(self.client, {"searchDirectoryPeople": {"people": [PERSON]}},
                          with_headers=False)
        out = self.client.search_directory_users("ann peak")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(rec.calls[0][0]).query)
        self.assertEqual(query["query"], ["ann peak"])
        self.assertEqual(query["sources"], ["DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"])
        self.assertEqual(out[0]["name"], "Ann Peak")

    def test_other_contacts_request_and_search(self):
        rec = GetRecorder(self.client, {
            "otherContacts:search": {"results": [{"person": PERSON}]},
            "otherContacts?": {"otherContacts": [PERSON]}}, with_headers=False)
        items, token = self.client.list_other_contacts_page()
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(rec.calls[0][0]).query)
        # otherContacts only accepts these person fields.
        self.assertEqual(query["readMask"], ["names,emailAddresses,phoneNumbers,photos"])
        self.assertIsNone(token)
        self.assertEqual(items[0]["source"], "other")
        found = self.client.search_other_contacts("ann")
        self.assertIn("otherContacts:search?query=ann", rec.calls[1][0])
        self.assertEqual(found[0]["id"], "people/123")


class TestSourceModel(unittest.TestCase):
    def test_defaults_per_account_type(self):
        self.assertEqual(contact_sources("microsoft", False),
                         [SOURCE_DIRECTORY, SOURCE_FREQUENT, SOURCE_MINE])
        self.assertEqual(contact_sources("microsoft", True),
                         [SOURCE_FREQUENT, SOURCE_MINE])
        self.assertEqual(contact_sources("google", False),
                         [SOURCE_DIRECTORY, SOURCE_OTHER, SOURCE_MINE])
        self.assertEqual(contact_sources("google", True), [SOURCE_OTHER, SOURCE_MINE])
        self.assertEqual(contact_sources("other", False), [SOURCE_MINE])

    def test_available_sources_follow_the_client(self):
        class OnlyMine:
            def list_contacts_page(self):
                pass

        self.assertEqual(available_sources("microsoft", False, OnlyMine()), [SOURCE_MINE])
        self.assertEqual(available_sources("google", True, None),
                         [SOURCE_OTHER, SOURCE_MINE])
        self.assertEqual(available_sources("google", False, GoogleClient)[0],
                         SOURCE_DIRECTORY)

    @_skip_ms
    def test_real_clients_offer_their_sources(self):
        self.assertEqual(available_sources("microsoft", False, GraphClient),
                         [SOURCE_DIRECTORY, SOURCE_FREQUENT, SOURCE_MINE])

    def test_read_only_and_copy_fields(self):
        entry = {"id": "U1", "name": "Ann", "emails": [{"address": "a@x", "label": ""}],
                 "phones": [{"number": "1", "type": "work"}], "job_title": "CTO",
                 "source": "directory", "read_only": True, "etag": "E"}
        self.assertTrue(is_read_only(entry))
        self.assertFalse(is_read_only({"id": "c1"}))
        fields = copy_fields(entry)
        self.assertNotIn("id", fields)
        self.assertNotIn("etag", fields)
        self.assertEqual(fields["emails"], [{"address": "a@x", "label": ""}])
        self.assertEqual(fields["job_title"], "CTO")


class TestRecipientPoolUsesDirectory(unittest.TestCase):
    def test_cached_directory_joins_the_pool(self):
        try:
            import gi_setup
        except ImportError:  # pragma: no cover
            self.skipTest("gi_setup missing")
        if not gi_setup.AVAILABLE:
            self.skipTest("GTK/Adw typelibs unavailable")
        from cloudy.core.account_registry import Account
        from cloudy.widgets.recipient_entry import RecipientSource, directory_key

        class App:
            cache = MemoryCache()

        account = Account.from_dict({"id": "a1", "display_name": "me@contoso.com",
                                     "provider": "microsoft", "signed_in": True})
        App.cache.set(directory_key(account), {"items": [
            {"id": "U1", "name": "Ann Peak",
             "emails": [{"address": "ann@contoso.com", "label": ""}]}], "next": None})
        App.cache.set(f"{account.id}:contacts:pool",
                      [{"name": "Bob", "email": "bob@x.com", "kind": "contact"},
                       {"name": "Ann P", "email": "ANN@contoso.com", "kind": "person"}])
        source = RecipientSource(App(), account)
        source.load()
        emails = [c["email"].lower() for c in source.candidates()]
        self.assertEqual(emails, ["bob@x.com", "ann@contoso.com"])  # de-duplicated
        self.assertEqual(directory_key(account), "a1:contacts:list:directory")


if __name__ == "__main__":
    unittest.main()
