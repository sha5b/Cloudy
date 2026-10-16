# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Compose / reply editor for the Mail surface.

A **non-modal window** (see ``editor_window.EditorWindow``) so you can copy from
other emails while writing. The To/Cc/Bcc fields autocomplete from the current
account's contacts, the People relevance list and — as you type — the
organisation directory (``recipient_entry.RecipientEntry``), inserting
``Name <email>``; several recipients may be separated by ``,`` or ``;``.

The body is a :class:`~cloudy.widgets.rich_editor.RichTextEditor` (formatting +
inline images), serialized to HTML on send. File attachments (any type, any
size the provider accepts; picked, pasted or dragged in) show as removable
chips, and toggles mark the message high-importance / request a read receipt.

``send_fn(to, subject, body_html, *, cc, bcc, attachments, importance,
read_receipt)`` does the actual send off-thread (``send_at=`` is added only
for a scheduled send); the window closes on success and toasts on failure.

With a ``draft_fn`` the composer behaves like Outlook/Gmail: it autosaves to
the provider's Drafts while you type (the first save creates the draft, later
ones update that same draft), asks before closing with unsaved changes, and
removes its autosaved draft once the message is sent or discarded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from gettext import gettext as _

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..core.contacts import recipient_addresses
from .editor_window import EditorWindow
from .recipient_entry import RecipientEntry, RecipientSource
from .rich_editor import RichTextEditor
from .source_nav import friendly_error, local_initial_folder, run_async

# Provider caps on one outgoing message (attachments included, before
# encoding): Gmail rejects anything over 25 MB; Exchange Online's default
# maximum send size is 150 MB (tenants may lower it — the server then says so).
_SIZE_LIMITS = {"google": 25 * 1024 * 1024, "microsoft": 150 * 1024 * 1024}
_AUTOSAVE_SECONDS = 30


def schedule_presets(now: datetime | None = None) -> list[tuple[str, datetime]]:
    """Outlook-style "Schedule send" choices as ``[(label, local datetime)]``:
    tomorrow morning and next Monday morning (08:00 local)."""
    now = now or datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=8, minute=0, second=0,
                                                 microsecond=0)
    days = (7 - now.weekday()) % 7 or 7
    monday = (now + timedelta(days=days)).replace(hour=8, minute=0, second=0,
                                                  microsecond=0)
    out = [(_("Tomorrow morning"), tomorrow)]
    if monday.date() != tomorrow.date():
        out.append((_("Monday morning"), monday))
    return out


def to_utc_iso(local: datetime) -> str:
    """A naive LOCAL datetime as the UTC ``…Z`` string Graph expects."""
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ComposeWindow(EditorWindow):
    def __init__(self, window, account, *, from_label: str, send_fn,
                 to: str = "", subject: str = "", body: str = "",
                 cc: str = "", bcc: str = "",
                 title: str | None = None, draft_fn=None,
                 subject_editable: bool = True, body_html: str | None = None,
                 inline_images=None, attachments=None, draft_id: str | None = None,
                 delete_draft_fn=None, can_schedule: bool = False,
                 recipients_editable: bool = True,
                 send_with_draft_id: bool = False):
        super().__init__(window, title=title or _("New Message"),
                         primary_label=_("Send"))
        self._window = window
        self._account = account
        self._send_fn = send_fn
        self._draft_fn = draft_fn
        self._delete_draft_fn = delete_draft_fn
        # The draft this composer writes to: given for a resumed draft, else
        # created by the first (auto)save. ``_owns_draft`` = we created it, so
        # it's ours to delete after sending (the sent copy supersedes it) or
        # when the user discards the message.
        self._draft_id = draft_id
        self._owns_draft = False
        # A resumed draft is sent AS that draft: send_fn then also receives
        # ``draft_id=`` (the id can change on save — Gmail re-keys it).
        self._send_with_draft_id = send_with_draft_id
        self._saving = False
        self._sending = False
        self._sent = False
        self._closing = False
        self._saved_sig = None
        self._attachments: list[dict] = []  # [{name, content_type, data, widget}]
        if draft_fn is not None:
            # Icon-only so the header still fits a narrow window.
            self._draft_btn = self.add_secondary(_("Save Draft"),
                                                 self._on_save_draft)
            self._draft_btn.set_icon_name("document-save-symbolic")
            self._draft_btn.set_tooltip_text(_("Save Draft"))
            self._draft_btn.update_property([Gtk.AccessibleProperty.LABEL],
                                            [_("Save Draft")])
        if can_schedule:
            self._header.pack_end(self._schedule_button())

        # From (read-only identity) + the autosave status line.
        from_lbl = Gtk.Label(label=_("From: %s") % from_label, xalign=0,
                             hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                             tooltip_text=from_label)
        from_lbl.add_css_class("dim-label")
        self._status = Gtk.Label(xalign=1)
        self._status.add_css_class("dim-label")
        self._status.add_css_class("caption")
        from_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        from_row.append(from_lbl)
        from_row.append(self._status)

        # Recipients, each with a suggestion popover over one shared source
        # (saved contacts + People + live directory search).
        self._recipients = RecipientSource(window.get_application(), account)
        self._to = self._recipient_entry(_("Recipients (comma-separated)"))
        self._to.set_text(to)
        self._cc = self._recipient_entry(_("Cc (comma-separated)"))
        self._bcc = self._recipient_entry(_("Bcc (comma-separated)"))

        # Cc/Bcc start hidden behind toggles next to the To field.
        self._cc_revealer = Gtk.Revealer(child=self._field(_("Cc"), self._cc))
        self._bcc_revealer = Gtk.Revealer(child=self._field(_("Bcc"), self._bcc))
        cc_toggle = Gtk.ToggleButton(label=_("Cc"))
        cc_toggle.add_css_class("flat")
        cc_toggle.connect("toggled",
                          lambda b: self._cc_revealer.set_reveal_child(b.get_active()))
        bcc_toggle = Gtk.ToggleButton(label=_("Bcc"))
        bcc_toggle.add_css_class("flat")
        bcc_toggle.connect("toggled",
                           lambda b: self._bcc_revealer.set_reveal_child(b.get_active()))
        # Prefill (e.g. reopening a draft, reply-all) — reveal the fields so
        # nothing is hidden, and later silently dropped on send.
        if cc:
            self._cc.set_text(cc)
            cc_toggle.set_active(True)
        if bcc:
            self._bcc.set_text(bcc)
            bcc_toggle.set_active(True)
        to_row = self._field(_("To"), self._to)
        to_row.append(cc_toggle)
        to_row.append(bcc_toggle)
        if not recipients_editable:
            # A group-conversation reply posts to the thread itself; there
            # are no recipients to edit.
            self._to.set_editable(False)
            cc_toggle.set_visible(False)
            bcc_toggle.set_visible(False)

        self._subject = Gtk.Entry(placeholder_text=_("Subject"), hexpand=True)
        self._subject.set_text(subject)
        if not subject_editable:
            self._subject.set_editable(False)

        self._editor = RichTextEditor()
        self._editor.on_files_dropped = self._on_files_dropped
        if body_html:
            self._editor.set_html(body_html, inline_images)
        elif body:
            self._editor.set_plain_text(body)

        # Attachment chips (revealed when there's at least one).
        self._chips = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                                  max_children_per_line=3, column_spacing=6,
                                  row_spacing=6, margin_top=4)
        self._chips_revealer = Gtk.Revealer(child=self._chips)
        for att in attachments or []:
            self._stage_attachment(att["data"], att.get("content_type")
                                   or "application/octet-stream",
                                   att.get("name") or _("attachment"))

        # Footer actions: attach files + high importance + read receipt.
        attach_btn = Gtk.Button(icon_name="mail-attachment-symbolic")
        attach_btn.set_child(self._btn_content("mail-attachment-symbolic",
                                               _("Attach Files")))
        attach_btn.connect("clicked", self._on_attach)
        self._importance = Gtk.ToggleButton(
            tooltip_text=_("Mark as high importance"))
        self._importance.set_child(self._btn_content("mail-mark-important-symbolic",
                                                     _("High importance")))
        # Read receipt asks the recipient's client to confirm they opened it:
        # Graph isReadReceiptRequested for Microsoft; for Gmail the standard
        # Disposition-Notification-To header (honoured by Outlook/Thunderbird/
        # Apple Mail recipients — Gmail's own UI only on Workspace).
        self._read_receipt = Gtk.ToggleButton(
            tooltip_text=_("Ask the recipient's mail app to confirm it was read"))
        self._read_receipt.set_child(self._btn_content("object-select-symbolic",
                                                       _("Read receipt")))
        # Wraps onto a second line in a narrow window rather than forcing
        # the window's minimum width.
        actions = Adw.WrapBox(child_spacing=8, line_spacing=8, margin_top=4)
        actions.append(attach_btn)
        actions.append(self._importance)
        actions.append(self._read_receipt)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        box.append(from_row)
        box.append(to_row)
        box.append(self._cc_revealer)
        box.append(self._bcc_revealer)
        box.append(self._field(_("Subject"), self._subject))
        box.append(self._editor)
        box.append(self._chips_revealer)
        box.append(actions)
        self.set_body(box)

        # Files dropped anywhere on the window (outside the body, where
        # images go inline) are attached.
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_window_drop)
        box.add_controller(drop)

        self._load_contacts()
        focus = self._editor if (to and subject) else self._to
        # Focus once, on first show — not on every un-minimize (that moved the
        # caret back mid-edit).
        def _focus_once(*_a):
            self.disconnect(handler)
            focus.grab_focus()

        handler = self.connect("map", _focus_once)
        # What "unchanged" means: the content as opened (a resumed draft or a
        # prefilled reply isn't dirty until the user edits it).
        self._saved_sig = self._signature()
        self.connect("close-request", self._on_close_request)
        # Escape closes — safe because close-request asks before discarding
        # unsaved changes. Bubble phase: a focused popup/completion still
        # gets the key first.
        esc = Gtk.ShortcutController()
        esc.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("Escape"),
            action=Gtk.NamedAction.new("window.close")))
        self.add_controller(esc)
        self._autosave_id = 0
        if draft_fn is not None:
            self._autosave_id = GLib.timeout_add_seconds(
                _AUTOSAVE_SECONDS, self._autosave_tick)

    @staticmethod
    def _field(label: str, widget: Gtk.Widget) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl = Gtk.Label(label=label, xalign=1, width_chars=7)
        lbl.add_css_class("dim-label")
        box.append(lbl)
        box.append(widget)
        return box

    @staticmethod
    def _btn_content(icon: str, label: str) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.append(Gtk.Image.new_from_icon_name(icon))
        row.append(Gtk.Label(label=label))
        return row

    def _recipient_entry(self, placeholder: str) -> Gtk.Entry:
        entry = RecipientEntry(self._recipients, placeholder_text=placeholder)
        entry.on_error = self.toast
        if hasattr(self._window, "open_contacts") and self._account is not None:
            entry.enable_address_book(self._open_address_book)
        return entry

    def _open_address_book(self, add_fn) -> None:
        """The field's address-book icon: the account's Contacts in pick mode
        (each **Add to Recipients** appends to that field)."""
        self._window.open_contacts(self._account, pick_fn=add_fn)

    def _load_contacts(self) -> None:
        self._recipients.load()

    # -- attachments ------------------------------------------------------
    def _on_attach(self, _btn) -> None:
        dialog = Gtk.FileDialog(title=_("Attach Files"))
        folder = local_initial_folder()
        if folder is not None:
            dialog.set_initial_folder(folder)
        dialog.open_multiple(self, None, self._on_attach_chosen)

    def _on_attach_chosen(self, dialog, result) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return
        if files is None:
            return
        for i in range(files.get_n_items()):
            self._add_attachment(files.get_item(i))

    def _on_window_drop(self, _target, value, _x, _y) -> bool:
        files = value.get_files() if value is not None else []
        self._on_files_dropped(files)
        return bool(files)

    def _on_files_dropped(self, files) -> None:
        for gfile in files or []:
            self._add_attachment(gfile)

    def _add_attachment(self, gfile) -> None:
        # Read off-thread: the picker can browse into a FUSE mount, where a
        # synchronous read means downloading the file on the GTK loop (same
        # pattern as chat_view's _on_attach_chosen).
        def work():
            ok, data, _etag = gfile.load_contents(None)
            if not ok:
                raise GLib.Error.new_literal(
                    GLib.quark_from_string("cloudy"), _("read failed"), 0)
            ctype = "application/octet-stream"
            info = gfile.query_info("standard::content-type", 0, None)
            if info and info.get_content_type():
                ctype = info.get_content_type()
            return bytes(data), ctype, gfile.get_basename() or _("attachment")

        def done(res, err) -> bool:
            if err is not None or res is None:
                self.toast(_("Couldn't read file: %s") % friendly_error(err))
            else:
                self._stage_attachment(*res)
            return False

        run_async(work, done)

    def _stage_attachment(self, data: bytes, ctype: str, name: str) -> None:
        entry = {"name": name, "content_type": ctype, "data": data}
        chip = self._chip(entry)
        entry["widget"] = chip
        self._attachments.append(entry)
        self._chips.append(chip)
        self._chips_revealer.set_reveal_child(True)

    def _chip(self, entry) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.add_css_class("card")
        box.set_margin_top(2)
        inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                        margin_top=4, margin_bottom=4, margin_start=8, margin_end=4)
        inner.append(Gtk.Image.new_from_icon_name("mail-attachment-symbolic"))
        inner.append(Gtk.Label(label=entry["name"],  # plain label: no esc()
                               ellipsize=Pango.EllipsizeMode.MIDDLE,
                               max_width_chars=22))
        size = Gtk.Label(label=GLib.format_size(len(entry["data"])))
        size.add_css_class("dim-label")
        size.add_css_class("caption")
        inner.append(size)
        remove = Gtk.Button(icon_name="window-close-symbolic",
                            tooltip_text=_("Remove attachment"))
        remove.add_css_class("flat")
        remove.connect("clicked", lambda *_a: self._remove_attachment(entry))
        inner.append(remove)
        box.append(inner)
        return box

    def _remove_attachment(self, entry) -> None:
        if entry in self._attachments:
            self._attachments.remove(entry)
        child = entry.get("widget")
        if child is not None:
            # FlowBox wraps each child in a FlowBoxChild.
            parent = child.get_parent()
            self._chips.remove(parent if isinstance(parent, Gtk.FlowBoxChild) else child)
        self._chips_revealer.set_reveal_child(bool(self._attachments))

    # -- schedule send ----------------------------------------------------
    def _schedule_button(self) -> Gtk.Widget:
        btn = Gtk.MenuButton(icon_name="alarm-symbolic",
                             tooltip_text=_("Schedule send"))
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        for label, when in schedule_presets():
            item = Gtk.Button(has_frame=False)
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            row.append(Gtk.Label(label=label, xalign=0))
            sub = Gtk.Label(label=when.strftime("%a %d %b, %H:%M"), xalign=0)
            sub.add_css_class("dim-label")
            sub.add_css_class("caption")
            row.append(sub)
            item.set_child(row)
            item.connect("clicked", lambda _b, w=when: (pop.popdown(),
                                                        self._send(send_at=w)))
            box.append(item)
        box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        box.append(Gtk.Label(label=_("Custom time"), xalign=0))
        cal = Gtk.Calendar()
        box.append(cal)
        time_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4,
                           halign=Gtk.Align.CENTER)
        hour = Gtk.SpinButton.new_with_range(0, 23, 1)
        hour.set_value(8)
        minute = Gtk.SpinButton.new_with_range(0, 55, 5)
        time_row.append(hour)
        time_row.append(Gtk.Label(label=":"))
        time_row.append(minute)
        box.append(time_row)
        go = Gtk.Button(label=_("Schedule"))
        go.add_css_class("suggested-action")

        def custom(_b):
            d = cal.get_date()
            when = datetime(d.get_year(), d.get_month(), d.get_day_of_month(),
                            int(hour.get_value()), int(minute.get_value()))
            pop.popdown()
            self._send(send_at=when)

        go.connect("clicked", custom)
        box.append(go)
        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    # -- send / save draft -------------------------------------------------
    def _collect(self):
        """Gather the message fields as ``(to, cc, bcc, subject, body_html,
        attachments)`` — shared by Send and Save draft."""
        # "," or ";" between recipients (Outlook users type ";").
        recipients = recipient_addresses(self._to.get_text())
        cc = recipient_addresses(self._cc.get_text())
        bcc = recipient_addresses(self._bcc.get_text())
        subject = self._subject.get_text().strip()
        body_html, inline = self._editor.get_html()
        # File attachments + the editor's inline images (cid-referenced).
        attachments = [
            {"name": a["name"], "content_type": a["content_type"], "data": a["data"]}
            for a in self._attachments
        ] + [
            {"name": img.get("name") or "image", "content_type": img["content_type"],
             "data": img["data"], "inline": True, "content_id": img["content_id"]}
            for img in inline
        ]
        return recipients, cc, bcc, subject, body_html, attachments

    def _signature(self):
        """A cheap fingerprint of everything the user can edit (dirty check)."""
        _r, _c, _b, subject, body_html, attachments = self._collect()
        return (self._to.get_text(), self._cc.get_text(), self._bcc.get_text(),
                subject, body_html,
                tuple((a["name"], len(a["data"])) for a in attachments))

    def _too_big(self, attachments) -> bool:
        limit = _SIZE_LIMITS.get(getattr(self._account, "provider", ""), 0)
        total = sum(len(a["data"]) for a in attachments)
        if limit and total > limit:
            self.toast(_("Attachments total %(size)s — over the %(limit)s "
                         "message limit. Share large files as a link instead.")
                       % {"size": GLib.format_size(total),
                          "limit": GLib.format_size(limit)})
            return True
        return False

    def on_primary(self) -> None:
        self._send()

    def _send(self, send_at: datetime | None = None) -> None:
        if self._sending:
            return
        if self._saving:
            # Let an in-flight autosave land first (it may re-key the draft
            # a resumed-draft send goes through).
            GLib.timeout_add(250, lambda: self._send(send_at) and False)
            return
        recipients, cc, bcc, subject, body_html, attachments = self._collect()
        if not recipients and self._to.get_editable():
            self.toast(_("Add at least one recipient."))
            return
        if self._too_big(attachments):
            return
        kwargs = {"cc": cc, "bcc": bcc, "attachments": attachments,
                  "importance": "high" if self._importance.get_active() else "normal",
                  "read_receipt": self._read_receipt.get_active()}
        if send_at is not None:
            if send_at <= datetime.now() + timedelta(minutes=1):
                self.toast(_("Pick a time in the future."))
                return
            kwargs["send_at"] = to_utc_iso(send_at)
        if self._send_with_draft_id:
            kwargs["draft_id"] = self._draft_id

        self._sending = True
        self.primary_btn.set_sensitive(False)
        self.toast(_("Sending…") if send_at is None else _("Scheduling…"))
        send_fn = self._send_fn
        run_async(
            lambda: send_fn(recipients, subject, body_html, **kwargs),
            lambda res, err: self._on_sent(res, err, send_at))

    def _save(self, *, quiet: bool, then=None) -> None:
        """Save into the provider's Drafts (create once, then update that
        draft). ``then(error)`` runs on the main loop afterwards."""
        if self._draft_fn is None:
            return
        if self._saving:
            if then is not None:
                # An autosave is in flight: retry once it lands, so an
                # explicit Save (or Save-on-close) is never silently dropped.
                GLib.timeout_add(250, lambda: self._save(quiet=quiet,
                                                         then=then) and False)
            return
        recipients, cc, bcc, subject, body_html, attachments = self._collect()
        sig = self._signature()
        self._saving = True
        if not quiet:
            self.toast(_("Saving draft…"))
        draft_fn, draft_id = self._draft_fn, self._draft_id

        def work():
            return draft_fn(recipients, subject, body_html, cc=cc, bcc=bcc,
                            attachments=attachments, draft_id=draft_id)

        def done(result, error) -> bool:
            self._saving = False
            if not error:
                new_id = (result or {}).get("id") if isinstance(result, dict) else None
                if new_id:
                    first = not self._draft_id
                    # Always adopt the returned id: Gmail re-keys a draft on
                    # update, so the old id would create a duplicate next time.
                    self._draft_id = new_id
                    if first:
                        self._owns_draft = True
                        if self._sent:
                            # The message went out while this first autosave
                            # was in flight — don't leave its draft behind.
                            self._discard_own_draft()
                self._saved_sig = sig
                self._status.set_label(
                    _("Draft saved %s") % datetime.now().strftime("%H:%M"))
            if then is not None:
                then(error)
            return False

        run_async(work, done)

    def _autosave_tick(self) -> bool:
        if self.get_root() is None or self._sent or self._closing:
            self._autosave_id = 0
            return False
        if not (self._sending or self._saving) and self._is_dirty():
            self._save(quiet=True)
        return True

    def _is_dirty(self) -> bool:
        return self._signature() != self._saved_sig

    def _on_save_draft(self) -> None:
        self._draft_btn.set_sensitive(False)

        def then(error):
            if error:
                self._draft_btn.set_sensitive(True)
                self.toast(_("Couldn't save draft: %s") % friendly_error(error))
                return
            self._window.add_toast(_("Draft saved."))
            self._finish_close()

        self._save(quiet=False, then=then)

    def _on_sent(self, _result, error, send_at=None) -> bool:
        self._sending = False
        if error:
            self.primary_btn.set_sensitive(True)
            self.toast(_("Couldn't send: %s") % friendly_error(error))
            return False
        self._sent = True
        self._discard_own_draft()
        self._window.add_toast(
            _("Message sent.") if send_at is None else
            _("Scheduled for %s.") % send_at.strftime("%a %d %b, %H:%M"))
        self._finish_close()
        return False

    def _discard_own_draft(self) -> None:
        """Delete the draft THIS composer autosaved (never a resumed one —
        that is sent or kept by its own flow)."""
        if not (self._owns_draft and self._draft_id and self._delete_draft_fn):
            return
        draft_id, fn = self._draft_id, self._delete_draft_fn
        self._owns_draft = False
        run_async(lambda: fn(draft_id), lambda _r, _e: False)

    # -- closing --------------------------------------------------------------
    def _finish_close(self) -> None:
        self._closing = True
        if self._autosave_id:
            GLib.source_remove(self._autosave_id)
            self._autosave_id = 0
        self.close()

    def _on_close_request(self, _win) -> bool:
        if self._closing or self._sent:
            return False
        recipients, _cc, _bcc, subject, _body, attachments = self._collect()
        empty = not (recipients or subject or attachments
                     or self._editor.get_plain_text().strip())
        if not self._is_dirty() or (empty and not self._owns_draft):
            self._closing = True
            if self._autosave_id:
                GLib.source_remove(self._autosave_id)
                self._autosave_id = 0
            return False  # nothing to lose
        dialog = Adw.AlertDialog(
            heading=_("Save this message as a draft?"),
            body=_("Your changes will be lost if you don't save them."))
        dialog.add_response("cancel", _("Keep Editing"))
        dialog.add_response("discard", _("Discard"))
        dialog.set_response_appearance("discard",
                                       Adw.ResponseAppearance.DESTRUCTIVE)
        if self._draft_fn is not None:
            dialog.add_response("save", _("Save Draft"))
            dialog.set_response_appearance("save",
                                           Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("save")
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response == "discard":
                self._discard_own_draft()
                self._finish_close()
            elif response == "save":
                def then(error):
                    if error:
                        self.toast(_("Couldn't save draft: %s")
                                   % friendly_error(error))
                        return
                    self._window.add_toast(_("Draft saved."))
                    self._finish_close()

                self._save(quiet=False, then=then)

        dialog.connect("response", on_response)
        dialog.present(self)
        return True  # stay open until the user decides


def signature_html(account) -> str:
    """The account's signature as HTML for the composer (``""`` when unset):
    the rich ``signature_html`` when one was saved, else the plain signature
    with its line breaks kept. Leads with two empty paragraphs so the new text
    goes above it."""
    import html as _html

    rich = (getattr(account, "signature_html", "") or "").strip()
    if not rich:
        plain = (getattr(account, "signature", "") or "").strip()
        if not plain:
            return ""
        rich = _html.escape(plain).replace("\n", "<br>")
    return f"<p><br></p><p><br></p><div>-- <br>{rich}</div>"


def compose_to(window, account, *, to: str = "", subject: str = "",
               body: str = "") -> ComposeWindow:
    """Open a composer for ``account`` prefilled with ``to`` (the Contacts
    tab's Email action, a ``mailto:`` unsubscribe link …) with draft autosave
    and the account's signature. ``window`` is the main window."""
    from .clients import build_account_client
    from .source_nav import invalidate_cached

    app = window.get_application()

    def client():
        return build_account_client(app, account)

    def send(recipients, subj, bod, *, cc=None, bcc=None, attachments=None,
             importance="normal", read_receipt=False, send_at=None):
        extra = {"send_at": send_at} if send_at else {}
        client().send_mail(to=recipients, subject=subj, body=bod, cc=cc, bcc=bcc,
                           html=True, attachments=attachments,
                           importance=importance, read_receipt=read_receipt,
                           **extra)
        invalidate_cached(app, account.id, "messages")

    def save_draft(recipients, subj, bod, *, cc=None, bcc=None,
                   attachments=None, draft_id=None):
        result = client().save_draft(to=recipients, subject=subj, body=bod,
                                     cc=cc, bcc=bcc, html=True,
                                     attachments=attachments, draft_id=draft_id)
        invalidate_cached(app, account.id, "messages")
        return result if isinstance(result, dict) else {}

    def delete_draft(draft_id):
        c = client()
        (c.delete_draft if hasattr(c, "delete_draft") else c.delete_message)(draft_id)

    import html as _html

    sig = signature_html(account)
    body_html = None
    if sig or body:
        body_html = (_html.escape(body).replace("\n", "<br>") if body else "") + sig
    win = ComposeWindow(window, account, from_label=account.display_name,
                        send_fn=send, to=to, subject=subject,
                        body_html=body_html, draft_fn=save_draft,
                        delete_draft_fn=delete_draft,
                        can_schedule=account.provider == "microsoft")
    win.present()
    return win
