# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Publish the user's own Teams presence while Cloudy runs.

Without this a user who only runs Cloudy decays to Away → Offline for
everyone else, because Teams only counts *publishing* clients. Graph lets a
delegated app own a **presence session** (``setPresence`` keyed by
``sessionId`` = the app's Azure client id) that Teams aggregates with the
user's other clients:

* **Available** while the user is active, **Away** after ``IDLE_AWAY_MS`` of
  desktop idle (GNOME ``org.gnome.Mutter.IdleMonitor.GetIdletime``, read
  asynchronously over the session bus). Without the idle monitor (non-GNOME,
  sandbox without the talk-name) it degrades to "time since a Cloudy window
  was last focused".
* The session is re-posted with ``expirationDuration=EXPIRATION`` every
  ``REFRESH_S`` (well before it lapses) and immediately on a state change.
* ``shutdown()`` posts ``clearPresence`` for every published session, bounded
  by a short timeout so quitting never hangs on the network.

A missing ``Presence.ReadWrite`` grant (account signed in before the scope
existed, or a tenant that blocks it) parks that account for
``SCOPE_RETRY_S`` and records ``error`` for the Chat view's status menu to
offer "Re-sign in" — never a toast, never a retry storm.

The manual status picker (``setUserPreferredPresence``) lives in the Chat
view; it reports the choice here (``set_manual``) so the menu can show it and
its local expiry. Graph enforces the real expiry; the heartbeat keeps running
under a manual status (preferred presence overrides the session, and the
session must still be alive when the manual status ends).

Work/school Microsoft accounts only — personal Microsoft accounts and Google
have no Teams presence.
"""

from __future__ import annotations

import threading
import time

from gi.repository import Gio, GLib

TICK_S = 30                   # idle sampling cadence
REFRESH_S = 240               # re-post the session this often (4 min) …
EXPIRATION = "PT10M"          # … with a 10 min lifetime: one missed beat is fine
IDLE_AWAY_MS = 5 * 60 * 1000  # Away after 5 min without input
SCOPE_RETRY_S = 1800          # a scope-less account is retried every 30 min
ERROR_RETRY_S = 60            # back-off after a transient failure
SHUTDOWN_TIMEOUT_S = 2.0      # clearPresence budget on quit

_ACTIVITY = {"Available": "Available", "Away": "Away"}


def _is_scope_error(error: str | None) -> bool:
    # Imported lazily: source_nav pulls in GTK, this module must stay importable
    # (and unit-testable) without a display.
    if not error:
        return False
    try:
        from ..widgets.source_nav import is_scope_error
    except Exception:  # noqa: BLE001 - fall back to the token-provider message
        return "requested scopes" in error
    return is_scope_error(error)


def _is_forbidden(error: str | None) -> bool:
    """Graph 401/403 on a presence write = the grant is missing/blocked."""
    return bool(error) and (error.startswith("Graph 403")
                            or error.startswith("Graph 401"))


class PresenceState:
    """Pure per-account state machine (no GLib, no network) — the publisher
    feeds it idle samples and request outcomes, and asks what to send."""

    def __init__(self):
        self.published: str | None = None   # availability last accepted by Graph
        self.published_at = 0.0             # monotonic time of that publish
        self.blocked_until = 0.0            # don't publish before this
        self.error = ""                     # "scope" | "" (for the UI)
        self.inflight = False
        self.manual: str | None = None      # manual availability, if any
        self.manual_until: float | None = None  # wall-clock expiry (None = Graph default)

    @staticmethod
    def wanted(idle_ms) -> str:
        if idle_ms is not None and idle_ms >= IDLE_AWAY_MS:
            return "Away"
        return "Available"

    def next_publish(self, idle_ms, now: float) -> str | None:
        """The availability to post now, or None (nothing due)."""
        if self.inflight or now < self.blocked_until:
            return None
        want = self.wanted(idle_ms)
        if want != self.published:
            return want
        if now - self.published_at >= REFRESH_S:
            return want  # heartbeat before the session expires
        return None

    def on_result(self, availability: str, error: str | None, now: float) -> None:
        self.inflight = False
        if not error:
            self.published = availability
            self.published_at = now
            self.error = ""
            return
        if _is_scope_error(error) or _is_forbidden(error):
            self.error = "scope"
            self.blocked_until = now + SCOPE_RETRY_S
        else:
            self.blocked_until = now + ERROR_RETRY_S
        # Unknown server state after a failure: re-post on the next due tick.
        self.published = None

    def unblock(self) -> None:
        """Retry right away (e.g. after the user re-signed in)."""
        self.blocked_until = 0.0
        self.error = ""

    def set_manual(self, availability: str | None,
                   until: float | None = None) -> None:
        self.manual = availability or None
        self.manual_until = until if availability else None

    def manual_now(self, wall_now: float) -> str | None:
        """The manual status still in force at ``wall_now`` (local view of the
        server-side expiry), else None."""
        if self.manual and self.manual_until is not None and wall_now >= self.manual_until:
            self.manual = None
            self.manual_until = None
        return self.manual

    def needs_clear(self) -> bool:
        return self.published is not None


class PresencePublisher:
    """Owns the heartbeat timer, the idle sampling and one PresenceState per
    eligible account. Started from ``Application.do_activate`` next to the
    notifier, stopped (with a bounded clearPresence) from ``do_shutdown``."""

    def __init__(self, app, *, spawn=None, clock=time.monotonic):
        self._app = app
        self._states: dict[str, PresenceState] = {}
        self._timer = None
        self._idle_ms = None          # last Mutter sample (None = unknown)
        self._idle_supported = True   # flips False on the first D-Bus failure
        self._last_focus = clock()
        self._clock = clock
        self._spawn = spawn or self._thread_spawn

    # -- public API ------------------------------------------------------
    def start(self) -> None:
        if self._timer is not None:
            return
        self._timer = GLib.timeout_add_seconds(TICK_S, self._tick)
        # First publish soon after launch (don't wait a whole tick).
        GLib.timeout_add_seconds(3, self._first_tick)

    def stop(self) -> None:
        if self._timer is not None:
            GLib.source_remove(self._timer)
            self._timer = None

    def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT_S) -> None:
        """Stop the heartbeat and clear every published session, waiting at
        most ``timeout`` seconds in total (daemon threads: an unfinished
        request dies with the process; the session then lapses on its own
        within EXPIRATION)."""
        self.stop()
        session = self._session_id()
        if not session:
            return
        threads = []
        for account in self._eligible_accounts():
            state = self._states.get(account.id)
            if state is None or not state.needs_clear():
                continue
            state.published = None
            client = self._client(account)
            if client is None or not hasattr(client, "clear_session_presence"):
                continue
            t = threading.Thread(target=self._quiet,
                                 args=(client.clear_session_presence, session),
                                 daemon=True)
            t.start()
            threads.append(t)
        deadline = time.monotonic() + max(0.0, timeout)
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))

    def state(self, account_id: str) -> PresenceState:
        return self._states.setdefault(account_id, PresenceState())

    def error(self, account_id: str) -> str:
        st = self._states.get(account_id)
        return st.error if st is not None else ""

    def set_manual(self, account_id: str, availability: str | None,
                   until: float | None = None) -> None:
        self.state(account_id).set_manual(availability, until)

    def manual(self, account_id: str) -> str | None:
        st = self._states.get(account_id)
        return st.manual_now(time.time()) if st is not None else None

    def retry(self, account_id: str) -> None:
        """Clear a parked account (after re-sign-in) and publish now."""
        self.state(account_id).unblock()
        self._tick()

    # -- internals -------------------------------------------------------
    @staticmethod
    def _quiet(fn, *args) -> None:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - best-effort on quit
            pass

    def _session_id(self) -> str:
        try:
            return self._app.microsoft_client_id() or ""
        except Exception:  # noqa: BLE001
            return ""

    def _eligible_accounts(self):
        try:
            accounts = self._app.registry.accounts()
        except Exception:  # noqa: BLE001
            return []
        out = []
        for a in accounts:
            if (getattr(a, "provider", "") != "microsoft"
                    or not getattr(a, "signed_in", False)
                    or getattr(a, "is_personal", False)):
                continue
            engine = getattr(self._app, "engine", None)
            if engine is not None:
                try:
                    if (engine.get(a.module_id) is not None
                            and not engine.is_enabled(a.module_id)):
                        continue
                except Exception:  # noqa: BLE001
                    pass
            out.append(a)
        return out

    def _client(self, account):
        try:
            from ..widgets.clients import build_account_client

            return build_account_client(self._app, account)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _thread_spawn(work, on_done) -> None:
        def run():
            try:
                work()
                err = None
            except Exception as exc:  # noqa: BLE001 - reported to the state machine
                err = str(exc)
            GLib.idle_add(lambda: on_done(err) and False)

        threading.Thread(target=run, daemon=True).start()

    def _first_tick(self) -> bool:
        self._tick()
        return False

    def _focus_idle_ms(self) -> int:
        """Fallback idle measure: time since a Cloudy window was focused."""
        now = self._clock()
        try:
            if any(w.is_active() for w in self._app.get_windows()):
                self._last_focus = now
        except Exception:  # noqa: BLE001
            self._last_focus = now
        return int((now - self._last_focus) * 1000)

    def _sample_idle(self) -> None:
        """Ask Mutter for the idle time (async; the answer is used next tick).
        The first failure (no GNOME, sandbox without the talk-name) switches
        to the focus fallback for the rest of the session."""
        if not self._idle_supported:
            return
        conn = None
        try:
            conn = self._app.get_dbus_connection()
        except Exception:  # noqa: BLE001
            conn = None
        if conn is None:
            self._idle_supported = False
            return

        def done(source, result):
            try:
                reply = source.call_finish(result)
                self._idle_ms = int(reply.unpack()[0])
            except Exception:  # noqa: BLE001 - degrade, never crash
                self._idle_supported = False
                self._idle_ms = None

        try:
            conn.call("org.gnome.Mutter.IdleMonitor",
                      "/org/gnome/Mutter/IdleMonitor/Core",
                      "org.gnome.Mutter.IdleMonitor", "GetIdletime",
                      None, GLib.VariantType.new("(t)"),
                      Gio.DBusCallFlags.NO_AUTO_START, 2000, None, done)
        except Exception:  # noqa: BLE001
            self._idle_supported = False

    def current_idle_ms(self):
        if self._idle_supported and self._idle_ms is not None:
            return self._idle_ms
        return self._focus_idle_ms()

    def _tick(self) -> bool:
        self._sample_idle()
        session = self._session_id()
        if not session:
            return True
        idle = self.current_idle_ms()
        now = self._clock()
        for account in self._eligible_accounts():
            self.publish_due(account, idle, now, session)
        return True  # keep the timer

    def publish_due(self, account, idle_ms, now, session) -> None:
        state = self.state(account.id)
        avail = state.next_publish(idle_ms, now)
        if avail is None:
            return
        client = self._client(account)
        if client is None or not hasattr(client, "set_session_presence"):
            return
        state.inflight = True

        def work():
            client.set_session_presence(session, avail, _ACTIVITY[avail], EXPIRATION)

        def done(err):
            state.on_result(avail, err, self._clock())
            return False

        self._spawn(work, done)
