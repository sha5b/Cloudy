# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Gmail settings half of the Google client: the vacation responder (out of
office) and filters (inbox rules, incl. "Block sender").

Needs ``gmail.settings.basic`` (SCOPES_MAIL_SETTINGS, a restricted scope);
without it Google answers 403 "insufficient authentication scopes", which the
UI turns into "Sign In Again". Gmail filters have no enabled/disabled state
and can't be edited in place — a change is delete + create. Shapes are in
``core.mailtools``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from gettext import gettext as _

from ...core.auth.google_oauth import SCOPES_MAIL_SETTINGS
from ...core.mailtools import RULE_ACTIONS

GMAIL = "https://gmail.googleapis.com/gmail/v1"
_SETTINGS = f"{GMAIL}/users/me/settings"


def _ms_to_iso(ms) -> str:
    try:
        value = int(ms or 0)
    except (TypeError, ValueError):
        return ""
    if not value:
        return ""
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _iso_to_ms(iso: str) -> str:
    when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return str(int(when.timestamp() * 1000))


class GoogleSettingsMixin:
    # -- vacation responder --------------------------------------------------
    def get_auto_reply(self) -> dict:
        v = self._get(f"{_SETTINGS}/vacation", SCOPES_MAIL_SETTINGS)
        start, end = _ms_to_iso(v.get("startTime")), _ms_to_iso(v.get("endTime"))
        return {
            "enabled": bool(v.get("enableAutoReply")),
            "scheduled": bool(start or end),
            "start": start, "end": end,
            "message": v.get("responseBodyHtml")
            or (v.get("responseBodyPlainText") or "").replace("\n", "<br>"),
            "external_message": None, "external_audience": "all",
            "subject": v.get("responseSubject") or "",
            "contacts_only": bool(v.get("restrictToContacts")),
            "domain_only": bool(v.get("restrictToDomain")),
        }

    @staticmethod
    def _vacation_body(s: dict) -> dict:
        body = {
            "enableAutoReply": bool(s.get("enabled")),
            "responseSubject": s.get("subject") or "",
            "responseBodyHtml": s.get("message") or "",
            "restrictToContacts": bool(s.get("contacts_only")),
            "restrictToDomain": bool(s.get("domain_only")),
        }
        if s.get("enabled") and s.get("scheduled"):
            if s.get("start"):
                body["startTime"] = _iso_to_ms(s["start"])
            if s.get("end"):
                body["endTime"] = _iso_to_ms(s["end"])
        return body

    def set_auto_reply(self, settings: dict) -> None:
        self._put(f"{_SETTINGS}/vacation", self._vacation_body(settings),
                  SCOPES_MAIL_SETTINGS)

    # -- filters ---------------------------------------------------------------
    @staticmethod
    def _rule_from_filter(f: dict) -> dict:
        crit = f.get("criteria") or {}
        act = f.get("action") or {}
        add = act.get("addLabelIds") or []
        remove = act.get("removeLabelIds") or []
        user_labels = [lab for lab in add if lab not in ("TRASH", "SPAM")]
        if "TRASH" in add:
            action = "delete"
        elif "SPAM" in add:
            action = "junk"
        elif user_labels and "INBOX" in remove:
            action = "move"
        elif "INBOX" in remove:
            action = "archive"
        elif "UNREAD" in remove:
            action = "read"
        else:
            action = "other"
        senders = [s.strip() for s in (crit.get("from") or "").split(" OR ")
                   if s.strip()]
        return {
            "id": f.get("id", ""), "name": "", "enabled": True,
            "from": senders, "subject": crit.get("subject") or "",
            "query": crit.get("query") or "",
            "action": action, "folder_id": user_labels[0] if user_labels else "",
            "editable": True,
        }

    def list_mail_rules(self) -> list[dict]:
        data = self._get(f"{_SETTINGS}/filters", SCOPES_MAIL_SETTINGS)
        return [self._rule_from_filter(f) for f in data.get("filter", []) or []]

    @staticmethod
    def _filter_body(rule: dict) -> dict:
        action = rule.get("action")
        if action not in RULE_ACTIONS or action == "junk":
            # The Gmail API refuses filters that add SPAM.
            raise ValueError(_("That action isn't available for Gmail filters."))
        senders = [a.strip() for a in rule.get("from") or [] if a.strip()]
        criteria = {}
        if senders:
            criteria["from"] = " OR ".join(senders)
        if (rule.get("subject") or "").strip():
            criteria["subject"] = rule["subject"].strip()
        if not criteria:
            raise ValueError(_("Add a sender or subject for the rule to match."))
        if action == "delete":
            act = {"addLabelIds": ["TRASH"]}
        elif action == "move":
            if not rule.get("folder_id"):
                raise ValueError(_("Pick a label to move to."))
            act = {"addLabelIds": [rule["folder_id"]], "removeLabelIds": ["INBOX"]}
        elif action == "archive":
            act = {"removeLabelIds": ["INBOX"]}
        else:  # read
            act = {"removeLabelIds": ["UNREAD"]}
        return {"criteria": criteria, "action": act}

    def create_mail_rule(self, rule: dict) -> dict:
        data = self._post(f"{_SETTINGS}/filters", self._filter_body(rule),
                          SCOPES_MAIL_SETTINGS)
        return self._rule_from_filter(data)

    def delete_mail_rule(self, rule_id: str) -> None:
        self._delete(f"{_SETTINGS}/filters/{rule_id}", SCOPES_MAIL_SETTINGS)

    def block_sender(self, address: str) -> dict:
        """Gmail's "Block": a filter sending that sender's mail to Trash."""
        return self.create_mail_rule({"from": [address], "action": "delete"})
