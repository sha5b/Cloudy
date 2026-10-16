# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Own-presence publishing + live chat changes + reaction notifications.

* ``PresenceState`` / ``PresencePublisher`` (core/presence.py): active →
  Available, idle → Away, heartbeat refresh before expiry, manual status
  expiry, scope errors park the account, quit clears only published sessions.
* Graph request shapes: setPresence / setUserPreferredPresence /
  clearPresence and the modified-since chat-message query (encoding).
* ChatView patches older bubbles in place from the modified-since poll and
  falls back silently when the filter is rejected.
* Notifier: "X reacted 👍 to your message" — baseline silent, once per
  reaction, never for my own, muted/open chats quiet.
"""

import copy
import time
import unittest

import gi_setup  # pins GI versions; exposes AVAILABLE

from fakes import FakeApp, FakeSettings

from cloudy.core import presence as presence_mod
from cloudy.core.account_registry import Account
from cloudy.core.cache import MemoryCache
from cloudy.core.notifications import NotificationManager, new_reactions_on_mine
from cloudy.core.presence import (
    IDLE_AWAY_MS,
    REFRESH_S,
    SCOPE_RETRY_S,
    PresencePublisher,
    PresenceState,
)

try:
    from cloudy.modules.microsoft365.graph import GraphClient
    from cloudy.modules.microsoft365.graph_chat import graph_utc, modified_since_url
    _GRAPH = True
except ImportError:  # msal missing in a minimal build chroot
    _GRAPH = False


def _acct(aid="ms-1", name="me@corp.com", provider="microsoft"):
    return Account.from_dict({"id": aid, "display_name": name,
                              "provider": provider, "signed_in": True})


# -- presence state machine ------------------------------------------------
class TestPresenceState(unittest.TestCase):
    def test_active_publishes_available_then_waits(self):
        st = PresenceState()
        self.assertEqual(st.next_publish(1000, 100.0), "Available")
        st.inflight = True
        self.assertIsNone(st.next_publish(1000, 101.0))  # one at a time
        st.on_result("Available", None, 101.0)
        self.assertIsNone(st.next_publish(2000, 130.0))  # nothing due

    def test_idle_switches_to_away_immediately_and_back(self):
        st = PresenceState()
        st.on_result("Available", None, 0.0)
        self.assertEqual(st.next_publish(IDLE_AWAY_MS, 10.0), "Away")
        st.on_result("Away", None, 10.0)
        self.assertIsNone(st.next_publish(IDLE_AWAY_MS + 60_000, 40.0))
        self.assertEqual(st.next_publish(500, 70.0), "Available")

    def test_heartbeat_refreshes_before_expiry(self):
        st = PresenceState()
        st.on_result("Available", None, 0.0)
        self.assertIsNone(st.next_publish(0, REFRESH_S - 1))
        self.assertEqual(st.next_publish(0, REFRESH_S), "Available")

    def test_unknown_idle_counts_as_active(self):
        self.assertEqual(PresenceState.wanted(None), "Available")

    def test_scope_error_parks_account_and_flags_ui(self):
        st = PresenceState()
        st.on_result("Available",
                     "not signed in (no token for the requested scopes)", 0.0)
        self.assertEqual(st.error, "scope")
        self.assertIsNone(st.next_publish(0, SCOPE_RETRY_S - 1))
        self.assertEqual(st.next_publish(0, SCOPE_RETRY_S), "Available")
        st2 = PresenceState()
        st2.on_result("Available", "Graph 403: Forbidden", 0.0)
        self.assertEqual(st2.error, "scope")
        st2.unblock()
        self.assertEqual(st2.next_publish(0, 1.0), "Available")

    def test_transient_error_backs_off_briefly(self):
        st = PresenceState()
        st.on_result("Available", "Graph 503: busy", 0.0)
        self.assertEqual(st.error, "")
        self.assertIsNone(st.next_publish(0, 10.0))
        self.assertEqual(st.next_publish(0, presence_mod.ERROR_RETRY_S), "Available")

    def test_manual_status_expires(self):
        st = PresenceState()
        st.set_manual("Busy", until=1000.0)
        self.assertEqual(st.manual_now(999.0), "Busy")
        self.assertIsNone(st.manual_now(1000.0))
        st.set_manual("DoNotDisturb", None)  # Graph default expiry
        self.assertEqual(st.manual_now(10 ** 12), "DoNotDisturb")
        st.set_manual(None)
        self.assertIsNone(st.manual_now(0))


class _PresenceClient:
    def __init__(self, fail=None):
        self.sets, self.clears, self.fail = [], [], fail

    def set_session_presence(self, session, avail, activity, expiration):
        if self.fail:
            raise RuntimeError(self.fail)
        self.sets.append((session, avail, activity, expiration))

    def clear_session_presence(self, session):
        self.clears.append(session)


class _PresenceApp(FakeApp):
    def __init__(self, accounts, client):
        super().__init__()
        self.registry._accounts = accounts
        self._client = client

    def microsoft_client_id(self):
        return "app-client-id"

    def get_account_client(self, account):
        return self._client

    def set_account_client(self, account, client):
        pass

    def get_windows(self):
        return []


class TestPresencePublisher(unittest.TestCase):
    def _pub(self, accounts, client):
        app = _PresenceApp(accounts, client)
        sync = lambda work, done: done(self._run(work))  # noqa: E731
        return PresencePublisher(app, spawn=sync, clock=lambda: self.now)

    @staticmethod
    def _run(work):
        try:
            work()
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    def setUp(self):
        self.now = 1000.0

    def test_publishes_only_for_work_accounts_with_session_id(self):
        client = _PresenceClient()
        work, personal, google = (_acct(), _acct("ms-2", "a@outlook.com"),
                                  _acct("g-1", "a@corp.com", "google"))
        pub = self._pub([work, personal, google], client)
        for a in (work, personal, google):
            if a in pub._eligible_accounts():
                pub.publish_due(a, 0, self.now, "app-client-id")
        self.assertEqual(client.sets,
                         [("app-client-id", "Available", "Available", "PT10M")])

    def test_idle_then_quit_clears_published_session(self):
        client = _PresenceClient()
        acct = _acct()
        pub = self._pub([acct], client)
        pub.publish_due(acct, IDLE_AWAY_MS + 1, self.now, "app-client-id")
        self.assertEqual(client.sets[-1][1:3], ("Away", "Away"))
        pub.shutdown(timeout=1.0)
        self.assertEqual(client.clears, ["app-client-id"])
        pub.shutdown(timeout=1.0)  # second quit: nothing left to clear
        self.assertEqual(client.clears, ["app-client-id"])

    def test_quit_without_publish_sends_nothing_and_is_bounded(self):
        client = _PresenceClient()
        pub = self._pub([_acct()], client)
        t0 = time.monotonic()
        pub.shutdown(timeout=0.5)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(client.clears, [])

    def test_scope_failure_surfaces_error_and_stops_retrying(self):
        client = _PresenceClient(
            fail="not signed in (no token for the requested scopes)")
        acct = _acct()
        pub = self._pub([acct], client)
        pub.publish_due(acct, 0, self.now, "app-client-id")
        self.assertEqual(pub.error(acct.id), "scope")
        client.fail = None
        self.now += 60
        pub.publish_due(acct, 0, self.now, "app-client-id")
        self.assertEqual(client.sets, [])  # parked — no retry storm
        pub.state(acct.id).unblock()
        pub.publish_due(acct, 0, self.now, "app-client-id")
        self.assertEqual(len(client.sets), 1)
        pub.shutdown(timeout=0.5)

    def test_manual_round_trip(self):
        pub = self._pub([_acct()], _PresenceClient())
        pub.set_manual("ms-1", "Busy", time.time() + 3600)
        self.assertEqual(pub.manual("ms-1"), "Busy")
        pub.set_manual("ms-1", "Busy", time.time() - 1)
        self.assertIsNone(pub.manual("ms-1"))


# -- Graph request shapes --------------------------------------------------
@unittest.skipUnless(_GRAPH, "msal not installed (graph import unavailable)")
class TestPresenceAndModifiedRequests(unittest.TestCase):
    def _client(self, payload=None):
        client = GraphClient.__new__(GraphClient)
        client.urls, client.posts = [], []

        def fake_get(url, scopes):
            client.urls.append((url, list(scopes)))
            return payload or {"value": []}

        client._get = fake_get
        client._post = lambda path, body, scopes: client.posts.append(
            (path, body, list(scopes))) or {}
        client._me_id = lambda: "me"
        return client

    def test_session_and_preferred_presence_bodies(self):
        c = self._client()
        c.set_session_presence("app-id", "Away", "Away", "PT10M")
        c.clear_session_presence("app-id")
        c.set_preferred_presence("Offline", "PT60M")
        c.set_preferred_presence("DoNotDisturb")
        c.clear_preferred_presence()
        paths = [p[0] for p in c.posts]
        self.assertEqual(paths, [
            "/me/presence/setPresence", "/me/presence/clearPresence",
            "/me/presence/setUserPreferredPresence",
            "/me/presence/setUserPreferredPresence",
            "/me/presence/clearUserPreferredPresence"])
        self.assertEqual(c.posts[0][1], {
            "sessionId": "app-id", "availability": "Away", "activity": "Away",
            "expirationDuration": "PT10M"})
        self.assertEqual(c.posts[1][1], {"sessionId": "app-id"})
        self.assertEqual(c.posts[2][1], {"availability": "Offline",
                                         "activity": "OffWork",
                                         "expirationDuration": "PT60M"})
        self.assertNotIn("expirationDuration", c.posts[3][1])
        self.assertIsNone(c.posts[4][1])
        for _path, _body, scopes in c.posts:
            self.assertEqual(scopes, ["Presence.ReadWrite"])

    def test_modified_since_url_encoding(self):
        url = modified_since_url("19:abc@thread.v2",
                                 "2026-10-16T11:30:00.1234567+02:00", 50)
        self.assertEqual(
            url,
            "/chats/19:abc@thread.v2/messages?$top=50"
            "&$orderby=lastModifiedDateTime%20desc"
            "&$filter=lastModifiedDateTime%20gt%202026-10-16T09:30:00.123Z")
        self.assertNotIn(" ", url)
        self.assertNotIn("+", url)
        self.assertNotIn("'", url)  # DateTimeOffset literals are unquoted
        self.assertEqual(graph_utc("2026-10-16T09:30:00Z"), "2026-10-16T09:30:00.000Z")
        self.assertEqual(graph_utc("garbage"), "")

    def test_modified_since_rows_and_watermark(self):
        payload = {"value": [
            {"id": "m1", "messageType": "message",
             "createdDateTime": "2026-10-01T09:00:00Z",
             "lastModifiedDateTime": "2026-10-16T10:00:05.5Z",
             "from": {"user": {"id": "me", "displayName": "Me"}},
             "body": {"contentType": "text", "content": "old message"},
             "reactions": [
                 {"reactionType": "like", "createdDateTime": "2026-10-16T10:00:05Z",
                  "user": {"user": {"id": "u2", "displayName": "Bo"}}},
                 {"reactionType": "like", "createdDateTime": "2026-10-16T09:00:00Z",
                  "user": {"user": {"id": "me"}}}]},
            {"id": "m0", "messageType": "message",
             "createdDateTime": "2026-09-01T09:00:00Z",
             "lastModifiedDateTime": "2026-10-16T10:00:01Z",
             "deletedDateTime": "2026-10-16T10:00:01Z",
             "from": {"user": {"id": "u2", "displayName": "Bo"}},
             "body": {"contentType": "text", "content": ""}},
        ]}
        c = self._client(payload)
        rows, newest = c.chat_messages_modified_since("c1", "2026-10-16T10:00:00Z")
        self.assertEqual(newest, "2026-10-16T10:00:05.5Z")
        self.assertEqual(c.urls[0][1], ["Chat.ReadWrite"])
        by = {r["id"]: r for r in rows}
        self.assertTrue(by["m0"]["deleted"])
        like = by["m1"]["reactions"][0]
        self.assertEqual(like["count"], 2)
        self.assertTrue(like["mine"])
        self.assertEqual(like["reactors"], [
            {"id": "u2", "name": "Bo", "at": "2026-10-16T10:00:05Z"}])


# -- reaction notifications -------------------------------------------------
def _row(mid, mine=True, reactors=(), text="my message"):
    return {"id": mid, "text": text, "is_mine": mine, "reactions": [
        {"emoji": "👍", "count": len(reactors), "mine": False,
         "users": [r["name"] for r in reactors], "reactors": list(reactors)}]}


_BO = {"id": "u2", "name": "Bo", "at": "2026-10-16T10:05:00Z"}
_CY_OLD = {"id": "u3", "name": "Cy", "at": "2026-10-10T08:00:00Z"}


class TestNewReactionsOnMine(unittest.TestCase):
    def test_only_mine_new_and_once(self):
        seen = set()
        rows = [_row("m1", reactors=[_BO, _CY_OLD]),
                _row("m2", mine=False, reactors=[_BO])]
        got = new_reactions_on_mine(rows, "2026-10-16T10:00:00Z", seen)
        self.assertEqual([(r["id"], e, w["name"]) for r, e, w in got],
                         [("m1", "👍", "Bo")])  # Cy predates the watermark
        self.assertEqual(new_reactions_on_mine(rows, "2026-10-16T10:00:00Z", seen), [])


class _ReactApp(FakeApp):
    def __init__(self, settings):
        super().__init__(settings=FakeSettings(settings))
        self.cache = MemoryCache()
        self.windows = []

    def get_windows(self):
        return list(self.windows)


_NOTIFY = {"notifications-enabled": True, "notify-respect-system-dnd": False,
           "quiet-hours-enabled": False, "notify-level": "all"}


class TestReactionNotifications(unittest.TestCase):
    def setUp(self):
        self.app = _ReactApp(dict(_NOTIFY))
        self.nm = NotificationManager(self.app)
        self.acct = _acct()
        self.chat = {"id": "c1", "name": "Ann Peak", "last_at": "2026-10-16T10:00:00Z"}

    def _sweep(self, rows, newest="2026-10-16T10:06:00Z"):
        jobs = [(self.chat, self.nm._reaction_marks.get(self.acct.id, {}).get(
            "c1") or "2026-10-16T10:00:00Z",
            "c1" not in self.nm._reaction_marks.get(self.acct.id, {}))]
        self.nm._on_reactions(self.acct, jobs, {"c1": (rows, newest)}, None)

    def test_baseline_silent_then_once_per_reaction(self):
        self._sweep([_row("m1", reactors=[_BO])])     # first sweep = baseline
        self.assertEqual(self.app.sent, [])
        ann = {"id": "u4", "name": "Ann", "at": "2026-10-16T10:07:00Z"}
        rows = [_row("m1", reactors=[_BO, ann])]
        self._sweep(rows, "2026-10-16T10:07:00Z")
        self.assertEqual(len(self.app.sent), 1)
        nid, note = self.app.sent[0]
        self.assertEqual(nid, "react-ms-1-c1-m1")
        self._sweep(copy.deepcopy(rows), "2026-10-16T10:07:00Z")  # same again
        self.assertEqual(len(self.app.sent), 1)
        self.assertEqual(self.nm._reaction_marks["ms-1"]["c1"],
                         "2026-10-16T10:07:00Z")

    def test_no_notification_for_others_messages_or_when_muted(self):
        self._sweep([])  # baseline
        self._sweep([_row("m9", mine=False,
                          reactors=[{"id": "u2", "name": "Bo",
                                     "at": "2026-10-16T10:09:00Z"}])])
        self.assertEqual(self.app.sent, [])
        self.acct.muted_sources = [{"kind": "chat", "id": "c1"}]
        self._sweep([_row("m1", reactors=[{"id": "u2", "name": "Bo",
                                           "at": "2026-10-16T10:09:00Z"}])])
        self.assertEqual(self.app.sent, [])

    def test_notify_level_priority_suppresses(self):
        self.app.settings.set_string("notify-level", "priority")
        self._sweep([])
        self._sweep([_row("m1", reactors=[{"id": "u2", "name": "Bo",
                                           "at": "2026-10-16T10:09:00Z"}])])
        self.assertEqual(self.app.sent, [])

    def test_rejected_filter_disables_sweep(self):
        self.nm._on_reactions(self.acct, [], {"unsupported": True}, None)
        self.assertIn("ms-1", self.nm._reaction_off)
        called = []
        self.nm._spawn = lambda *a: called.append(a)
        self.nm._poll_reactions(self.acct, [self.chat])
        self.assertEqual(called, [])


# -- ChatView: in-place patch from the modified-since poll ----------------
if gi_setup.AVAILABLE:
    from gi.repository import Gtk

    from test_chat_sweep import FakeChatClient, _ChatSweepBase, _msg, _pump

    class _ModClient(FakeChatClient):
        def __init__(self):
            super().__init__()
            self.modified = {}
            self.mod_calls = []
            self.reject = False

        def chat_messages_modified_since(self, chat_id, since, *, limit=50):
            self.mod_calls.append((chat_id, since))
            if self.reject:
                raise RuntimeError("Graph 400: Invalid filter clause")
            rows = copy.deepcopy(self.modified.get(chat_id, []))
            newest = max((r.get("modified", "") for r in rows), default="")
            return rows, newest

    @unittest.skipUnless(gi_setup.AVAILABLE, "GTK/Adw typelibs unavailable")
    class TestChatModifiedPatch(_ChatSweepBase):
        def setUp(self):
            super().setUp()
            self.client = _ModClient()
            self.app.set_account_client(self.account, self.client)
            self.client.chats_page1 = [{"id": "c1", "name": "Ann", "kind": "oneOnOne",
                                        "preview": "", "last_at": "2026-08-20T19:00:00Z",
                                        "unread": False, "from_me": False,
                                        "member_ids": [], "member_count": 0}]
            # m1 is "older history" (paged in), m2..m4 the newest page.
            self.client.pages["c1"] = [
                _msg(f"m{i}", f"text {i}", modified=f"2026-08-20T1{i}:00:00Z")
                for i in range(1, 5)]
            self._reload_chats()
            self.view.open_chat("c1")
            _pump()

        def test_seeds_watermark_and_patches_bubble_in_place(self):
            self.assertEqual(self.view._mod_marks["c1"], "2026-08-20T14:00:00Z")
            untouched = self.view._bubble_widgets["m3"]
            old = self.view._bubble_widgets["m1"]
            patched = _msg("m1", "text 1 (edited)", edited=True,
                           modified="2026-08-20T20:00:00Z",
                           reactions=[{"emoji": "👍", "count": 1, "mine": False,
                                       "users": ["Bo"]}])
            self.client.modified["c1"] = [patched]
            self.view._mod_polled_at = 0.0
            self.view._kick_modified("c1")
            _pump()
            self.assertEqual(self.client.mod_calls, [("c1", "2026-08-20T14:00:00Z")])
            new = self.view._bubble_widgets["m1"]
            self.assertIsNot(new, old)                         # swapped …
            self.assertIs(self.view._bubble_widgets["m3"], untouched)  # … alone
            self.assertIs(new.get_parent(), self.view._thread)
            first = self.view._thread.get_first_child()
            while first is not None and first is not new and \
                    first not in self.view._bubble_widgets.values():
                first = first.get_next_sibling()
            self.assertIs(first, new)  # still at the top, not moved to the end
            self.assertEqual(self.view._mod_marks["c1"], "2026-08-20T20:00:00Z")
            cached = {m["id"]: m for m in self.view._cached_messages("c1")}
            self.assertEqual(cached["m1"]["text"], "text 1 (edited)")
            # The next page poll sees the same state: no full rebuild.
            sig = self.view._thread_sig
            self.view._apply_modified("c1", [copy.deepcopy(patched)])
            self.assertEqual(self.view._thread_sig, sig)

        def test_delete_becomes_tombstone_in_place(self):
            self.client.modified["c1"] = [
                _msg("m2", "", deleted=True, modified="2026-08-20T21:00:00Z")]
            self.view._mod_polled_at = 0.0
            self.view._kick_modified("c1")
            _pump()
            self.assertIn("m2", self.view._bubble_widgets)
            labels = [w.get_label() for w in _iter(self.view._bubble_widgets["m2"])
                      if isinstance(w, Gtk.Label)]
            self.assertNotIn("text 2", labels)

        def test_rejected_filter_falls_back_silently(self):
            self.client.reject = True
            self.view._mod_polled_at = 0.0
            self.view._kick_modified("c1")
            _pump()
            self.assertTrue(self.view._mod_unsupported)
            self.assertEqual(self.window.toasts, [])
            self.view._mod_polled_at = 0.0
            self.view._kick_modified("c1")
            _pump()
            self.assertEqual(len(self.client.mod_calls), 1)  # never retried

        def test_throttled(self):
            self.view._mod_polled_at = 0.0
            self.view._kick_modified("c1")
            _pump()
            self.view._kick_modified("c1")  # within _MOD_POLL_SECONDS
            _pump()
            self.assertEqual(len(self.client.mod_calls), 1)

        def test_status_button_reads_own_presence(self):
            self.client.get_my_presence = lambda: {"availability": "Busy",
                                                   "activity": "InACall"}
            self.view._refresh_own_presence()
            _pump()
            self.assertEqual(self.view._my_presence, "Busy")
            self.assertIsNotNone(self.view._me_avatar._presence_dot)

        def test_status_scope_error_shows_resign(self):
            def fail(_a, _e):
                raise RuntimeError("not signed in (no token for the requested scopes)")
            self.client.set_preferred_presence = fail
            self.view._set_my_status("Busy")
            _pump()
            self.assertTrue(self.view._me_err.get_visible())

    def _iter(widget):
        yield widget
        child = widget.get_first_child()
        while child is not None:
            yield from _iter(child)
            child = child.get_next_sibling()


if __name__ == "__main__":
    unittest.main()
