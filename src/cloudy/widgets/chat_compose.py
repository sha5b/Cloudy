# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""New-chat composer for the Chat surface.

A **non-modal window** (``editor_window.EditorWindow``), matching the Mail/Event
windows. The To field is the mail composer's ``RecipientEntry`` (saved contacts,
people you work with, live directory search), and accepts **several**
recipients (comma/semicolon separated) to start a group chat — with an optional
group name. ``create_fn(recipients, topic, text)`` starts the chat off-thread
and returns the new chat id; the window closes on success and calls
``on_created(chat_id)``.
"""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Gtk

from ..core.contacts import recipient_addresses
from .editor_window import EditorWindow
from .recipient_entry import RecipientEntry, RecipientSource
from .source_nav import friendly_error, run_async


class ChatComposeWindow(EditorWindow):
    def __init__(self, window, account, *, create_fn, on_created=None, body="",
                 to: str = ""):
        super().__init__(window, title=_("New Chat"), primary_label=_("Start Chat"))
        self._window = window
        self._account = account
        self._create_fn = create_fn
        self._on_created = on_created
        self._initial_body = body

        self._recipients = RecipientSource(window.get_application(), account)
        self._to = RecipientEntry(
            self._recipients,
            placeholder_text=_("Names or emails — separate with commas"))
        self._to.on_error = self.toast
        if to:
            self._to.set_text(to)
        self._topic = Gtk.Entry(
            placeholder_text=_("Group name (optional, for 3+ people)"),
            hexpand=True)

        self._body = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                  top_margin=10, bottom_margin=10,
                                  left_margin=12, right_margin=12)
        if self._initial_body:
            self._body.get_buffer().set_text(self._initial_body)
        body_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True,
                                         hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         child=self._body)
        body_scroll.add_css_class("card")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        box.append(self._field(_("To"), self._to))
        box.append(self._field(_("Name"), self._topic))
        box.append(body_scroll)
        self.set_body(box)

        self._load_contacts()
        self.connect("map", lambda *_a: (self._body if to else self._to).grab_focus())

    @staticmethod
    def _field(label: str, widget: Gtk.Widget) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl = Gtk.Label(label=label, xalign=1, width_chars=7)
        lbl.add_css_class("dim-label")
        box.append(lbl)
        box.append(widget)
        return box

    def _load_contacts(self) -> None:
        self._recipients.load()

    # -- create -----------------------------------------------------------
    def on_primary(self) -> None:
        # De-duplicate while preserving order (a group chat with the same person
        # twice is rejected by Graph).
        recipients = recipient_addresses(self._to.get_text())
        if not recipients:
            self.toast(_("Pick someone to chat with."))
            return
        # A bare name typed without picking a suggestion isn't an address —
        # Graph would bind users('Ann') and fail with an opaque 404.
        bad = [r for r in recipients if "@" not in r]
        if bad:
            self.toast(_("“%s” isn't an email address — pick a suggestion or "
                         "type the full address.") % bad[0])
            return
        buf = self._body.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        if not text:
            self.toast(_("Write a message to start the chat."))
            return
        topic = self._topic.get_text().strip()
        self.primary_btn.set_sensitive(False)
        self.toast(_("Starting…"))
        create_fn = self._create_fn
        run_async(lambda: create_fn(recipients, topic, text),
                  self._on_created_result)

    def _on_created_result(self, chat_id, error) -> bool:
        if error:
            self.primary_btn.set_sensitive(True)
            self.toast(_("Couldn't start chat: %s") % friendly_error(error))
            return False
        self._window.add_toast(_("Chat started."))
        if self._on_created is not None:
            self._on_created(chat_id)
        self.close()
        return False
