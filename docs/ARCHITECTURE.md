<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Shahab Nedaei
-->

# Architecture

Cloudy is a GNOME-native (GTK4 / Libadwaita) Python application that
**orchestrates** existing Linux backends rather than reimplementing sync or mail
protocols. It is modeled on [Alpaca](https://github.com/Jeffser/Alpaca): pure
Python (PyGObject), Meson build, Blueprint UI compiled into a GResource, packaged
as a Flatpak on the GNOME runtime, with an "instance manager + provider
class" module pattern.

## High-level picture

```
                        ┌──────────────────────────────────────┐
                        │  Cloudy (Flatpak, sandboxed UI)    │
                        │                                        │
   Adw.NavigationSplitView ── sidebar (accounts / modules)       │
                        │   └─ content stack (Files/Mail/Cal/Chat/Teams)│
                        │                                        │
   core/  ── module engine · account registry · secrets · auth   │
                        │                                        │
   modules/ ─ microsoft365 · gmail · eds_reader (opt.)           │
                        └───────────────┬────────────────────────┘
                                        │ D-Bus
            ┌───────────────────────────┴───────────────────────────┐
            │            Host (outside the sandbox)                  │
            │  sync/mount daemons: onedrive (abraunegg) · onedriver  │
            │  · rclone (each mount in its own systemd user scope)   │
            └────────────────────────────────────────────────────────┘
```

**Why the split?** FUSE mounts do not work cleanly from inside a Flatpak
sandbox (a mount made there is invisible to the host file manager). The design
runs the mount daemons **on the host** (`flatpak-spawn --host`), each in its own
systemd user scope so it outlives the app.

## Process model

| Component | Where it runs | Language | Talks to |
|---|---|---|---|
| Cloudy UI | Flatpak sandbox | Python / PyGObject | D-Bus, libsecret portal, Graph/Gmail HTTPS |
| `onedrive` (abraunegg) | host user systemd unit | D (binary) | OneDrive/SharePoint via Graph |
| `onedriver` | host user systemd unit | Go (binary) | OneDrive via Graph (FUSE on-demand) |
| `rclone` (optional) | host | Go (binary) | OneDrive via Graph (VFS mount) |

## Layers inside the app

### 1. Shell (`src/application.py`, `src/window.py`)
- `Adw.Application` subclass; single-instance; actions (`quit`, `preferences`,
  `about`) and accelerators.
- `Adw.NavigationSplitView` shell: sidebar lists accounts and module surfaces;
  the content side is an `Adw.ViewStack` switched per module.
- Adaptive (small-window friendly) per the GNOME HIG.

### 2. Core (`src/core/`)
- **`interfaces.py`** — the stable contracts. `ServiceModule` plus capability
  mix-ins `FilesCapability`, `MailCapability`, `CalendarCapability`,
  `ChatCapability`, `TeamsCapability` (Teams channels + OneNote). Modules are
  decoupled from the shell through these.
- **`account_registry.py`** — analogous to Alpaca's `instance_manager.py`. Holds
  configured accounts, persists non-secret state in GSettings, emits change
  signals the UI binds to.
- **`plugin_engine.py`** — module discovery. Starts as a simple dynamic-import
  registry over `src/modules/`; designed to migrate to **`libpeas-2`** once the
  interfaces stabilize (see [MODULES.md](MODULES.md)).
- **`secrets.py`** — libsecret wrapper (Secret Service portal inside Flatpak).
  Stores OAuth/MSAL token caches; never plaintext.
- **`presence.py`** — publishes the user's Teams presence (Microsoft
  work/school): a `setPresence` session (Available / Away after 5 minutes of
  GNOME idle time, refreshed every 4 minutes, cleared on quit) and the manual
  `setUserPreferredPresence` status behind the chat header's status picker.
- **`mount_state.py`** — the one cached snapshot of what is mounted and alive;
  nothing else reads the mount table.
- **`theme_icon.py`** — keeps the system app icon on the logo variant that
  matches the colour scheme (per-user copy in `$XDG_DATA_HOME/icons`).
- **`auth/`** — `msal_graph.py` (MSAL device-code / PKCE for Microsoft Graph)
  and `google_oauth.py` (Google OAuth2 for Gmail). See [AUTH.md](AUTH.md).

### 3. Modules (`src/modules/`)
**A module is a provider = one account = one login.** It implements
`ServiceModule` plus one or more capability mix-ins, and surfaces *all* of them
from a single authentication. The shell renders surfaces per capability, not per
module.

- **`microsoft365/`** — one Microsoft Graph login surfacing five capabilities:
  Files (OneDrive/SharePoint/Teams), Mail, Calendar, Chat (Teams chat), and
  Teams (channels + the team OneNote notebook) — the last two on work/school
  accounts. **OneDrive is the Files capability, not a separate account.** Files
  orchestrates `abraunegg/onedrive` (selective sync) + `onedriver`/`rclone`
  (on-demand); mail/calendar/chat/teams use the shared Graph client. (`module.py`
  + `files.py` + `graph.py` + `abraunegg.py`.)
- **`gmail/`** — the Google provider: Gmail + Google Calendar + Google Chat
  (Workspace accounts) from one Google login.
- **`eds_reader/`** (optional) — read calendars/contacts the user already
  configured in GNOME Online Accounts via Evolution Data Server.

### 4. Widgets (`src/widgets/`)
Reusable GTK4 subclasses (account rows, file rows, sync-status badges).

## Authentication UX

Sign-in opens the user's **system browser** (auth-code + PKCE via a loopback
redirect); no credentials touch the app, and tokens land in libsecret. Cloudy
ships its own **multi-tenant client ID** so there is **no manual app
registration** — one click → browser → consent → done. Device-code is the
headless fallback. See [AUTH.md](AUTH.md).

## Files in the file manager: the "network folder" model

The user's mental model is a **mapped network drive**: pick a Teams/SharePoint
library and it just **appears in Nautilus** (under *Other Locations / Network*
and the sidebar). We get that automatically by **mounting**, not by writing
shell code:

- A library is exposed as a **GVfs / GMount** (via `onedriver` FUSE, `rclone
  mount`, or the GNOME OneDrive gvfs backend). Any GMount shows up in Nautilus's
  Network + sidebar **with no extra integration** — the same way GNOME Online
  Accounts' OneDrive appears today.
- So the flow is: **select a Teams library in Cloudy → we mount it → it
  appears in the file manager.** On-demand (network-drive-like) is the default
  for Teams/SharePoint; full local sync (abraunegg) is the opt-in alternative.
- Extras (upload status, *Copy Share Link*) live in the in-app Files browser;
  there is no file-manager extension.

This keeps the heavy lifting in proven mount backends and limits our custom shell
code to the value-add layer.

## Key external decisions (web-verified June 2026)

- **Runtime**: `org.gnome.Platform` **50** (Fedora 44 ships GNOME 50; the 48
  runtime reached EOL on 2026-03-24).
- **Exchange**: **Microsoft Graph only.** EWS soft-blocks 2026-10-01 and is fully
  retired 2027-04-01.
- **On-demand files**: Linux has no kernel cloud-filter API (no CFAPI/File
  Provider equivalent), so on-demand is approximated with FUSE (`onedriver`) or
  rclone's VFS cache. `abraunegg/onedrive` 2.5.x also advertises a Windows-style
  on-demand mode now. True placeholder/overlay semantics are **not achievable**.

See [RESEARCH.md](RESEARCH.md) for the full findings and sources.
