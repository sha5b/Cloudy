<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Shahab Nedaei
-->

# Authentication

All Microsoft 365 / OneDrive / Exchange access goes through **Microsoft Graph**
with **OAuth2**. Google access uses **Google OAuth2** + the Gmail/Calendar APIs.
Tokens are stored via **libsecret**, never in plaintext.

## Microsoft Graph (Entra ID app registration)

> **For end users**: Cloudy ships a multi-tenant client ID, so signing in is
> just browser → consent. The steps below are
> only for the project maintainer registering that shared app, or for users who
> set `CLOUDY_MS_CLIENT_ID` / the `microsoft-client-id` setting to their own.

1. In the Microsoft Entra admin center, **register an application**; set
   **Supported account types** to *Accounts in any organizational directory and
   personal Microsoft accounts* (multi-tenant).
2. Add a **"Mobile and desktop applications"** platform with the loopback
   redirect URI **`http://localhost`** (MSAL's interactive flow uses a loopback
   server; also add
   `https://login.microsoftonline.com/common/oauth2/nativeclient`). This is a
   **public client** — no client secret.
3. Enable **"Allow public client flows"**.
4. Delegated scopes (request the subset each module needs):
   - Files: `Files.ReadWrite.All`, `Sites.ReadWrite.All`
   - Mail/Calendar/Contacts: `Mail.ReadWrite`, `Calendars.ReadWrite`,
     `Contacts.ReadWrite`
   - Chat (Teams, work/school accounts): `Chat.ReadWrite`
   - Presence (work/school): `Presence.Read.All` (colleagues' dots + your
     own status) and `Presence.ReadWrite` (publish your own presence session
     so others see you Available/Away while only Cloudy runs, plus the manual
     status picker). `Presence.ReadWrite` is a delegated user-consentable
     scope (no admin consent by default); a tenant whose consent policy
     restricts user consent will need an admin to approve it. Accounts
     signed in before it was added keep working (reading is unaffected) and
     the Chat status menu offers **Re-sign in** to grant it.
   - Mailbox settings: `MailboxSettings.ReadWrite` — automatic replies (out
     of office) and inbox rules (incl. **Block Sender** → Junk Email). It is
     delegated and **user-consentable by default**, but a tenant whose consent
     policy restricts user consent needs an admin to approve it (the Rules /
     Automatic Replies windows then show **Sign In Again** and nothing else
     breaks). Bundled with `Presence.ReadWrite` in **one** re-consent.
   - Organisation directory: `User.ReadBasic.All` — the Contacts window's
     **Directory** source (the default for work/school accounts): everyone in
     the tenant via `GET /users` (paged by `@odata.nextLink`), server search
     via `$search="displayName:…" OR "mail:…"` (`ConsistencyLevel: eventual`
     + `$count=true`), directory photos (`/users/{id}/photo/$value`), and
     extra hits in the To-field search. Why this scope: the personal
     `/me/contacts` folder is empty for most work accounts and `/me/people`
     only lists people you're "relevant" to, so without it Contacts looked
     empty. It is delegated and **user-consentable by default** (basic
     profile: name, mail, UPN, job title, phones, office). `department` and
     other extended properties may need `User.Read.All`, which Cloudy does
     **not** request — when Graph refuses the extended `$select` with 403
     the client retries with the default property set and shows whatever
     comes back. Bundled into the same re-consent as `Presence.ReadWrite` /
     `MailboxSettings.ReadWrite`; until then the Directory source shows
     **Sign In Again** and the other sources keep working.
   - Contacts window's other sources + directory search use scopes already
     granted: `Contacts.ReadWrite` (**My Contacts** + contact folders),
     `People.Read` (**Frequent** — `/me/people`, relevance-ranked — and the
     `/me/people?$search=` live recipient search), `Group.ReadWrite.All`
     (expanding a distribution list into its members).
   - Also requested (see `core/auth/msal_graph.py` for the full list):
     `Mail.Send`, shared-mailbox scopes, `People.Read`, `Team.ReadBasic.All`,
     `Group.ReadWrite.All`, `User.ReadBasic.All`, channel scopes,
     `Notes.ReadWrite.All`/`Notes.Create`.
   - Always: `User.Read`, `offline_access`, `openid`, `profile`

   All scopes are requested **up front in one consent**, so adding a capability
   (e.g. Chat) forces existing accounts to **Sign Out → Sign In** to re-consent.

### Auth flow — system browser + loopback (primary)

The user clicks **Sign In** and we run the **authorization code + PKCE** flow
through their **default web browser**:

1. Start a throwaway loopback HTTP server on `http://127.0.0.1:<random-port>`.
2. Open the system browser (via the **OpenURI portal** / `Gtk.UriLauncher`) at
   the provider's real consent page, with `redirect_uri` = that loopback URL.
3. The user authenticates and consents in the browser (no credentials ever
   touch Cloudy).
4. The provider redirects to the loopback URL; the server captures the `code`,
   and MSAL exchanges it (with the PKCE verifier) for tokens.
5. The loopback server shuts down; we show the account as signed in.

**Device code flow** (`initiate_device_flow` / `acquire_token_by_device_flow`)
is kept as a **fallback** for headless/remote sessions where no browser is
available ("enter this code at microsoft.com/devicelogin").

Use **MSAL for Python** (`msal`). Persist its `SerializableTokenCache` into
libsecret; refresh silently with `acquire_token_silent`. Always request
`offline_access` for long-lived refresh tokens.

### One-click setup — we ship the client ID

To avoid making users register an Azure/Google app, Cloudy ships a single
**multi-tenant public client ID** owned by the project (the same pattern rclone,
abraunegg, and GNOME Evolution use). Sign-in is then one click → browser →
consent → done, with **no manual app registration**. The client ID is public by
design (public clients hold no secret); it is configurable via GSettings/env for
users who prefer their own registration.

### Business / tenant caveats

- `*.All` and `Sites.ReadWrite.All` scopes frequently require **tenant admin
  consent**. Treat "an admin must approve this app" as a first-class onboarding
  state.
- Some tenants are "unmanaged" and block third-party apps (`AADSTS65005`) until
  an admin claims the domain.
- **AIP-protected files** report mismatched size/hash via Graph and may fail
  integrity checks — handle in status/error UI.

## Google (Gmail + Calendar)

Same UX as Microsoft: **system browser + loopback + PKCE**, implemented directly
on urllib (no Google SDKs). Tokens (access + refresh) stored in libsecret;
`access_token` refreshes transparently. Configurable via the `google-client-id`
setting / `CLOUDY_GOOGLE_CLIENT_ID` env.

One-time setup for the project maintainer:

1. Create a **Google Cloud project** and an **OAuth client** (Desktop app type).
2. Enable the Gmail API, Google Calendar API, People API and Google Chat API.
3. Scopes (all requested up front, in one consent):
   - Mail: `gmail.modify`, `gmail.send`
   - Calendar: `calendar.events`
   - Contacts: `contacts` (read/write — the Contacts window's **My
     Contacts** creates, edits and deletes contacts and groups; it replaced
     `contacts.readonly`), `contacts.other.readonly` (auto-saved "other
     contacts": the **Other Contacts** source — the default for consumer
     Gmail — and autocomplete)
   - Directory: `directory.readonly` — the Contacts window's **Directory**
     source for **Workspace** accounts (its default there):
     `people:listDirectoryPeople` / `searchDirectoryPeople` with
     `sources=DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE`, plus live colleague
     search in To/Cc/Bcc. Consumer Gmail has no directory, so the source
     isn't offered there and the recipient search returns nothing.
   - Mail settings: `gmail.settings.basic` — vacation responder (automatic
     replies) and filters (rules, Block Sender). A **restricted** scope like
     `gmail.modify`; `contacts` and `directory.readonly` are **sensitive**.
   - Chat (**Workspace accounts only**): `chat.spaces.readonly`,
     `chat.messages` — these are **restricted** scopes, so Google app
     verification is required before non-test users can consent; on a consumer
     Gmail account the Chat API is unavailable and the Chat view degrades to a
     clear "needs a Workspace account" message.
   - Always: `openid email profile`
4. The installed-app flow uses a loopback redirect (`http://localhost:<port>`)
   with PKCE; the refresh token is kept in libsecret. Adding a scope forces
   existing accounts to re-consent (Sign Out → Sign In).

## Why not EWS / Evolution-EWS?

Exchange Web Services soft-blocks for non-Microsoft apps on **2026-10-01** and is
**fully retired 2027-04-01** ("no exceptions and no re-enablement"). Basic Auth
was retired in 2022 and `ApplicationImpersonation` deprecated Feb 2025. Anything
built on EWS has a hard expiry, so Cloudy targets **Graph** for Exchange.

## Secret storage

`core/secrets.py` wraps libsecret's simple API. Inside the Flatpak sandbox this
transparently uses the **Secret Service portal** with a per-app local keyring —
no broad `--talk-name=org.freedesktop.secrets` hole required.
