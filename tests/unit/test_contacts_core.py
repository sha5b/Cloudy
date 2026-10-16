# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Pure recipient/contact helpers (core.contacts) — no GTK needed."""

import unittest

from cloudy.core.contacts import (
    candidate_label,
    candidates_from_contacts,
    clean_contact_fields,
    contact_display_name,
    contact_search_key,
    current_token,
    merge_candidates,
    parse_recipients,
    rank_candidates,
    recipient_addresses,
    replace_token,
    section_letter,
    split_recipients,
)


class TestRecipientParsing(unittest.TestCase):
    def test_split_on_comma_and_semicolon(self):
        self.assertEqual(split_recipients("a@x.com; b@y.com, c@z.com;"),
                         ["a@x.com", "b@y.com", "c@z.com"])

    def test_quoted_names_keep_their_separators(self):
        text = '"Peak, Ann" <ann@x.com>; "Bo; B" <bo@x.com>'
        self.assertEqual(recipient_addresses(text), ["ann@x.com", "bo@x.com"])
        self.assertEqual(parse_recipients(text)[0], ("Peak, Ann", "ann@x.com"))

    def test_addresses_dedupe_case_insensitively(self):
        self.assertEqual(recipient_addresses("A@x.com, a@X.com; b@x.com"),
                         ["A@x.com", "b@x.com"])

    def test_current_token_is_the_segment_being_typed(self):
        self.assertEqual(current_token("a@x.com; An"), "An")
        self.assertEqual(current_token("a@x.com, "), "")
        self.assertEqual(current_token('"Peak, A'), '"Peak, A')  # open quote

    def test_replace_token_keeps_earlier_recipients(self):
        self.assertEqual(replace_token("a@x.com; an", "Ann <ann@x.com>"),
                         "a@x.com; Ann <ann@x.com>, ")
        self.assertEqual(replace_token("an", ["X <x@c>", "Y <y@c>"]),
                         "X <x@c>, Y <y@c>, ")

    def test_candidate_label_quotes_specials(self):
        self.assertEqual(candidate_label({"name": "Peak, Ann", "email": "a@x"}),
                         '"Peak, Ann" <a@x>')
        self.assertEqual(candidate_label({"name": "a@x", "email": "a@x"}), "a@x")
        self.assertEqual(candidate_label({"name": "Team", "email": "",
                                          "kind": "group"}), "Team")


class TestRanking(unittest.TestCase):
    POOL = [
        {"name": "Zed Annex", "email": "zed@corp.com"},
        {"name": "Ann Peak", "email": "ann@corp.com"},
        {"name": "Joanna", "email": "jo@corp.com"},
        {"name": "Bob", "email": "annual-report@corp.com"},
    ]

    def test_email_prefix_then_name_prefix_then_word_then_substring(self):
        ranked = [c["email"] for c in rank_candidates(self.POOL, "ann")]
        self.assertEqual(ranked, ["ann@corp.com", "annual-report@corp.com",
                                  "zed@corp.com", "jo@corp.com"])

    def test_excludes_addresses_already_in_the_field(self):
        ranked = rank_candidates(self.POOL, "ann", exclude=["ANN@corp.com"])
        self.assertNotIn("ann@corp.com", [c["email"] for c in ranked])

    def test_limit_and_empty_query(self):
        self.assertEqual(len(rank_candidates(self.POOL, "corp", limit=2)), 2)
        self.assertEqual(rank_candidates(self.POOL, "  "), [])

    def test_merge_drops_duplicates_but_keeps_groups(self):
        merged = merge_candidates(
            [{"name": "A", "email": "a@x"}, {"name": "G", "email": "",
                                             "kind": "group", "group_id": "g1"}],
            [{"name": "A2", "email": "A@X"}, {"name": "", "email": ""},
             {"name": "G", "email": "", "kind": "group", "group_id": "g1"}])
        self.assertEqual([c["name"] for c in merged], ["A", "G"])

    def test_candidates_from_normalized_and_legacy_rows(self):
        cands = candidates_from_contacts([
            {"id": "1", "name": "Ann", "emails": [{"address": "a@x"},
                                                  {"address": "a2@x"}]},
            {"name": "Bob", "email": "b@x", "kind": "person"},
            {"name": "Team", "email": "", "kind": "group", "group_id": "g"},
        ])
        self.assertEqual([(c["email"], c["kind"]) for c in cands],
                         [("a@x", "contact"), ("a2@x", "contact"),
                          ("b@x", "person"), ("", "group")])


class TestContactHelpers(unittest.TestCase):
    def test_display_name_fallbacks(self):
        self.assertEqual(contact_display_name({"name": " Ann "}), "Ann")
        self.assertEqual(contact_display_name({"given_name": "Ann",
                                               "surname": "Peak"}), "Ann Peak")
        self.assertEqual(contact_display_name({"company": "Corp"}), "Corp")
        self.assertEqual(contact_display_name(
            {"emails": [{"address": "a@x"}]}), "a@x")

    def test_section_letter(self):
        self.assertEqual(section_letter({"name": "ann"}), "A")
        self.assertEqual(section_letter({"name": "42 Club"}), "#")
        self.assertEqual(section_letter({"name": "Émile"}), "É")

    def test_search_key_covers_mail_phone_company(self):
        key = contact_search_key({"name": "Ann", "company": "Corp",
                                  "emails": [{"address": "a@x.com"}],
                                  "phones": [{"number": "+49 1"}]})
        for part in ("ann", "corp", "a@x.com", "+49 1"):
            self.assertIn(part, key)

    def test_clean_fields(self):
        f = clean_contact_fields({
            "given_name": " Ann ", "surname": "Peak",
            "emails": [{"address": " a@x "}, {"address": ""},
                       {"address": "A@X"}],
            "phones": [{"number": " 1 ", "type": "pager"},
                       {"number": "", "type": "home"}],
        })
        self.assertEqual(f["name"], "Ann Peak")
        self.assertEqual(f["emails"], [{"address": "a@x", "label": ""}])
        self.assertEqual(f["phones"], [{"number": "1", "type": "mobile"}])


if __name__ == "__main__":
    unittest.main()
