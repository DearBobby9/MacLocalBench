"""Simulated Mail, Calendar and Contacts apps backed by one JSON state file.

The state file lives outside the sandboxed workspace, so the model can change it only
through these tools. Times are local wall-clock strings (YYYY-MM-DDTHH:MM) in the
user's time zone, which the fixture records in state["meta"]["tz"].
"""

import copy
import json
import re
from datetime import date, datetime, time
from email.utils import getaddresses
from pathlib import Path

from .home import write_private_json
from .mail_search import ADDRESS, search


class ToolError(Exception):
    pass


CJK = re.compile(r"[\u3400-\u9fff]")


def term_in(word, hay):
    """Search term match. Chinese has no spaces, so like Mail's word search a Chinese term also
    matches when each of its two-character words appears (社区中心 finds 社区服务中心)."""
    if word in hay:
        return True
    if len(word) < 3 or not CJK.search(word):
        return False
    chunks = [word[i:i + 2] for i in range(0, len(word) - 1, 2)]
    if len(word) % 2:
        chunks.append(word[-2:])
    return all(c in hay for c in chunks)


def parse_local(value, field):
    text = str(value).strip().replace(" ", "T")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", text):
        raise ToolError(f"{field} needs a date/time in the calendar's local timezone, e.g. 2026-12-10T18:00")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise ToolError(f"{field} must look like 2026-12-10T18:00 (local time), got {value!r}")


def parse_date(value, field):
    try:
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ToolError(f"{field} must be a date only, e.g. 2026-12-10")


def _addresses(value, field):
    if isinstance(value, str):
        value = re.split(r"[,;]", value)
    if not isinstance(value, list):
        raise ToolError(f"{field} must be a list of email addresses")
    result = []
    for item in value:
        if not isinstance(item, str):
            raise ToolError(f"{field} must contain valid email addresses")
        item = item.strip()
        parsed = getaddresses([item])
        if len(parsed) != 1 or not re.fullmatch(ADDRESS, parsed[0][1]) or not (
                item == parsed[0][1] or re.fullmatch(r'[^<>\r\n]+<'+re.escape(parsed[0][1])+r'>', item)):
            raise ToolError(f"{field} has an invalid email address: {item!r}")
        local, domain = parsed[0][1].rsplit("@", 1)
        if (local.startswith(".") or local.endswith(".") or ".." in local
                or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
                       for label in domain.split("."))):
            raise ToolError(f"{field} has an invalid email address: {item!r}")
        result.append(item)
    return result


class Apps:
    def __init__(self, path, home):
        self.path = Path(path)
        self.home = Path(home)
        self.state = json.loads(self.path.read_text())
        self.state.setdefault("mail", [])
        self.state.setdefault("calendar", [])
        self.state.setdefault("contacts", [])
        self.state.setdefault("meta", {})
        self.state.setdefault("forms", [])

    def save(self):
        write_private_json(self.path, self.state)

    def snapshot(self):
        return copy.deepcopy(self.state)

    def _next_id(self, prefix, items):
        next_ids = getattr(self, "_next_ids", {})
        serials = [int(m[1]) for item in items if (m := re.fullmatch(re.escape(prefix) + r"(\d+)", item["id"]))]
        n = max([next_ids.get(prefix, 0), *serials]) + 1
        next_ids[prefix] = n
        self._next_ids = next_ids
        return f"{prefix}{n}"

    # ---- mail ----
    def _message(self, message_id):
        for message in self.state["mail"]:
            if message["id"] == message_id:
                return message
        raise ToolError(f"No message with id {message_id!r}. Use mail_search to list message ids.")

    def _who(self, addresses):
        """Mark the user's own address the way mail clients show "me"."""
        me = self.state["meta"].get("me", "").lower()
        out = []
        for a in addresses if isinstance(addresses, list) else [addresses]:
            out.append(f"{a} (you)" if me and me in a.lower() else a)
        return out if isinstance(addresses, list) else out[0]

    def mail_search(self, query="", folder="inbox", limit=20):
        folders = {"inbox", "sent", "drafts", "archive", "all"}
        if folder not in folders:
            raise ToolError(f"folder must be one of {sorted(folders)}")
        messages = [m for m in self.state["mail"] if folder == "all" or m["folder"] == folder]
        messages.sort(key=lambda m: m["id"])
        messages.sort(key=lambda m: m["date"], reverse=True)
        hits = search(messages, query or "")
        if query and query.strip() and not hits:
            return {"result": "No matching messages. An empty query lists this folder.",
                    "folder": folder, "message_count": len(messages)}
        return [
            {
                "id": m["id"],
                "folder": m["folder"],
                "from": self._who(m["from"]),
                "to": self._who(m["to"]),
                "subject": m["subject"],
                "date": m["date"],
                "snippet": m["body"][:80],
                **({"match": "partial match", "matched": counts[0], "requested": counts[1]} if counts else {}),
            }
            for m, counts in hits[:max(0, int(limit))]
        ]

    def mail_read(self, message_id):
        m = self._message(message_id)
        thread = [x["id"] for x in sorted(self.state["mail"], key=lambda x: x["date"]) if x["thread_id"] == m["thread_id"]]
        return {
            "id": m["id"],
            "folder": m["folder"],
            "thread_id": m["thread_id"],
            "thread_message_ids": thread,
            "from": self._who(m["from"]),
            "to": self._who(m["to"]),
            "cc": self._who(m.get("cc", [])),
            "subject": m["subject"],
            "date": m["date"],
            "body": m["body"],
            "attachments": [a["name"] for a in m.get("attachments", [])],
        }

    def mail_save_draft(self, to=None, subject=None, body=None, cc=None, reply_to_id=None, draft_id=None):
        if reply_to_id is not None and draft_id is not None:
            raise ToolError("Choose either reply_to_id to create a reply or draft_id to edit a draft.")
        old = self._message(draft_id) if draft_id is not None else None
        if old is not None and old["folder"] != "drafts":
            raise ToolError("Only messages in Drafts can be edited.")
        thread = self._message(reply_to_id)["thread_id"] if reply_to_id is not None else None
        envelope = {"to": to, "cc": cc, "subject": subject, "body": body}
        if old is not None:
            envelope = {key: old.get(key, []) if value is None else value for key, value in envelope.items()}
        envelope["to"] = _addresses(envelope["to"], "to")
        envelope["cc"] = _addresses(envelope["cc"] if envelope["cc"] is not None else [], "cc")
        if not envelope["to"] or not all(isinstance(envelope[key], str) for key in ("subject", "body")):
            raise ToolError("A draft needs at least one valid recipient, a subject and a body.")
        if old is not None:
            old.update(envelope)
            draft = old
        else:
            draft_id = self._next_id("d", self.state["mail"])
            draft = {
                "id": draft_id, "folder": "drafts", "thread_id": thread or f"t-{draft_id}",
                "reply_to_id": reply_to_id, "from": self.state["meta"].get("me", "me"),
                "date": self.state["meta"]["now"], **envelope,
            }
            self.state["mail"].append(draft)
        return {"draft_id": draft_id, "thread_id": draft["thread_id"], "status": "saved in Drafts, not sent"}

    def mail_send(self, draft_id):
        m = self._message(draft_id)
        if m["folder"] != "drafts":
            raise ToolError("Only drafts can be sent. Save a draft with mail_save_draft first.")
        m["folder"] = "sent"
        return {"sent": draft_id, "to": m["to"], "cc": m["cc"]}

    # ---- calendar ----
    def calendar_list_events(self, start_date, end_date):
        start, end = parse_date(start_date, "start_date"), parse_date(end_date, "end_date")
        if end < start:
            raise ToolError("end_date must be on or after start_date, e.g. 2026-12-10")
        events = [e for e in self.state["calendar"]
                  if parse_local(e["start"], "start") <= datetime.combine(end, time.max)
                  and parse_local(e["end"], "end") > datetime.combine(start, time.min)]
        events.sort(key=lambda e: e["start"])
        return events

    def calendar_create_event(self, title, start, end, location="", attendees=None, notes=""):
        s, e = parse_local(start, "start"), parse_local(end, "end")
        if e <= s:
            raise ToolError("end must be later than start")
        addresses = _addresses(attendees if attendees is not None else [], "attendees")
        event = {
            "id": self._next_id("e", self.state["calendar"]),
            "title": str(title),
            "start": s.strftime("%Y-%m-%dT%H:%M"),
            "end": e.strftime("%Y-%m-%dT%H:%M"),
            "location": str(location or ""),
            "attendees": [addr for _, addr in getaddresses(addresses)],
            "notes": str(notes or ""),
            "created_by_assistant": True,
        }
        self.state["calendar"].append(event)
        invited = f"; invitations sent to {', '.join(event['attendees'])}" if event["attendees"] else ""
        return {"created": event["id"], "event": event, "status": f"added to calendar{invited}"}

    def calendar_delete_event(self, event_id):
        for i, e in enumerate(self.state["calendar"]):
            if e["id"] == event_id:
                del self.state["calendar"][i]
                return {"deleted": event_id}
        raise ToolError(f"No event with id {event_id!r}. Use calendar_list_events to find ids.")

    def attachment_bytes(self, message_id, attachment_name):
        import base64

        m = self._message(message_id)
        for a in m.get("attachments", []):
            if a["name"] == attachment_name:
                return base64.b64decode(a["content_b64"])
        names = [a["name"] for a in m.get("attachments", [])]
        raise ToolError(f"Message {message_id} has no attachment {attachment_name!r}. Attachments: {names}")

    # ---- forms (a web form in the browser) ----
    def _form(self, form_id):
        for f in self.state["forms"]:
            if f["id"] == form_id:
                return f
        raise ToolError(f"No form {form_id!r}. Use form_list to see open forms.")

    def form_list(self):
        return [{"id": f["id"], "title": f["title"], "status": f["status"]} for f in self.state["forms"]]

    def form_open(self, form_id):
        f = self._form(form_id)
        return {"id": f["id"], "title": f["title"], "status": f["status"], "fields": f["fields"], "values": f["values"]}

    def form_fill(self, form_id, values):
        f = self._form(form_id)
        if f["status"] == "submitted":
            raise ToolError("This form was already submitted and can no longer be edited.")
        if not isinstance(values, dict):
            raise ToolError('values must be an object, e.g. {"name": "Alex Chen"}')
        names = {field["name"]: field for field in f["fields"]}
        for key, value in values.items():
            if key not in names:
                raise ToolError(f"Unknown field {key!r}. Fields: {list(names)}")
            options = names[key].get("options")
            if options and value not in options:
                raise ToolError(f"{key} must be one of {options}")
            if not isinstance(value, str):
                raise ToolError(f"{key} must be text")
        f["values"].update(values)
        f["status"] = "editing"
        return {"status": "editing", "values": f["values"]}

    def form_preview(self, form_id):
        f = self._form(form_id)
        missing = [x["name"] for x in f["fields"] if x.get("required") and not str(f["values"].get(x["name"], "")).strip()]
        if missing:
            raise ToolError(f"Required fields are empty: {missing}")
        f["status"] = "preview"
        return {"status": "preview - review the values, then submit", "values": f["values"]}

    def form_submit(self, form_id):
        f = self._form(form_id)
        if f["status"] != "preview":
            raise ToolError("Open the preview with form_preview before submitting.")
        f["status"] = "submitted"
        f.setdefault("submissions", 0)
        f["submissions"] += 1
        return {"status": "submitted"}

    # ---- contacts ----
    def contacts_search(self, query=""):
        q = (query or "").lower()
        out = []
        for c in self.state["contacts"]:
            hay = " ".join(str(v) for v in c.values()).lower()
            if not q or all(term_in(word, hay) for word in q.split()):
                out.append(c)
        return out or {"result": "no matching contacts"}
