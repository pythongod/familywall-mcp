"""Read-only iCalendar feed of the family calendar, for dashboards and calendar apps.

``GET /calendar.ics?token=<feed token>[&member=<first name>][&split=1]`` returns the
events from ``PAST_DAYS`` ago through ``FUTURE_DAYS`` ahead as one
``text/calendar`` document. Clients that cannot send headers (Homepage's
calendar widget, phone calendar subscriptions) can only carry a secret in the
URL, so feeds use their own static tokens (``FAMILYWALL_FEED_<N>_*``),
separate from agent tokens: a feed token never authenticates ``/mcp``, and an
agent token never opens a feed. Only SHA-256 digests are configured.

With ``split=1`` every event lands in exactly one feed, so a dashboard can
colour each person differently without duplicates: a member's feed holds only
the events assigned to that member alone, and the feed without ``member`` holds
the rest (everyone, several people, nobody, or someone no longer in the family).

Every failure the caller could use to probe (missing or wrong token, unknown
member) is a plain 404, so the route does not advertise itself. Recurring
events arrive from FamilyWall already expanded into occurrences, so each one
is written as its own ``VEVENT`` and the RRULE is deliberately not copied.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from familywall_mcp.config import AppConfig, FeedToken
from familywall_mcp.errors import FamilyWallError
from familywall_mcp.familywall.calendar import AllDaySpan, CalendarEvent
from familywall_mcp.familywall.discovery import FamilyMember
from familywall_mcp.models import Principal
from familywall_mcp.services.principal_context import PrincipalContext

PAST_DAYS = 7
FUTURE_DAYS = 54
"""7 back + today + 54 ahead = 62 days, the calendar service's range limit."""

CACHE_SECONDS = 300
FEED_TOKEN_PREFIX = "fwf_"
PRODID = "-//familywall-mcp//calendar feed//EN"

ContextLoader = Callable[[Principal], Awaitable[PrincipalContext]]
Clock = Callable[[], datetime]


_TOKEN_IN_QUERY = re.compile(r"(?i)(\btoken=)[^&\s\"]+")


class RedactQueryTokens(logging.Filter):
    """Blank ``token=`` query values in log records (uvicorn's access log
    prints the full request path, which for the feed carries its secret)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _TOKEN_IN_QUERY.sub(r"\1[redacted]", record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                _TOKEN_IN_QUERY.sub(r"\1[redacted]", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def _not_found() -> Response:
    return PlainTextResponse("Not Found", status_code=404)


def find_feed(feeds: Iterable[FeedToken], token: str | None) -> FeedToken | None:
    """The feed whose digest matches ``token``; every digest is compared."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    match: FeedToken | None = None
    for feed in feeds:
        if hmac.compare_digest(feed.token_sha256, digest):
            match = feed
    return match


def find_member(members: Iterable[FamilyMember], name: str) -> FamilyMember | None:
    """The one member whose first or display name equals ``name`` (case-insensitive)."""
    wanted = name.strip().casefold()
    if not wanted:
        return None
    hits = [
        m for m in members if wanted in {(m.first_name or "").casefold(), m.display_name.casefold()}
    ]
    return hits[0] if len(hits) == 1 else None


def events_for_member(events: Iterable[CalendarEvent], member: FamilyMember) -> list[CalendarEvent]:
    """Events the member attends by name, plus events assigned to everyone."""
    return [e for e in events if e.to_all or member.account_id in e.attendee_ids]


def _sole_owner(event: CalendarEvent, member_ids: frozenset[str]) -> str | None:
    """The one current member this event belongs to alone, if any."""
    if event.to_all or len(event.attendee_ids) != 1:
        return None
    (owner,) = event.attendee_ids
    return owner if owner in member_ids else None


def split_events(
    events: Iterable[CalendarEvent],
    members: Iterable[FamilyMember],
    member: FamilyMember | None,
) -> list[CalendarEvent]:
    """The member's sole events, or (``member`` None) every event no one member owns alone."""
    member_ids = frozenset(m.account_id for m in members)
    wanted = member.account_id if member is not None else None
    return [e for e in events if _sole_owner(e, member_ids) == wanted]


def unique_events(context_days: Iterable[Iterable[CalendarEvent]]) -> list[CalendarEvent]:
    """Flatten per-day agendas; a multi-day event appears once, in first-seen order."""
    seen: set[str] = set()
    out: list[CalendarEvent] = []
    for day in context_days:
        for event in day:
            if event.occurrence_id not in seen:
                seen.add(event.occurrence_id)
                out.append(event)
    return out


def _escape(text: str) -> str:
    """RFC 5545 TEXT escaping."""
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _fold(line: str) -> str:
    """Fold a content line at 75 octets without splitting a UTF-8 character."""
    out: list[str] = []
    current = ""
    limit = 75
    for char in line:
        if len((current + char).encode()) > limit:
            out.append(current)
            current = " " + char
            limit = 75
        else:
            current += char
    out.append(current)
    return "\r\n".join(out)


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _day(value: date) -> str:
    return value.strftime("%Y%m%d")


def _vevent(event: CalendarEvent, stamp: datetime) -> list[str]:
    lines = [
        "BEGIN:VEVENT",
        f"UID:{_escape(event.occurrence_id)}@familywall-mcp",
        f"DTSTAMP:{_utc(stamp)}",
    ]
    span = event.span
    if isinstance(span, AllDaySpan):
        # FamilyWall's all-day end date is inclusive; iCalendar's is exclusive.
        lines.append(f"DTSTART;VALUE=DATE:{_day(span.start_date)}")
        lines.append(f"DTEND;VALUE=DATE:{_day(span.end_date + timedelta(days=1))}")
    else:
        lines.append(f"DTSTART:{_utc(span.start)}")
        lines.append(f"DTEND:{_utc(span.end)}")
    lines.append(f"SUMMARY:{_escape(event.title)}")
    if event.location:
        lines.append(f"LOCATION:{_escape(event.location)}")
    if event.description:
        lines.append(f"DESCRIPTION:{_escape(event.description)}")
    lines.append("END:VEVENT")
    return lines


def render_ics(events: Iterable[CalendarEvent], calendar_name: str, stamp: datetime) -> str:
    """One VCALENDAR document with a VEVENT per event, CRLF line endings."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape(calendar_name)}",
    ]
    for event in events:
        lines.extend(_vevent(event, stamp))
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


@dataclass
class _CachedFeed:
    body: str
    expires: datetime


class CalendarFeed:
    """Serves ``/calendar.ics``: token check, member filter, short in-memory cache."""

    def __init__(
        self,
        config: AppConfig,
        load_context: ContextLoader,
        clock: Clock = lambda: datetime.now(UTC),
        cache_seconds: int = CACHE_SECONDS,
    ) -> None:
        self._feeds = config.feeds
        self._load_context = load_context
        self._clock = clock
        self._ttl = timedelta(seconds=cache_seconds)
        self._contexts: dict[str, PrincipalContext] = {}
        self._cache: dict[tuple[str, str, bool], _CachedFeed] = {}
        self._lock = asyncio.Lock()

    async def handle(self, request: Request) -> Response:
        feed = find_feed(self._feeds, request.query_params.get("token"))
        if feed is None:
            return _not_found()
        member_name = request.query_params.get("member", "").strip()
        split = request.query_params.get("split") == "1"
        key = (feed.name, member_name.casefold(), split)
        now = self._clock()

        async with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached.expires > now:
                return self._ics(cached.body)
            try:
                body = await self._build(feed, member_name, split, now)
            except FamilyWallError:
                if cached is not None:
                    # FamilyWall is unreachable: an old feed beats an empty calendar.
                    return self._ics(cached.body)
                return PlainTextResponse("FamilyWall is unavailable", status_code=503)
            if body is None:
                return _not_found()
            self._cache[key] = _CachedFeed(body, now + self._ttl)
            return self._ics(body)

    async def _context(self, subject: str) -> PrincipalContext:
        context = self._contexts.get(subject)
        if context is None:
            context = await self._load_context(Principal(subject=subject, scopes=frozenset()))
            self._contexts[subject] = context
        return context

    async def _build(
        self, feed: FeedToken, member_name: str, split: bool, now: datetime
    ) -> str | None:
        ctx = await self._context(feed.subject)
        family = ctx.discovered_family
        member: FamilyMember | None = None
        if member_name:
            member = find_member(family.members, member_name)
            if member is None:
                # The cached member list may be stale: rediscover once.
                self._contexts.pop(feed.subject, None)
                ctx = await self._context(feed.subject)
                family = ctx.discovered_family
                member = find_member(family.members, member_name)
            if member is None:
                return None
        timezone = ctx.authenticated_member_timezone
        today = now.date()
        overview = await ctx.calendar_service.get_range_overview(
            today - timedelta(days=PAST_DAYS),
            today + timedelta(days=FUTURE_DAYS),
            timezone,
            ctx.family_context.calendar_id,
        )
        events = unique_events(day.events for day in overview.days)
        name = family.name
        if split:
            events = split_events(events, family.members, member)
        elif member is not None:
            events = events_for_member(events, member)
        if member is not None:
            name = f"{family.name} – {member.first_name or member.display_name}"
        return render_ics(events, name, now)

    @staticmethod
    def _ics(body: str) -> Response:
        return Response(
            body,
            media_type="text/calendar; charset=utf-8",
            headers={"Cache-Control": "private, max-age=300"},
        )
