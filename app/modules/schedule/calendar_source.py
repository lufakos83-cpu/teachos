"""Πηγή γεγονότων ημερολογίου.

Η λογική συγχρονισμού δουλεύει πάνω σε `CalendarSource`, ώστε να ελέγχεται με
ψεύτικο ημερολόγιο χωρίς σύνδεση στο internet. Η `GoogleCalendarSource` είναι η
πραγματική υλοποίηση.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from app.config import TIMEZONE

_tz = ZoneInfo(TIMEZONE)


@dataclass
class GEvent:
    id: str
    title: str
    start: datetime | None  # UTC naive
    end: datetime | None
    all_day: bool = False
    status: str = "confirmed"  # confirmed | tentative | cancelled
    updated: str | None = None


class CalendarSource(Protocol):
    calendar_id: str

    def list_events(self, start: datetime, end: datetime) -> list[GEvent]: ...

    def get_event(self, event_id: str) -> GEvent | None: ...


def to_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz)
    return dt.astimezone(UTC).replace(tzinfo=None)


def _parse_point(point: dict | None) -> tuple[datetime | None, bool]:
    if not point:
        return None, False
    if point.get("dateTime"):
        return to_utc_naive(datetime.fromisoformat(point["dateTime"])), False
    if point.get("date"):
        d = date.fromisoformat(point["date"])
        return to_utc_naive(datetime.combine(d, time(0, 0))), True
    return None, False


def parse_google_event(item: dict) -> GEvent:
    start, all_day = _parse_point(item.get("start"))
    end, _ = _parse_point(item.get("end"))
    return GEvent(
        id=item["id"], title=(item.get("summary") or "").strip(), start=start, end=end,
        all_day=all_day, status=item.get("status", "confirmed"), updated=item.get("updated"),
    )


class GoogleCalendarSource:
    """Ανάγνωση από το Google Calendar API (μόνο ανάγνωση στο Βήμα 2)."""

    def __init__(self, credentials, calendar_id: str = "primary"):  # noqa: ANN001
        from googleapiclient.discovery import build

        self.calendar_id = calendar_id
        self._svc = build("calendar", "v3", credentials=credentials, cache_discovery=False)

    def list_events(self, start: datetime, end: datetime) -> list[GEvent]:
        events: list[GEvent] = []
        token = None
        while True:
            resp = self._svc.events().list(
                calendarId=self.calendar_id, singleEvents=True, showDeleted=True,
                timeMin=start.replace(tzinfo=UTC).isoformat(),
                timeMax=end.replace(tzinfo=UTC).isoformat(),
                maxResults=250, pageToken=token,
            ).execute()
            events.extend(parse_google_event(i) for i in resp.get("items", []))
            token = resp.get("nextPageToken")
            if not token:
                return events

    def get_event(self, event_id: str) -> GEvent | None:
        from googleapiclient.errors import HttpError

        try:
            item = self._svc.events().get(calendarId=self.calendar_id,
                                          eventId=event_id).execute()
        except HttpError as exc:
            if exc.resp.status in (404, 410):
                return None
            raise
        return parse_google_event(item)

    def create_event(self, title: str, start: datetime, end: datetime,
                     description: str | None = None) -> GEvent:
        body = {"summary": title,
                "start": {"dateTime": start.replace(tzinfo=UTC).isoformat(),
                          "timeZone": TIMEZONE},
                "end": {"dateTime": end.replace(tzinfo=UTC).isoformat(), "timeZone": TIMEZONE}}
        if description:
            body["description"] = description
        item = self._svc.events().insert(calendarId=self.calendar_id, body=body).execute()
        return parse_google_event(item)

    def list_calendars(self) -> list[dict]:
        resp = self._svc.calendarList().list().execute()
        return [{"id": c["id"], "summary": c.get("summary", ""), "primary": c.get("primary", False)}
                for c in resp.get("items", [])]


class FakeCalendarSource:
    """Ημερολόγιο στη μνήμη για τους ελέγχους."""

    def __init__(self, calendar_id: str = "primary"):
        self.calendar_id = calendar_id
        self.events: dict[str, GEvent] = {}
        self.created: list[tuple[GEvent, str | None]] = []

    def add(self, eid: str, title: str, start_local: datetime, minutes: int,
            **kw) -> GEvent:
        start = to_utc_naive(start_local)
        ev = GEvent(eid, title, start, start + timedelta(minutes=minutes), **kw)
        self.events[eid] = ev
        return ev

    def list_events(self, start: datetime, end: datetime) -> list[GEvent]:
        return [e for e in self.events.values()
                if e.start is not None and e.start < end and (e.end or e.start) > start]

    def get_event(self, event_id: str) -> GEvent | None:
        return self.events.get(event_id)

    def create_event(self, title: str, start: datetime, end: datetime,
                     description: str | None = None) -> GEvent:
        eid = f"new{len(self.events) + 1}"
        ev = GEvent(eid, title, start, end)
        self.events[eid] = ev
        self.created.append((ev, description))
        return ev
