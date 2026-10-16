# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Shared image decoding for the inline-image surfaces (mail/chat/teams/editor)."""

from __future__ import annotations

import io


def thumbnail_texture(data: bytes, max_edge: int):
    """Decode image bytes into a ``Gdk.Texture`` downscaled so its longest side
    is at most ``max_edge`` px.

    The downscale happens *during* decode (the loader's ``size-prepared``
    signal), so a huge source image (a OneNote scan, a high-res screenshot) is
    never fully decoded into memory — keeping the GPU upload under the texture
    limit and stopping an over-large image from OOM-ing the renderer. Raises
    ``ValueError`` if the bytes can't be decoded.

    This helper uses GDK and must run on the GTK main thread."""
    from gi.repository import GdkPixbuf

    loader = GdkPixbuf.PixbufLoader()

    def _on_size(ldr, w, h):
        if w <= 0 or h <= 0:
            return
        scale = min(1.0, max_edge / w, max_edge / h)
        if scale < 1.0:
            ldr.set_size(max(1, int(w * scale)), max(1, int(h * scale)))

    loader.connect("size-prepared", _on_size)
    try:
        loader.write(data)
    finally:
        try:
            loader.close()  # always close, or GdkPixbuf warns on finalize
        except Exception:  # noqa: BLE001 - write() already reported the error
            pass
    pix = loader.get_pixbuf()
    if pix is None:
        raise ValueError("undecodable image")
    return _pixbuf_texture(pix)


def _pixbuf_texture(pix):
    """``Gdk.Texture`` from a pixbuf without the deprecated
    ``Gdk.Texture.new_for_pixbuf`` (GTK 4.20): wrap its pixels as a
    ``Gdk.MemoryTexture`` directly — no PNG round-trip."""
    from gi.repository import Gdk

    fmt = (Gdk.MemoryFormat.R8G8B8A8 if pix.get_has_alpha()
           else Gdk.MemoryFormat.R8G8B8)
    return Gdk.MemoryTexture.new(
        pix.get_width(), pix.get_height(), fmt,
        pix.read_pixel_bytes(), pix.get_rowstride())


def shrink_image_bytes(data: bytes, max_edge: int) -> bytes:
    """Thread-safe image downscale using Pillow.

    Decodes ``data`` (PNG/JPEG/etc.), scales it so the longest edge is at most
    ``max_edge`` px, and returns PNG bytes. This is safe to call from worker
    threads because it does not touch GDK/GTK. Raises ``ValueError`` on
    undecodable input."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise ValueError("Pillow is required for thread-safe image scaling") from exc

    img = Image.open(io.BytesIO(data))
    img.thumbnail((max_edge, max_edge))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def texture_from_png_bytes(data: bytes):
    """Create a ``Gdk.Texture`` from PNG bytes. Must run on the GTK main thread."""
    from gi.repository import Gdk, GLib

    return Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
