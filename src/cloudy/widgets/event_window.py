# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Standalone event-detail window.

Opening an event (from the Calendar grid, the agenda list, or the Dashboard)
presents this **non-modal** window — the project convention for read/act
surfaces — rather than swapping an inline pane. It fetches the event off-thread,
shows the detail (time, repeat, location, organizer, show-as/private/reminder,
categories, attachments, the attendee response tracker, body) with Join/Open,
RSVP (message / silent / whole series / propose a new time), and Edit /
Delete-or-Cancel-meeting / Forward actions in the header.

**Edit happens inline**: the ✏️ button swaps the detail pane for the shared
``event_compose.EventForm`` with Save/Cancel in the header, then calls
``client.update_event`` off-thread. For an occurrence of a recurring series
the Edit and Delete actions ask Outlook's question — *this event* or *the
whole series* (the series is edited through its master, loaded first).
``on_changed`` is invoked after a successful RSVP, edit, delete or cancel so
the opener can refresh.
"""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Adw, Gtk

from .event_time import local_to_utc_iso
from .format import esc
from .metrics import WIN_READ
from .source_nav import friendly_error, invalidate_cached, run_async


class EventDetailWindow(Adw.Window):
    __gtype_name__ = "CloudyEventDetailWindow"

    def __init__(self, window, account, event_id: str, *, on_changed=None):
        # NOT transient_for: an independent toplevel gets minimize/maximize
        # (GNOME hides those on transient "dialog" windows).
        super().__init__(modal=False, default_width=WIN_READ[0],
                         default_height=WIN_READ[1], title=_("Event"))
        self._window = window
        self._account = account
        self._eid = event_id
        self._on_changed = on_changed
        self._event: dict = {}
        self._editing = False
        self._form = None          # the EventForm while editing
        self._edit_target = ""     # id the Save PATCHes (occurrence or series)

        self._content = Adw.Bin(vexpand=True)
        self._content.set_child(self._spinner())

        # -- detail-mode header buttons --
        self._delete_btn = Gtk.Button(
            icon_name="user-trash-symbolic", tooltip_text=_("Delete event"),
            sensitive=False)
        self._delete_btn.connect("clicked", self._on_delete_clicked)
        self._edit_btn = Gtk.Button(
            icon_name="document-edit-symbolic", tooltip_text=_("Edit event"),
            sensitive=False)
        self._edit_btn.connect("clicked", self._on_edit_clicked)
        self._forward_btn = Gtk.MenuButton(
            icon_name="mail-forward-symbolic", tooltip_text=_("Forward invitation"),
            visible=False)
        self._forward_btn.set_popover(self._forward_popover())
        # -- edit-mode header buttons --
        self._cancel_btn = Gtk.Button(label=_("Cancel"))
        self._cancel_btn.connect("clicked", lambda _b: self._exit_edit())
        self._save_btn = Gtk.Button(label=_("Save"))
        self._save_btn.add_css_class("suggested-action")
        self._save_btn.connect("clicked", self._on_save_clicked)

        header = Adw.HeaderBar()
        header.set_decoration_layout(":minimize,maximize,close")
        header.pack_start(self._cancel_btn)
        header.pack_end(self._delete_btn)
        header.pack_end(self._edit_btn)
        header.pack_end(self._forward_btn)
        header.pack_end(self._save_btn)
        self._header = header
        self._set_mode(editing=False)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(self._content)
        # Feedback belongs on THIS window: the main window may be hidden
        # (background mode) or behind it.
        self._toasts = Adw.ToastOverlay(child=toolbar)
        self.set_content(self._toasts)
        # Like EditorWindow: keep the app alive while an inline edit is open
        # (closing the main window with background mode off killed it).
        app = window.get_application() if hasattr(window, "get_application") else None
        if app is not None:
            self.set_application(app)

        # Escape closes the detail view; while editing inline it's ignored
        # (there's no unsaved-changes guard on the inline form).
        esc_keys = Gtk.ShortcutController()
        esc_keys.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("Escape"),
            action=Gtk.CallbackAction.new(self._on_escape)))
        self.add_controller(esc_keys)

        self._load()

    def _on_escape(self, *_args) -> bool:
        if self._editing:
            return False
        self.close()
        return True

    def _toast(self, message: str) -> None:
        self._toasts.add_toast(Adw.Toast(title=message, use_markup=False))

    def _client(self):
        from .clients import build_account_client

        return build_account_client(self._window.get_application(), self._account)

    # -- load -------------------------------------------------------------
    def _load(self) -> None:
        eid = self._eid
        run_async(lambda: self._client().get_event(eid), self._on_loaded)

    def _on_loaded(self, event, error) -> bool:
        if error:
            # A vanished event is almost always a declined invitation: Outlook
            # removes declined meetings from the calendar server-side (unless
            # "Save declined events" is on in Outlook settings). Explain that
            # instead of dumping the raw Graph JSON on the user.
            if "ErrorItemNotFound" in str(error):
                self._content.set_child(Adw.StatusPage(
                    icon_name="dialog-error-symbolic",
                    title=_("This event is no longer on your calendar"),
                    description=esc(_(
                        "It may have been canceled — or declined: Outlook "
                        "removes declined invitations from your calendar. To "
                        "keep them (shown as “Declined”), turn on “Save "
                        "declined events” in Outlook’s calendar settings."))))
                return False
            self._content.set_child(Adw.StatusPage(
                icon_name="dialog-error-symbolic",
                title=_("Couldn't open event"),
                description=esc(friendly_error(error))))
            return False
        self._event = event
        if event.get("subject"):
            self.set_title(event["subject"])
        self._render_detail()
        editable = not str(self._eid).startswith("group:")
        self._delete_btn.set_sensitive(editable)
        self._edit_btn.set_sensitive(editable)
        self._delete_btn.set_tooltip_text(
            _("Cancel meeting") if self._can_cancel() else _("Delete event"))
        self._forward_btn.set_visible(bool(event.get("can_forward"))
                                      and not event.get("cancelled"))
        return False

    def _render_detail(self) -> None:
        from .event_view import build_event_content

        self._set_mode(editing=False)
        self._content.set_child(build_event_content(
            self._event, on_rsvp=self._on_rsvp,
            on_attachment=self._open_attachment,
            on_remove=self._do_delete))

    def _set_mode(self, *, editing: bool) -> None:
        """Swap the header between detail (Edit/Delete) and edit (Cancel/Save)."""
        self._editing = editing
        self._edit_btn.set_visible(not editing)
        self._delete_btn.set_visible(not editing)
        if editing:
            self._forward_btn.set_visible(False)
        self._cancel_btn.set_visible(editing)
        self._save_btn.set_visible(editing)
        self.set_title(_("Edit Event") if editing
                       else (self._event.get("subject") or _("Event")))

    def _is_occurrence(self) -> bool:
        ev = self._event
        return bool(ev.get("series_id")) and not ev.get("series_master") \
            and ev.get("series_id") != self._eid

    def _can_cancel(self) -> bool:
        return bool(self._event.get("can_cancel")) and not self._event.get("cancelled")

    # -- edit -------------------------------------------------------------
    def _on_edit_clicked(self, _btn) -> None:
        if not self._is_occurrence():
            mode = "series" if self._event.get("series_master") else "edit"
            self._enter_edit(self._event, self._eid, mode)
            return
        self._ask_scope(_("Edit Recurring Event"),
                        _("Change just this occurrence, or every event in the series?"),
                        _("This Event"), _("Whole Series"),
                        self._edit_scope_chosen)

    def _ask_scope(self, heading, body, one_label, all_label, on_choice) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("one", one_label)
        dialog.add_response("all", all_label)
        dialog.set_default_response("one")
        dialog.connect("response", lambda _d, r: on_choice(r)
                       if r in ("one", "all") else None)
        dialog.present(self)

    def _edit_scope_chosen(self, choice: str) -> None:
        if choice == "one":
            self._enter_edit(self._event, self._eid, "edit")
            return
        series_id = self._event.get("series_id", "")
        self._content.set_child(self._spinner())
        run_async(lambda: self._client().get_event(series_id),
                  lambda master, err: self._on_master_loaded(series_id, master, err))

    def _on_master_loaded(self, series_id, master, error) -> bool:
        if error or not master:
            self._toast(_("Couldn't open the series: %s") % friendly_error(error))
            self._render_detail()
            return False
        self._enter_edit(master, series_id, "series")
        return False

    def _enter_edit(self, event: dict, target: str, mode: str) -> None:
        from .event_compose import EventForm

        ms = self._account.provider == "microsoft"
        schedule_fn = None
        if ms and not self._account.is_personal:
            def schedule_fn(emails, start, end, interval):
                return self._client().get_schedule(emails, start, end, interval)
        self._edit_target = target
        self._form = EventForm(
            provider=self._account.provider, initial=event, mode=mode,
            schedule_fn=schedule_fn, self_email=self._account.display_name)
        self._set_mode(editing=True)
        if mode == "series":
            self.set_title(_("Edit Series"))
        self._content.set_child(Gtk.ScrolledWindow(
            vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=self._form))

    def _exit_edit(self) -> None:
        self._form = None
        self._edit_target = ""
        self._render_detail()

    def _on_save_clicked(self, _btn) -> None:
        form = self._form
        if form is None:  # form already torn down (save landed, reload in flight)
            return
        fields = form.collect()
        if isinstance(fields, str):
            self._toast(fields)
            return
        if getattr(form, "dropped_inline_images", False):
            self._toast(_("Inline images can't go into an event description — "
                          "attach them instead."))
        removed = form.removed_attachments()
        target = self._edit_target or self._eid
        fields.pop("calendar_id", None)  # moving between calendars isn't offered
        self._save_btn.set_sensitive(False)
        self._toast(_("Saving…"))

        def work():
            client = self._client()
            result = client.update_event(target, **fields)
            for att_id in removed:
                client.delete_event_attachment(target, att_id)
            return result

        run_async(work, self._on_saved)

    def _on_saved(self, _result, error) -> bool:
        self._save_btn.set_sensitive(True)
        if error:
            self._toast(_("Couldn't save event: %s") % friendly_error(error))
            return False
        self._toast(_("Event saved."))
        self._changed()
        self._form = None
        # Leave edit mode NOW: with Save still showing until the reload lands,
        # a second click hit the emptied form (KeyError), repeatably so if the
        # reload failed.
        self._set_mode(editing=False)
        self._load()  # reloads detail
        return False

    # -- actions ----------------------------------------------------------
    def _on_rsvp(self, action: str, *, comment: str = "", send: bool = True,
                 series: bool = False, proposed=None) -> None:
        self._toast(_("Sending response…"))
        target = self._event.get("series_id") if series else self._eid
        target = target or self._eid
        extra = {}
        if proposed is not None:
            extra = {"proposed_start_iso": local_to_utc_iso(proposed[0], all_day=False),
                     "proposed_end_iso": local_to_utc_iso(proposed[1], all_day=False)}

        def work():
            self._client().respond_event(target, action, comment, send, **extra)

        run_async(work, self._rsvp_done)

    def _rsvp_done(self, _result, error) -> bool:
        if error:
            self._toast(_("Couldn't send response: %s") % friendly_error(error))
            return False
        self._toast(_("Response sent."))
        # The invite badge/banner lags behind an RSVP by design (slow sweep
        # cadence) — nudge the notifier to re-sweep this account now.
        notifier = getattr(self._window.get_application(), "notifier", None)
        if hasattr(notifier, "refresh_invites"):
            notifier.refresh_invites(self._account.id)
        self._changed()
        self._load()  # refresh the detail (response state changed)
        return False

    def _on_delete_clicked(self, _btn) -> None:
        if self._can_cancel():
            self._ask_cancel()
            return
        occurrence = self._is_occurrence()
        organizer_meeting = bool(self._event.get("is_organizer")) and bool(
            self._event.get("attendees"))
        body = (_("Guests will be told the meeting is canceled.")
                if organizer_meeting else _("This removes the event from the calendar."))
        dialog = Adw.AlertDialog(heading=_("Delete Event?"), body=body)
        dialog.add_response("cancel", _("Cancel"))
        if occurrence:
            dialog.add_response("one", _("This Event"))
            dialog.add_response("all", _("All Events in the Series"))
            dialog.set_response_appearance("all", Adw.ResponseAppearance.DESTRUCTIVE)
        else:
            dialog.add_response("one", _("Delete"))
        dialog.set_response_appearance("one", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", self._on_delete_response)
        dialog.present(self)

    def _on_delete_response(self, _dialog, response: str) -> None:
        if response == "one":
            self._do_delete()
        elif response == "all":
            self._do_delete(self._event.get("series_id") or self._eid)

    def _ask_cancel(self) -> None:
        """Organizer of a meeting: cancel it with an optional message to the
        attendees (Graph ``/cancel``) — Outlook's "Cancel meeting"."""
        dialog = Adw.AlertDialog(
            heading=_("Cancel Meeting?"),
            body=_("Attendees are sent a cancellation and the meeting is "
                   "removed from your calendar."))
        message = Gtk.Entry(placeholder_text=_("Message to attendees (optional)"))
        dialog.set_extra_child(message)
        dialog.add_response("keep", _("Keep Meeting"))
        dialog.add_response("one", _("Cancel This Meeting")
                            if not self._is_occurrence() else _("Cancel This Occurrence"))
        if self._is_occurrence():
            dialog.add_response("all", _("Cancel the Series"))
            dialog.set_response_appearance("all", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("one", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", lambda _d, r: self._do_cancel(
            r, message.get_text().strip()))
        dialog.present(self)

    def _do_cancel(self, response: str, comment: str) -> None:
        if response not in ("one", "all"):
            return
        target = (self._event.get("series_id") or self._eid) if response == "all" \
            else self._eid
        self._toast(_("Canceling meeting…"))
        run_async(lambda: self._client().cancel_event(target, comment), self._deleted)

    def _do_delete(self, target: str | None = None) -> None:
        self._toast(_("Deleting…"))
        target = target or self._eid
        run_async(lambda: self._client().delete_event(target), self._deleted)

    def _deleted(self, _result, error) -> bool:
        if error:
            self._toast(_("Couldn't delete event: %s") % friendly_error(error))
            return False
        self._window.add_toast(_("Event deleted."))
        self._changed()
        self.close()
        return False

    # -- forward (Microsoft) ------------------------------------------------
    def _forward_popover(self) -> Gtk.Popover:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=8, margin_bottom=8, margin_start=8, margin_end=8,
                      width_request=300)
        to = Gtk.Entry(placeholder_text=_("To (comma-separated)"))
        note = Gtk.Entry(placeholder_text=_("Message (optional)"))
        send = Gtk.Button(label=_("Forward"), halign=Gtk.Align.END)
        send.add_css_class("suggested-action")
        box.append(to)
        box.append(note)
        box.append(send)
        pop = Gtk.Popover(child=box)

        def on_send(_b):
            from .event_compose import split_addresses

            recipients = split_addresses(to.get_text())
            if not recipients:
                self._toast(_("Add someone to forward to."))
                return
            comment = note.get_text().strip()
            pop.popdown()
            to.set_text("")
            note.set_text("")
            eid = self._eid
            run_async(lambda: self._client().forward_event(eid, recipients, comment),
                      self._forwarded)

        send.connect("clicked", on_send)
        return pop

    def _forwarded(self, _result, error) -> bool:
        self._toast(_("Couldn't forward: %s") % friendly_error(error) if error
                    else _("Invitation forwarded."))
        return False

    # -- attachments --------------------------------------------------------
    def _open_attachment(self, att: dict) -> None:
        if not att.get("id"):
            return
        name = att.get("name") or _("attachment")
        self._toast(_("Opening %s…") % name)
        eid = self._eid
        run_async(lambda: self._client().fetch_event_attachment(eid, att["id"]),
                  lambda data, err: self._on_attachment(att, data, err))

    def _on_attachment(self, att: dict, data, error) -> bool:
        name = att.get("name") or _("attachment")
        if error or not data:
            self._toast(_("Couldn't open attachment: %s")
                        % (friendly_error(error) if error else _("no data")))
            return False
        if (att.get("content_type") or "").lower().startswith("image"):
            from .media_window import ImageWindow

            ImageWindow(self, data, name).present()
            return False
        from .attachments import save_bytes_dialog

        save_bytes_dialog(self, data, name, lambda err: self._toast(
            _("Couldn't save: %s") % friendly_error(err) if err else _("Saved")))
        return False

    def _changed(self) -> None:
        self._invalidate()
        if self._on_changed is not None:
            self._on_changed()

    def _invalidate(self) -> None:
        # Every opener (Calendar tab, Dashboard, notifications) may hold a
        # "fresh" cached copy of this event; drop them all so the next render
        # can't serve the pre-write state.
        invalidate_cached(self._window.get_application(),
                          self._account.id, "events")

    @staticmethod
    def _spinner() -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, halign=Gtk.Align.CENTER,
                      valign=Gtk.Align.CENTER, hexpand=True, vexpand=True)
        sp = Gtk.Spinner(width_request=32, height_request=32)
        sp.start()
        box.append(sp)
        return box
