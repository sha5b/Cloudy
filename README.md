<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Shahab Nedaei
-->

<div align="center">

<img src="data/icons/hicolor/256x256/apps/io.github.sha5b.Cloudy.png" width="128" alt="Cloudy logo" />

# Cloudy

**Microsoft 365 and Google — files, mail, calendar and chat — in one GNOME-native window.**

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](COPYING)
![Platform](https://img.shields.io/badge/Fedora%2044-GNOME%2050-3584e4)
![Toolkit](https://img.shields.io/badge/GTK4-Libadwaita-purple)
![Packaging](https://img.shields.io/badge/Flatpak-%26%20RPM-success)

[**Website**](https://sha5b.github.io/Cloudy/) · [**Download**](https://github.com/sha5b/Cloudy/releases) · [Privacy](https://sha5b.github.io/Cloudy/privacy.html) · [Terms](https://sha5b.github.io/Cloudy/terms.html)

</div>

---

A native **GTK4 / Libadwaita** super-app for Fedora that brings **Microsoft 365**
(OneDrive + Teams/SharePoint, Mail, Calendar, Chat, Teams channels + OneNote) and
**Google** (Gmail, Calendar, Drive, Chat) into one window — with live network-drive mounts that show up in the
file-manager sidebar, and a unified,
provider-agnostic **mail + calendar + chat** surface.

Cloudy does **not** reinvent sync engines. It *orchestrates* proven backends —
`rclone` for the FUSE file mounts, and **Microsoft Graph** / **Google REST** for
mail, calendar & chat — behind one adaptive UI.

## Screenshots

| Calendar | Files |
|---|---|
| ![Calendar](data/screenshots/calendar.png) | ![Files](data/screenshots/files-libraries.png) |

| Mail | In-app browser |
|---|---|
| ![Mail](data/screenshots/mail.png) | ![Browser](data/screenshots/files-browser.png) |

## Features

- **Microsoft 365** (OneDrive + Teams/SharePoint libraries) and **Google**
  (Gmail, Calendar, My Drive) accounts side by side.
- **Files** as live `rclone` FUSE mounts — two-way network drives that appear in
  the file-manager sidebar and an in-app browser (not synced copies). A drive
  you mount **stays mounted until you unmount it**, even after Cloudy quits;
  startup only brings back drives that died (reboot, crash). Right-click
  **Copy Share Link** for OneDrive / SharePoint files, and optional offline sync.
- **Mail**: read (HTML, remote images blocked until you allow them), compose
  with rich text, inline images and attachments of any size, drafts that
  autosave, reply / reply-all / forward that **keep your To/Cc/Bcc/subject
  edits**, scheduled send (Microsoft), archive / junk / delete with **Undo**,
  folders you can create / rename / delete, Outlook categories and Gmail
  labels, server-side search and unread / flagged / attachment filters, a
  conversation strip in the reader, `.eml` save and open, and
  **Me / Teams / Shared** mailbox sources. **Meeting invitations** render an
  invite card with Accept / Tentative / Decline and a Join link. Also:
  **Group by Conversation** (threaded list with counts), **sort** by date,
  sender, subject or importance (Microsoft), Outlook's **Focused / Other**
  inbox with "Move to Focused/Other", **automatic replies** (out of office),
  **rules / Gmail filters** incl. **Block Sender**, one-click **Unsubscribe**
  for mailing lists, **Print**, and **rich (HTML) signatures** per account.
  To/Cc/Bcc suggest from **all your saved contacts** and — as you type — your
  organisation's **directory** (Microsoft work, Google Workspace).
- **Contacts** (the header's people button, in its own window): your
  organisation's **Directory** (Microsoft work, Google Workspace), the people
  you work with most, people you've emailed, and your saved address book —
  browse A–Z, search on the server, contact cards with photo, save directory
  entries to your contacts, create / edit / delete, Outlook contact folders
  and Google contact groups, and **Email**, **Chat** (Teams) or **New Event**
  with one click. Pick recipients from it straight from the composer.
- **Activity** (the header's bell): what needs you — invitations awaiting a
  reply, @mentions and reactions, live meetings, recent mail and chats — in
  a side panel, with a badge when something is waiting.
- **Calendar**: **Day, Work week, Week and Month** views plus an agenda;
  **drag to reschedule** or resize; recurring events (edit one occurrence or
  the series); reminders, attendees (required / optional) and **free/busy**
  for Microsoft work accounts; Teams meeting links; attachments; show-as,
  private and time-zone options; per-calendar colours and visibility; RSVP
  with a message or a proposed new time; organizer **Cancel meeting**.
- **Chat**: a Teams-style messenger for **Teams chats** (work/school Microsoft
  accounts) and **Google Chat** (Workspace) — 1:1, group and meeting threads;
  send **any file** (drag-and-drop, paste, large uploads with progress);
  received files as proper chips with preview / open / download; GIFs, code
  snippets and cards; real **quoted replies**; any-emoji **reactions** (yours
  highlighted, and a notification when someone reacts to your message);
  edit / delete, pinned messages, @mentions, rich text, group management,
  search, and a "new messages ↓" pill that never yanks you away from what
  you're reading.
- **Your presence**: while Cloudy runs, colleagues see you **Available** (Away
  after 5 minutes idle) — no Teams client needed. Set Busy, Do not disturb, Be
  right back, Appear away or Appear offline from the chat header.
- **Teams** (Microsoft work/school): pick a **team** to browse its **channels**,
  read and post in threads, or open its **Notes** tab — the team's **OneNote**
  notebook, with sections and pages you can read and edit.
- **Overview**: an at-a-glance dashboard across every account — upcoming
  events, recent mail, file changes, pinned mailboxes/calendars, and an
  **Activity** feed of recent chats and starred channels.
- **Adaptive**: works from phone width (360 px) to a wide desktop; the app
  icon follows the system light/dark style.
- **Desktop integration**: system `mailto:` / `.ics` / `.eml` handler and
  notifications (with Do Not Disturb, quiet hours and per-chat mute).
- **Secrets** stored via **libsecret** — never plaintext. No telemetry; the
  committed repo ships zero credentials.

## Install

Built and tested for **Fedora 44 (GNOME 50)**.

```bash
# Flatpak (single-file bundle from a release):
flatpak install --user ./io.github.sha5b.Cloudy.flatpak

# RPM:
sudo dnf install ./cloudy-*.noarch.rpm
```

See the [releases page](https://github.com/sha5b/Cloudy/releases).

## Build from source

```bash
# 1. Install everything (toolchain + host backends + Flatpak runtime):
make bootstrap

# 2a. Build, install, and run locally:
make run

# 2b. …or build a sandboxed Flatpak:
make flatpak flatpak-run

# 2c. …or build distributable artifacts (RPM + .flatpak) into release/:
make release
```

Common targets: `make build`, `make test`, `make lint`, `make clean`. Dev
toolchain is user-space (`meson`/`ninja` via `pip --user`). OAuth client IDs are
baked at build time or supplied via `.env` — see [docs/SECRETS.md](docs/SECRETS.md).

## Documentation

- [docs/HANDOFF.md](docs/HANDOFF.md) — current status, gotchas, backlog
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · [docs/AUTH.md](docs/AUTH.md) · [docs/SECRETS.md](docs/SECRETS.md) · [docs/BUILDING.md](docs/BUILDING.md) · [docs/MODULES.md](docs/MODULES.md) · [docs/ROADMAP.md](docs/ROADMAP.md)

## Legal

- [Privacy Policy](https://sha5b.github.io/Cloudy/privacy.html) · [Terms of Service](https://sha5b.github.io/Cloudy/terms.html)
- Licensed under the **GNU General Public License v3.0 or later** — see [COPYING](COPYING). Each source file carries an SPDX identifier.
- Cloudy is an independent project, **not affiliated with Microsoft or Google**. All trademarks belong to their respective owners.

## Credits

- Logo and app icon designed by **Johannes Krumböck** — [krumboeck.xyz](https://krumboeck.xyz/)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
