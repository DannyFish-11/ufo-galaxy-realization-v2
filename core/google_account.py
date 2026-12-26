"""core/google_account.py —— 用登录过的 Google 账号收发邮件、读写日历(Node_16_Email、Node_123_Calendar 用)。

令牌由 ``core/oauth_connectors.py`` 保管和续期。没登录时 :func:`signed_in` 为假,两个节点照旧走 SMTP / 本机日历。
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta
from email.message import Message
from typing import Any, Dict, List, Optional

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR = "https://www.googleapis.com/calendar/v3/calendars/primary/events"


def signed_in() -> bool:
    from core.oauth_connectors import token_for

    return bool(token_for("google"))


async def _call(method: str, url: str, **kw: Any) -> Dict[str, Any]:
    import httpx

    from core.oauth_connectors import token_for

    token = await asyncio.to_thread(token_for, "google")
    async with httpx.AsyncClient(timeout=30.0) as client:
        answer = await client.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kw)
    if answer.status_code >= 400:
        try:
            why = answer.json()["error"]["message"]
        except Exception:  # noqa: BLE001
            why = answer.text[:200]
        raise RuntimeError(f"Google 拒绝了({answer.status_code}): {why}")
    return answer.json() if answer.content else {}


# ── 邮件 ──────────────────────────────────────────────────────────────────────


async def send_mail(message: Message) -> str:
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    return (await _call("POST", f"{GMAIL}/messages/send", json={"raw": raw}))["id"]


def _headers(mail: Dict[str, Any]) -> Dict[str, str]:
    wanted = {"from", "to", "cc", "subject", "date"}
    found = mail.get("payload", {}).get("headers", [])
    return {h["name"].lower(): h["value"] for h in found if h["name"].lower() in wanted}


async def list_mail(query: str, limit: int) -> List[Dict[str, Any]]:
    """``query`` 就是 Gmail 搜索框里那一套(``is:unread``、``from:某人``)。"""
    found = await _call("GET", f"{GMAIL}/messages", params={"q": query, "maxResults": limit})

    async def head(mail_id: str) -> Dict[str, Any]:
        mail = await _call("GET", f"{GMAIL}/messages/{mail_id}", params={"format": "metadata"})
        unread = "UNREAD" in mail.get("labelIds", [])
        return {"id": mail_id, **_headers(mail), "snippet": mail.get("snippet", ""), "unread": unread}

    return list(await asyncio.gather(*(head(m["id"]) for m in found.get("messages", []))))


def _text_of(part: Dict[str, Any], kind: str) -> str:
    if part.get("mimeType") == kind and part.get("body", {}).get("data"):
        data = part["body"]["data"]
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    return next((t for t in (_text_of(p, kind) for p in part.get("parts", [])) if t), "")


async def read_mail(mail_id: str) -> Dict[str, Any]:
    mail = await _call("GET", f"{GMAIL}/messages/{mail_id}", params={"format": "full"})
    payload = mail.get("payload", {})
    body = _text_of(payload, "text/plain") or _text_of(payload, "text/html")
    return {"id": mail_id, **_headers(mail), "body": body}


# ── 日历 ──────────────────────────────────────────────────────────────────────

_REPEAT = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY"}


def _when(at: datetime) -> Dict[str, str]:
    return {"dateTime": at.astimezone().isoformat()}


def _to_google(fields: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "summary": fields["title"],
        "description": fields.get("description", ""),
        "location": fields.get("location", ""),
        "start": _when(fields["start_time"]),
        "end": _when(fields["end_time"]),
        "attendees": [{"email": a} for a in fields.get("attendees") or []],
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": fields.get("reminder_minutes", 15)}],
        },
    }
    if fields.get("recurrence") in _REPEAT:
        # 重复的日程 Google 要一个写明的时区;本机时区没有名字时按 UTC 说同一个时刻
        try:
            from tzlocal import get_localzone_name

            zone = get_localzone_name()
        except Exception:  # noqa: BLE001
            zone = "UTC"
        out["recurrence"] = [f"RRULE:FREQ={_REPEAT[fields['recurrence']]}"]
        out["start"]["timeZone"] = out["end"]["timeZone"] = zone
    return out


def _at(value: Dict[str, str]) -> datetime:
    """Google 的时刻(整天的日程只有日期)→ 本机时间,不带时区(本机日历一直是这么存的)。"""
    if value.get("date"):
        return datetime.fromisoformat(value["date"])
    return datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def _from_google(event: Dict[str, Any]) -> Dict[str, Any]:
    now = datetime.now()
    popups = event.get("reminders", {}).get("overrides") or []
    return {
        "id": event["id"],
        "title": event.get("summary", "(没有标题)"),
        "description": event.get("description", ""),
        "start_time": _at(event["start"]),
        "end_time": _at(event["end"]),
        "location": event.get("location", ""),
        "attendees": [a.get("email", "") for a in event.get("attendees", [])],
        "reminder_minutes": popups[0]["minutes"] if popups else 15,
        "created_at": _at({"dateTime": event["created"]}) if event.get("created") else now,
        "updated_at": _at({"dateTime": event["updated"]}) if event.get("updated") else now,
    }


async def list_events(start: Optional[datetime], end: Optional[datetime]) -> List[Dict[str, Any]]:
    """主日历里这段时间的日程(重复的拆成一次一次)。没给起止时:从现在起一年。"""
    start = start or datetime.now()
    params = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": 250,
        "timeMin": start.astimezone().isoformat(),
        "timeMax": (end or start + timedelta(days=365)).astimezone().isoformat(),
    }
    found: List[Dict[str, Any]] = []
    while True:
        page = await _call("GET", CALENDAR, params=params)
        found += [_from_google(e) for e in page.get("items", []) if e.get("status") != "cancelled" and e.get("start")]
        if not page.get("nextPageToken"):
            return found
        params["pageToken"] = page["nextPageToken"]


async def create_event(fields: Dict[str, Any]) -> Dict[str, Any]:
    return _from_google(await _call("POST", CALENDAR, json=_to_google(fields)))


async def update_event(event_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    return _from_google(await _call("PATCH", f"{CALENDAR}/{event_id}", json=_to_google(fields)))


async def get_event(event_id: str) -> Dict[str, Any]:
    return _from_google(await _call("GET", f"{CALENDAR}/{event_id}"))


async def delete_event(event_id: str) -> None:
    await _call("DELETE", f"{CALENDAR}/{event_id}")
