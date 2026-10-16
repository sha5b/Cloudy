# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Mailbox-settings domain of the Graph client: automatic replies (out of
office), inbox rules (incl. "Block sender") and the Focused Inbox override.

Automatic replies and rules need ``MailboxSettings.ReadWrite``
(SCOPES_MAILBOX_SETTINGS — added in the 2026-10 re-consent bundle); a token
without it raises the usual "no token for the requested scopes" GraphError,
which the UI turns into an inline "Sign In Again". Focused/Other moves only
need ``Mail.ReadWrite``. Shapes are documented in ``core.mailtools``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from gettext import gettext as _

from ...core.auth.msal_graph import SCOPES_MAIL, SCOPES_MAILBOX_SETTINGS
from ...core.mailtools import RULE_ACTIONS
from .graph_http import GraphError

_RULES = "/me/mailFolders/inbox/messageRules"


def _graph_dt_to_iso(dt: dict | None) -> str:
    """``{dateTime, timeZone}`` → ISO-8601 UTC (``…Z``); ``""`` when unset.
    A non-UTC IANA zone is converted; an unknown (Windows) zone name is read
    as UTC — Graph returns automatic-reply times in UTC unless asked
    otherwise, so that fallback is the common case anyway."""
    if not dt or not dt.get("dateTime"):
        return ""
    raw = dt["dateTime"][:19]
    try:
        naive = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    tz = dt.get("timeZone") or "UTC"
    aware = naive.replace(tzinfo=timezone.utc)
    if tz.upper() not in ("UTC", "Z"):
        try:
            from zoneinfo import ZoneInfo

            aware = naive.replace(tzinfo=ZoneInfo(tz))
        except Exception:  # noqa: BLE001 - Windows zone names etc.
            pass
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_to_graph_dt(iso: str) -> dict:
    when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return {"dateTime": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "UTC"}


class GraphMailSettingsMixin:
    # -- automatic replies ---------------------------------------------------
    def get_auto_reply(self) -> dict:
        data = self._get("/me/mailboxSettings/automaticRepliesSetting",
                         SCOPES_MAILBOX_SETTINGS)
        status = data.get("status") or "disabled"
        return {
            "enabled": status != "disabled",
            "scheduled": status == "scheduled",
            "start": _graph_dt_to_iso(data.get("scheduledStartDateTime")),
            "end": _graph_dt_to_iso(data.get("scheduledEndDateTime")),
            "message": data.get("internalReplyMessage") or "",
            "external_message": data.get("externalReplyMessage") or "",
            "external_audience": data.get("externalAudience") or "none",
            "subject": "", "contacts_only": False, "domain_only": False,
        }

    @staticmethod
    def _auto_reply_body(s: dict) -> dict:
        if not s.get("enabled"):
            status = "disabled"
        elif s.get("scheduled") and s.get("start") and s.get("end"):
            status = "scheduled"
        else:
            status = "alwaysEnabled"
        setting = {
            "status": status,
            "internalReplyMessage": s.get("message") or "",
            "externalReplyMessage": (s.get("external_message")
                                     if s.get("external_message") is not None
                                     else s.get("message")) or "",
            "externalAudience": s.get("external_audience") or "none",
        }
        if status == "scheduled":
            setting["scheduledStartDateTime"] = _iso_to_graph_dt(s["start"])
            setting["scheduledEndDateTime"] = _iso_to_graph_dt(s["end"])
        return {"automaticRepliesSetting": setting}

    def set_auto_reply(self, settings: dict) -> None:
        self._patch("/me/mailboxSettings", self._auto_reply_body(settings),
                    SCOPES_MAILBOX_SETTINGS)

    # -- rules -----------------------------------------------------------------
    def _junk_folder_id(self) -> str:
        if not getattr(self, "_junk_id", None):
            self._junk_id = self._get("/me/mailFolders/junkemail?$select=id",
                                      SCOPES_MAIL).get("id", "")
        return self._junk_id

    def _rule_from_json(self, r: dict, junk_id: str = "") -> dict:
        cond = r.get("conditions") or {}
        acts = r.get("actions") or {}
        senders = [((a.get("emailAddress") or {}).get("address") or "")
                   for a in cond.get("fromAddresses") or []]
        senders += list(cond.get("senderContains") or [])
        folder = acts.get("moveToFolder") or ""
        if acts.get("delete") or acts.get("permanentDelete"):
            action = "delete"
        elif folder and junk_id and folder == junk_id:
            action = "junk"
        elif folder:
            action = "move"
        elif acts.get("markAsRead"):
            action = "read"
        else:
            action = "other"
        return {
            "id": r.get("id", ""),
            "name": r.get("displayName") or "",
            "enabled": bool(r.get("isEnabled", True)),
            "from": [s for s in senders if s],
            "subject": ", ".join(cond.get("subjectContains") or []),
            "action": action,
            "folder_id": folder,
            "sequence": r.get("sequence") or 0,
            "editable": not r.get("hasError") and not r.get("isReadOnly"),
        }

    def list_mail_rules(self) -> list[dict]:
        data = self._get(_RULES, SCOPES_MAILBOX_SETTINGS)
        try:
            junk = self._junk_folder_id()
        except Exception:  # noqa: BLE001 - only labels junk-vs-move
            junk = ""
        rules = [self._rule_from_json(r, junk) for r in data.get("value", [])]
        return sorted(rules, key=lambda r: r.get("sequence") or 0)

    def _rule_body(self, rule: dict, sequence: int) -> dict:
        action = rule.get("action")
        if action not in RULE_ACTIONS or action == "archive":
            raise ValueError(_("That action isn't available for Outlook rules."))
        conditions = {}
        senders = [a.strip() for a in rule.get("from") or [] if a.strip()]
        if senders:
            conditions["fromAddresses"] = [{"emailAddress": {"address": a}}
                                           for a in senders]
        subject = [s.strip() for s in (rule.get("subject") or "").split(",")
                   if s.strip()]
        if subject:
            conditions["subjectContains"] = subject
        if not conditions:
            raise ValueError(_("Add a sender or subject for the rule to match."))
        actions = {"stopProcessingRules": True}
        if action == "delete":
            actions["delete"] = True
        elif action == "junk":
            actions["moveToFolder"] = self._junk_folder_id()
        elif action == "move":
            if not rule.get("folder_id"):
                raise ValueError(_("Pick a folder to move to."))
            actions["moveToFolder"] = rule["folder_id"]
        elif action == "read":
            actions["markAsRead"] = True
            actions.pop("stopProcessingRules")
        name = (rule.get("name") or "").strip() or (
            _("From %s") % ", ".join(senders) if senders else subject[0])
        return {"displayName": name, "sequence": max(1, int(sequence)),
                "isEnabled": bool(rule.get("enabled", True)),
                "conditions": conditions, "actions": actions}

    def create_mail_rule(self, rule: dict) -> dict:
        try:
            existing = self._get(_RULES, SCOPES_MAILBOX_SETTINGS).get("value", [])
            seq = max([r.get("sequence") or 0 for r in existing] + [0]) + 1
        except Exception:  # noqa: BLE001 - a sequence is only an ordering hint
            seq = 1
        data = self._post(_RULES, self._rule_body(rule, seq),
                          SCOPES_MAILBOX_SETTINGS)
        return self._rule_from_json(data, getattr(self, "_junk_id", ""))

    def delete_mail_rule(self, rule_id: str) -> None:
        self._delete(f"{_RULES}/{rule_id}", SCOPES_MAILBOX_SETTINGS)

    def set_mail_rule_enabled(self, rule_id: str, enabled: bool) -> None:
        self._patch(f"{_RULES}/{rule_id}", {"isEnabled": bool(enabled)},
                    SCOPES_MAILBOX_SETTINGS)

    def block_sender(self, address: str) -> dict:
        """Outlook's "Block sender": a rule moving that sender's mail to
        Junk Email from now on."""
        return self.create_mail_rule({"name": _("Block %s") % address,
                                      "from": [address], "action": "junk"})

    # -- Focused Inbox -----------------------------------------------------------
    def set_focused(self, message_id: str, focused: bool, *,
                    sender: str = "", always: bool = True) -> None:
        """Move a message to Focused/Other and (``always``) add a sender
        override so future mail from them lands there too."""
        scope_base, raw_id, scopes = self._message_scope(message_id)
        cls = "focused" if focused else "other"
        self._patch(f"{scope_base}/messages/{raw_id}",
                    {"inferenceClassification": cls}, scopes)
        if always and sender and scope_base == "/me":
            try:
                self._post("/me/inferenceClassification/overrides",
                           {"classifyAs": cls,
                            "senderEmailAddress": {"address": sender}},
                           SCOPES_MAIL)
            except GraphError:
                pass  # an override for this sender may exist already (409)
