# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Read view for a single mail message.

The body is rendered as real HTML in a sandboxed ``WebKit.WebView`` (JavaScript
disabled, links opened in the system browser, background matched to the GTK
theme). If WebKitGTK isn't available we fall back to tidy plain text so the app
still works everywhere.
"""

from __future__ import annotations

import html
import io
import re
from email.utils import getaddresses
from gettext import gettext as _

from gi.repository import Adw, GLib, Gtk, Pango

from .format import esc, sender_email, sender_name, short_time

_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_RE = re.compile(r"<(script|style|head)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_BLOCK_RE = re.compile(r"</(p|div|tr|table|h[1-6]|li|ul|ol|blockquote)>", re.IGNORECASE)


def _to_text(body: str) -> str:
    """Convert an HTML or plain body to tidy, readable plain text (fallback)."""
    if "<" in body and ">" in body:
        body = _STYLE_RE.sub("", body)
        body = re.sub(r"<br\s*/?>", "\n", body, flags=re.IGNORECASE)
        body = _BLOCK_RE.sub("\n", body)
        body = _TAG_RE.sub("", body)
        body = html.unescape(body)

    lines = [ln.strip() for ln in body.replace("\r", "").split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# -- HTML rendering ------------------------------------------------------
# Emails are authored for a light background; like every desktop mail client we
# always render them on a white "page" so the message's own (usually dark) text
# stays readable regardless of the app's light/dark theme.
_PAGE_BG = "#ffffff"


# Attribute text inside a tag: quoted values may contain ``>`` (``alt="a>b"``),
# so they're consumed whole instead of stopping at the first ``>``.
_TAG_ATTRS = r"""(?:[^>"']|"[^"]*"|'[^']*')*"""
# A cid: src in any quoting style: "cid:x", 'cid:x' or bare cid:x.
_CID_SRC = r"""(?<![\w-])src\s*=\s*(?:"cid:([^"]*)"|'cid:([^']*)'|cid:([^\s>"']+))"""
_CID_IMG_RE = re.compile(r"<img\b" + _TAG_ATTRS + r"?" + _CID_SRC + _TAG_ATTRS + ">",
                         re.IGNORECASE)
_CID_SRC_RE = re.compile(_CID_SRC, re.IGNORECASE)

# Remote image sources are blocked by default to prevent tracking pixels / IP
# leaks. Only http(s) image URLs are replaced (with a transparent inline
# placeholder, plus a ``data-cloudy-blocked`` marker); cid: (resolved to
# data:) and other schemes are left alone. The reader's "Load images" opt-in
# re-renders the same body with ``load_remote=True``.
_REMOTE_IMG_RE = re.compile(
    r"(<img\b[^>]*?(?<![\w-])src\s*=\s*(['\"]))(https?://[^'\"]+)\2([^>]*)>",
    re.IGNORECASE,
)
_REMOTE_BG_RE = re.compile(
    r"(background(?:-image)?\s*:\s*[^;]*url\s*\(\s*['\"]?)(https?://[^'\"\)]+)(['\"]?\s*\))",
    re.IGNORECASE,
)
# A 1x1 transparent GIF: blocked images collapse out of sight instead of
# littering the message with broken-image glyphs; the banner below the
# header says why and offers to load them.
_REMOTE_IMG_PLACEHOLDER = (
    "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)


_INLINE_MAX_EDGE = 1400  # downscale inline images past this (longest edge)


def _shrink_inline(b64: str, content_type: str):
    """Downscale an over-large inline image so the WebView stays smooth to
    scroll (full-resolution screenshots embedded as data URIs make it crawl).
    Returns ``(b64, content_type)`` unchanged if it's already small or on any
    decode/encode error."""
    import base64

    try:
        from .imaging import shrink_image_bytes

        data = base64.b64decode(b64)
        # Pillow gives the decoded size without full decode/scale, so we can
        # bail out early for small images.
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
            if max(w, h) <= _INLINE_MAX_EDGE:
                return b64, content_type
        png = shrink_image_bytes(data, _INLINE_MAX_EDGE)
        return base64.b64encode(png).decode(), "image/png"
    except Exception:  # noqa: BLE001 - undecodable → keep the original
        pass
    return b64, content_type


def prepare_message(msg: dict) -> dict:
    """Downscale a fetched message's over-large inline images IN PLACE.

    Worker-thread safe (Pillow only, no GDK). Call it in the fetch worker:
    otherwise the decode/resize/encode of every big pasted screenshot ran on
    the GTK thread at render time — and again on "Load images" and each RSVP
    re-render. Already-small images pass through (render then re-checks the
    size cheaply and keeps them)."""
    for img in (msg or {}).get("inline_images") or []:
        if img.get("content_bytes"):
            img["content_bytes"], img["content_type"] = _shrink_inline(
                img["content_bytes"], img.get("content_type") or "image/png")
    return msg


def _resolve_cids(content: str, inline_images) -> str:
    """Replace ``src="cid:…"`` references with inline ``data:`` URIs built from
    the message's inline attachments (contentId match, ``<>`` tolerated)."""
    uris = {}
    for img in inline_images or []:
        cid = (img.get("content_id") or "").strip().strip("<>")
        if cid and img.get("content_bytes"):
            b64, ctype = _shrink_inline(
                img["content_bytes"], img.get("content_type") or "image/png")
            uris[cid] = f"data:{ctype};base64,{b64}"

    def repl(match):
        cid = next(g for g in match.groups() if g is not None)
        uri = uris.get(cid.strip().strip("<>"))
        return f'src="{uri}"' if uri else match.group(0)

    return _CID_SRC_RE.sub(repl, content)


def _block_remote_images(body: str) -> str:
    """Replace remote image URLs with a transparent inline placeholder and
    mark the tag ``data-cloudy-blocked`` (idempotent, and lets tests / styling
    find neutralized images). css ``url(http…)`` backgrounds are swapped too."""
    body = _REMOTE_IMG_RE.sub(_blocked_img_tag, body)
    body = _REMOTE_BG_RE.sub(r"\1" + _REMOTE_IMG_PLACEHOLDER + r"\3", body)
    return body


def _blocked_img_tag(match) -> str:
    if "data-cloudy-blocked" in match.group(0):
        return match.group(0)  # already neutralized — leave it alone
    return (match.group(1) + _REMOTE_IMG_PLACEHOLDER + match.group(2)
            + ' data-cloudy-blocked="1"' + match.group(4) + ">")


def _has_remote_images(body: str) -> bool:
    """True when the HTML body references at least one remote image — i.e.
    rendering it will neutralize something worth offering the "Load images"
    opt-in for."""
    body = body or ""
    return bool(_REMOTE_IMG_RE.search(body) or _REMOTE_BG_RE.search(body))


def _wrap_html(content: str, is_html: bool, inline_images=None,
               load_remote: bool = False) -> str:
    """Wrap a message body in a minimal HTML document on a light page."""
    fg, bg, link, quote = "#1a1a1a", _PAGE_BG, "#1a73e8", "#5e5c64"

    if is_html:
        # Resolve inline (cid:) images to data URIs so they render; any cid
        # without a matching attachment is dropped (it'd be a broken "?" — common
        # in Outlook/Teams meeting invites). http(s) images are blocked by
        # default to avoid tracking pixels / IP leaks.
        body = _resolve_cids(content, inline_images)
        body = _CID_IMG_RE.sub("", body)
        if not load_remote:
            body = _block_remote_images(body)
    else:
        body = "<pre>%s</pre>" % html.escape(content)

    # Belt and braces for the regex blocking above: a CSP stops every other
    # way mail HTML can phone home (unquoted src, srcset, background=,
    # <link rel=stylesheet>, @import, iframes, video posters…). Remote
    # images/styles are allowed only once the user opted in.
    remote = " http: https:" if load_remote else ""
    csp = ("default-src 'none'; "
           f"img-src data: cid:{remote}; "
           f"style-src 'unsafe-inline' data:{remote}; "
           f"font-src data:{remote}")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  html, body {{ margin: 0; padding: 18px 20px; background: {bg}; color: {fg};
    font-family: -gtk-system-font, "Cantarell", sans-serif; font-size: 15px;
    line-height: 1.55; word-wrap: break-word; overflow-wrap: break-word; }}
  img {{ max-width: 100%; height: auto; }}
  a {{ color: {link}; }}
  table {{ max-width: 100% !important; border-collapse: collapse; }}
  pre {{ white-space: pre-wrap; word-wrap: break-word;
    font-family: -gtk-system-font, "Cantarell", sans-serif; margin: 0; }}
  blockquote {{ margin: 0 0 0 12px; padding-left: 12px;
    border-left: 3px solid {quote}; color: {quote}; }}
</style></head>
<body>{body}</body></html>"""


def _body_widget(msg: dict, *, load_remote: bool = False) -> Gtk.Widget:
    body = msg.get("body", "") or ""
    inline = msg.get("inline_images") or []
    has_images = bool(inline) or "<img" in body.lower()
    # Some messages (notably Microsoft meeting accept/decline notifications)
    # carry no body at all — fall back to the server preview, then to a clear
    # placeholder, rather than rendering a blank white page. An image-only body
    # is NOT empty (its text strips to "" but the pictures are the content).
    if not _to_text(body).strip() and not has_images:
        if msg.get("meeting_response"):
            return _meeting_response_card(msg)
        preview = (msg.get("preview") or "").strip()
        if preview:
            return html_body_widget(preview, False)
    return html_body_widget(body, msg.get("body_html", False), inline,
                            load_remote=load_remote)


def _meeting_response_card(msg: dict) -> Gtk.Widget:
    """For an empty-bodied meeting accept/decline notification, show who
    responded and how, instead of a blank page."""
    # Whole sentences per response, so translators get full grammar.
    meta = {
        "accepted": ("object-select-symbolic",
                     _("%(who)s accepted the meeting"), "success"),
        "tentative": ("dialog-question-symbolic",
                      _("%(who)s tentatively accepted the meeting"), "warning"),
        "declined": ("window-close-symbolic",
                     _("%(who)s declined the meeting"), "error"),
    }
    icon_name, sentence, accent = meta.get(
        msg.get("meeting_response"),
        ("mail-read-symbolic", _("%(who)s responded to the meeting"), "dim-label"))
    who = sender_name(msg.get("from", "")) or _("Someone")

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, vexpand=True,
                  hexpand=True, valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER,
                  margin_start=24, margin_end=24)
    icon = Gtk.Image.new_from_icon_name(icon_name)
    icon.set_pixel_size(48)
    icon.add_css_class(accent)
    box.append(icon)
    line = Gtk.Label(label=sentence % {"who": who},
                     wrap=True, justify=Gtk.Justification.CENTER)
    line.add_css_class("title-3")
    box.append(line)
    subject = (msg.get("subject") or "").strip()
    if subject:
        sub = Gtk.Label(label=subject, wrap=True, justify=Gtk.Justification.CENTER)
        sub.add_css_class("dim-label")
        box.append(sub)
    return box


def html_body_widget(content: str, is_html: bool, inline_images=None,
                     *, load_remote: bool = False) -> Gtk.Widget:
    """A WebKit view of an HTML/plain body (links open externally), or a
    plain-text label fallback if WebKitGTK isn't available. Reused by the mail
    reader and the calendar event detail. ``load_remote`` opts this one render
    into fetching http(s) images (the reader's "Load images" button); the
    default neutralizes them."""
    content = content or ""
    # Empty body → a clear placeholder instead of a blank white page (covers
    # meeting notifications and any content-less message/event). Inline images
    # count as content even though their text strips to "".
    has_images = bool(inline_images) or "<img" in content.lower()
    if not _to_text(content).strip() and not has_images:
        return _empty_placeholder()
    view = _build_webview(
        _wrap_html(content, is_html, inline_images, load_remote))
    return view if view is not None else _text_fallback(content)


def _open_uri_external(uri: str) -> None:
    """Open a clicked mail link in the user's browser. Prefers ``Gtk.show_uri``,
    which routes through the OpenURI portal under Flatpak — where
    ``Gio.AppInfo.launch_default_for_uri`` finds no handler and silently fails,
    the reason links wouldn't open. Falls back to ``Gio.AppInfo`` off-sandbox."""
    if not uri:
        return
    try:
        Gtk.show_uri(None, uri, 0)  # 0 == GDK_CURRENT_TIME
        return
    except Exception:  # noqa: BLE001 - fall back below
        pass
    try:
        from gi.repository import Gio

        Gio.AppInfo.launch_default_for_uri(uri, None)
    except Exception:  # noqa: BLE001
        pass


#: One hidden, never-shown WebView that every reader view is "related" to.
#: Related views share a single web process, so opening a message no longer
#: spawns (and tearing the reader down no longer kills) a sandboxed WebKit
#: process each time — that churn cost ~100 ms per message and logged
#: "Broken pipe" / "Error releasing name …WebProcess" warnings whenever a
#: view was dropped while its process was still starting.
_ANCHOR = None


def _anchor_view(WebKit):
    global _ANCHOR
    if _ANCHOR is None:
        _ANCHOR = WebKit.WebView()
        _ANCHOR.get_settings().set_enable_javascript(False)
    return _ANCHOR


def _build_webview(html_doc: str):
    """Build the shared sandboxed WebView for a complete HTML document, or None
    if WebKitGTK isn't available on this runtime. Links open in the browser."""
    from ..core.gi_compat import require

    if require("WebKit", ("6.0", "6.1")) is None:
        return None  # no WebKitGTK on this runtime
    try:
        from gi.repository import Gdk, WebKit
    except ImportError:
        return None

    view = WebKit.WebView(vexpand=True, hexpand=True,
                          related_view=_anchor_view(WebKit))

    settings = view.get_settings()
    settings.set_enable_javascript(False)
    for off in ("set_enable_javascript_markup", "set_enable_webgl",
                "set_enable_html5_local_storage", "set_enable_html5_database"):
        try:
            getattr(settings, off)(False)
        except Exception:  # noqa: BLE001 - setting may not exist on this build
            pass

    rgba = Gdk.RGBA()
    rgba.parse(_PAGE_BG)
    view.set_background_color(rgba)

    # Links open in the user's browser; never navigate inside the reader.
    def _on_decide(_view, decision, decision_type):
        new_window = decision_type == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION
        if new_window or decision_type == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            nav = decision.get_navigation_action()
            clicked = nav.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
            # A plain click, or a target="_blank" link (which arrives as a
            # new-window request — scripting is off, so nothing else handles it).
            uri = nav.get_request().get_uri() or ""
            if clicked or new_window:
                _open_uri_external(uri)
                decision.ignore()
                return True
            # Anything else that tries to navigate the reader away from the
            # loaded document (<meta http-equiv="refresh">, a form submit…)
            # is dropped: it would fetch a remote page inside the reader.
            if not uri.startswith("about:"):
                decision.ignore()
                return True
        return False

    view.connect("decide-policy", _on_decide)
    view.load_html(html_doc, None)
    return view


def _empty_placeholder() -> Gtk.Widget:
    # The one shared empty-state widget, so this matches every other "nothing
    # here" surface in the app instead of a bespoke icon+title box.
    from .source_nav import status_page

    return status_page("mail-read-symbolic", _("No message content"))


def _text_fallback(content: str) -> Gtk.Widget:
    scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    clamp = Adw.Clamp(maximum_size=720, margin_top=12, margin_bottom=24,
                      margin_start=18, margin_end=18)
    label = Gtk.Label(label=_to_text(content) or _("(empty message)"),
                      xalign=0, yalign=0, wrap=True, selectable=True)
    label.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
    label.add_css_class("body")
    clamp.set_child(label)
    scrolled.set_child(clamp)
    return scrolled


def _attachment_icon(att: dict) -> str:
    ctype = (att.get("content_type") or "").lower()
    name = (att.get("name") or "").lower()
    if ctype.startswith("image"):
        return "image-x-generic-symbolic"
    if ctype.startswith("message/") or name.endswith(".eml"):
        return "mail-read-symbolic"
    if ctype.startswith("text/calendar") or name.endswith(".ics"):
        return "x-office-calendar-symbolic"
    return "mail-attachment-symbolic"


def _attachments_bar(attachments, on_open, on_save=None,
                     on_save_all=None) -> Gtk.Widget:
    """A wrapping row of attachment chips: clicking one calls ``on_open(att)``
    (view/open it), the chip's save button ``on_save(att)``; with several
    attachments a "Save all" button calls ``on_save_all(attachments)``."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                  margin_top=8, margin_bottom=8, margin_start=20, margin_end=20)
    flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                       max_children_per_line=4, column_spacing=6, row_spacing=6)
    for att in attachments:
        chip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        chip.add_css_class("linked")
        chip.add_css_class("cloudy-mail-attachment")
        open_btn = Gtk.Button(tooltip_text=_("Open"))
        inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        inner.append(Gtk.Image.new_from_icon_name(_attachment_icon(att)))
        inner.append(Gtk.Label(label=att.get("name") or _("attachment"),
                               ellipsize=Pango.EllipsizeMode.MIDDLE, max_width_chars=24))
        size = int(att.get("size") or 0)
        if size:
            size_lbl = Gtk.Label(label=GLib.format_size(size))
            size_lbl.add_css_class("dim-label")
            size_lbl.add_css_class("caption")
            inner.append(size_lbl)
        open_btn.set_child(inner)
        open_btn.connect("clicked", lambda _b, a=att: on_open(a))
        chip.append(open_btn)
        if on_save is not None:
            save_btn = Gtk.Button(icon_name="document-save-symbolic",
                                  tooltip_text=_("Save…"))
            save_btn.connect("clicked", lambda _b, a=att: on_save(a))
            chip.append(save_btn)
        flow.append(chip)
    box.append(flow)
    if on_save_all is not None and len(attachments) > 1:
        all_btn = Gtk.Button(label=_("Save All…"), halign=Gtk.Align.START)
        all_btn.add_css_class("flat")
        all_btn.connect("clicked", lambda _b: on_save_all(list(attachments)))
        box.append(all_btn)
    return box


def _copy_to_clipboard(widget: Gtk.Widget, text: str) -> None:
    """Copy ``text`` and, if a toast overlay is in the ancestry, confirm it.

    Both reader hosts (the mail pane and the pop-out window) wrap their content
    in an ``Adw.ToastOverlay``; walk up to whichever one we're inside."""
    widget.get_clipboard().set(text)
    node = widget.get_parent()
    while node is not None and not isinstance(node, Adw.ToastOverlay):
        node = node.get_parent()
    if node is not None:
        node.add_toast(Adw.Toast(title=_("Copied %s") % text, timeout=2,
                                  use_markup=False))


def _on_address_link(label: Gtk.Label, uri: str) -> bool:
    # Our address links use a private "copy:<addr>" scheme so clicking copies
    # instead of trying to launch a handler. Returning True suppresses the
    # default (open-URI) behaviour.
    if uri.startswith("copy:"):
        _copy_to_clipboard(label, uri[len("copy:"):])
    return True


def _address_row(prefix: str, value: str) -> Gtk.Widget | None:
    """A dim "Prefix:" line whose addresses are each a click-to-copy link.

    Rendered as a single wrapping markup label so many recipients flow onto
    multiple lines naturally. getaddresses() splits RFC 5322 lists properly —
    a naive comma split broke display names like ``"Doe, John" <j@x>``."""
    addrs = [e for _n, e in getaddresses([value or ""]) if e]
    if not addrs:
        return None
    links = ", ".join(f'<a href="copy:{esc(a)}">{esc(a)}</a>' for a in addrs)
    row = Gtk.Label(xalign=0, wrap=True, use_markup=True)
    row.set_markup(f"{esc(prefix)} {links}")
    row.add_css_class("dim-label")
    row.add_css_class("caption")
    row.set_tooltip_text(_("Click an address to copy it"))
    row.connect("activate-link", _on_address_link)
    return row


# -- public builders -----------------------------------------------------
def build_message_content(msg: dict, on_open_attachment=None, on_rsvp=None,
                          *, on_save_attachment=None, on_save_all=None,
                          conversation: Gtk.Widget | None = None,
                          on_unsubscribe=None) -> Gtk.Widget:
    """Reader content: a fixed header (subject/sender/date) + the body view.

    ``on_open_attachment(att)`` (optional) is called when an attachment chip is
    clicked; without it, chips are hidden. ``on_save_attachment(att)`` /
    ``on_save_all(atts)`` add per-chip Save and "Save all". When the message
    carries a meeting invite (``msg["invite"]``) and ``on_rsvp`` is given, an
    Accept / Tentative / Decline bar is shown above the body.
    ``conversation`` (optional) is the thread strip shown above the body.
    ``on_unsubscribe(info)`` adds an Unsubscribe button when the message
    carries a usable ``List-Unsubscribe`` (``msg["unsubscribe"]``).
    Suitable for a reading pane or page.
    """
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

    header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                     margin_top=16, margin_bottom=10, margin_start=20, margin_end=20)
    box.append(header)

    subject = Gtk.Label(label=msg.get("subject") or _("(no subject)"),
                        xalign=0, wrap=True)
    subject.add_css_class("title-2")
    header.append(subject)

    if msg.get("from") or msg.get("received"):
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, margin_top=4)
        if msg.get("from"):
            who = Gtk.Label(label=sender_name(msg["from"]), xalign=0, hexpand=True, wrap=True)
            who.add_css_class("heading")
            line.append(who)
        if msg.get("received"):
            when = Gtk.Label(label=short_time(msg["received"]), xalign=1,
                             valign=Gtk.Align.START)
            when.add_css_class("dim-label")
            when.add_css_class("caption")
            line.append(when)
        header.append(line)

    # From / To / Cc / Bcc — each address spelled out in full and individually
    # clickable to copy it to the clipboard. From mirrors the recipient rows;
    # Bcc is normally only present on mail you sent.
    for prefix, value in ((_("From:"), sender_email(msg.get("from", ""))),
                          (_("To:"), msg.get("to")),
                          (_("Cc:"), msg.get("cc")),
                          (_("Bcc:"), msg.get("bcc"))):
        row = _address_row(prefix, value)
        if row is not None:
            header.append(row)

    # Outlook categories / Gmail labels, flag and importance as small pills.
    pills = []
    if msg.get("important"):
        pills.append((_("High importance"), "cloudy-mail-pill-important"))
    if msg.get("starred"):
        pills.append((_("Flagged"), "cloudy-mail-pill-flag"))
    for cat in msg.get("categories") or []:
        pills.append((cat, "cloudy-mail-category"))
    if pills:
        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                        margin_top=4)
        for text, css in pills:
            pill = Gtk.Label(label=text, ellipsize=Pango.EllipsizeMode.END,
                             max_width_chars=24)
            pill.add_css_class("cloudy-mail-pill")
            pill.add_css_class(css)
            strip.append(pill)
        header.append(strip)

    unsub = msg.get("unsubscribe")
    if unsub and on_unsubscribe is not None:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                      margin_top=4)
        note = Gtk.Label(label=_("This message is from a mailing list."),
                         xalign=0, wrap=True, hexpand=True)
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        bar.append(note)
        btn = Gtk.Button(label=_("Unsubscribe"), valign=Gtk.Align.CENTER)
        btn.add_css_class("pill")
        btn.add_css_class("small")
        btn.connect("clicked", lambda *_a: on_unsubscribe(unsub))
        bar.append(btn)
        header.append(bar)

    invite = msg.get("invite")
    if invite and on_rsvp is not None:
        from .event_view import build_invite_card

        bar = build_invite_card(invite, on_rsvp)
        bar.set_margin_start(20)
        bar.set_margin_end(20)
        bar.set_margin_bottom(6)
        box.append(Gtk.Separator())
        box.append(bar)

    attachments = msg.get("attachments") or []
    if attachments and on_open_attachment is not None:
        box.append(Gtk.Separator())
        box.append(_attachments_bar(attachments, on_open_attachment,
                                    on_save_attachment, on_save_all))
    if conversation is not None:
        box.append(Gtk.Separator())
        box.append(conversation)
    box.append(Gtk.Separator())
    box.append(_reader_body(msg))
    return box


# -- .eml (RFC 822) files ------------------------------------------------
def parse_eml(raw: bytes) -> dict:
    """An RFC 822 message (an ``.eml`` attachment / file) as the normalized
    message dict the reader renders. Attachments carry their bytes inline
    (``data``) — there's no server to fetch them from — and inline ``cid:``
    parts become ``inline_images``. Pure stdlib; safe on a worker thread."""
    import base64
    from email import policy
    from email.parser import BytesParser
    from email.utils import parsedate_to_datetime

    msg = BytesParser(policy=policy.default).parsebytes(raw or b"")
    received = ""
    try:
        when = parsedate_to_datetime(msg.get("date", ""))
        if when is not None:
            received = when.isoformat()
    except (TypeError, ValueError, IndexError):
        received = ""
    body_part = msg.get_body(preferencelist=("html", "plain"))
    body, is_html = "", False
    if body_part is not None:
        try:
            body = body_part.get_content()
        except (LookupError, KeyError, ValueError):
            body = (body_part.get_payload(decode=True) or b"").decode(
                "utf-8", "replace")
        is_html = body_part.get_content_type() == "text/html"
    inline, attachments = [], []
    for i, part in enumerate(msg.walk()):
        if part.is_multipart() or part is body_part:
            continue
        data = part.get_payload(decode=True) or b""
        cid = (part.get("content-id") or "").strip().strip("<>")
        filename = part.get_filename()
        if cid and not filename and part.get_content_maintype() == "image":
            inline.append({"content_id": cid,
                           "content_type": part.get_content_type(),
                           "content_bytes": base64.b64encode(data).decode()})
            continue
        if part.get_content_disposition() in ("attachment", "inline") or filename:
            if cid and is_html and f"cid:{cid}" in body:
                inline.append({"content_id": cid,
                               "content_type": part.get_content_type(),
                               "content_bytes": base64.b64encode(data).decode()})
                continue
            attachments.append({"id": f"eml:{i}",
                                "name": filename or _("attachment"),
                                "content_type": part.get_content_type(),
                                "size": len(data), "data": data})
    return {
        "id": "",
        "subject": str(msg.get("subject", "") or "") or _("(no subject)"),
        "from": str(msg.get("from", "") or ""),
        "to": str(msg.get("to", "") or ""),
        "cc": str(msg.get("cc", "") or ""),
        "received": received,
        "body": body,
        "body_html": is_html,
        "inline_images": inline,
        "attachments": attachments,
    }


def _reader_body(msg: dict) -> Gtk.Widget:
    """The message body plus, when remote images were neutralized in it, a
    slim banner offering to load them — for THIS message only (no global
    setting): the button just re-renders the same body with remote content
    allowed."""
    body = msg.get("body", "") or ""
    if not (msg.get("body_html", False) and _has_remote_images(body)):
        return _body_widget(msg)
    holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    banner = Adw.Banner(
        title=_("Some images were blocked to protect your privacy"),
        button_label=_("Load Images"), revealed=True)
    body_view = _body_widget(msg)  # remote content neutralized
    holder.append(banner)
    holder.append(body_view)

    def _load(_banner) -> None:
        nonlocal body_view
        banner.set_revealed(False)
        holder.remove(body_view)
        body_view = _body_widget(msg, load_remote=True)
        holder.append(body_view)

    banner.connect("button-clicked", _load)
    return holder


# -- printing ------------------------------------------------------------
def find_webview(widget):
    """The WebKit view inside a reader widget tree, or ``None``."""
    stack = [widget] if widget is not None else []
    while stack:
        w = stack.pop()
        if type(w).__gtype__.name == "WebKitWebView":
            return w
        child = w.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return None


def print_text_pages(text: str, lines_per_page: int) -> list[list[str]]:
    """Split plain text into pages of ``lines_per_page`` lines (the
    no-WebKit print fallback paginates by line)."""
    lines = (text or "").splitlines() or [""]
    per = max(1, int(lines_per_page))
    return [lines[i:i + per] for i in range(0, len(lines), per)]


def message_print_text(msg: dict) -> str:
    """Header block + plain-text body for the fallback printout."""
    head = [msg.get("subject") or _("(no subject)")]
    for label, key in ((_("From:"), "from"), (_("To:"), "to"),
                       (_("Cc:"), "cc"), (_("Date:"), "received")):
        if msg.get(key):
            head.append(f"{label} {msg[key]}")
    body = msg.get("body", "") or ""
    text = _to_text(body) if msg.get("body_html") else body
    return "\n".join(head) + "\n\n" + text


def print_message(parent, reader: Gtk.Widget | None, msg: dict) -> None:
    """Print the open message: WebKit's own print operation when the reader
    renders HTML (keeps the formatting and images), else a plain-text
    ``Gtk.PrintOperation`` (no WebKitGTK on this runtime)."""
    view = find_webview(reader)
    if view is not None:
        from gi.repository import WebKit

        op = WebKit.PrintOperation.new(view)
        op.run_dialog(parent)
        return
    text = message_print_text(msg)
    op = Gtk.PrintOperation()
    op.set_job_name(msg.get("subject") or "message")
    state = {}

    def begin(operation, ctx):
        layout = ctx.create_pango_layout()
        layout.set_font_description(Pango.FontDescription.from_string("Sans 10"))
        layout.set_text("X", -1)
        line_h = max(1, layout.get_pixel_size()[1])
        per = int(ctx.get_height() // line_h) - 1
        state["pages"] = print_text_pages(text, per)
        state["width"] = ctx.get_width()
        operation.set_n_pages(len(state["pages"]))

    def draw(_operation, ctx, page_nr):
        cr = ctx.get_cairo_context()
        layout = ctx.create_pango_layout()
        layout.set_font_description(Pango.FontDescription.from_string("Sans 10"))
        layout.set_width(int(state["width"] * Pango.SCALE))
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        layout.set_text("\n".join(state["pages"][page_nr]), -1)
        from gi.repository import PangoCairo

        cr.move_to(0, 0)
        PangoCairo.show_layout(cr, layout)

    op.connect("begin-print", begin)
    op.connect("draw-page", draw)
    try:
        op.run(Gtk.PrintOperationAction.PRINT_DIALOG, parent)
    except GLib.Error:
        pass
