<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Shahab Nedaei
-->

# Cloudy — Handoff / Continue Here

Cloudy is a **GTK4 / Libadwaita (Python / PyGObject)** super-app for **Microsoft 365 (OneDrive + Teams/SharePoint, Mail, Calendar)** and **Google (Gmail, Calendar, Drive)** on Fedora 44 (GNOME 50). It orchestrates proven backends (rclone for mounts; Microsoft Graph / Google REST for mail/calendar) rather than reimplementing them. Read `docs/ARCHITECTURE.md`, `docs/AUTH.md`, `docs/SECRETS.md`, `docs/ROADMAP.md` for depth.

## Current status (v0.3.5 + the 2026-10-16 pass below)

Working and shipped (RPM + Flatpak; `make release` reinstalls the user Flatpak so the running app == release):
- **Sign-in** (Microsoft via MSAL, Google via loopback+PKCE), tokens in libsecret.
- **Files** = rclone FUSE mounts: OneDrive + Teams libraries (MS) and My Drive + Shared with me + Shared Drives (Google), with Mount↔Unmount, an in-app `Adw.NavigationView` browser, and `recent_changes` (bounded scan) feeding the Dashboard.
- **Mail** with Me/Teams/Shared sources, shared-mailbox add, pagination, Unread virtual folder, per-account folder memory, multi-select + arrow-nav + delete, search, CC/BCC, read-receipt request (MS), inline re-sign-in on scope errors, pop-out message window.
- **Calendar** with Me/Teams/Shared sources, month grid + agenda, past events, RSVP for **both** MS and Google, "Live now" marker, multi-select/search/delete. Meeting-invite emails show an invite card with Accept/Tentative/Decline: Microsoft invites are detected as Graph `eventMessage`s (`$expand=microsoft.graph.eventMessage/event`) and answered via the real `/me/events/{id}/accept…` action (`sendResponse: true`, so organizer tracking updates); plain `.ics` invites keep the iMIP `METHOD:REPLY` path (`core/ics.py`). **Both providers aggregate secondary/shared-in calendars** into the Me source, and the notifier badges the Calendar tab with unanswered invitations (+ a "You're invited" banner).
- **Chat** (MS Teams chats; Google Chat Workspace-only) and **Teams** (channels + OneNote) capabilities, work/school MS only — hidden for personal accounts.
- **Activity** (header bell panel since 2026-10-16; was the first tab): aggregates recent mail + upcoming/unanswered invites + recent chats + Teams reacted/mentioned.
- **Dashboard** (Pinned / Upcoming / Recent mail / Recent file changes, + Activity feed for work MS accounts), **Command palette** (Ctrl+K), **persistent offline cache**, **notifications** with DND/quiet-hours/relevance-tiers/per-source mute/digest batching, secrets, rclone auto-provision. (The Nautilus extension + D-Bus status service were removed in 2026-10; drives still appear in the file-manager sidebar via a GTK bookmark.)
- 0.2.4 added RSVP + Activity; 0.2.5 added fuller mail headers, pop-out message window, accurate chat presence; 0.2.8 added per-account client cache, in-place Mail/Chat list updates, M365 share-link path resolution, RFC 5545 iCalendar parsing, pinned/checksum rclone provisioning, and Graph calendar/OneNote fixes; 0.2.9 added invite→calendar sync (mail RSVP updates your own calendar, cancellations removable), mail organization (right-click mark-unread/flag/move-to-folder, drafts save + resume), cache invalidation on every write (fixes stale event times), the /etc/localtime IANA timezone fix (CEST 400), the run_async toplevel-window fix (modals stuck on spinner), parser hardening, and the GraphClient per-domain split (graph_http/files/mail/calendar/chat/teams).
- 0.3.2 (full Graph/Google client audit) added Graph-native meeting-invite cards + RSVP with organizer tracking, the pending-invitation Calendar badge/notification, nested Outlook mail folders, secondary-calendar aggregation for Microsoft, upload-session sends for >3 MB attachments, replies that keep the quoted thread (`comment`, not `message.body`), native Graph forward (keeps inline images/attachments), `Group.ReadWrite.All` (group replies 403'd on read-only; re-sign-in needed), chat-file permission grants (recipients could never open sent files), a fully async Nautilus extension (the sync `ManagedRoots` D-Bus call froze Nautilus), and the Google fixes: `calendar.calendarlist.readonly` scope (calendar list always 403'd), chat edit `updateMask`, own-message detection via OIDC `sub`, charset-aware body decoding, event pagination, rotated-refresh-token persistence, granular-consent 403 → "Re-sign in".
- 0.3.3 made chat threads tell the whole story: Graph `systemEventMessage`s (member added — with the Teams-style shared-history suffix computed from `visibleHistoryStartDateTime` —, removed, left, chat renamed, call started/ended) render as centered status rows (`_system_event_row` in `graph_chat.py` → `_system_row` in `chat_view.py`; unknown event kinds are hidden, not noise), and deleted messages keep a dim "X deleted this message" tombstone (row flag `deleted`) instead of being filtered out of the page. Neither row type gets the message context menu/selection.

**Verification convention** (applies to nearly every change below): GUI cannot be driven from a headless/agent shell (Wayland handoff kills the wrapper shell, exit 144). So changes are verified by `make build` + `make test` (4–5 meson validators + the `tests/unit/` logic suite, 153 tests) + `make lint` (py_compile) + `make ruff` + a **headless import/instantiate smoke test** (`gi.require_version` then import/instantiate each widget module — `window.py`/`application.py` can't be imported standalone, their `Gtk.Template` needs the compiled gresource), then the user runs `make run`/`make flatpak-run` to eyeball. "Not yet eyeballed" boilerplate is omitted per-entry below.

---

## Latest pass (2026-10-16) — cleanup, parity, presence (uncommitted until reviewed)

What changed, in one place (details in CHANGELOG "Unreleased" and the
sections below):
- **Mounts** run in their own systemd user scope and outlive the app (root
  cause of "drives drop / slow startup"); longer listing/file caches; locked +
  atomic `mounts.json`/bookmark writes. See "Mount daemons live in their own
  systemd user scope" below.
- **Nautilus extension + D-Bus status service removed**; Copy Share Link moved
  into the in-app browser.
- **Chat**: Teams-parity pass (files any size, quoted replies, reactions,
  pins, GIF/code/cards, scroll anchoring + "new messages" pill), then
  presence publishing (`core/presence.py`) + modified-since polling +
  reaction notifications. No "Open in Teams" hop — Cloudy is the client.
- **Calendar**: Day/Work week/Week time grid (`month_grid.TimeGrid`), drag to
  reschedule, recurrence, free/busy, attachments, colours, search. View mode +
  hidden calendars persist in `~/.config/cloudy/calendar-view.json`.
- **Mail**: reply/forward keep edits, archive/junk/Undo, folder CRUD,
  categories/labels, server filters, autosaved drafts, scheduled send (MS),
  `.eml` save/open (`application._open_eml`).
- **UI sweep**: responsive to 360 px (breakpoints; calendar too), HIG
  capitalization, Keyboard Shortcuts dialog, confirmations for destructive
  actions, Ctrl+I/Ctrl+U mark read/unread.
- **Icons**: generated from `data/icons/logo-source.svg` by
  `scripts/make-icons.py`; theme-aware via `core/theme_icon.py`.
- **Account ids are never reused** (`AccountRegistry.new_id` random suffix);
  removal purges `"<id>:"` cache entries.
- **Re-consent needed**: `Presence.ReadWrite` (Microsoft) — existing accounts
  sign out → in once.
- **Not yet eyeballed live**: everything above passed `make test` + headless
  widget smokes/offscreen renders only. Live-check lists are in each feature
  section.
- **Contacts + mail gaps (built, 2026-10-16, second half)** — see the
  section "Contacts tab, recipient suggestions, mail gaps" below.
- **Header redesign + server contacts (2026-10-16, late)** — five tabs
  (Files/Mail/Calendar/Chat/Board), Activity → header bell panel, Contacts →
  own window with Directory/Frequent/Other/My Contacts sources. See
  "Header redesign + contacts from the server" below.
- **Re-consent bundle**: `Presence.ReadWrite` + `MailboxSettings.ReadWrite`
  + `User.ReadBasic.All` (Microsoft) and `contacts` (write) + `directory.readonly` +
  `gmail.settings.basic` (Google) — one Sign Out → Sign In per account.

### Header redesign + contacts from the server (2026-10-16, late)
User feedback: "contacts are not loaded — I want the ones from the servers"
and "the tab bar looks ridiculous" (seven unevenly spaced tabs + two bundled
tab icons rendering as blank boxes).
- **Tabs** (`widgets/account_header.py`): `TAB_ORDER` = Files, Mail,
  Calendar, Chat, Board (`account_tabs(caps, is_personal=)` drops Chat/Board
  for consumer accounts); `initial_tab()` = remembered tab, else **Mail**.
  Header: Refresh at the start; **people** button (Contacts) + **bell**
  (Activity) at the end. Below 760sp the switcher goes to Adw's NARROW
  policy (icon over label — "Cal…"/"Bo…" ellipsized otherwise); below
  560sp it's swapped for the account name + a bottom `ViewSwitcherBar`.
  Only the last matching breakpoint applies, so each narrower one repeats
  the wider ones' setters.
- **Activity** = `Adw.OverlaySplitView` (sidebar at END, `pin_sidebar=True`
  — without it every breakpoint (un)collapse hid/showed the panel on its
  own) wrapping the account page; `BellButton.button.active` ↔
  `show-sidebar` (bidirectional). Docked ≥920sp, overlaid below, full width
  below 560sp (`sidebar-width-fraction` 1.0 + huge max width) with its own
  back button. `ActivityView(columns=1, on_items=)` — panel mode drops the
  section blurbs, wraps titles, keeps times whole. Badge =
  `activity_view.attention_count(items, seen)`: invites awaiting a reply +
  mentions/reactions newer than the last panel open (`_activity_seen`,
  in-memory); seeded from `notifier.pending_invites_count` before the feed
  loads. The ActivityView is built on account show (it used to be the
  default tab, so no extra network cost).
- **Contacts window** (`widgets/contacts_window.py`): non-modal
  `Adw.Window`, one per account (`window._contacts_windows`), size in
  `~/.config/cloudy/contacts-window.json`, Escape closes, Ctrl+F searches,
  initial focus on the search entry (otherwise the first row grabbed focus,
  got selected and — on a narrow window — opened its card). Pick mode
  (`open_contacts(account, pick_fn=)`): the composer's To/Cc/Bcc fields have
  an address-book icon (`RecipientEntry.enable_address_book`) → card shows
  only **Add to Recipients** → `RecipientEntry.add_recipient`.
- **Deep links**: `AccountSurfacesMixin.open_account_tab` (mixin so it's
  unit-testable without the template) routes "activity" → panel,
  "contacts" → window, anything else → the tab if present. Command palette
  lists the tabs + Activity + Contacts. Window actions `win.activity`
  (Ctrl+Shift+A) and `win.contacts` (Ctrl+Shift+C), in the Shortcuts dialog.
- **Contact sources** (`core.contacts.contact_sources` /
  `available_sources` / `SOURCE_METHODS`): MS work = Directory, Frequent,
  My Contacts; MS personal = Frequent, My Contacts; Workspace = Directory,
  Other Contacts, My Contacts; consumer Gmail = Other Contacts, My Contacts
  (first = default; a client lacking a page method doesn't offer that
  source — `clients.client_class_for` probes the class without building
  auth). Graph: `list_directory_page` (`/users?$select=…&$top=999&$orderby=
  displayName`, nextLink paging, 403 on the extended `$select` → retry with
  `USER_SELECT_BASIC`), `search_directory_users` (`$search="displayName:q"
  OR "mail:q"`, `$count=true`, `ConsistencyLevel: eventual`), `user_photo`,
  `list_frequent_page` / `search_frequent` (`/me/people`, persons only).
  Google: `list_directory_page` / `search_directory_users`
  (`listDirectoryPeople` / `searchDirectoryPeople`,
  `DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE`), `list_other_contacts_page` /
  `search_other_contacts` (readMask limited to names/emails/phones/photos).
  Server entries carry `source` + `read_only`; the card hides Edit/Delete
  and shows **Save** (= `create_contact(copy_fields(c))`). Cache keys:
  My Contacts unchanged (`<id>:contacts:list:<group|all>`), others
  `<id>:contacts:list:<source>`. Empty / scope / error states are full-pane
  status pages in the list column (`_list_stack` "status").
- **Why contacts "didn't load"**: the tab listed only `/me/contacts` (the
  personal Outlook folder) — empty for most work users, so it said "No
  contacts yet." No scope or cache bug found: Google reads still work on
  `contacts.readonly` tokens (GoogleAuth ignores the requested scopes; a
  granular-consent 403 is caught by `is_scope_error`), and MSAL returns no
  token for unconsented scopes → "Sign In Again".
- **Recipient pool**: `RecipientSource` merges the cached Directory list
  (`<id>:contacts:list:directory`) into the suggestions;
  `GraphClient.search_directory` adds `/users` hits when `/me/people` has
  fewer than the limit (errors ignored — no scope, personal account).
- **Icons**: `cloudy-chat-symbolic` / `cloudy-board-symbolic` redrawn as
  plain single-colour paths (the old half-opacity layers rendered as a grey
  block). The "blank boxes" in the earlier renders were the harness: its
  StubApp used another application id, so `/io/github/sha5b/Cloudy/icons`
  wasn't on the icon theme path — the real app resolves them.
- **Scope**: `User.ReadBasic.All` (`SCOPES_DIRECTORY`) added to the bundled
  Microsoft sign-in — another reason for the one Sign Out → Sign In.
- **Live-check**: (1) re-consent a work account → Contacts opens on
  Directory with the whole tenant; scroll to page 2 (>999 users), Enter-search
  a surname, open someone → photo, Save → appears in My Contacts; (2) a
  tenant that hides `department`: list still loads (basic select retry);
  (3) un-reconsented account → Directory shows Sign In Again, Frequent/My
  Contacts still work; (4) Workspace → Directory; consumer Gmail → Other
  Contacts; (5) bell badge counts an invite + a fresh @mention, opening the
  panel drops the mention; resize 1440 → 900 → 360 with the panel open;
  (6) composer To field → address-book icon → Add to Recipients (twice);
  (7) dashboard/palette "Contacts"/"Activity" entries and notification
  clicks land on the new surfaces; (8) Ctrl+Shift+A / Ctrl+Shift+C.

### Contacts tab, recipient suggestions, mail gaps (2026-10-16)
- **Contacts capability** (`interfaces.ContactsCapability`, both modules) →
  `widgets/contacts_view.py` (split view, A–Z sections via a header func,
  paging on scroll, Enter = server search, group dropdown, card with
  Email/Chat/New Event, Edit/Delete) + `widgets/contact_editor.py`
  (non-modal `EditorWindow`). *Superseded the same day*: Contacts is no longer
  a tab — see "Header redesign + contacts from the server" below.
  Cache keys `<id>:contacts:list:<group>`, `<id>:contacts:groups`,
  `<id>:contacts:pool`; every write calls `invalidate_cached(app, id,
  "contacts")`. Shapes in `core/contacts.py` (pure).
- **Clients**: `graph_contacts.py` (contacts, contact folders, People search,
  DL expansion via `/groups?$filter=mail eq` + `transitiveMembers`),
  `graph_mail_settings.py` (automatic replies, messageRules, Block sender →
  Junk, Focused override); `gmail/google_people.py` (connections, groups via
  `memberResourceNames` + `people:batchGet`, etag-guarded `updateContact`,
  `searchDirectoryPeople`), `gmail/google_settings.py` (vacation, filters,
  Block → Trash). `list_messages_page(sort=)` (Graph `$orderby` + a lead
  `$filter` clause on the same property; a 400 on a non-date sort falls back
  to date order); `get_message` now returns `unsubscribe` (Graph via
  `$select=internetMessageHeaders`).
- **`widgets/recipient_entry.py`**: `RecipientEntry` (a `Gtk.Entry`, so
  callers keep `get_text()`), suggestion popover, 250 ms debounce +
  generation counter for stale directory answers, capture-phase keys so
  Escape closes the popover not the composer. `RecipientSource` per window.
  Use `core.contacts.recipient_addresses()` (handles `;` and quoted names)
  instead of `getaddresses` for recipient fields.
- **Mail view**: `group_threads` (`core/mailtools.py`) drives the threaded
  list — heads keyed `thread:<conversation id>`, children by message id, so
  `patch_listbox` stays incremental; a collapsed head acts on every message
  of the thread (`_thread_mids`). A non-default sort is transient (not merged
  into the cache, no live merge). View options live in
  `~/.config/cloudy/mail-view.json` (no GSettings key); tests patch
  `mailtools.load/store_mail_view_prefs`. Signature: `Account.signature_html`
  (rich) + `signature` (plain fallback), edited in `mail_settings.SignatureWindow`.
- **`source_nav.clear_listbox` only removes rows now** — a list with a header
  func also parents its header widgets in the listbox ("Tried to remove
  non-child" otherwise).
- **Not feasible / not done**: Outlook *personal contact groups* (contact
  lists) aren't in Graph v1.0 — only contact folders; Gmail can't sort or
  file filters into Spam (the API refuses SPAM in filters), Gmail filters
  have no on/off and no in-place edit; editing an existing rule is
  delete + create; pictures in signatures are dropped; Graph rule conditions
  beyond sender/subject are shown but not editable.
- **Known**: the composer and the mail reader header are still wider than
  360 px (the rich-editor toolbar is 388 px; the reader header with Archive
  needs 422 px) — pre-existing, not from this pass.
- **Live-check list**: (1) re-consent both providers once; (2) Contacts: page
  through a large address book, search, open a Google contact with a photo,
  create/edit/delete, create/delete a folder/group, Email/Chat/New Event;
  (3) To field: type 2+ letters of a colleague not in contacts → directory
  hit (MS work, Workspace); consumer Gmail shows only saved contacts; pick a
  Google group → members; Ctrl+Enter on a DL → members; (4) Automatic
  replies on/off + scheduled, both providers (Graph returns times in UTC?
  verify); (5) Rules: create, toggle, delete; Block Sender on a mail → rule
  + message in Junk/Trash; (6) Focused/Other filter + Move to Other (check
  the override appears in Outlook web); (7) sort by Sender/Subject/
  Importance with the Unread filter (confirm no 400 fallback), Load older
  keeps the order; (8) Group by Conversation with live new mail; (9)
  Unsubscribe on a real newsletter (one-click, mailto, web); (10) Print with
  and without WebKit; (11) rich signature in new/reply/forward.

## Standing gotchas & known limitations

### Mount state — read the snapshot, never the system
- **`core/mount_state.py::MountState.get()` is the only thing that may ask the
  system what is mounted.** It owns one snapshot (`mounted`, `healthy`,
  `health(path)`) and refreshes it on startup, on `Gio.UnixMountMonitor` mount
  events, after Cloudy mounts/unmounts, and on a 5-minute fallback tick (a
  Flatpak sandbox gets no events for host mounts). Reading it is pure memory —
  safe on the GTK thread, and free however often Nautilus asks.
- The two raw probes are `mounts.read_mount_table()` and
  `mounts.read_process_cmdlines()`. **Both block** (host subprocesses in
  Flatpak); only `MountState` and worker-thread code in `mounts.py` may call
  them. Stub these two in tests — never let a test read the real mount table.
- **Never `stat`/`ismount`/`resolve` a mountpoint.** A stale FUSE endpoint makes
  the call hang in the kernel, uninterruptibly. Every check is a string compare
  against the snapshot.
- **A stale mount must be detached at once**, which `refresh_blocking()` does
  for remembered Cloudy mountpoints. Cloudy writes each mountpoint into
  `~/.config/gtk-3.0/bookmarks`, so a dead endpoint is stat'd by the Nautilus
  sidebar, every GTK file chooser and Shell search — one dead daemon freezes
  file handling across the desktop. This is the freeze users report.
- **GIO reports an rclone mount as local** (`filesystem::type: fuse`,
  `filesystem::remote: FALSE`; only `fuse.sshfs` is in glib's remote list). So
  Nautilus's `show-image-thumbnails`/`show-directory-item-counts` `local-only`
  defaults treat a cloud drive like a local disk and thumbnail/count every
  file — and under `--vfs-cache-mode full` each thumbnail downloads the file.
  There is no app-side lever for this; it is a user setting
  (`gsettings set org.gnome.nautilus.preferences show-image-thumbnails never`).
- **Mount daemons live in their own systemd user scope** (`MountManager._detached_prefix`:
  `systemd-run --user --scope --collect … rclone mount … --daemon`). GNOME
  D-Bus-activates Cloudy into `dbus-:1.x-io.github.sha5b.Cloudy@0.service`
  (`KillMode=control-group`), so before this every `rclone mount --daemon` —
  forked and setsid'd but still in that cgroup — was killed when the app quit,
  and each launch had to remount everything (the "slow / not staying mounted"
  report). Now drives stay up until the user unmounts or logs out; startup only
  remounts what died. Falls back to a plain `--daemon` when no systemd user
  manager is reachable (probed once per process).
- **`mounts.json` and the GTK bookmarks file are written under `_files_lock`
  with an atomic rename** — the startup remount runs mounts in parallel, and
  unsynchronized read-modify-write lost entries.
- **The Nautilus extension and the D-Bus status service were removed.** The
  sidebar entry is just the GTK bookmark; *Copy Share Link* lives in the in-app
  browser's right-click menu (Microsoft only). `provisioner.remove_legacy_nautilus_extension`
  deletes a per-user copy an older release installed.

- **The app icon follows the colour scheme** (`core/theme_icon.py`): icon themes
  have no dark/light app-icon mechanism, so on every `Adw.StyleManager` `dark`
  flip we copy the matching variant (bundled in the gresource, SVG + 8 PNG
  sizes — PNGs because this system's GdkPixbuf has no SVG loader, and a system
  PNG would win exact-size lookups) into `$XDG_DATA_HOME/icons/hicolor`, which
  shadows the installed icon. Skipped in Flatpak (can't write the host dir).
  The uninstall script removes the copies. Generated by `scripts/make-icons.py`.

### Architecture / conventions
- **Tabs are built lazily** (`window._build_tab`, driven by
  `notify::visible-child-name`). Do not go back to building every capability
  view in `_show_account`: that created five views and ~6 concurrent network
  loads per account switch. `_account_mail_view` and friends stay `None` until
  their tab is first shown, so every user must null-check (they already did,
  for signed-out accounts).
- **Use `source_nav.run_async(work, on_done)`** for all off-thread work, never raw `threading.Thread`+`GLib.idle_add`; callback signature is `(result, error)`, capture extra ids via lambda (`lambda res, err: self._on_x(id, res, err)`).
- **Pango markup**: Adw row/title/StatusPage text is parsed as markup — wrap dynamic text with `widgets/format.esc()`. Mail/agenda lists use plain `Gtk.Label` (immune).
- **Graph query URLs**: encode values with spaces (e.g. `$orderby=... desc`) or urllib aborts ("URL can't contain control characters").
- **GSettings**: `Gio.Settings.new()` *aborts the process* if the schema isn't installed — look up via `SettingsSchemaSource` first (see `mounts._setting`). New schema keys need `make build` (recompiles + reinstalls schema).
- **New scopes force re-consent**: existing accounts must Sign Out → Sign In to pick up added scopes; Mail/Calendar surface this with an inline **Re-sign in** button on scope errors (`is_scope_error`).
- **`Account.from_dict`** tolerates missing keys (adding fields safe; removing drops on next save). New fields must be added to the `from_dict` allowlist or they silently drop (this bit `muted_sources`). Extra fields: `full_sync`, `mount_location`, `shared_mailboxes`, `pinned_sources`, `muted_sources`.
- **Network-mount scans are dangerous**: `os.walk` over a FUSE mount can stall / trigger downloads. Keep scanning bounded (`recent_changes` `max_scan`), and only over `MountState.healthy` mountpoints — a deadline cannot interrupt a stuck readdir.
- **Rendering is bounded too**: `file_browser._RENDER_CAP` (500) caps how many rows/tiles are built in one pass. Every entry is a widget tree built on the GTK thread, so an uncapped SharePoint folder froze the app for seconds.
- **Module on/off is per-provider**: the Accounts on/off switch toggles the whole `module_id` (`enabled-modules`), shared by all accounts of a provider.
- **Single-instance app**: quit the running instance before relaunching (a new launch hands off and exits 0) — also required for CSS to reload.
- **meson install doesn't prune**: `make install` removes the installed package tree first so renamed/removed modules don't linger as phantom providers.
- **Smoke-test by INSTANTIATING widgets**, not just importing (`Gtk.init_check()` works headless here; a `monthdatescal` typo once passed import but crashed `MonthGrid()`).
- **Windows must be non-transient** (no `transient_for`) for GNOME to show minimize/maximize. Editor surfaces are non-modal `Adw.Window`s (`EditorWindow`), never modal `Adw.Dialog`.
- **GTK4 CSS has no `!important`** (errors "junk at end of value" — that's why early flat-avatar attempts silently failed); use plain longhand at `PRIORITY_APPLICATION`.
- **`make release` installs the bundle**; other flatpak builds need `make flatpak-test` to update the *running* app (stale-build confusion looks like the fix didn't work).

### Avatars / presence (final, correct version — supersedes earlier attempts)
- `Adw.Avatar`'s coloured background lives on an **internal child gizmo** whose CSS node is `avatar` (carries `.color1–.color14`), *not* on the `Adw.Avatar` widget (node `widget`). So a `avatar.cloudy-avatar-flat` selector matches nothing — reach the inner node as a descendant: `.cloudy-avatar-flat.cloudy-avatar-flat avatar { … }`. Widget tree: `Avatar(widget) → AdwGizmo(avatar, .colorN) → Label/Image`.
- Flat **per-person** palette: `_avatar` adds `cloudy-avatar-c{0..7}` by a stable byte-sum hash of the contact name (`_avatar_color_index`); palette `.cloudy-avatar-cN avatar` in `style.css` (solid fills, white initials).
- **Presence dot** is **CSS-drawn** (a sized `Gtk.Box` with `.cloudy-presence`/`-{state}`), not a `media-record-symbolic` icon, so it can't go missing under a runtime theme; Offline/unknown shows a grey dot. `_on_presence` merges **without downgrading** a known availability to blank/unknown (the second per-chat fetch often returns `PresenceUnknown` and a blind `dict.update` erased a freshly-resolved status). Don't reintroduce the removed `print("[presence] …")` diagnostics.

### Own presence publishing (2026-10)
- Cloudy now **publishes** the user's Teams presence (before, it only read others' — a Cloudy-only user decayed to Away → Offline). `core/presence.py::PresencePublisher` (started next to the notifier in `application.do_activate`, `shutdown()` first thing in `do_shutdown`) owns one `PresenceState` per Microsoft work/school account (personal + Google skipped).
- Graph `POST /me/presence/setPresence` with `sessionId` = the app's Azure client id (`app.microsoft_client_id()`), `Available/Available` or `Away/Away`, `expirationDuration=PT10M`, re-posted every 4 min (`REFRESH_S`) and immediately on a state change. Away after 5 min idle (`IDLE_AWAY_MS`) via **async** `org.gnome.Mutter.IdleMonitor.GetIdletime` on the session bus (`/org/gnome/Mutter/IdleMonitor/Core`); the first D-Bus failure switches to a fallback of "time since a Cloudy window was focused". Flatpak needs `--talk-name=org.gnome.Mutter.IdleMonitor` (added to the manifest).
- Quit: `clearPresence` (same sessionId) for each published session in daemon threads, joined with a **2 s total budget**; an unfinished request just lets the session lapse within 10 min.
- New scope **`Presence.ReadWrite`** (`SCOPES_PRESENCE_WRITE`, kept separate from `SCOPES_PRESENCE` so reading keeps working on older tokens). A scope/401/403 failure parks that account for 30 min (`SCOPE_RETRY_S`, no retry storm, no toast) and sets `state.error = "scope"`, which the Chat status menu shows as an inline **Re-sign in**. A successful manual status change un-parks it (`retry`).
- **Status picker** (`chat_view._build_status_button`): own avatar + dot in the Chat list header (work/school only). `setUserPreferredPresence` with Available / Busy / Do not disturb / Be right back / Appear away / Appear offline (`Offline`+`OffWork`), "Clear after" 1 h / 4 h / Today (minutes to local midnight) / Don't clear (= Graph's default: 1 day for Busy/DND, 7 days otherwise — Graph has no "never"); **Reset status** = `clearUserPreferredPresence`. The dot reads `GET /me/presence` (60 s presence tick, on menu open, 3 s after a change since Teams aggregates asynchronously). The preferred presence overrides the session; the heartbeat keeps running under it.

### Chat polling: modified-since + reaction notifications (2026-10)
- The open-thread poll only fetches the newest page ordered by `createdDateTime`, so reactions/edits/deletes on anything above it never arrived. `_kick_poll` now also runs (throttled to every 15 s, `_MOD_POLL_SECONDS`) `graph_chat.chat_messages_modified_since` → `GET /chats/{id}/messages?$top=50&$orderby=lastModifiedDateTime%20desc&$filter=lastModifiedDateTime%20gt%202026-10-16T09:30:00.123Z` (`modified_since_url`; datetime **unquoted** UTC-Z via `graph_utc`, spaces `%20`, never a raw `+`). Rows carry `modified`; the per-chat watermark (`_mod_marks`) is seeded from the first page's newest server stamp and advanced to the newest returned `lastModifiedDateTime`. `_apply_modified` patches only messages already held (cache + `_update_one_bubble` per changed row, scroll held via `_pin_value`/`_hold_position`), so no rebuild and no jump; unknown ids are ignored (new messages come from the page poll). A `Graph 400` (filter rejected) sets `_mod_unsupported` and silently falls back to page-only polling.
- Reaction rows now include `reactors: [{id, name, at}]` (others only; mine stays `mine=True`).
- **Reaction notifications** (`notifications._poll_reactions`, triggered from `_on_chat`): every 4 min per account, the 10 most recently active chats get the same modified-since query against a notifier-side watermark. `new_reactions_on_mine` keeps reactions by others on **my** messages whose `createdDateTime` is after the watermark, deduped by `message/emoji/user` key. First sweep per chat = silent baseline (also after restart — watermarks are in-memory); muted chats and the open+focused chat stay quiet; banners obey `_allowed(2)` (DND/quiet hours/notify-level). Banner "Name reacted 👍 to your message: snippet", id `react-{acct}-{chat}-{msg}`, deep-links via `app.notify-open-chat`. A 400 disables the sweep for that account.
- Tests: `tests/unit/test_presence_publish.py` (state machine, publisher eligibility/quit, request bodies + URL encoding, in-place patching, fallback, reaction dedupe/baseline/mute/level).

### Read receipts — standing limitation
Neither Graph nor Google exposes whether *another* person read your **chat** message (it's a private Teams feature); the chat status glyph stays Sent/Sending (`_status_glyph`/`_apply_status` shows ONE glyph on my most-recent message: clock→check, **no "Seen"/eye**). **Email** is the only place a read receipt is possible — implemented via Graph `isReadReceiptRequested`, gated to Microsoft accounts in the composer.

### ChatView teardown (accepted minor leak)
A first attempt stopped poll/presence timers on `unrealize`, but `Adw.ViewStack` unrealizes the hidden Chat page on tab switch, so it killed presence dots permanently. Reverted. Timers self-cancel via `get_root() is None`, so the orphan-timer leak is minor and accepted; a targeted teardown (only on real account removal) is the proper future fix.

---

## Already investigated — NOT implementable (don't redo)
- **Google Chat for personal accounts**: the Chat *product* exists for consumer Gmail but the Chat *REST API* requires a Business/Enterprise Workspace account. Hiding the Chat tab for personal Google accounts (`window.py` `is_personal` filter) is correct. Nothing to build.
- **Delegated/shared Gmail mailboxes**: Gmail has no end-user delegated-mailbox REST access (needs domain-wide delegation via a service account + admin) — impossible for a desktop OAuth app.
- **Accessing your *own* address as a "shared" source** returns Graph 403 ErrorAccessDenied — expected; use the **Me** source.
- **Not feasible for a delegated desktop client** (don't promise): typing indicators, chat read receipts ("Seen"), true push (we poll — change notifications need a public HTTPS endpoint), adaptive-card submit actions, link-preview generation, native per-chat mute/pin-to-top (kept local), starting calls (Join opens the meeting URL), stickers/GIF search (needs a Giphy key). Quoted replies (`messageReference`), pinned messages, hide/leave chat and file upload sessions *are* built (2026-10 parity pass).
- **`meetingMessageType`** can't be `$select`ed or entity-cast on the messages endpoint (both 400) — the "X accepted" card was dropped; empty meeting-response emails fall back to a "No message content" placeholder.

---

## Recently completed (0.2.8)

- **Per-account client cache** — `widgets/clients.build_account_client` now reuses a cached client per `account.id` stored on `CloudyApplication`; evicted on sign-out/removal. Removes the repeated MSAL/libsecret rebuild on every request.
- **Incremental Mail/Chat list updates** — `source_nav.patch_listbox` diffs rows in place so refreshes preserve selection/scroll instead of rebuilding the whole `ListBox`.
- **Microsoft 365 share-link path resolution** — `files.create_share_link` resolves a local path back to the correct `(drive_id, relative_path)` via remembered mount records.
- **Graph calendar hardening** — create/update send local wall-clock time + IANA timezone; `list_events` routes personal/shared/group calendars and uses `Prefer: outlook.timezone`.
- **OneNote pagination** — notebooks/sections/pages follow `@odata.nextLink`.
- **RFC 5545 iCalendar parser** — `core/ics.py` handles escapes and quoted parameters.
- **Pinned rclone provisioning** — `v1.74.3` with SHA-256 checksums for `amd64`/`arm64`.
- **Google OAuth cleanup** — local redirect server is always shut down.

## Biggest remaining wins — NOT done (architectural; need GUI/live-API testing, get sign-off)
1. ~~**Lazy view construction**~~ — done (`window._build_tab`).
2. ~~**Gmail inbox is a serial N+1**~~ — verified already parallelized at e7c7206 (ThreadPoolExecutor ≤8, order-preserving; regression-tested under random latency).
3. **Image decode on the main thread** in chat/teams `done()` callbacks and `message_view.html_body_widget` (inline-image shrink+re-encode) — move decode into the worker thread.
4. **Shared-helper dedup**: one image `texture_from_bytes` (4 copies: media_window/rich_editor/teams_view/chat_view), one `_attachment_chip` (2), one `_reply_quote` (2) — extract to a shared module.
5. ~~**Mail `refresh_live` collapses pagination**~~ — FIXED (2026-08-27 second wave): page-1 merge via `_merge_message_pages`, cursor survives, scroll anchored.

---

## Known, deliberately NOT fixed (need live-API verification)
- ~~**Calendar display does not show an end date for multi-day spans**~~ — FIXED (second wave): `_format_when`/`_ical_when` render "30 Aug – 2 Sep · All day" / "30 Aug, 15:00 – 31 Aug, 09:00" style spans, provider-normalized; single-day output unchanged. Still worth a live eyeball.
- ~~**Mail `refresh_live` collapses pagination**~~ — FIXED (second wave, see above).
- ~~Files `_load`/`_toggle_expand` race; unbounded render~~ — fixed. `_scan` itself is still unbounded for a folder with very many entries (the *render* is capped, the directory read is not).
- **Google Shared Drives UNTESTED on a real Workspace account** (user has only personal Google): `MountManager.list_google_shared_drives` spins a throwaway rclone `drive` remote and parses `rclone backend drives` JSON — the JSON shape + Shared Drives path need a Workspace account to confirm. Shared-with-me is testable on personal. Shared Drives only appear *after* the user has mounted something once (an rclone token must already exist; the app holds no Google Drive OAuth scope).

---

## Deferred follow-ups (scoped, asked-for, not yet built)
- **Conversation threading** in Mail: the list is a flat `ListBox` entangled with pagination, optimistic send-reconcile, unread filter, multi-select and search; grouping by Graph `conversationId` / Gmail `threadId` is a few-hundred-line rewrite + client shape changes. Own focused pass.
- **Send outbox** (queue/retry sends offline): pairs with the offline cache but a separate non-trivial surface.
- **Google Tasks**: net-*new* (Microsoft To Do isn't in the app either), not parity — candidate for a future shared Tasks capability.
- **Unified cross-account inbox/agenda.** (Free/busy `getSchedule` and Day/Work week/Week time-grid views were built in the 2026-10 calendar parity pass; view mode + hidden calendars persist per account in `~/.config/cloudy/calendar-view.json`.)
- **Arbitrary file attachments** in chat (non-image PDFs/docs): OneDrive upload then reference as a `reference` attachment.
- **Forward into an existing chat** (chat picker) — today Forward opens a *new* chat prefilled.
- **Google Chat write ops** (image send, edit, reactions, member list, message search) are stubbed (`GoogleError`/`[]`) — needs Workspace media-upload + APIs.
- **Streaming sync activation**: when sync type = `stream`, auto-mount the account's libraries at startup (today disabled; only `full` bisync wired).
- **Live transfer status**: mount rclone with `--rc`, poll `core/stats` for ↓/↑ in the Files tab — also a better source for Dashboard "Recent file changes" than walking the mount.
- **Multi-account-per-module**: the Accounts on/off switch toggles the whole module; if multiple same-provider accounts become common, add a real per-account `enabled` flag.
- **Notifications P2** (from the CSCW/HCI research backlog): **Meeting auto-focus** (derive in-meeting state from the user's own calendar, auto-suppress tier-2 — coarse only, never expose meeting titles; gate behind a setting, keep items recoverable via badges since misfires silently swallow notifications); **Dashboard catch-up** ("since you were away" unread markers + per-channel unread counts — NOTE: cheap per-channel unread isn't available from Graph; chats half feasible, channels need a workaround). #6 "appear offline / invisible" deliberately dropped per the user. Research flagged no direct evidence on threading-vs-linear or grounding/search — separate pass.
- **OneNote edit fidelity (v1 limitation)**: editing an existing page seeds the rich-text editor from **plain text**, so existing formatting is lost on save (new pages are full fidelity).
- ~~**Contacts dropdown**~~ — done 2026-10-16: `GtkEntryCompletion` replaced by `widgets/recipient_entry.py` (custom popover, all contacts + live directory search).

---

## Open bug backlog (from the full-app audit — triaged, NOT yet fixed)

**Security / privacy:**
- ~~Google OAuth has no `state` parameter~~ — FIXED (2026-08-27 second wave): random per-flow state, in-handler 403 rejection + fail-closed check, injected codes never exchanged.
- ~~Google OAuth stores `code`/`error` on the class~~ — FIXED: results live on the per-flow `HTTPServer` instance.
- ~~OAuth loopback binds `127.0.0.1` but `redirect_uri` says `localhost`~~ — FIXED/verified: both use the literal `127.0.0.1`.
- ~~Mail reader loads remote content~~ — FIXED: remote images/CSS blocked by default; per-message "Load images" banner in the reader (cid:/data: always render).
- ⚠️ **Rotate the Google client secret** (it was pasted in chat during setup) — a Google Cloud Console action, not a code fix.

**Correctness:**
- ~~No `@odata.nextLink` pagination in `graph.py`~~ — verified FIXED at e7c7206 (all listings route through `_get_all`; `list_chat_members` joined them in the second wave).
- ~~Mount success/failure mis-detected~~ — fixed earlier by `_await_mount` (polls the mount table after the `--daemon` fork).
- ~~`recent_changes` inner-directory bounding~~ — verified already fixed (deadline/count checked inside the filenames loop; only a stuck `readdir` is uninterruptible, as documented).
- ~~`respond_event` only blocks `group:` ids~~ — verified fixed (current code routes `shared:` via `/users/{address}/events/...`).
- ~~Google `reply_all` drops CC/other recipients~~ — verified FIXED at e7c7206 (To = sender + original To, Cc kept, deduped, self excluded; regression-tested).
- **Unbounded dedup growth** (`notifications.py`) — `_seen_mail` / `_notified_events` only ever grow; `_trim_set` caps now exist, audit again if background mode long-runs matter.

**Low / robustness:** `create_share_link` hardcodes `scope:"organization"` (invalid for consumer OneDrive); Google `get_event` `body_html` heuristic (`"<" in s and ">" in s`) false-positives plain text; cid-image strip regex in `message_view.py` over-matches on `>` in attribute values and misses unquoted `src=cid:`; `file_browser` rename/new-folder accept names with `/`/`..` (path traversal within the browser); EDS publish builds a bare `VEVENT` with a likely-wrong parent UID so may never publish.

**Edge in shipped inline event edit:** removing **all** attendees in the inline editor doesn't clear them server-side because `update_event` only sends `attendees` when the list is non-empty. (NOTE: a later session's fix #1 below claims to have addressed `attendees=[]` — verify which is current against `update_event` before relying on either.)

**Credentials note:** ⚠️ the Google client secret was pasted in chat during setup — **rotate it** in Google Cloud Console before any public release.

---

## Changelog (reverse-chronological)

### Second wave — open-items pass (2026-08-27)
Closes everything actionable from the audit's open list. `make test` 4/4, **360 unit tests**, lint + ruff clean, headless instantiate smoke green. Not yet eyeballed in the GUI.
- **Teams channel notifications (new)**: the notifier sweeps starred channels every ~240 s (one newest-page request per channel, in-flight guarded, MS work accounts only), watermarks the newest content row (roots + replies; system/deleted skipped) under `channel-seen:{account}` in the cache, and on a newer post from someone else badges the **Teams tab** (`window.set_account_channel_unread`, seeded on account show) and emits a NORMAL banner deep-linking via the new `app.notify-open-teams` action. Muted channels (`kind:"channel"` mutes) suppress banner + badge but still advance the watermark. Opening a channel in the Teams view calls `notifier.mark_channel_read` + `note_channel_seen` (root+replies newest), so on-screen reading clears the badge. Digest batching includes channel posts. Dashboard `_channel_activity` skips system/tombstone snippets and gates on the watermark.
- **OneNote editor is a non-modal `EditorWindow`** (`NoteEditorWindow` in teams_view): navigation can no longer destroy a draft; Save PATCHes with the ids captured at open and reloads the section only if still on screen; failed saves keep the window open for retry.
- **Mail**: `refresh_live` merges page 1 (`_merge_message_pages`) instead of collapsing "Load older" pages — cursor survives, scroll anchored, selection kept; the reader **blocks remote images by default** (cid:/data: always render) with a per-message "Load images" `Adw.Banner` (pop-out window gets it free).
- **Calendar**: multi-day events show their span ("30 Aug – 2 Sep · All day" / "30 Aug, 15:00 – 31 Aug, 09:00"; `_format_when`/`_ical_when`, provider-normalized end handling, single-day output unchanged).
- **Chat parity**: search hits jump to the message (`_pending_scroll_mid`); "(edited)" indicator (`lastEditedDateTime` → row flag → footer caption, in `_msg_sig`); reaction **un-react** toggle (`unset_reaction` + optimistic pill removal with rollback).
- **Auth hardening**: Google OAuth `state` enforced in-handler (403 + fail-closed; injected codes never exchanged), per-flow result storage verified, `127.0.0.1` literal on both sides verified; 12 new tests.
- **Verified already-fixed at e7c7206** (tests added, notes updated): `_get_all` pagination everywhere (plus `list_chat_members` now paginates), Google `reply_all` CC semantics, Gmail N+1 parallelization.
- Tests 271 → 360 (`test_google_oauth`, `test_channel_notify`, `test_mail_sweep`, `test_message_view` blocking, calendar-span formatting, graph pagination/reactions, chat sweep extensions).

### Headless UI sweep harness (2026-08-27, same day)
`tests/unit/test_chat_sweep.py` (13 tests) + `test_mount_sweep.py` (2): drive the **real ChatView/FilesView** headlessly against a `FakeChatClient` injected via the app's per-account client cache (`app.set_account_client`) and a simulated `MountState` snapshot — no network, no real chats, no real mounts. `_pump()` runs a short GLib main loop so `run_async` results deliver; the view must be parented in a `Gtk.Window` or the caller-root guard drops every callback. Covers list kinds/sections/presence/unread, every message shape (links, markup, reply/forward quotes, images, reactions, system rows, tombstones), send→adopt-by-id, failed-send cross-chat guard, composer clearing, load-older ordering, read-ack mapping, scroll state derivation, search keying, and render-time ceilings. **Two bugs it caught, both fixed**: (1) the "Loading chats…" placeholder row survived `patch_listbox` forever on a cold cache (`_render_filtered` now drops unkeyed rows); (2) a message delivered while the Chat tab was hidden was never acked even after returning to the tab (identical-content polls are signature no-ops) — `_on_mapped` now acks the backlog.

### Full-app audit fix pass — chat, calendar, mail, Teams, dashboard, mounts (2026-08-27)
Five parallel deep audits + a startup/mount trace found ~68 verified bugs; this pass fixes them. `make test` 4/4, 256 unit tests, lint + ruff clean, headless instantiate smoke of all touched widgets green. **Not yet eyeballed in the GUI** — `make run` and check: chat send/switch flows, calendar multi-day chips + DST-sensitive event saves, mail timestamps/attachments, Teams forward quotes + "Load older", Dashboard rows.
- **Chat** (`chat_view.py`): `_optimistic` is chat-scoped (`{chat_id, widget, text, confirmed_id}`) and cleared on switch — an in-flight echo can no longer migrate into another conversation; adoption matches the **message id** returned by the send POST (text-equality fallback), so rich sends (markdown/@mention/multi-line+image) don't duplicate; `_mark_failed` records the send-time chat id; `open_chat` clears the entry text + staged attachments; `_ack_open_chat` also requires `get_mapped()` (no more read-while-hidden); `_MD_BOLD/_MD_ITALIC` moved to module level with boundary guards and Google text-only sends take the plain path with a worker-side fallback (an underscore no longer kills a send); `_on_chats` merges page 1 into the loaded list (`_merge_chat_pages`) so background refreshes don't collapse pagination; search rows carry `_patch_key`s; tombstone ids are un-hidden once the server returns them as `deleted`.
- **Calendar**: `event_time.local_to_utc_iso` resolves the local **ZoneInfo** (target-date offset — DST-correct saves); `ics.parse_invite` converts TZID'd DTSTART/DTEND to the user's zone; `_range_iso` pads a day each side; `month_grid.expand_days` spreads multi-day events across the grid AND agenda (Graph exclusive-midnight ends step back a day, Google inclusive ends don't); Google `dateTime`s normalized to local-naive in `_event_from_json`; attendee **types** round-trip (dicts `{"email","type"}` accepted by both providers' create/update); `Notifier.refresh_invites(account_id)` + calls from event-window and mail-view RSVP success paths; EDS all-day `DTEND` exclusive for both providers; arrow-nav filters hidden rows; transient refetch errors keep stale data; empty day headers pruned after multi-delete; "No events match" row.
- **Mail**: `_ical_dt` module-level helper accepts dict/str/None (the eventMessage `startDateTime`-string crash); `format.short_time` parses + localizes; folder-load *failure* (≠ empty) surfaces error/re-auth instead of parking in Unread with hidden placeholders; real inbox id captured for the badge-decrement guard; composer attach + attachment save off-thread; inline-image-only drafts kept after send (not deleted); `save_draft(..., draft_id=)` PATCHes Graph / PUTs Gmail (resume no longer duplicates); chip double-escape removed; Ctrl+R guarded during load; folder labels refresh on live refresh; `friendly_error` in the three raw spots; `getaddresses` for Gmail header rows; native-forward Subject read-only; group-mailbox Enter-search disabled with a toast. `message_window` attachments fixed via the main-window parent.
- **Teams** (`teams_view.py`/`graph_teams.py`/`graph_http.py`): `_forward_quote` ported (forwards render); `fetch_bytes(url, scopes=)` (channel images use `SCOPES_CHANNELS` — future-proof for per-scope tokens); `_posts_signature` mirrors chat's `_msg_sig` (edits/reply-reactions/attachments detected); failed post/reply restores the text; scroll anchor preserved across re-renders; `_image_cache` per channel; "Load older messages" pagination with `_merge_posts`; `_TEAMS_SCOPE_HINT`; dead `notepages:` invalidation removed; `_on_page_saved` reloads the saved section; system events + tombstones flow through `_system_event_row` and render as dim rows; OneNote title PATCHed when changed.
- **Dashboard/shell** (`dashboard_view`/`activity_view`/`files_view`/`source_nav`): async `launch_default_for_uri`; upload status queried with the **scoped** remote name (indicator was structurally dead); Unread stat/badge use the fetched server total; `_iso_sort_key`/`_local_date` (parsed, not string-compared); Activity badge = unread chats only; Activity feed keeps content on transient errors + SWR-cached under `<account>:activity`; `status_page()` escapes internally (callers pass RAW text — teams_view's five pre-escaped call sites were de-escaped); Mounted stat uses `healthy`; files rows keyed by mountpoint.
- **Mounts/startup** (`mounts.py`/`files.py`/`sync.py`): `remount_saved` = serial `ensure_remote` (create-only-if-missing) + **parallel** mounts (≤4); `_await_mount` polls at 0.5 s; reconcile adoption accepts account-scoped remote names; mount records remember their `base` and `files._resolve_path` uses it (old account-id guess never matched) without `Path.resolve()` through FUSE; the startup bisync is deferred ~90 s (`enable(account, immediate=False)`); `.cloudy-reactions`/`.cloudy-replies` CSS rules added.
- **Still open (small, known)**: the Teams channel **Mute** bell is still a no-op (nothing polls channels in the notifier — needs a starred-channel watermark sweep before it means anything); the OneNote inline editor can still be destroyed by a channel switch mid-edit (proper fix = move it into an `EditorWindow`); a system event as a channel's newest post can surface as the Dashboard channel snippet; dashboard "Unread" preview list still counts only the preview page (the stat card is server-side now). Mail `refresh_live` pagination collapse and the calendar `_format_when` multi-day end label remain the known deferred items.
- Unit suite: 153 → 256 (`test_chat_logic`, `test_teams_channels`, `test_calendar_spans`, `test_event_time` DST, `test_ics` TZID, `test_google_client` normalization/draft-PUT, `test_graph` `_ical`/save_draft, `test_format` local time, `test_dashboard_view`, `test_activity_view`, `test_files` scoped-reconcile/base-fallback).

### 0.3.4 — full-app stability audit (files freezes, chat/badges, threading) (2026-08-04)
Four parallel deep audits (chat, badges, file-browser/mounts, app-wide threading) + fixes; `make test` 5/5, 139 unit tests, headless instantiate smoke test green.
- **File-browser lock-ups (the "locks up all the time")**: `_open_uri` used the *sync* `Gio.AppInfo.launch_default_for_uri`, which stats + content-sniffs the FUSE file on the GTK thread (forever on a hung mount) → now `launch_default_for_uri_async`. Rename/New-folder ran `Path.resolve()` (lstat/readlink walk) on the mount in the dialog handler → replaced with the pure-string `_child_inside` (normpath+commonpath). Chat's attach/save file I/O (`load_contents`/`replace_contents`) moved off-thread too.
- **Flatpak mount-table storm**: `MountManager.active_mounts()` is a sync `flatpak-spawn --host` in Flatpak and was called once per drive on the main thread (tab map, every 3 s during uploads). Now: 2 s TTL cache on the mount table (`_TABLE_TTL`, invalidated on mount/unmount; `fresh=True` for `_await_mount`), `files_view.refresh_mount_states` warms it off-thread, `_refresh_upload_status` filters mounted drives inside the worker.
- **Dead-mount detection**: `files_view._on_row_activated` now checks `mount_health` off-thread — "stale" (daemon gone) toasts "isn't responding — unmount and mount it again" instead of an eternal "Loading…". New `MountManager.healthy_mounts()` (one ps read for all mounts); `dashboard._scan_roots` walks only live mountpoints (a hung readdir can't be interrupted by `recent_changes`' deadline). Subprocess timeouts added to `unmount`/`_lazy_unmount`/`has_remote`/`create_remote`/`delete_remote`.
- **Chat unread coherence**: `_read_ids` is now a **watermark dict** (chat id → last_at at read time), not a permanent set — a newer message re-bolds the row, so row state and the red badge agree. New `notifier.set_open_chat` (set in `open_chat`, cleared/re-set on unmap/map): `_on_chat` skips badging the on-screen chat while the main window is focused. `_ack_open_chat` (from `_on_poll`) advances the watermark + server read marker for messages rendered in the open focused chat.
- **Tombstones actually render**: `_has_content` now passes `deleted` rows (0.3.3's tombstones were filtered out as empty — dead code).
- **Failed sends survive re-renders**: `_failed_bubbles` (chat id, widget) is re-appended by `_full_render`; a still-un-acked optimistic echo survives too unless its server copy is already in the page (no duplicates). `_mark_sending` unregisters on retry. Also: stale `_chats_more_row` nulled in `_set_list_message` (GTK-CRITICAL).
- **Notifier**: `_main_window()` (finds the CloudyWindow via `get_windows()`) replaces every `props.active_window` badge push — badges no longer freeze while a composer/media window has focus. `_spawn` gives each (kind, account) poll an in-flight guard (no stacking under 429 throttling). `_prime_once` clears its source id (shutdown GLib-CRITICAL).
- **Teams view**: poll re-render preserves in-progress reply drafts + only auto-scrolls when already near the bottom; dropped `esc()` on plain labels (double-escape); `_valid_markup` pre-check before `set_markup` (which g_warns + blanks, never raises).
- **Google**: `GoogleError` carries `status`; `list_messages_page` tolerates per-message 404s (one deleted mail no longer blanks the page; 401/403 still propagate). `list_chats` populates `last_at` from `lastActiveTime` (Google chat badge detection was structurally dead). `GoogleAuth.acquire_token` refresh path is lock-serialized (racing refreshes could lose a rotated refresh token → forced re-sign-in). `graph_chat._user_bind` doubles apostrophes in `users('…')` binds (OData).
- **EDS**: module-level RLock around uid-index load→publish→save (+ `_get_client` lazy init); Preferences enable-toggle backfill runs via new `publish_all_cached_events_async` (was seconds of sync D-Bus on the GTK thread). `application._migrate_legacy_settings` short-circuits via a marker file (was up to 3×5 s dconf subprocesses every launch).
- **Dashboard**: first-load errors render a status page instead of an eternal spinner; the Unread stat uses `client.inbox_unread()` (server-side) instead of counting the 25-message preview page. **window.py**: `_show_dashboard`/`_show_disabled_account`/`_remove_account` reset `_account_shown`/`_tab_pages`/view refs (notifier pushes were badging detached ViewStackPages and refetching for detached views); `esc()` on the turned-off StatusPage title and sign-in placeholder description.
- Unit suite grew to 139 (`test_google_client` page-tolerance/last_at, `test_graph` `_user_bind`).
- **NOT fixed (deliberate)**: Google OAuth `state`/class-attr/localhost items, mail remote-content loading (security backlog — behavior changes needing sign-off); Mail `refresh_live` pagination collapse; Files `_load`/`_toggle_expand` nav race; calendar multi-day end date (live-API testing needed).

### rclone mount reliability: SharePoint uploads, logging, reconciliation, sync status (2026-07-09)
All in `modules/microsoft365/mounts.py` (+ `widgets/files_view.py`, `application.py`); tests in `tests/unit/test_files.py` (`TestMountArgv`, `TestReconcile`).
- **Root cause of "files uploaded via Nautilus never reach the server"**: SharePoint / OneDrive-for-Business **rewrites Office documents** (`.docx`/`.pptx`/`.xlsx`) server-side, so the stored file differs in size/hash from what rclone uploaded. rclone's post-upload verify then logs `corrupted on transfer: sizes differ`, **deletes its copy, and retries forever** — the file never lands. Plain files (PDFs, images, CAD) are unaffected, which is why it looked intermittent. Fix: `rclone_mount_argv` appends `--ignore-size --ignore-checksum` **for OneDrive mounts only** (new `onedrive=` flag threaded through `mount()`/`mount_drive()`/`FilesModule.mount_drive`); Google keeps its integrity checks. Verified live — every stuck Office file uploaded on try #1.
- **Daemon logging + rotation**: `rclone mount --daemon` discarded ALL output, so upload failures were invisible. Every mount now logs to `~/.local/share/cloudy/logs/rclone-<account>-<drive>.log` (`--log-file --log-level INFO`); `_rotate_log` moves a >5 MB log aside to `.log.1` on (re)mount. Also added explicit `--vfs-write-back 5s`. Helpers: `log_root()`, `log_file_for()`.
- **Bookmark ⟷ record ⟷ remote reconciliation** (`reconcile_mounts`, run once at startup before `remount_saved`): fixes the silent-data-loss class where a Nautilus sidebar bookmark outlives its mount (writes into it land in a bare local stub and never upload). For each Cloudy bookmark whose drive isn't mounted: **adopt** it if its rclone remote still exists + the mountpoint maps to a known account (reconstruct the `mounts.json` record from `config dump` — token/drive_id already in the remote, no re-auth), else **remove** the stale bookmark. Also records live-but-unremembered mounts. This is what heals "`mounts.json` remembered only 1 of 4 mounted drives". Helpers: `bookmark_paths()`, `config_dump()`, `_reconstruct_record()`, `_remember()`.
- **Live sync status** (`--rc` unix socket per mount + `upload_status()` → `{uploading, queued, errored}` from `vfs/stats`): Files view rows show `↑ Uploading N…` / `Synced` / `⚠ N didn't upload`, polled off-thread every 3 s while a queue drains (`_refresh_upload_status`, stops on unmap). **Crucially the mount must survive rc failure**: a leftover socket makes rclone abort the whole mount as fatal, so `mount()` tries with `--rc` then retries once WITHOUT it (`_rclone_mount_once(..., rc=)`); sockets are cleared before mount and on unmount. Socket dir: `rc_root()` = `~/.local/share/cloudy/rc`.
- **Fixed a test-isolation landmine**: `test_files.py` wrote `_save_mount_records([])` to the **real** `mounts.json` (running the suite wiped the user's live-mount records!). Now patches `_mount_state_file` to a temp path via `_isolate_state_file`.
- **STILL LACKING / follow-ups**: (1) the running app is a **Flatpak** — source changes need `make flatpak-test` + app restart to take effect; the 90 s watchdog will otherwise keep remounting with the installed (old) code. (2) `upload_status` reads only VFS counters — a file rejected outright (bad name/too big) shows in the log but not the indicator; consider surfacing `erroredFiles` details. (3) reconciliation adopts by folder-name (safe_name), so an adopted drive's label may show underscores until the user remounts it from the Files view. (4) no global "all drives synced" summary on the Dashboard yet.

### 0.2.4 release — RSVP + Activity feed (2026-06-18)
- Calendar RSVP works for MS *and* Google (Google gained `respond_event`; calendar was always writable, old `can_respond=False` was just unimplemented); unanswered invites render dimmed-but-clickable (`responseStatus` now in the list query).
- Meeting-invite **emails** show Accept/Tentative/Decline sending a standards `METHOD:REPLY` iMIP via new `core/ics.py` (parser + reply builder).
- New **Activity** tab (`widgets/activity_view.py`; now the header bell panel) — aggregates recent mail + upcoming/unanswered invites + recent chats; MS adds "reacted to"/"mentioned you" via `GraphClient.recent_chat_activity()` (bounded scan of 8 most-recent chats).
- Image viewer (`media_window.py`): scroll-zoom + drag-pan; multi-image chat messages lay out as an `Adw.WrapBox` gallery. Composer gained `isReadReceiptRequested` toggle (MS only).
- CI: `.github/workflows/release.yml` bumped checkout@v4→v6, action-gh-release@v2→v3 (Node 20→24). Release recipe: `gh release create vX.Y.Z --target main --notes-file <section>` creates the tag (triggers build) and sets notes at create time.

### Chat/Teams/OneNote rework + cross-tab bug sweep (2026-06-17)
- **Chat** (`widgets/chat_view.py`): `refresh_live()` re-fetches the chat list so a new message bumps its conversation to top (wired via `notifications._on_chat` → `window.refresh_account_chat`; skipped during search; re-selects open chat). Reply quotes — Graph parses Teams `messageReference` into a `reply_to` dict; `_bubble` renders a clickable quote (`_scroll_to_message` scrolls+flashes, toasts if not loaded). Optimistic echo now covers *every* send (`_render_pending` renders attached images from memory via `_local_image_widget`). Memory-safe image decode: `_thumb_texture`/`_texture_from_bytes` downscale *during* decode via the loader `size-prepared` signal (fixes OOM on huge images), raise `ValueError` on undecodable payload.
- **Graph**: `_strip_reply_placeholder`, `_parse_message_reference`, `_split_attachments`; `_chat_message_row`/`_channel_message_row` return `reply_to` + cleaned body.
- **Teams** (`teams_view.py`): `_message_block` renders the same `_reply_quote` for channel posts/replies.
- **Cross-tab sweep**: escape NavigationPage/StatusPage titles (Mail/Calendar/Files); `.get("id")` instead of hard subscripts (folder/event/delete `KeyError` fixes); `"Group.Read" in str(error)` (was `TypeError`); right-click `Popover` `unparent()` on `closed` (leak); command-palette Down/Tab + Up/Shift+Tab wrap; added `.cloudy-bubble-image` rule.
- **Cleanup pass**: removed dead code (`message_view.make_message_page`, `chat_view._initials`/`_QUICK_REACTIONS`, `RichTextEditor.is_empty`, `graph.site_by_path`, `send_chat_image`/`unset_reaction`, `window._account_menu_button`, `interfaces.CAPABILITY_KEYS`, `dashboard._pretty_day`, `mounts.authorize_onedrive`/`create_onedrive_remote`; `Account.is_business` kept — covered by unit suite); popover leaks fixed; Dashboard mail/calendar fetches split into separate try-blocks so one scope error doesn't blank the account overview.

### Command palette + offline cache + unit suite (2026-06-16)
- **Command palette** (`widgets/command_palette.py`): `Adw.Dialog` via `command-palette` action (Ctrl+K), lists signed-in accounts' visible surfaces + app actions, type-filter, ↑/↓/Tab nav, Enter activates. Imports `CAPABILITY_UI` from `window` *inside* `_build_entries` (keeps module headless-importable).
- **Persistent offline cache** (`core/cache.py`): `MemoryCache(ttl, path=…)` persists JSON-serializable entries to `~/.cache/cloudy/cache.json` (atomic, throttled ~5s, `flush()` in `do_shutdown`); non-serializable values stay in-memory. Disk entries are **backdated past the TTL** so they read as stale — instant offline render, then revalidate. No view changes needed.
- **Headless logic test suite** (`tests/unit/`): 69 `unittest` tests over the pure/logic layer (cache, Account roundtrip, pin/mute/scope helpers, Google/Graph normalization + id-routing, notifier gating/quiet-hours/digest, mount helpers, `capabilities_of`, `esc`). `make test` / `make test-unit`. `gi_setup.py` pins GI; `fakes.py` provides Fake App/Settings/Registry/Window.

### Google parity — multi-calendar + Drive sources (2026-06-16)
- **Multi-calendar** (`google_client.list_events`): aggregates every shown calendar (calendarList `selected`/`primary`) in parallel (`ThreadPoolExecutor` ≤8); a bad calendar returns `[]` without sinking the agenda. Id routing mirrors Graph: non-primary ids wrapped `gcal\x1f<calId>\x1f<eventId>` (`_wrap_event_id`/`_unwrap_event_id`); get/update/delete hit `/calendars/<calId>/events/<id>`. Read-only calendars (holidays/birthdays) return 403 → toast. Each event carries `calendar` name + `color`. Create still targets `primary`.
- **Drive sources** (`files_view.py`, `mounts.py`): Files lists My Drive + Shared with me (instant) + Shared Drives (enumerated off-thread via rclone — see "deliberately NOT verified" above). Mount opts branch on `drive.kind`: `google_shared_with_me`→`shared_with_me=true`, `google_shared_drive`→`team_drive=<id>`.

### Notifications digest batching + Preferences split (2026-06-16)
- **`notify-level` value `digest`** (`all`|`digest`|`priority`): `digest` = tier-1 immediate + tier-2 batched. Per-account pending buffer `self._digest`; `_flush_digest` on a 600s timer builds one LOW summary per account ("3 new messages in 2 chats · 2 new emails", `ngettext` plurals), holds the queue while `_focus_active()` and releases when focus clears (nothing dropped). Digest summary banners carry empty id → `application.py` falls back to `open_account_tab(account, "chat"|"mail")`.
- **Preferences split**: new **Notifications** tab (Alerts + Quiet hours groups); General keeps a slimmed Background group.

### Notifications P1 + chat status polish (2026-06-15)
- Research-driven (CSCW/HCI: *abstract beats full beats none*; *presence ≠ availability*; gate delivery, don't add signals).
- **System DND + quiet hours**: `_focus_active()` = system DND (GNOME `org.gnome.desktop.notifications` `show-banners`, schema-guarded/cached, degrades to "not DND") **or** a nightly HH:MM quiet window (wraps midnight via lexical compare on zero-padded times).
- **Relevance tiers**: tier-1 (1:1 chat / important mail / reminder → HIGH) vs tier-2 (group chat / ordinary mail → NORMAL); `_allowed(tier)` gates the **banner only** (badges/unread always update). `notify-level` `all`|`priority`.
- **Per-chat/-channel mute**: `Account.muted_sources` (added to `from_dict` allowlist) + `is_muted`/`toggle_mute`; bell toggle in Chat/Teams headers; muted ⇒ no banner and no badge.
- New GSettings keys (need `make build`): `notify-level`, `notify-respect-system-dnd`, `quiet-hours-enabled`, `quiet-hours-start`, `quiet-hours-end`.
- **Chat bubble polish**: fluid send (optimistic echo widget is **adopted** under the real id on confirm, no rebuild/image-reload); single delivery indicator (clock→check, no eye); reactions as pills below the bubble.

### Dashboard Activity + chat/notes fixes (2026-06-15)
- Dashboard **Activity** feed (work MS accounts): Team channels (latest post per starred channel) + Chats (recent + starred floated). Channel rows → Teams tab, chat rows → `open_chat`. **Pinned** section now only collects mail/calendar pins.
- **Star channels & chats**: `toggle_pin(**extra)` (channel pin carries `team_id`/`team_name`); kinds `"channel"`/`"chat"`.
- Chat images no longer reload on every send/receive (`_image_cache` by URL, reset on chat switch, reused via `_picture_for`).
- OneNote crash hardening: `_render_note_body` dropped `Adw.Clamp` (full-width) and splits text blocks over `_MAX_LABEL_CHARS` (12k) across labels so one paragraph can't overrun the GL texture ceiling (`gsk_gpu_upload_cairo_op` segfault).
- Gmail folder dropdown moved to its own full-width bar below the header (was the capped HeaderBar title widget).

### Teams tab — channels + OneNote (2026-06-15, v0.2.1)
- New top-level **Teams** capability, MS work/school only. `TeamsCapability` wired like the others. New scopes: `SCOPES_CHANNELS` (`Channel.ReadBasic.All`, `ChannelMessage.Read.All`, `ChannelMessage.Send` — **tenant-admin consent**) + `SCOPES_NOTES` (`Notes.ReadWrite.All`, `Notes.Create`).
- Graph: `list_joined_teams` (id+name, **not** the file-mount `list_teams`), `list_team_channels`, `list_channel_messages_page` (`$expand=replies`), send/reply channel; OneNote against the **group** notebook (`/groups/{teamId}/onenote/…`): list/get/create/update + `fetch_note_image` (bearer-auth).
- `teams_view.py`: `Adw.NavigationSplitView`, channel content = inner ViewStack of Conversation + Notes. **Notes rendering is NATIVE, not WebKit** (a full-page WebView snapshot overran the GPU texture limit and segfaulted in `gsk_gpu_upload_cairo_op` on GTK 4.22 / Intel-Mesa / Wayland even with `WEBKIT_DISABLE_DMABUF_RENDERER=1`); `_render_note_body` walks HTML splitting `<img>` from text.
- CI: manifest no longer builds `blueprint-compiler` from gitlab.gnome.org (SDK 48+ bundles it; a 503 there broke the 0.2.0 build).

### Chat scroll smoothness + animations (2026-06-15)
- **Incremental thread updates**: `_render_thread` keeps per-message fingerprints (`_rendered_sigs`/`_msg_sig`); an unchanged prefix → append only (`_appended_only`), full render only for edits/reactions/deletes — stops the thread flickering and re-downloading every inline image every 5s. Un-acked optimistic echo forces a full rebuild (`_has_optimistic`).
- **Scroll state derived from the adjustment** via `value-changed` (`_on_thread_scrolled`), *replacing* `EventControllerScroll` — wheel/trackpad/scrollbar-drag/keyboard all update pinned state identically; programmatic moves go through `_set_scroll` with an `_adjusting` guard; `changed` re-pins on height change.
- **Per-frame position hold** (`_hold_position`, `add_tick_callback` over ~350ms) replaces the one-shot idle re-pin — collapses multi-jump when loading older history; `_on_older` updates `_rendered_sigs`/`_thread_sig` so a later poll takes the cheap append path.
- Animated "jump to latest" (`Adw.TimedAnimation`, EASE_OUT_CUBIC 250ms); new-bubble fade-in (`.cloudy-bubble-new`, 220ms, removed after play). Caches (list/thread/members/contacts) on `app.cache`, 90s SWR; clients paginate (`$top=50` chats, `$top=30` messages) and batch (presence, contacts).

### Chat capability + Mail/Calendar/shell UX (2026-06-15)
- **New Chat capability** (`chat_view.py`, `chat_compose.py`), 4th alongside Files/Mail/Calendar. Teams chat = work/school MS (delegated `Chat.ReadWrite`); Google Chat = Workspace-only (degrades for consumer Gmail). Tab + Teams/Shared mail sources hidden for personal accounts (`Account.is_personal` email-domain heuristic).
- Chat list: 1:1/group/meeting; unread = bold + accent dot (Teams `viewpoint.lastMessageReadDateTime`, never when `from_me` or marker missing — was a false-unread bug); "You:" prefix; conversational dates; pagination; name filter + server-side `/search/query` message search.
- Thread: bubbles, older-message pagination, pins to bottom on open; empty/system messages skipped.
- Compose: Enter sends (no button); attach (paperclip) + Ctrl+V paste stage thumbnails; images as Teams **inline hosted content** (base64); `@mentions` build HTML `<at id>` tags + `mentions[]`.
- Per-message right-click: reaction (`setReaction`), Reply (inline quote), Forward (new chat prefilled), Copy, Select (multi-select), Download, Copy link, Edit/Delete (own). Inline images downloaded with bearer token (hosted-content URLs 401 on plain open), downscaled to 240px (scale the *pixbuf*, not `set_size_request`); relative `../hostedContents/..` resolved to absolute.
- New chat (`ChatComposeWindow`, an `EditorWindow`): To autocomplete; `start_chat` creates/reuses 1:1. Group chat: `start_group_chat`, header people-button roster popover to rename/add/remove. Presence dots (`POST /communications/getPresencesByUserId`, `Presence.Read`, 60s batch, patched in place).
- Notifications: chat polled (`_poll_chat`), popup + deep-link `app.notify-open-chat` → `window.open_chat`; sidebar red chat-unread badge (`_chat_unread`/`chat_unread_count`/`mark_chat_read`).
- Client chat methods (Graph + Google, same shapes): `list_chats[_page]`, `list_chat_messages[_page]`, `list_chat_members`, `send_chat_message`/`_images`/`_html`, `fetch_bytes`, `edit`/`delete_chat_message`, `set_reaction`, `start_chat`, `search_messages`. Google raises `GoogleError` for Teams-only writes. `SCOPES_CHAT` added (`Chat.ReadWrite` / Workspace chat scopes).
- **Mail/Calendar/shell**: per-account sidebar unread badges (mail accent pill via `inbox_unread()` + red chat pill); mail pagination + Unread virtual folder + per-account folder memory + multi-select/arrow-nav/search; calendar "● Live now" + multi-select/arrow-nav/search + event-id deep-link fix; teal accent `#2190a4` at APPLICATION priority.

### Inline event edit + refactor + bug audit (2026-06-15, earlier)
- **Inline event edit**: Edit (✏️) toggles `EventDetailWindow` detail into an inline form (subject, all-day, day, start/end, location, removable attendees, description) → `client.update_event`. `get_event` returns attendees with `email`. Description prefills plain-text bodies only (HTML-bodied start blank). `EventWindow` still used for New.
- Refactor: shared event date/time helpers → `widgets/event_time.py` (`iso_to_local_naive`, `parse_hhmm`, `local_to_utc_iso`).
- Bug fixes: `update_event` treats `attendees=None` as "leave" but a list (incl `[]`) as "set" (clearing attendees now works); inline multi-day events keep their day span (`_edit_day_span`); `notifications.py` prime timer is now a one-shot `_prime_once` returning `False` (was sharing `_tick` → fired forever, doubling poll traffic).

### Rebrand, packaging, calendar redesign (2026-06-14)
- **App-ID rebrand**: `com.fiberelements.Cloudy` → `io.github.sha5b.Cloudy` (data files, schema id, D-Bus name/paths, icons, gresource prefix, Makefile); author → Shahab Nedaei (sha5b). Best-effort dconf migration in `application._migrate_legacy_settings` (works on host/RPM; Flatpak runtime has no `dconf` CLI → re-add accounts there once).
- **Packaging**: Fedora RPM (`packaging/cloudy.spec`, noarch, meson) `make rpm`/`srpm`; Flatpak bundle `make flatpak-bundle`; `make release` → `release/` (RPM + single-file `.flatpak`) and installs the bundle. Credentials baked at build via `meson.options` → generated GSettings vendor override (`data/cloudy.gschema.override.in`), read from `.env`; source ships empty defaults; no secrets in git.
- **Host-visible Flatpak mounts**: rclone runs on the host via `flatpak-spawn --host` into `~/.local/share/cloudy/mounts` (manifest grants `--talk-name=org.freedesktop.Flatpak` + `--filesystem`); `mounts.active_mounts()` reads `/proc/self/mountinfo` (stall-proof; fixed the dashboard hang).
- **Nautilus**: quick Unmount menu item (file view, not sidebar — API can't touch sidebar bookmarks); extension auto-installs (RPM → system path; Flatpak → copied to host on first run via `provisioner.ensure_host_nautilus_extension`).
- **Calendar redesign**: month grid (`widgets/month_grid.py`) in Calendar tab + Dashboard; past events; clicking an event opens a non-modal `event_window.py` (detail + RSVP + delete + Edit). Meeting attendee response tracker (pills grouped by status via `Adw.WrapBox`).
- **Per-account mountpoints** (`mounts.mount_base_for`): each account's drives mount under their own folder so same-named drives don't collide; D-Bus status walks ancestors for the nesting.
- Dashboard cached (SWR) + Refresh; contacts autocomplete (MS People API `/me/people`+`/me/contacts` + `People.Read`; Google connections + otherContacts + `contacts.other.readonly` — both need re-sign-in); account add auto-enables the provider's module; WebKit blank-mail fix (`WEBKIT_DISABLE_DMABUF_RENDERER=1`); design system (`data/style.css`, `widgets/metrics.py` 4px scale, `source_nav.status_page`/`loading_box`, `.cloudy-meta`/`-day`/`-chip`/`-pill`/`-section`).

---

## Build / run / test
```bash
make run            # meson build+install into _install, then launch ./_install/bin/cloudy
make build|test|lint|clean
make venv           # uv dev environment (.venv); every target picks it up automatically
make test-unit      # just the headless logic suite (fast, no build/schema)
make ruff           # unused/undefined names (config in pyproject.toml)
make flatpak flatpak-run   # sandboxed (org.gnome.Platform 50)
make release        # builds RPM + Flatpak bundle and reinstalls the bundle
```
- Dev toolchain is **user-space**: `meson`/`ninja` via `pip --user` (`export PATH="$HOME/.local/bin:$PATH"`); `blueprint-compiler` auto-fetched via the wrap; `msal` via `pip --user`. `rclone` auto-provisioned (rootless) into `~/.local/share/cloudy/bin/rclone` on first run; also bundled in the Flatpak.
- `meson test` runs 4–5 validation tests (desktop/schema/metainfo/blueprint) + the unit suite.

## Credentials (set up locally; repo is public-safe)
- **Microsoft**: multi-tenant Entra public client ID `dcd8ee18-6e62-4c5a-b01f-86f9556f8fed` (not a secret). **Google**: Desktop OAuth client.
- Real values live outside git in `.env` (gitignored) and/or `~/.config/cloudy/secrets.env`, loaded into `CLOUDY_*` env on startup by `core/credentials.py`. `.env.example` is the template (see `docs/SECRETS.md`). Env vars `CLOUDY_MS_CLIENT_ID`, `CLOUDY_GOOGLE_CLIENT_ID`, `CLOUDY_GOOGLE_CLIENT_SECRET` override the matching GSettings keys.

## How it works (key decisions)
- **Auth**: system browser + loopback. MS = MSAL (`core/auth/msal_graph.py`); Google = loopback+PKCE on urllib (`core/auth/google_oauth.py`). Tokens in libsecret (`core/secrets.py`). Sign-in requests **all** scopes up front (Files+Teams+Channels+Notes+Groups+Mail+Calendar+Chat+`Mail.ReadWrite.Shared`+People) so one consent covers everything.
- **Shared/group sources** (MS): `list_shared_folders`/`list_shared_events` use `/users/{address}` + `Mail.ReadWrite.Shared`; group mail/calendars use `/groups/{id}` + `Group.Read.All`. IDs prefixed `shared:<addr>:` / `group:<id>:` so `get_message`/`get_event` route back. Mail & Calendar share the Me/Teams/Shared model; scaffolding in `widgets/source_nav.py` (`SourceTabs`, `run_async`, `clear_listbox`, placeholders, `is_scope_error`, `present_add_shared_dialog`, pin helpers).
- **Files = rclone mounts** (`modules/microsoft365/mounts.py`): rclone does its own browser auth (built-in app id), reused per account. Mount → live two-way FUSE network drive (own systemd user scope, outlives the app) + GTK sidebar bookmark → appears in the file-manager sidebar. **Mount layout** (`mount-layout`): `one-folder` (global mount location) or `individual` (per-account `Account.mount_location`); `mountpoint_for`/`mount` take an optional `base`, `account_mount_base(loc)` resolves it.
- **In-app browser** (`widgets/file_browser.py`): Files tab is an `Adw.NavigationView` — Libraries (mount toggles) at root; a mounted library row pushes a `FileBrowserPage`. Listing off-thread; `recent_changes(roots)` (bounded) powers the Dashboard.
- **Offline sync** (`core/sync.py`): `default-sync-type=full` + per-account toggle → `rclone bisync` into `…/cloudy/synced` on a timer. `stream` disables the per-account toggle (mounting stays manual); auto-mount-on-login not built.
- **Caching**: `core/cache.py` MemoryCache on `app.cache` (SWR, 90s TTL, persisted to disk); Refresh invalidates per account.
- **UI shell** (`window.py`): sidebar (Overview + accounts) → per-account `ViewSwitcher` over the capability tabs; `open_mail(account, mid)` / `open_account_tab(account, tab)` deep-link entry points. A turned-off account shows "Turned off".
- **Application lifecycle** (`application.py`): `CloudyApplication(Adw.Application)` with `HANDLES_OPEN` (system Mail/Calendar handler): `do_open` routes `mailto:` → `ComposeWindow`, `.ics` → `EventWindow`. Owns registry, cache, engine, secrets, sync_manager, notifier. Background mode (`run-in-background`, default off): close-request hides + `app.hold()`.
- **Preferences** (`preferences.py`): **General** (Mount location · layout · caching · sync type · Start at login + slimmed Background group), **Notifications** (Alerts + Quiet hours), **Accounts** (per-account `ExpanderRow`: services on/off = `enabled-modules`, Sign In/Out, Remove; Sync files offline + Mount location).
- **Pinning ("star")**: ★ in Mail/Calendar/Teams/Chat toggles `Account.pinned_sources` `{kind, source, id, name, **extra}`; Dashboard renders them.

## Layout
`src/cloudy/{main,application,window,preferences,account_dialog}.py`; `core/` (interfaces, plugin_engine, account_registry, secrets, cache, credentials, provisioner, sync, theme_icon, notifications, ics, eds_publish, gi_compat, auth/); `modules/microsoft365/` (graph, files, mounts, abraunegg); `modules/gmail/` (google_client); `widgets/` (files/mail/calendar/dashboard/message/event/chat/teams/activity/media views, source_nav, file_browser, clients, editor_window, format, event_time, command_palette, month_grid, metrics). Data in `data/` (gschema, desktop, metainfo, blueprints, icons); Flatpak manifest `io.github.sha5b.Cloudy.yml`.
