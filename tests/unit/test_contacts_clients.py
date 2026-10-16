# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Request shapes of the new client surfaces, both providers: contacts CRUD +
groups + directory search + group expansion, automatic replies, rules /
filters + Block sender, Focused/Other, sorted listings, List-Unsubscribe.

The HTTP verbs are stubbed with recorders, so these check exactly which
endpoint / query / JSON body each call produces and how responses normalize.
"""

import unittest
import urllib.parse

try:
    from cloudy.modules.microsoft365.graph import GraphClient, GraphError
    _MS = True
except ImportError:  # msal missing in a minimal build chroot
    _MS = False

from cloudy.modules.gmail.google_client import GoogleClient, GoogleError

_skip_ms = unittest.skipUnless(_MS, "msal not installed (graph import unavailable)")


class Recorder:
    """Stub every verb on a client; GETs answer from ``routes`` (first
    substring match) or ``{}``."""

    def __init__(self, client, routes=None, *, get_with_headers=True):
        self.calls = []
        self.routes = list((routes or {}).items())
        rec = self

        def get(path, scopes, headers=None):
            rec.calls.append(("GET", path, None))
            for frag, value in rec.routes:
                if frag in path:
                    if isinstance(value, Exception):
                        raise value
                    return value() if callable(value) else value
            return {}

        def write(verb):
            def fn(path, body, scopes):
                rec.calls.append((verb, path, body))
                return {}
            return fn

        client._get = get if get_with_headers else (lambda url, scopes: get(url, scopes))
        client._post = write("POST")
        client._patch = write("PATCH")
        client._put = write("PUT")
        client._delete = lambda path, scopes: rec.calls.append(("DELETE", path, None))

    def last(self, verb):
        return [c for c in self.calls if c[0] == verb][-1]


def _graph(routes=None):
    client = GraphClient.__new__(GraphClient)
    return client, Recorder(client, routes)


def _google(routes=None):
    client = GoogleClient.__new__(GoogleClient)
    return client, Recorder(client, routes, get_with_headers=False)


GRAPH_CONTACT = {
    "id": "C1", "displayName": "Ann Peak", "givenName": "Ann", "surname": "Peak",
    "emailAddresses": [{"name": "Ann", "address": "ann@x.com"}],
    "businessPhones": ["+1 work"], "homePhones": [], "mobilePhone": "+1 mob",
    "companyName": "Corp", "jobTitle": "CTO", "department": "R&D",
    "personalNotes": "met at expo", "parentFolderId": "F1",
}

GOOGLE_PERSON = {
    "resourceName": "people/c1", "etag": "E1",
    "names": [{"displayName": "Ann Peak", "givenName": "Ann", "familyName": "Peak"}],
    "emailAddresses": [{"value": "ann@x.com", "type": "work",
                        "formattedType": "Work"}],
    "phoneNumbers": [{"value": "+1 mob", "type": "mobile"},
                     {"value": "+1 fax", "type": "workFax"}],
    "organizations": [{"name": "Corp", "title": "CTO", "department": "R&D"}],
    "biographies": [{"value": "met at expo"}],
    "memberships": [{"contactGroupMembership":
                     {"contactGroupResourceName": "contactGroups/fam"}}],
    "photos": [{"url": "https://lh3.example/p.jpg"}],
}

FIELDS = {"given_name": "Ann", "surname": "Peak", "company": "Corp",
          "job_title": "CTO", "department": "R&D", "notes": "n",
          "emails": [{"address": "ann@x.com"}, {"address": "a2@x.com"}],
          "phones": [{"number": "1", "type": "mobile"},
                     {"number": "2", "type": "work"},
                     {"number": "3", "type": "home"}]}


@_skip_ms
class TestGraphContacts(unittest.TestCase):
    def test_list_page_url_and_normalization(self):
        client, rec = _graph({"/me/contacts": {
            "value": [GRAPH_CONTACT], "@odata.nextLink": "https://g/next"}})
        items, token = client.list_contacts_page()
        path = rec.calls[0][1]
        self.assertTrue(path.startswith("/me/contacts?$top=100&$select="))
        self.assertIn("$orderby=displayName", path)
        self.assertEqual(token, "https://g/next")
        c = items[0]
        self.assertEqual(c["name"], "Ann Peak")
        self.assertEqual(c["emails"], [{"address": "ann@x.com", "label": "Ann"}])
        self.assertEqual(c["phones"], [{"number": "+1 mob", "type": "mobile"},
                                       {"number": "+1 work", "type": "work"}])
        self.assertEqual((c["company"], c["job_title"], c["department"],
                          c["notes"], c["groups"]),
                         ("Corp", "CTO", "R&D", "met at expo", ["F1"]))

    def test_folder_page_and_next_token_passthrough(self):
        client, rec = _graph({"contactFolders": {"value": []}})
        client.list_contacts_page(folder_id="F1")
        self.assertTrue(rec.calls[0][1].startswith("/me/contactFolders/F1/contacts?"))
        client.list_contacts_page("https://graph/next")
        self.assertEqual(rec.calls[1][1], "https://graph/next")

    def test_search_uses_startswith_filter_and_escapes_quotes(self):
        client, rec = _graph({"/me/contacts": {"value": []}})
        client.search_contacts("O'Neil")
        flt = urllib.parse.unquote(rec.calls[0][1].split("$filter=")[1])
        self.assertIn("startswith(displayName,'O''Neil')", flt)
        self.assertIn("startswith(companyName,'O''Neil')", flt)

    def test_create_update_delete_bodies(self):
        client, rec = _graph()
        client.create_contact(FIELDS, group_id="F9")
        verb, path, body = rec.last("POST")
        self.assertEqual(path, "/me/contactFolders/F9/contacts")
        self.assertEqual(body["displayName"], "Ann Peak")
        self.assertEqual(body["mobilePhone"], "1")
        self.assertEqual(body["businessPhones"], ["2"])
        self.assertEqual(body["homePhones"], ["3"])
        self.assertEqual([e["address"] for e in body["emailAddresses"]],
                         ["ann@x.com", "a2@x.com"])
        self.assertEqual(body["personalNotes"], "n")
        client.update_contact("C1", dict(FIELDS, phones=[]))
        verb, path, body = rec.last("PATCH")
        self.assertEqual(path, "/me/contacts/C1")
        self.assertIsNone(body["mobilePhone"])  # cleared, not left behind
        self.assertEqual(body["businessPhones"], [])
        client.delete_contact("C1")
        self.assertEqual(rec.last("DELETE")[1], "/me/contacts/C1")

    def test_graph_keeps_at_most_three_addresses(self):
        body = GraphClient._contact_body(
            {"emails": [{"address": f"{i}@x"} for i in range(5)]})
        self.assertEqual(len(body["emailAddresses"]), 3)

    def test_groups_are_contact_folders(self):
        client, rec = _graph({"/me/contactFolders": {
            "value": [{"id": "F2", "displayName": "zeta"},
                      {"id": "F1", "displayName": "Alpha"}]}})
        groups = client.list_contact_groups()
        self.assertEqual([(g["id"], g["kind"]) for g in groups],
                         [("F1", "folder"), ("F2", "folder")])
        client.create_contact_group("New")
        self.assertEqual(rec.last("POST")[1:], ("/me/contactFolders",
                                                {"displayName": "New"}))
        client.delete_contact_group("F1")
        self.assertEqual(rec.last("DELETE")[1], "/me/contactFolders/F1")

    def test_directory_search_people_api(self):
        client, rec = _graph({"/me/people": {"value": [
            {"displayName": "Ann", "personType": {"class": "Person"},
             "scoredEmailAddresses": [{"address": "ann@x.com"}]},
            {"displayName": "All Staff", "personType": {"class": "Group"},
             "scoredEmailAddresses": [{"address": "all@x.com"}]}]}})
        out = client.search_directory('an"n')
        path = rec.calls[0][1]
        self.assertIn("$search=" + urllib.parse.quote('"ann"'), path)
        self.assertIn("$top=10", path)
        self.assertEqual([(c["email"], c["kind"]) for c in out],
                         [("ann@x.com", "directory"), ("all@x.com", "group")])
        self.assertEqual(client.search_directory("  "), [])

    def test_expand_distribution_list(self):
        client, rec = _graph({
            "/groups?$filter=": {"value": [{"id": "G1"}]},
            "/groups/G1/transitiveMembers": {"value": [
                {"displayName": "Ann", "mail": "ann@x.com"},
                {"displayName": "Nested", "mail": "n@x.com",
                 "@odata.type": "#microsoft.graph.group"},
                {"displayName": "No mailbox"}]}})
        members = client.expand_group({"email": "all@x.com", "kind": "group"})
        self.assertEqual(members, [{"name": "Ann", "email": "ann@x.com"}])
        self.assertIn(urllib.parse.quote("mail eq 'all@x.com'"), rec.calls[0][1])

    def test_expand_contact_folder(self):
        client, _rec = _graph({"/me/contactFolders/F1/contacts":
                               {"value": [GRAPH_CONTACT]}})
        self.assertEqual(client.expand_group({"group_id": "F1", "kind": "group"}),
                         [{"name": "Ann Peak", "email": "ann@x.com"}])


@_skip_ms
class TestGraphMailSettings(unittest.TestCase):
    def test_auto_reply_read(self):
        client, _rec = _graph({"automaticRepliesSetting": {
            "status": "scheduled", "externalAudience": "contactsOnly",
            "scheduledStartDateTime": {"dateTime": "2026-10-20T08:00:00.0000000",
                                       "timeZone": "UTC"},
            "scheduledEndDateTime": {"dateTime": "2026-10-27T17:00:00",
                                     "timeZone": "UTC"},
            "internalReplyMessage": "<p>away</p>",
            "externalReplyMessage": "<p>out</p>"}})
        s = client.get_auto_reply()
        self.assertTrue(s["enabled"] and s["scheduled"])
        self.assertEqual((s["start"], s["end"]),
                         ("2026-10-20T08:00:00Z", "2026-10-27T17:00:00Z"))
        self.assertEqual(s["external_audience"], "contactsOnly")

    def test_auto_reply_bodies(self):
        client, rec = _graph()
        client.set_auto_reply({"enabled": True, "scheduled": True,
                               "start": "2026-10-20T08:00:00Z",
                               "end": "2026-10-21T08:00:00Z",
                               "message": "in", "external_message": "out",
                               "external_audience": "all"})
        verb, path, body = rec.last("PATCH")
        self.assertEqual(path, "/me/mailboxSettings")
        setting = body["automaticRepliesSetting"]
        self.assertEqual(setting["status"], "scheduled")
        self.assertEqual(setting["scheduledStartDateTime"],
                         {"dateTime": "2026-10-20T08:00:00", "timeZone": "UTC"})
        self.assertEqual((setting["internalReplyMessage"],
                          setting["externalReplyMessage"],
                          setting["externalAudience"]), ("in", "out", "all"))
        client.set_auto_reply({"enabled": True, "scheduled": False, "message": "m"})
        setting = rec.last("PATCH")[2]["automaticRepliesSetting"]
        self.assertEqual(setting["status"], "alwaysEnabled")
        self.assertNotIn("scheduledStartDateTime", setting)
        client.set_auto_reply({"enabled": False})
        self.assertEqual(rec.last("PATCH")[2]["automaticRepliesSetting"]["status"],
                         "disabled")

    def test_rules_list_normalizes_actions(self):
        client, _rec = _graph({
            "junkemail": {"id": "JUNK"},
            "messageRules": {"value": [
                {"id": "R2", "displayName": "b", "sequence": 2, "isEnabled": False,
                 "conditions": {"subjectContains": ["sale"]},
                 "actions": {"moveToFolder": "JUNK"}},
                {"id": "R1", "displayName": "a", "sequence": 1,
                 "conditions": {"fromAddresses": [
                     {"emailAddress": {"address": "x@y"}}]},
                 "actions": {"delete": True}}]}})
        rules = client.list_mail_rules()
        self.assertEqual([(r["id"], r["action"], r["enabled"]) for r in rules],
                         [("R1", "delete", True), ("R2", "junk", False)])
        self.assertEqual(rules[0]["from"], ["x@y"])
        self.assertEqual(rules[1]["subject"], "sale")

    def test_create_rule_and_block_sender_bodies(self):
        client, rec = _graph({
            "junkemail": {"id": "JUNK"},
            "messageRules": {"value": [{"id": "R1", "sequence": 4}]}})
        client.create_mail_rule({"name": "", "from": ["a@x"], "subject": "a, b",
                                 "action": "move", "folder_id": "F7"})
        verb, path, body = rec.last("POST")
        self.assertEqual(path, "/me/mailFolders/inbox/messageRules")
        self.assertEqual(body["sequence"], 5)
        self.assertEqual(body["conditions"], {
            "fromAddresses": [{"emailAddress": {"address": "a@x"}}],
            "subjectContains": ["a", "b"]})
        self.assertEqual(body["actions"], {"moveToFolder": "F7",
                                           "stopProcessingRules": True})
        self.assertTrue(body["displayName"])
        client.block_sender("spam@evil.example")
        body = rec.last("POST")[2]
        self.assertEqual(body["actions"]["moveToFolder"], "JUNK")
        self.assertEqual(body["conditions"]["fromAddresses"][0]["emailAddress"]
                         ["address"], "spam@evil.example")

    def test_rule_validation(self):
        client, _rec = _graph()
        with self.assertRaises(ValueError):
            client._rule_body({"action": "delete"}, 1)  # no condition
        with self.assertRaises(ValueError):
            client._rule_body({"from": ["a@x"], "action": "archive"}, 1)

    def test_rule_toggle_and_delete(self):
        client, rec = _graph()
        client.set_mail_rule_enabled("R1", False)
        self.assertEqual(rec.last("PATCH")[1:], (
            "/me/mailFolders/inbox/messageRules/R1", {"isEnabled": False}))
        client.delete_mail_rule("R1")
        self.assertEqual(rec.last("DELETE")[1], "/me/mailFolders/inbox/messageRules/R1")

    def test_focused_move_and_sender_override(self):
        client, rec = _graph()
        client.set_focused("M1", False, sender="news@x.com")
        patch = [c for c in rec.calls if c[0] == "PATCH"][0]
        self.assertEqual(patch[1:], ("/me/messages/M1",
                                     {"inferenceClassification": "other"}))
        self.assertEqual(rec.last("POST")[1:], (
            "/me/inferenceClassification/overrides",
            {"classifyAs": "other", "senderEmailAddress": {"address": "news@x.com"}}))

    def test_focused_override_conflict_is_ignored(self):
        client, rec = _graph()

        def boom(path, body, scopes):
            raise GraphError("Graph 409: exists")

        client._post = boom
        client.set_focused("M1", True, sender="a@x")  # must not raise


@_skip_ms
class TestGraphListing(unittest.TestCase):
    def test_sorted_listing_url(self):
        client, rec = _graph({"/messages": {"value": []}})
        client.list_messages_page("inbox", sort="subject", filter_kind="focused")
        url = urllib.parse.unquote(rec.calls[0][1])
        self.assertIn("$orderby=subject asc,receivedDateTime desc", url)
        self.assertIn("$filter=subject ne 'zz-cloudy-none' and "
                      "inferenceClassification eq 'focused'", url)
        self.assertNotIn(" ", rec.calls[0][1])

    def test_sort_400_falls_back_to_date(self):
        attempts = []

        def answer():
            attempts.append(1)
            if len(attempts) == 1:
                raise GraphError("Graph 400: too complex")
            return {"value": [{"id": "M1", "subject": "s"}]}

        client, rec = _graph({"/messages": answer})
        msgs, _tok = client.list_messages_page("inbox", sort="from",
                                               filter_kind="unread")
        self.assertEqual([m["id"] for m in msgs], ["M1"])
        self.assertIn("receivedDateTime%20desc", rec.calls[-1][1])

    def test_row_carries_focus_class(self):
        row = GraphClient._message_row({"id": "M", "inferenceClassification": "other"})
        self.assertEqual(row["focused"], "other")

    def test_get_message_reads_list_unsubscribe(self):
        client, rec = _graph({"/me/messages/M1": {
            "id": "M1", "subject": "News", "body": {"content": "x",
                                                    "contentType": "text"},
            "internetMessageHeaders": [
                {"name": "List-Unsubscribe", "value": "<https://l.example/u>"},
                {"name": "List-Unsubscribe-Post",
                 "value": "List-Unsubscribe=One-Click"}]}})
        client._inline_images = lambda *a: []
        client._file_attachments = lambda *a: []
        msg = client.get_message("M1")
        self.assertIn("internetMessageHeaders", rec.calls[0][1])
        self.assertEqual(msg["unsubscribe"], {"mailto": "",
                                              "https": "https://l.example/u",
                                              "one_click": True})


class TestGoogleContacts(unittest.TestCase):
    def test_list_page_and_normalization(self):
        client, rec = _google({"people/me/connections": {
            "connections": [GOOGLE_PERSON], "nextPageToken": "T2"}})
        items, token = client.list_contacts_page()
        url = rec.calls[0][1]
        self.assertIn("sortOrder=FIRST_NAME_ASCENDING", url)
        self.assertIn("pageSize=100", url)
        self.assertEqual(token, "T2")
        c = items[0]
        self.assertEqual((c["id"], c["etag"], c["name"]), ("people/c1", "E1", "Ann Peak"))
        self.assertEqual(c["phones"], [{"number": "+1 mob", "type": "mobile"},
                                       {"number": "+1 fax", "type": "mobile"}])
        self.assertEqual(c["groups"], ["contactGroups/fam"])
        self.assertEqual(c["photo_url"], "https://lh3.example/p.jpg")
        client.list_contacts_page("T2")
        self.assertIn("pageToken=T2", rec.calls[1][1])

    def test_default_photo_is_not_a_photo(self):
        c = GoogleClient._contact_from_person(
            {"resourceName": "people/c2", "photos": [{"url": "u", "default": True}]})
        self.assertEqual(c["photo_url"], "")

    def test_group_page_uses_members_and_batch_get(self):
        client, rec = _google({
            "contactGroups/fam?maxMembers": {"memberResourceNames":
                                             [f"people/c{i}" for i in range(3)]},
            "people:batchGet": {"responses": [{"person": GOOGLE_PERSON}]}})
        items, token = client.list_contacts_page(folder_id="contactGroups/fam",
                                                 limit=2)
        self.assertEqual(token, "2")
        self.assertIn("resourceNames=people/c0&resourceNames=people/c1",
                      rec.calls[1][1])
        client.list_contacts_page("2", folder_id="contactGroups/fam", limit=2)
        self.assertIn("resourceNames=people/c2", rec.calls[-1][1])

    def test_create_update_delete(self):
        client, rec = _google()
        client._post = lambda url, body, scopes: (
            rec.calls.append(("POST", url, body)) or dict(GOOGLE_PERSON))
        client.create_contact(FIELDS, group_id="contactGroups/fam")
        create = [c for c in rec.calls if c[0] == "POST"][0]
        self.assertIn("people:createContact", create[1])
        body = create[2]
        self.assertEqual(body["names"], [{"givenName": "Ann", "familyName": "Peak"}])
        self.assertEqual([p["type"] for p in body["phoneNumbers"]],
                         ["mobile", "work", "home"])
        self.assertEqual(body["organizations"][0]["title"], "CTO")
        self.assertEqual(body["biographies"][0]["contentType"], "TEXT_PLAIN")
        add = rec.last("POST")
        self.assertEqual(add[1].split("/v1/")[1], "contactGroups/fam/members:modify")
        self.assertEqual(add[2], {"resourceNamesToAdd": ["people/c1"]})

        client.update_contact("people/c1", dict(FIELDS, etag="E9"))
        verb, url, body = rec.last("PATCH")
        self.assertIn("people/c1:updateContact?updatePersonFields=", url)
        self.assertEqual(body["etag"], "E9")
        client.delete_contact("people/c1")
        self.assertTrue(rec.last("DELETE")[1].endswith("people/c1:deleteContact"))

    def test_update_fetches_the_etag_when_missing(self):
        client, rec = _google({"people/c1?personFields": dict(GOOGLE_PERSON)})
        client.update_contact("people/c1", {"given_name": "A"})
        self.assertEqual(rec.last("PATCH")[2]["etag"], "E1")

    def test_display_name_only_contact(self):
        body = GoogleClient._person_body({"name": "Corp Reception"})
        self.assertEqual(body["names"], [{"unstructuredName": "Corp Reception"}])

    def test_groups_keep_user_groups_and_starred(self):
        client, rec = _google({"contactGroups?": {"contactGroups": [
            {"resourceName": "contactGroups/myContacts", "name": "myContacts",
             "groupType": "SYSTEM_CONTACT_GROUP"},
            {"resourceName": "contactGroups/starred", "formattedName": "Starred",
             "groupType": "SYSTEM_CONTACT_GROUP"},
            {"resourceName": "contactGroups/fam", "name": "Family",
             "groupType": "USER_CONTACT_GROUP", "memberCount": 3}]}})
        groups = client.list_contact_groups()
        self.assertEqual([g["id"] for g in groups],
                         ["contactGroups/starred", "contactGroups/fam"])
        client.create_contact_group("Club")
        self.assertEqual(rec.last("POST")[2], {"contactGroup": {"name": "Club"}})
        client.delete_contact_group("contactGroups/fam")
        self.assertTrue(rec.last("DELETE")[1].endswith(
            "contactGroups/fam?deleteContacts=false"))

    def test_directory_search_and_consumer_degrade(self):
        client, rec = _google({"searchDirectoryPeople": {"people": [
            {"names": [{"displayName": "Ann"}],
             "emailAddresses": [{"value": "ann@corp.com"}]}]}})
        out = client.search_directory("ann")
        self.assertIn("sources=DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE", rec.calls[0][1])
        self.assertEqual(out, [{"name": "Ann", "email": "ann@corp.com",
                                "kind": "directory"}])
        client, _rec = _google({"searchDirectoryPeople":
                                GoogleError("Google 400: no directory", status=400)})
        self.assertEqual(client.search_directory("ann"), [])

    def test_pool_paginates_and_adds_groups(self):
        pages = {"n": 0}

        def connections():
            pages["n"] += 1
            if pages["n"] == 1:
                return {"connections": [GOOGLE_PERSON], "nextPageToken": "P2"}
            return {"connections": [{"names": [{"displayName": "Bo"}],
                                     "emailAddresses": [{"value": "bo@x"}]}]}

        client, rec = _google({
            "people/me/connections": connections,
            "otherContacts": {"otherContacts": [
                {"emailAddresses": [{"value": "ANN@x.com"}]},
                {"emailAddresses": [{"value": "o@x"}]}]},
            "contactGroups?": {"contactGroups": [
                {"resourceName": "contactGroups/fam", "name": "Family",
                 "groupType": "USER_CONTACT_GROUP", "memberCount": 2}]}})
        pool = client.list_contacts()
        self.assertEqual([(c["email"], c["kind"]) for c in pool],
                         [("ann@x.com", "contact"), ("bo@x", "contact"),
                          ("o@x", "person"), ("", "group")])
        self.assertIn("pageToken=P2", rec.calls[1][1])


class TestGoogleSettings(unittest.TestCase):
    def test_vacation_roundtrip(self):
        client, rec = _google({"settings/vacation": {
            "enableAutoReply": True, "responseSubject": "Away",
            "responseBodyPlainText": "line1\nline2", "restrictToContacts": True,
            "startTime": "1792483200000"}})
        s = client.get_auto_reply()
        self.assertTrue(s["enabled"] and s["scheduled"] and s["contacts_only"])
        self.assertEqual(s["message"], "line1<br>line2")
        self.assertTrue(s["start"].endswith("Z"))
        client.set_auto_reply(dict(s, end="2026-11-01T00:00:00Z"))
        verb, url, body = rec.last("PUT")
        self.assertTrue(url.endswith("/users/me/settings/vacation"))
        self.assertEqual(body["endTime"], "1793491200000")
        self.assertEqual(body["responseSubject"], "Away")
        self.assertTrue(body["restrictToContacts"])
        client.set_auto_reply({"enabled": False, "scheduled": True,
                               "start": "2026-11-01T00:00:00Z"})
        body = rec.last("PUT")[2]
        self.assertFalse(body["enableAutoReply"])
        self.assertNotIn("startTime", body)

    def test_filters_normalize(self):
        client, _rec = _google({"settings/filters": {"filter": [
            {"id": "F1", "criteria": {"from": "a@x OR b@y"},
             "action": {"addLabelIds": ["TRASH"]}},
            {"id": "F2", "criteria": {"subject": "news"},
             "action": {"addLabelIds": ["Label_1"], "removeLabelIds": ["INBOX"]}},
            {"id": "F3", "criteria": {"query": "x"},
             "action": {"removeLabelIds": ["INBOX"]}},
            {"id": "F4", "criteria": {"from": "c@z"},
             "action": {"removeLabelIds": ["UNREAD"]}}]}})
        rules = client.list_mail_rules()
        self.assertEqual([(r["id"], r["action"]) for r in rules],
                         [("F1", "delete"), ("F2", "move"), ("F3", "archive"),
                          ("F4", "read")])
        self.assertEqual(rules[0]["from"], ["a@x", "b@y"])
        self.assertEqual(rules[1]["folder_id"], "Label_1")

    def test_filter_bodies_and_block(self):
        client, rec = _google()
        client.create_mail_rule({"from": ["a@x", "b@y"], "subject": "s",
                                 "action": "move", "folder_id": "Label_9"})
        verb, url, body = rec.last("POST")
        self.assertTrue(url.endswith("/users/me/settings/filters"))
        self.assertEqual(body, {"criteria": {"from": "a@x OR b@y", "subject": "s"},
                                "action": {"addLabelIds": ["Label_9"],
                                           "removeLabelIds": ["INBOX"]}})
        client.block_sender("spam@evil.example")
        self.assertEqual(rec.last("POST")[2], {
            "criteria": {"from": "spam@evil.example"},
            "action": {"addLabelIds": ["TRASH"]}})
        with self.assertRaises(ValueError):
            client._filter_body({"from": ["a@x"], "action": "junk"})
        client.delete_mail_rule("F1")
        self.assertTrue(rec.last("DELETE")[1].endswith("/settings/filters/F1"))

    def test_get_message_reads_list_unsubscribe(self):
        client, _rec = _google({"/messages/M1?format=full": {
            "id": "M1", "payload": {"mimeType": "text/plain", "headers": [
                {"name": "List-Unsubscribe", "value": "<mailto:u@l.example>"}],
                "body": {"data": ""}}, "snippet": "hi"}})
        msg = client.get_message("M1")
        self.assertEqual(msg["unsubscribe"],
                         {"mailto": "mailto:u@l.example", "https": "",
                          "one_click": False})

    def test_list_ignores_sort(self):
        client, rec = _google({"/users/me/messages?": {"messages": []}})
        client.list_messages_page("INBOX", sort="from")
        self.assertNotIn("sort", rec.calls[0][1])


if __name__ == "__main__":
    unittest.main()
