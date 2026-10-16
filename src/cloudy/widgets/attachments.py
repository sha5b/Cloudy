# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Shared mail-attachment handling, used by both the mail reader pane and the
pop-out message window: open (in-app viewer or the system's default app),
save one, save all."""

from __future__ import annotations

import os
import uuid
from gettext import gettext as _
from gettext import ngettext
from typing import Callable

from gi.repository import Gio, GLib, Gtk

from .source_nav import friendly_error, run_async


def safe_filename(name: str) -> str:
    """A bare, harmless file name for ``name`` (attachment names come from
    the sender: no directories, no ``..``, no control characters)."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = "".join(ch for ch in base if ch >= " " and ch != "\x7f")
    if base in ("", ".", ".."):
        base = _("attachment")
    return base[:200]


# Types never handed to the system launcher straight from an e-mail: they
# can run code (scripts, launchers, installers). They're offered for saving
# instead, like Outlook's "potentially unsafe attachment" handling.
_UNSAFE_EXT = {
    "desktop", "sh", "bash", "zsh", "csh", "run", "bin", "appimage", "exe",
    "msi", "bat", "cmd", "com", "scr", "ps1", "vbs", "js", "jse", "wsf",
    "jar", "py", "pl", "rb", "deb", "rpm", "flatpakref", "lnk", "reg",
}


def _is_unsafe(name: str, ctype: str) -> bool:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    ctype = (ctype or "").lower()
    return ext in _UNSAFE_EXT or ctype in (
        "application/x-executable", "application/x-desktop",
        "application/x-shellscript", "application/x-sharedlib",
        "application/x-msdownload", "application/vnd.microsoft.portable-executable")


def _is_eml(att: dict) -> bool:
    ctype = (att.get("content_type") or "").lower()
    return ctype.startswith("message/rfc822") or \
        (att.get("name") or "").lower().endswith(".eml")


def _is_ics(att: dict) -> bool:
    ctype = (att.get("content_type") or "").lower()
    return ctype.startswith("text/calendar") or \
        (att.get("name") or "").lower().endswith(".ics")


def _fetch(parent, account, mid, att, toast, on_bytes) -> None:
    """Deliver the attachment's bytes to ``on_bytes(data)`` — straight from
    ``att["data"]`` (an .eml's parts carry their bytes) or fetched off-thread."""
    name = att.get("name") or _("attachment")
    if att.get("data") is not None:
        on_bytes(att["data"])
        return
    if not mid or not att.get("id"):
        return
    toast(_("Opening %s…") % name)

    def work():
        from .clients import build_account_client

        client = build_account_client(parent.get_application(), account)
        return client.fetch_mail_attachment(mid, att["id"])

    def done(data, error):
        if error or not data:
            toast(_("Couldn't open attachment: %s")
                  % (friendly_error(error) if error else _("no data")))
            return False
        on_bytes(data)
        return False

    run_async(work, done)


def open_attachment(parent: Gtk.Window, account, mid: str, att: dict,
                    toast: Callable[[str], None]) -> None:
    """Open an attachment the way a desktop mail client does: images in the
    in-app viewer, attached e-mails (.eml / Outlook items) in a reader
    window, calendar files in the Add-event editor, anything else in the
    system's default app for its type. ``parent`` roots windows/dialogs;
    ``toast(text)`` reports progress and errors."""
    _fetch(parent, account, mid, att,
           toast, lambda data: _open_bytes(parent, account, data, att, toast))


def save_attachment(parent: Gtk.Window, account, mid: str, att: dict,
                    toast: Callable[[str], None]) -> None:
    """Fetch an attachment and offer a Save dialog for it."""
    _fetch(parent, account, mid, att, toast,
           lambda data: _save(parent, toast, data,
                              safe_filename(att.get("name") or "")))


def _open_bytes(parent, account, data: bytes, att: dict, toast) -> None:
    name = safe_filename(att.get("name") or "")
    ctype = (att.get("content_type") or "").lower()
    if ctype.startswith("image") and not ctype.startswith("image/svg"):
        from .media_window import ImageWindow

        ImageWindow(parent, data, name).present()
        return
    if _is_eml(att):
        from .message_view import parse_eml
        from .message_window import MessageWindow

        try:
            message = parse_eml(data)
        except Exception as exc:  # noqa: BLE001 - malformed .eml
            toast(_("Couldn't read the message: %s") % exc)
            return
        MessageWindow(parent, account, None, message=message).present()
        return
    if _is_unsafe(name, ctype):
        toast(_("“%s” could run programs — save it and check it first.") % name)
        _save(parent, toast, data, name)
        return
    host = parent if hasattr(parent, "open_event_from_ics") else \
        getattr(parent, "_parent", None)
    if _is_ics(att) and host is not None and hasattr(host, "open_event_from_ics"):
        _write_temp(data, name, lambda path, err: (
            toast(_("Couldn't open attachment: %s") % friendly_error(err))
            if err else host.open_event_from_ics(path)))
        return

    def launch(path, err):
        if err:
            toast(_("Couldn't open attachment: %s") % friendly_error(err))
            return
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(path))

        def launched(lnch, result):
            try:
                lnch.launch_finish(result)
            except GLib.Error:
                # No app for this type (or the user cancelled the chooser):
                # fall back to saving it somewhere useful.
                _save(parent, toast, data, name)

        launcher.launch(parent, None, launched)

    _write_temp(data, name, launch)


def _write_temp(data: bytes, name: str, on_done) -> None:
    """Write ``data`` to a private per-open cache directory (never a shared
    /tmp path) off-thread, then ``on_done(path, error)``."""
    def work():
        folder = os.path.join(GLib.get_user_cache_dir(), "cloudy",
                              "attachments", uuid.uuid4().hex)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        path = os.path.join(folder, safe_filename(name))
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    run_async(work, lambda path, err: on_done(path, err) and False)


def save_all_attachments(parent: Gtk.Window, account, mid: str, atts: list,
                         toast: Callable[[str], None]) -> None:
    """Pick a folder, then download every attachment into it (unique names)."""
    from .source_nav import local_initial_folder

    dialog = Gtk.FileDialog(title=_("Save all attachments"))
    folder = local_initial_folder()
    if folder is not None:
        dialog.set_initial_folder(folder)

    def chosen(d, result):
        try:
            target = d.select_folder_finish(result)
        except GLib.Error:
            return
        if target is None or not target.get_path():
            return
        dest = target.get_path()
        toast(ngettext("Saving %d attachment…", "Saving %d attachments…", len(atts))
              % len(atts))

        def work():
            from .clients import build_account_client

            client = None
            saved = 0
            for att in atts:
                data = att.get("data")
                if data is None:
                    if client is None:
                        client = build_account_client(parent.get_application(),
                                                      account)
                    data = client.fetch_mail_attachment(mid, att["id"])
                path = _unique_path(dest, safe_filename(att.get("name") or ""))
                with open(path, "wb") as fh:
                    fh.write(data)
                saved += 1
            return saved

        def done(saved, error) -> bool:
            if error:
                toast(_("Couldn't save: %s") % friendly_error(error))
            else:
                toast(ngettext("Saved %d attachment", "Saved %d attachments", saved) % saved)
            return False

        run_async(work, done)

    dialog.select_folder(parent, None, chosen)


def _unique_path(folder: str, name: str) -> str:
    """``folder/name``, or ``name (2).ext`` … when that already exists."""
    stem, ext = os.path.splitext(name)
    path = os.path.join(folder, name)
    n = 2
    while os.path.exists(path):
        path = os.path.join(folder, f"{stem} ({n}){ext}")
        n += 1
    return path


def save_bytes_dialog(parent: Gtk.Window, data: bytes, name: str,
                      on_done: Callable[[str | None], None],
                      on_cancel: Callable[[], None] | None = None) -> None:
    """Show a save dialog for ``data`` and write it when the user confirms.

    ``on_done(message)`` is called with ``None`` on success or an error string.
    A cancelled dialog calls ``on_cancel()`` when given (else ``on_done(None)``,
    the historical behaviour)."""
    from .source_nav import local_initial_folder

    dialog = Gtk.FileDialog(title=_("Save"), initial_name=name)
    folder = local_initial_folder()
    if folder is not None:
        dialog.set_initial_folder(folder)

    def _on_saved(d, result):
        try:
            gfile = d.save_finish(result)
        except GLib.Error:
            gfile = None  # user cancelled
        if gfile is None:
            (on_cancel or (lambda: on_done(None)))()
            return

        def work():
            gfile.replace_contents(data, None, False,
                                   Gio.FileCreateFlags.NONE, None)
            return True

        def done(_ok, err) -> bool:
            on_done(err)  # None on success
            return False

        # Write off-thread: the destination can sit on a FUSE mount, where a
        # synchronous write blocks the GTK loop on a network transfer.
        run_async(work, done)

    dialog.save(parent, None, _on_saved)


def _save(parent: Gtk.Window, toast: Callable[[str], None], data, name) -> None:
    def on_done(error):
        if error:
            toast(_("Couldn't save: %s") % friendly_error(error))
        else:
            toast(_("Saved"))

    # A cancelled dialog used to toast "Saved" — nothing was written.
    save_bytes_dialog(parent, data, name, on_done, on_cancel=lambda: None)
