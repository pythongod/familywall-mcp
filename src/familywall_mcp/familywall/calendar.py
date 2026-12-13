"""Calendar event parsing and wire-to-domain adaptation.

This module parses FamilyWall calendar events and adapts them to local domain
models. It handles both timed and all-day events, with proper timezone and
datetime handling.

Key design principles:
- The FamilyWall server already expands recurrence; we never do local expansion.
- All-day events are pure dates; we never timezone-convert them.
- Events are de-duplicated by occurrence_id only, never by series_id.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import Field

from familywall_mcp.errors import MalformedPayloadError
from familywall_mcp.familywall.wire import coerce_bool
from familywall_mcp.models import DomainModel


class TimedSpan(DomainModel):
    """A time span for events with specific times (allDay == "false")."""

    start: datetime
    """Timezone-aware datetime in UTC."""

    end: datetime
    """Exclusive end, timezone-aware in UTC."""


class AllDaySpan(DomainModel):
    """A date span for all-day events (allDay == "true")."""

    start_date: date
    """Calendar date, taken verbatim from the UTC date component."""

    end_date: date
    """Calendar date, taken verbatim from the UTC date component."""


class EventReminder(DomainModel):
    """One reminder entry from an event's ``reminderList``, held verbatim."""

    type: str
    """Verbatim ``reminderType`` (e.g. ``"SNOOZE"``)."""

    unit: str
    """Verbatim ``reminderUnit`` (e.g. ``"MINUTE"``)."""

    value: str
    """Verbatim ``reminderValue`` (e.g. ``"30"``)."""


class Reminder(DomainModel):
    """A notification before an event: `value` `unit`s ahead of its start.

    Every reminder seen in the verified account has reminderType SNOOZE, so that
    is the only type this client sends.
    """

    unit: Literal["MINUTE", "HOUR", "DAY"]
    value: int = Field(ge=0, le=100_000)

    def label(self) -> str:
        return f"{self.value} {self.unit}"


DEFAULT_TIMED_REMINDERS: tuple[Reminder, ...] = (Reminder(unit="MINUTE", value=30),)
"""The web app's fallback for a timed event when no member default is known."""


def typed_reminders(reminders: tuple[EventReminder, ...] | None) -> tuple[Reminder, ...]:
    """The reminders of an event that this client understands, in order.

    Entries with an unknown unit or a non-numeric value are skipped.
    """
    parsed: list[Reminder] = []
    for entry in reminders or ():
        try:
            parsed.append(Reminder.model_validate({"unit": entry.unit, "value": int(entry.value)}))
        except (TypeError, ValueError):
            continue
    return tuple(parsed)


class CalendarEvent(DomainModel):
    """A parsed FamilyWall calendar event occurrence."""

    occurrence_id: str
    """Event ID; unique per occurrence."""

    series_id: str
    """Event master ID; same for all occurrences in a series."""

    occurrence_index: int | None
    """Position in the series (string integer from upstream)."""

    title: str
    """Event title."""

    span: TimedSpan | AllDaySpan
    """Either timed or all-day time span."""

    raw_start: str
    """Raw upstream startDate string, preserved verbatim."""

    raw_end: str
    """Raw upstream endDate string, preserved verbatim."""

    event_type: str
    """Event type as received (e.g. "UNKNOWN", "BIRTHDAY_ACCOUNT")."""

    calendar_id: str | None
    """Calendar ID (e.g. "calendar/<family_id>")."""

    event_timezone: str | None
    """IANA timezone name as received, unvalidated."""

    location: str | None
    """Event location."""

    description: str | None
    """Event description."""

    recurrence_rule: str | None
    """iCal RRULE string, preserved verbatim."""

    is_recurring: bool
    """True if recurrency is not in (None, "", "NONE")."""

    is_series_exception: bool
    """True if recurrencyExceptionOfId is present."""

    attendee_ids: tuple[str, ...] = ()
    """Account IDs of named attendees (from attendeeIds); empty when absent."""

    to_all: bool | None = None
    """Whether the event is assigned to everyone (from toAll); None when absent."""

    editable: bool | None = None
    """Whether the signed-in member can edit this event (from editable); None when absent."""

    reminders: tuple[EventReminder, ...] | None = None
    """Reminders from ``reminderList``, verbatim. ``None`` when the field is absent
    or malformed (a malformed value never skips the event: reminders are not
    needed for reads); ``()`` when the field is present but empty."""

    color: str | None = None
    """The event's colour as an upper-case hex code (from ``color``); ``None``
    when the event has no colour. A malformed value reads as ``None``."""

    color_name: str | None = None
    """The palette entry's name (from ``colorInfo``): a custom name such as
    "Holidays" or a system colour such as "PEACH". ``None`` when absent."""


class ParsedEvents(DomainModel):
    """Result of parsing a calendar event list."""

    events: tuple[CalendarEvent, ...]
    """Successfully parsed events."""

    skipped: int
    """Count of malformed events skipped."""


def parse_events(payload: object) -> ParsedEvents:
    """Parse calendar events from a FamilyWall API response.

    Accepts a bare array of events or, tolerantly, an object wrapping it
    under known keys (events, datas, updatedCreated, results).

    Malformed individual events are skipped; a malformed payload raises
    MalformedPayloadError.

    Args:
        payload: The parsed JSON object or array from an evtlistinterval response.

    Returns:
        ParsedEvents with successfully parsed events and a count of skipped ones.

    Raises:
        MalformedPayloadError: If payload is not a recognized shape.
    """
    events_list: list[Any] | None = None

    # Handle bare array (the real shape from FamilyWall)
    if isinstance(payload, list):
        events_list = payload
    # Handle wrapped arrays
    elif isinstance(payload, dict):
        for key in ("events", "datas", "updatedCreated", "results"):
            if key in payload and isinstance(payload[key], list):
                events_list = payload[key]
                break

    if events_list is None:
        raise MalformedPayloadError()

    parsed_events: list[CalendarEvent] = []
    skipped = 0

    for event_obj in events_list:
        try:
            event = _parse_single_event(event_obj)
            parsed_events.append(event)
        except (KeyError, ValueError, MalformedPayloadError):
            skipped += 1

    return ParsedEvents(events=tuple(parsed_events), skipped=skipped)


def _parse_single_event(obj: Any) -> CalendarEvent:
    """Parse a single event object.

    Args:
        obj: A raw event object from the API.

    Returns:
        A CalendarEvent.

    Raises:
        KeyError: For missing required fields.
        ValueError: For invalid field values.
        MalformedPayloadError: For type mismatches.
    """
    if not isinstance(obj, dict):
        raise ValueError("event must be an object")

    # Required string fields
    event_id: str = obj["eventId"]
    event_master_id: str = obj["eventMasterId"]
    title: str = obj["text"]
    raw_start: str = obj["startDate"]
    raw_end: str = obj["endDate"]
    all_day_str: str = obj["allDay"]

    if not isinstance(event_id, str):
        raise ValueError("eventId must be a string")
    if not isinstance(event_master_id, str):
        raise ValueError("eventMasterId must be a string")
    if not isinstance(title, str):
        raise ValueError("text must be a string")
    if not isinstance(raw_start, str):
        raise ValueError("startDate must be a string")
    if not isinstance(raw_end, str):
        raise ValueError("endDate must be a string")

    # Parse boolean (API sends "true"/"false" strings)
    all_day = coerce_bool(all_day_str)

    # Optional fields
    occurrence_index_raw = obj.get("occurenceIndex")
    occurrence_index: int | None = None
    if occurrence_index_raw is not None:
        if isinstance(occurrence_index_raw, str):
            occurrence_index = int(occurrence_index_raw)
        elif isinstance(occurrence_index_raw, int):
            occurrence_index = occurrence_index_raw
        else:
            raise ValueError("occurenceIndex must be a string or int")

    event_type: str = obj.get("eventType", "UNKNOWN")
    if not isinstance(event_type, str):
        raise ValueError("eventType must be a string")

    calendar_id: str | None = obj.get("calendarId")
    if calendar_id is not None and not isinstance(calendar_id, str):
        raise ValueError("calendarId must be a string or null")

    event_timezone: str | None = obj.get("timeZone")
    if event_timezone is not None and not isinstance(event_timezone, str):
        raise ValueError("timeZone must be a string or null")

    location: str | None = obj.get("where")
    if location is not None and not isinstance(location, str):
        raise ValueError("where must be a string or null")

    description: str | None = obj.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError("description must be a string or null")

    recurrence_rule: str | None = obj.get("rrule")
    if recurrence_rule is not None and not isinstance(recurrence_rule, str):
        raise ValueError("rrule must be a string or null")

    # Recurrency field: determine if recurring
    recurrency: str | None = obj.get("recurrency")
    if recurrency is not None and not isinstance(recurrency, str):
        raise ValueError("recurrency must be a string or null")
    is_recurring = recurrency not in (None, "", "NONE")

    # Check if this is a series exception
    is_series_exception = "recurrencyExceptionOfId" in obj

    # Assignment fields (optional; a malformed value skips the whole event,
    # via the same ValueError/MalformedPayloadError skip-and-count path).
    attendee_ids_raw = obj.get("attendeeIds", [])
    if not isinstance(attendee_ids_raw, list) or not all(
        isinstance(entry, str) for entry in attendee_ids_raw
    ):
        raise ValueError("attendeeIds must be a list of strings")
    attendee_ids: tuple[str, ...] = tuple(attendee_ids_raw)

    to_all_raw = obj.get("toAll")
    to_all: bool | None = coerce_bool(to_all_raw) if to_all_raw is not None else None

    editable_raw = obj.get("editable")
    editable: bool | None = coerce_bool(editable_raw) if editable_raw is not None else None

    # reminderList: a malformed value gives None rather than skipping the
    # event (reminders are not needed for reads, unlike attendeeIds/toAll/
    # editable above, which are load-bearing for assignment).
    reminders = _parse_reminders(obj.get("reminderList"))

    # Colour: never load-bearing, so a malformed value reads as no colour.
    color, color_name = _parse_event_color(obj.get("color"), obj.get("colorInfo"))

    # Parse the time span
    try:
        span = _parse_span(raw_start, raw_end, all_day)
    except ValueError as e:
        raise ValueError(f"failed to parse span: {e}") from e

    return CalendarEvent(
        occurrence_id=event_id,
        series_id=event_master_id,
        occurrence_index=occurrence_index,
        title=title,
        span=span,
        raw_start=raw_start,
        raw_end=raw_end,
        event_type=event_type,
        calendar_id=calendar_id,
        event_timezone=event_timezone,
        location=location,
        description=description,
        recurrence_rule=recurrence_rule,
        is_recurring=is_recurring,
        is_series_exception=is_series_exception,
        attendee_ids=attendee_ids,
        to_all=to_all,
        editable=editable,
        reminders=reminders,
        color=color,
        color_name=color_name,
    )


def _parse_event_color(color_raw: Any, info_raw: Any) -> tuple[str | None, str | None]:
    """Read an event's colour hex and palette name, tolerating any malformed shape."""
    color = color_raw.strip().upper() if isinstance(color_raw, str) and color_raw.strip() else None
    name: str | None = None
    if color is not None and isinstance(info_raw, dict):
        for key in ("name", "colorSystem"):
            value = info_raw.get(key)
            if isinstance(value, str) and value.strip():
                name = value.strip()
                break
    return color, name


class PaletteColor(DomainModel):
    """One entry of the family's colour palette (from ``colorlist``)."""

    hex: str
    """Upper-case hex code, e.g. ``#FFB07C``; what ``evtupdate`` takes as ``color``."""

    system_name: str | None
    """FamilyWall's built-in colour name, e.g. ``PEACH``; ``None`` for a custom entry."""

    name: str | None
    """The family's own name for a custom entry, e.g. "Holidays"; ``None`` otherwise."""

    def label(self) -> str:
        """The name a caller uses for this colour."""
        return self.name or self.system_name or self.hex


def parse_color_list(payload: object) -> tuple[PaletteColor, ...]:
    """Parse a ``colorlist`` response: a bare array of palette entries.

    Entries without a usable hex code are skipped. Live shape (2026-12-09): each
    entry has ``cc`` (hex), ``metaId`` (``color/<family>_-N``), ``sortingIndex``,
    ``rights``, and either ``colorSystem`` (a built-in colour) or ``name`` (a
    custom one).

    Raises:
        MalformedPayloadError: If the payload is not a list.
    """
    if not isinstance(payload, list):
        raise MalformedPayloadError()
    colors: list[PaletteColor] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        hex_raw = entry.get("cc")
        if not isinstance(hex_raw, str) or not _HEX_COLOR.fullmatch(hex_raw.strip()):
            continue
        system = entry.get("colorSystem")
        name = entry.get("name")
        colors.append(
            PaletteColor(
                hex=hex_raw.strip().upper(),
                system_name=system.strip() if isinstance(system, str) and system.strip() else None,
                name=name.strip() if isinstance(name, str) and name.strip() else None,
            )
        )
    return tuple(colors)


_HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def resolve_palette_color(palette: Sequence[PaletteColor], wanted: str) -> PaletteColor:
    """Find the palette entry a caller named, ignoring case and ``_``/space.

    ``wanted`` matches a custom name, a system name (``PEACH``, ``pale purple``)
    or a hex code. Only entries of the family's own palette are ever sent, so a
    colour the apps cannot show is never written.

    Raises:
        ValueError: If no entry, or more than one, matches.
    """
    key = _color_key(wanted)
    matches = [
        color
        for color in palette
        if key
        in {_color_key(v) for v in (color.hex, color.name, color.system_name) if v is not None}
    ]
    unique = {color.hex: color for color in matches}
    if len(unique) == 1:
        return next(iter(unique.values()))
    names = ", ".join(color.label() for color in palette)
    if not unique:
        raise ValueError(f"No colour named {wanted!r}. Available: {names}.")
    raise ValueError(f"More than one colour matches {wanted!r}. Available: {names}.")


def _color_key(value: str) -> str:
    return value.strip().casefold().replace("_", " ")


def _parse_reminders(reminder_list_raw: Any) -> tuple[EventReminder, ...] | None:
    """Parse ``reminderList`` verbatim, tolerating any malformed shape.

    Unlike the assignment fields, a malformed ``reminderList`` never fails the
    whole event: reminders are not needed for reads, so this returns ``None``
    instead of raising.

    Args:
        reminder_list_raw: The raw ``reminderList`` value, or ``None`` if absent.

    Returns:
        ``None`` if absent or malformed; ``()`` if present and empty; otherwise
        a tuple of ``EventReminder`` parsed from each entry's ``reminderType``,
        ``reminderUnit`` and ``reminderValue``.
    """
    if reminder_list_raw is None or not isinstance(reminder_list_raw, list):
        return None

    reminders: list[EventReminder] = []
    for entry in reminder_list_raw:
        if not isinstance(entry, dict):
            return None
        reminder_type = entry.get("reminderType")
        reminder_unit = entry.get("reminderUnit")
        reminder_value = entry.get("reminderValue")
        if not (
            isinstance(reminder_type, str)
            and isinstance(reminder_unit, str)
            and isinstance(reminder_value, str)
        ):
            return None
        reminders.append(
            EventReminder(type=reminder_type, unit=reminder_unit, value=reminder_value)
        )

    return tuple(reminders)


def _parse_span(raw_start: str, raw_end: str, all_day: bool) -> TimedSpan | AllDaySpan:
    """Parse start/end timestamps into a time span.

    For all-day events, extracts the date component without any timezone
    conversion. For timed events, parses as UTC instants.

    Args:
        raw_start: startDate string (format: YYYY-MM-DDTHH:MM:SS.sssZ)
        raw_end: endDate string (format: YYYY-MM-DDTHH:MM:SS.sssZ)
        all_day: Whether this is an all-day event.

    Returns:
        TimedSpan or AllDaySpan.

    Raises:
        ValueError: If timestamps cannot be parsed.
    """
    # Parse both as UTC datetimes
    try:
        start_dt = datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(raw_end.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"failed to parse timestamps: {e}") from e

    if all_day:
        # For all-day events, take the date component verbatim from the UTC
        # representation (no timezone conversion to the event's timezone).
        # The Z is a carrier, not a real instant.
        start_date = start_dt.date()
        end_date = end_dt.date()
        return AllDaySpan(start_date=start_date, end_date=end_date)
    else:
        # For timed events, the times are real UTC instants
        return TimedSpan(start=start_dt, end=end_dt)


def build_interval_fields(
    calendar_id: str,
    start: datetime,
    end: datetime,
) -> dict[str, str]:
    """Build query parameters for an evtlistinterval request.

    Constructs the interval boundary parameters in ISO 8601 format with
    explicit offset as required by FamilyWall.

    NOTE: The server ignores the calendarId parameter. It is sent here for
    contract fidelity only and does not act as an access boundary. No
    caller-supplied calendar ID may be treated as a filter.

    Args:
        calendar_id: Calendar ID to include in the request.
        start: Interval start (timezone-aware datetime).
        end: Interval end (timezone-aware datetime).

    Returns:
        A dict with keys: partnerScope, calendarId, a00from, a00to.
    """
    # Convert to ISO 8601 with explicit offset
    # isoformat() with timezoneinfo produces +HH:MM format
    start_iso = start.isoformat()
    end_iso = end.isoformat()

    return {
        "partnerScope": "Family",
        "calendarId": calendar_id,
        "a00from": start_iso,
        "a00to": end_iso,
    }


def _attendee_fields(to_all: bool, attendee_account_ids: Sequence[str]) -> dict[str, str]:
    """``isToAll`` plus one ``attendee.N.accountId`` per ID, as probe A1 verified."""
    if not attendee_account_ids:
        raise ValueError("attendee_account_ids must not be empty")
    fields = {"isToAll": "true" if to_all else "false"}
    for index, account_id in enumerate(attendee_account_ids):
        fields[f"attendee.{index}.accountId"] = account_id
    return fields


_NON_RECURRING = {
    "picture": "$empty",
    "private": "",
    "recurrency": "NONE",
    "recurrencyInterval": "1",
    "byDay": "",
    "byMonthDay": "",
    "recurrencyEndDate": "$empty",
}


def build_create_event_fields(
    *,
    title: str,
    start: datetime,
    end: datetime,
    timezone: str,
    to_all: bool,
    attendee_account_ids: Sequence[str],
    location: str | None = None,
    description: str | None = None,
    reminders: tuple[Reminder, ...] = DEFAULT_TIMED_REMINDERS,
) -> dict[str, str]:
    """Build form fields for an evtcreate request: one timed, non-recurring event.

    Evidence: the field set is source-derived from the reference client, whose
    hard-coded ``Europe/London`` timezone is replaced by the event's own zone.
    Attendees and the reminder are as verified by probe A1 (2026-09-25,
    ``docs/contracts/calendar.md#mutations``): everyone is ``isToAll=true``
    **plus** an ``attendee.N.accountId`` for every member (not ``isToAll=true``
    alone); named members are ``isToAll=false`` with ``attendee.0..N-1``, in
    the given order. ``reminders`` replaces the event's whole reminder list, and
    an empty tuple sends ``reminderList=$empty`` (live-verified 2026-09-29).
    ``color`` is omitted rather than invented.

    This function only ever receives resolved account IDs, never member
    names: name resolution happens one layer up, before any wire call.

    ``start`` and ``end`` must already be in ``timezone``. They are sent as local
    wall-clock times carrying that zone's own offset, so the same instant results
    whether the server honours the offset or reads the wall clock in
    ``timeZone``. The offset form is the one evtlistinterval accepts live.

    Args:
        title: Event title.
        start: Aware start datetime in ``timezone``.
        end: Aware exclusive end datetime in ``timezone``.
        timezone: IANA timezone name the event belongs to.
        to_all: Whether every family member is meant. When ``True``,
            ``attendee_account_ids`` must still list every member (the
            everyone encoding sends both).
        attendee_account_ids: FamilyWall account IDs to send, in order. Never
            empty, even for ``to_all=True``.
        location: Optional location.
        description: Optional description.
        reminders: The event's reminders; defaults to the web app's 30 minutes.

    Returns:
        The complete evtcreate form fields.

    Raises:
        ValueError: If a datetime is naive, or ``attendee_account_ids`` is empty.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("event start and end must be timezone-aware")

    fields: dict[str, str] = {
        "partnerScope": "Family",
        "text": title,
        "startDate": start.isoformat(timespec="seconds"),
        "endDate": end.isoformat(timespec="seconds"),
        "timeZone": timezone,
        "where": location or "",
        "description": description or "",
    }
    fields.update(_attendee_fields(to_all, attendee_account_ids))
    fields.update(_NON_RECURRING)
    fields.update(reminder_fields(reminders))
    return fields


def build_create_all_day_event_fields(
    *,
    title: str,
    start_date: date,
    end_date: date,
    timezone: str,
    to_all: bool,
    attendee_account_ids: Sequence[str],
    location: str | None = None,
    description: str | None = None,
    reminders: tuple[Reminder, ...] = (),
) -> dict[str, str]:
    """Build form fields for an evtcreate request: one all-day, non-recurring event.

    Uses the encoding the server returns for all-day events: ``allDay=true`` and
    offset-less midnight on the first day to 23:59:59 on the last, so
    ``end_date`` is inclusive (live-verified 2026-09-23). Attendees and
    reminders are encoded as for ``build_create_event_fields``.

    Raises:
        ValueError: If ``end_date`` is before ``start_date``, or
            ``attendee_account_ids`` is empty.
    """
    if end_date < start_date:
        raise ValueError("end_date must not be before start_date")

    start_wire, end_wire = all_day_wire_bounds(start_date, end_date)
    fields: dict[str, str] = {
        "partnerScope": "Family",
        "text": title,
        "allDay": "true",
        "startDate": start_wire,
        "endDate": end_wire,
        "timeZone": timezone,
        "where": location or "",
        "description": description or "",
    }
    fields.update(_attendee_fields(to_all, attendee_account_ids))
    fields.update(_NON_RECURRING)
    fields.update(reminder_fields(reminders))
    return fields


def build_update_attendees_fields(
    *,
    event_id: str,
    calendar_id: str,
    to_all: bool,
    attendee_account_ids: Sequence[str],
) -> dict[str, str]:
    """Build form fields for an evtupdate request that changes only attendees.

    Evidence: probe A1 (2026-09-25, ``docs/contracts/calendar.md#mutations``).
    A request carrying only ``partnerScope``, ``option=All``, ``calendarId``,
    ``metaId``, ``isToAll`` and ``attendee.N.accountId`` changed the attendees
    and left every other field (title, instants, zone, reminder, privacy,
    recurrence) unchanged; the attendee set is replaced, not merged. Nothing
    else is sent, and no other field is rebuilt from the event being updated.

    Everyone is ``isToAll=true`` **plus** an ``attendee.N.accountId`` for every
    member, matching ``build_create_event_fields``'s verified everyone
    encoding; named members are ``isToAll=false`` with ``attendee.0..N-1``, in
    the given order.

    This function only ever receives resolved account IDs, never member
    names: name resolution happens one layer up, before any wire call.

    Args:
        event_id: The occurrence ID to update, sent as ``metaId``.
        calendar_id: The event's calendar ID (e.g. ``"calendar/{family_id}"``).
        to_all: Whether every family member is meant. When ``True``,
            ``attendee_account_ids`` must still list every member (the
            everyone encoding sends both).
        attendee_account_ids: FamilyWall account IDs to send, in order. Never
            empty, even for ``to_all=True``.

    Returns:
        The complete evtupdate form fields: ``partnerScope``, ``option``,
        ``calendarId``, ``metaId``, ``isToAll`` and one
        ``attendee.N.accountId`` per ID, in that order.

    Raises:
        ValueError: If ``attendee_account_ids`` is empty.
    """
    fields: dict[str, str] = {
        "partnerScope": "Family",
        "option": "All",
        "calendarId": calendar_id,
        "metaId": event_id,
    }
    fields.update(_attendee_fields(to_all, attendee_account_ids))
    return fields


def parse_created_event_id(payload: object) -> str | None:
    """Extract the new event's occurrence ID from an evtcreate response.

    Evidence: ``source-only``. The reference client reads ``a00.r.r`` as an event
    object. A response without a usable ID yields ``None`` rather than an error,
    because the event may still have been created.

    Args:
        payload: The unwrapped evtcreate result.

    Returns:
        The ``eventId`` (or ``metaId``) string, or None if absent.
    """
    if not isinstance(payload, dict):
        return None
    for key in ("eventId", "metaId"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


# evtcreate and evtupdate read a time without an offset as UTC; the `timeZone`
# field does not shift it. Live evidence (2026-09-23): "2026-09-30T14:00:00" sent
# with timeZone=Europe/Berlin was stored as 2026-09-30T14:00:00.000Z. Updates
# therefore send timed instants as their UTC wall-clock.
_WALL_CLOCK = "%Y-%m-%dT%H:%M:%S"


def utc_wall_clock(moment: datetime) -> str:
    """Render an aware datetime as the offset-less UTC wall-clock evtupdate expects.

    Raises:
        ValueError: If `moment` is naive.
    """
    if moment.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return moment.astimezone(UTC).strftime(_WALL_CLOCK)


def all_day_wire_bounds(start_date: date, end_date: date) -> tuple[str, str]:
    """The midnight-to-23:59:59 bounds for an all-day span; `end_date` is inclusive."""
    return f"{start_date.isoformat()}T00:00:00", f"{end_date.isoformat()}T23:59:59"


EventOption = Literal["All", "OnlyOne"]
"""The evtupdate/evtdelete scopes this client sends. `OnlyAfter` is never sent."""


def build_delete_event_fields(event_id: str, option: EventOption = "All") -> dict[str, str]:
    """Build evtdelete fields.

    `option=All` on a series occurrence removes the whole series, so callers must
    establish that the target is a single event before sending it. `OnlyOne` on
    a series occurrence removes just that occurrence; its siblings then list its
    index in `recurrencyDeletedOccurence` (live evidence, 2026-10-10).

    Raises:
        ValueError: If `event_id` is not an event identifier.
    """
    if not event_id.startswith("event/"):
        raise ValueError("event_id must start with 'event/'")
    return {
        "partnerScope": "Family",
        "option": option,
        "eventId.0": event_id,
    }


# Keys a caller-supplied change may never set: they select the target and scope.
_UPDATE_ENVELOPE = frozenset({"partnerScope", "option", "metaId", "eventId"})


def build_update_event_fields(
    event_id: str, changes: dict[str, str], option: EventOption = "All"
) -> dict[str, str]:
    """Build evtupdate fields for a partial update of one event.

    evtupdate only changes the fields it is sent. Live evidence (2026-09-29): a
    title-only and then a times-only update left the reminder, location,
    description, sharing and privacy of a test event untouched. `option=All` is
    the only option the server offers for a single event; callers must confirm
    the event is single before sending it. `OnlyOne` on a series occurrence
    turns just that occurrence into its own event (a new eventId carrying
    `recurrencyExceptionOfId`), with the changes applied (live, 2026-10-10).

    Raises:
        ValueError: For a non-event id, no changes, or a change that names an
            envelope key.
    """
    if not event_id.startswith("event/"):
        raise ValueError("event_id must start with 'event/'")
    if not changes:
        raise ValueError("an update needs at least one change")
    if _UPDATE_ENVELOPE & changes.keys():
        raise ValueError("changes may not set the update envelope")
    return {"partnerScope": "Family", "option": option, "metaId": event_id, **changes}


def build_event_id_fields(event_id: str) -> dict[str, str]:
    """Fields for the single-event reads evtget, evtupdateoption and evtdeleteoption."""
    return {"partnerScope": "Family", "eventId": event_id}


def parse_single_event(payload: object) -> CalendarEvent:
    """Parse one event object, as evtget returns it.

    Raises:
        MalformedPayloadError: If the payload is not a well-formed event.
    """
    if not isinstance(payload, dict):
        raise MalformedPayloadError()
    try:
        return _parse_single_event(payload)
    except (KeyError, ValueError, TypeError) as exc:
        raise MalformedPayloadError() from exc


def parse_event_options(payload: object) -> tuple[str, ...]:
    """Parse the option list evtupdateoption / evtdeleteoption return.

    A single event yields ("All",); a series occurrence also offers "OnlyOne"
    and "OnlyAfter" (live evidence, 2026-09-29).

    Raises:
        MalformedPayloadError: If the payload is not a list of strings.
    """
    if not isinstance(payload, list) or not all(isinstance(o, str) for o in payload):
        raise MalformedPayloadError()
    return tuple(payload)


def reminder_fields(reminders: tuple[Reminder, ...]) -> dict[str, str]:
    """Encode reminders as the web app's serialiser flattens them.

    A reminder list sent to evtcreate or evtupdate replaces the event's whole
    list, and "$empty" clears it (live evidence, 2026-09-29).
    """
    if not reminders:
        return {"reminderList": "$empty"}
    fields: dict[str, str] = {}
    for index, reminder in enumerate(reminders):
        prefix = f"reminderList.{index}."
        fields[prefix + "reminderType"] = "SNOOZE"
        fields[prefix + "reminderUnit"] = reminder.unit
        fields[prefix + "reminderValue"] = str(reminder.value)
    return fields


def parse_default_reminder(payload: object) -> Reminder | None:
    """The member's default reminder from settingsgetperfamily, if it has one.

    The FamilyWall apps give a new timed event its creator's default reminder;
    this is that setting (defaultReminderUnit / defaultReminderValue).
    """
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    if not isinstance(payload, dict):
        return None
    value = payload.get("defaultReminderValue")
    if not isinstance(value, (str, int)):
        return None
    try:
        return Reminder.model_validate(
            {"unit": payload.get("defaultReminderUnit"), "value": int(value)}
        )
    except (TypeError, ValueError):
        return None
