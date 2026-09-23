"""Single-event calendar writes: create and delete.

Scope is deliberately narrow. Only single, non-recurring events are created or
deleted. The only delete the protocol is known to offer (`evtdelete` with
`option=All`) plausibly removes a whole series, so recurring events and series
exceptions are refused before any delete request is sent.

Both operations follow the list mutations' receipt discipline: a receipt is
written before the request leaves the process, an uncertain outcome is recorded
as UNKNOWN and never retried, and replaying an operation ID returns the stored
outcome without contacting FamilyWall again.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from familywall_mcp.errors import (
    ErrorInfo,
    FamilyWallError,
    InvalidEnvelopeError,
    MalformedPayloadError,
    RateLimitedError,
    TransportError,
)
from familywall_mcp.familywall.calendar import (
    CalendarEvent,
    build_all_day_event_fields,
    build_delete_event_fields,
    build_interval_fields,
    build_timed_event_fields,
    parse_created_event_id,
    parse_events,
)
from familywall_mcp.interfaces import ReceiptRepository
from familywall_mcp.models import DomainModel, OperationReceipt, Principal
from familywall_mcp.services.calendar import CalendarTransport
from familywall_mcp.services.lists import WriteOutcome

MAX_TITLE_LENGTH = 500
MAX_EVENT_DAYS = 366
RECEIPT_TTL = timedelta(hours=24)

# The request left the process but its effect is unknowable from here.
_UNCERTAIN_ERRORS = (TransportError, RateLimitedError, InvalidEnvelopeError, MalformedPayloadError)


class EventWriteResult(DomainModel):
    """Outcome of an event create or delete."""

    outcome: WriteOutcome
    event_id: str | None = None


def _invalid(message: str) -> FamilyWallError:
    return FamilyWallError(
        ErrorInfo(
            code="invalid_event",
            message=message,
            recovery="Correct the event details and try again.",
        )
    )


def _payload_hash(fields: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _zone(timezone: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise _invalid("The timezone is not a known IANA zone.") from exc


def _local_day(on_date: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The half-open local-midnight window covering one calendar day."""
    start = datetime.combine(on_date, time(0), tzinfo=zone)
    end = datetime.combine(on_date + timedelta(days=1), time(0), tzinfo=zone)
    return start, end


class CalendarWriteService:
    """Creates and deletes single calendar events."""

    def __init__(self, transport: CalendarTransport) -> None:
        self.transport = transport

    async def create_event(
        self,
        principal: Principal,
        *,
        title: str,
        start: datetime | date,
        end: datetime | date,
        all_day: bool,
        timezone: str,
        location: str | None,
        description: str | None,
        operation_id: str,
        receipt_repository: ReceiptRepository,
        family_id: str,
        calendar_id: str,
    ) -> EventWriteResult:
        """Create one non-recurring event, then read it back.

        Args:
            principal: The authenticated subject.
            title: Event title; surrounding whitespace is removed.
            start: Timezone-aware datetime, or a date when `all_day`.
            end: Timezone-aware datetime, or an inclusive date when `all_day`.
            all_day: Whether this is an all-day event.
            timezone: The member's IANA timezone.
            location: Optional location.
            description: Optional description.
            operation_id: Caller-supplied idempotency key.
            receipt_repository: Receipt store for idempotency.
            family_id: Family scope for the receipt.
            calendar_id: The family calendar, used for the readback.

        Returns:
            CONFIRMED when the readback shows the new event, ACKNOWLEDGED when the
            server accepted it but the readback could not show it, UNKNOWN when
            the outcome cannot be determined.

        Raises:
            FamilyWallError: `invalid_event` for bad input (zero requests sent),
                or `operation_id_conflict` when the key was used for other content.
        """
        if not operation_id or not operation_id.strip():
            raise ValueError("operation_id must not be empty")

        title = title.strip()
        if not title:
            raise _invalid("The event needs a title.")
        if len(title) > MAX_TITLE_LENGTH:
            raise _invalid(f"The title is longer than {MAX_TITLE_LENGTH} characters.")
        zone = _zone(timezone)

        if all_day:
            if isinstance(start, datetime) or isinstance(end, datetime):
                raise _invalid("An all-day event takes dates, not times.")
            if end < start:
                raise _invalid("The event ends before it starts.")
            if (end - start).days >= MAX_EVENT_DAYS:
                raise _invalid(f"The event is longer than {MAX_EVENT_DAYS} days.")
            fields = build_all_day_event_fields(
                title=title,
                start_date=start,
                end_date=end,
                timezone=timezone,
                location=location or "",
                description=description or "",
            )
            window = _local_day(start, zone)
        else:
            if not isinstance(start, datetime) or not isinstance(end, datetime):
                raise _invalid("A timed event takes a start and end time.")
            if start.tzinfo is None or end.tzinfo is None:
                raise _invalid("Event times must carry a timezone.")
            if end <= start:
                raise _invalid("The event ends before it starts.")
            if end - start >= timedelta(days=MAX_EVENT_DAYS):
                raise _invalid(f"The event is longer than {MAX_EVENT_DAYS} days.")
            fields = build_timed_event_fields(
                title=title,
                start=start,
                end=end,
                timezone=timezone,
                location=location or "",
                description=description or "",
            )
            # Overlap-based interval: any window inside the event returns it.
            window = (start, start + timedelta(minutes=1))

        payload_hash = _payload_hash(fields)
        replayed = await self._replay(principal, operation_id, payload_hash, receipt_repository)
        if replayed is not None:
            return replayed

        await self._record(
            receipt_repository,
            principal,
            family_id,
            calendar_id,
            operation_id,
            payload_hash,
            "pending",
        )

        try:
            response = await self.transport.call("evtcreate", fields)
            event_id = parse_created_event_id(response)
        except _UNCERTAIN_ERRORS:
            await self._record(
                receipt_repository,
                principal,
                family_id,
                calendar_id,
                operation_id,
                payload_hash,
                "unknown",
            )
            return EventWriteResult(outcome=WriteOutcome.UNKNOWN)

        present = await self._is_present(event_id, calendar_id, window)
        outcome = WriteOutcome.CONFIRMED if present else WriteOutcome.ACKNOWLEDGED
        result = EventWriteResult(outcome=outcome, event_id=event_id)
        await self._record(
            receipt_repository,
            principal,
            family_id,
            calendar_id,
            operation_id,
            payload_hash,
            "succeeded",
            result,
        )
        return result

    async def delete_event(
        self,
        principal: Principal,
        *,
        event_id: str,
        on_date: date,
        timezone: str,
        operation_id: str,
        receipt_repository: ReceiptRepository,
        family_id: str,
        calendar_id: str,
    ) -> EventWriteResult:
        """Delete one single, non-recurring event found on `on_date`.

        The event is looked up on that local day first. It must exist there and
        must be neither part of a series nor a series exception, or nothing is
        sent. The day is re-read afterwards to confirm the event is gone.

        Returns:
            CONFIRMED when the readback no longer shows the event, ACKNOWLEDGED
            when the readback failed, UNKNOWN when the server did not confirm the
            delete or the event is still present.

        Raises:
            FamilyWallError: `invalid_event`, `event_not_found`,
                `recurring_event_delete_unsupported` (all with no delete sent), or
                `operation_id_conflict`.
        """
        if not operation_id or not operation_id.strip():
            raise ValueError("operation_id must not be empty")

        try:
            fields = build_delete_event_fields(event_id)
        except ValueError as exc:
            raise _invalid("That is not an event identifier.") from exc
        zone = _zone(timezone)
        window = _local_day(on_date, zone)

        payload_hash = _payload_hash(fields)
        replayed = await self._replay(principal, operation_id, payload_hash, receipt_repository)
        if replayed is not None:
            return replayed

        target = await self._find(event_id, calendar_id, window)
        if target is None:
            raise FamilyWallError(
                ErrorInfo(
                    code="event_not_found",
                    message="No event with that identifier is on that day.",
                    recovery="Check the event and its date with get_week_overview.",
                )
            )
        if (
            target.is_recurring
            or target.is_series_exception
            or (target.series_id != target.occurrence_id)
        ):
            raise FamilyWallError(
                ErrorInfo(
                    code="recurring_event_delete_unsupported",
                    message=(
                        "This event belongs to a recurring series. Deleting it here "
                        "could remove the whole series, so it was not deleted."
                    ),
                    recovery="Delete this occurrence in the FamilyWall app.",
                )
            )

        await self._record(
            receipt_repository,
            principal,
            family_id,
            calendar_id,
            operation_id,
            payload_hash,
            "pending",
        )

        try:
            response = await self.transport.call("evtdelete", fields)
        except _UNCERTAIN_ERRORS:
            await self._record(
                receipt_repository,
                principal,
                family_id,
                calendar_id,
                operation_id,
                payload_hash,
                "unknown",
            )
            return EventWriteResult(outcome=WriteOutcome.UNKNOWN, event_id=event_id)

        if response not in ("true", True):
            outcome = WriteOutcome.UNKNOWN
        else:
            try:
                still_there = await self._find(event_id, calendar_id, window) is not None
            except FamilyWallError:
                outcome = WriteOutcome.ACKNOWLEDGED
            else:
                outcome = WriteOutcome.UNKNOWN if still_there else WriteOutcome.CONFIRMED

        result = EventWriteResult(outcome=outcome, event_id=event_id)
        status = "unknown" if outcome is WriteOutcome.UNKNOWN else "succeeded"
        await self._record(
            receipt_repository,
            principal,
            family_id,
            calendar_id,
            operation_id,
            payload_hash,
            status,
            result,
        )
        return result

    async def _replay(
        self,
        principal: Principal,
        operation_id: str,
        payload_hash: str,
        receipt_repository: ReceiptRepository,
    ) -> EventWriteResult | None:
        """Return the stored outcome for a known operation ID, or None if new."""
        receipt = await receipt_repository.get(principal, operation_id)
        if receipt is None:
            return None
        if receipt.payload_hash != payload_hash:
            raise FamilyWallError(
                ErrorInfo(
                    code="operation_id_conflict",
                    message="An operation with this ID already exists with different content.",
                    recovery="Use a different operation ID for this request.",
                )
            )
        if receipt.upstream_id:
            try:
                return EventWriteResult.model_validate_json(receipt.upstream_id)
            except ValueError:
                pass
        # A pending receipt means a process died mid-request; an unknown one
        # means the request's effect was never established. Neither is success.
        return EventWriteResult(outcome=WriteOutcome.UNKNOWN)

    async def _record(
        self,
        receipt_repository: ReceiptRepository,
        principal: Principal,
        family_id: str,
        calendar_id: str,
        operation_id: str,
        payload_hash: str,
        status: str,
        result: EventWriteResult | None = None,
    ) -> None:
        await receipt_repository.put(
            OperationReceipt(
                subject=principal.subject,
                family_id=family_id,
                list_id=calendar_id,
                operation_id=operation_id,
                payload_hash=payload_hash,
                status=status,  # type: ignore[arg-type]
                upstream_id=result.model_dump_json() if result is not None else None,
                expires_at=datetime.now(UTC) + RECEIPT_TTL,
            )
        )

    async def _find(
        self,
        event_id: str,
        calendar_id: str,
        window: tuple[datetime, datetime],
    ) -> CalendarEvent | None:
        fields = build_interval_fields(calendar_id, *window)
        parsed = parse_events(await self.transport.call("evtlistinterval", fields))
        for event in parsed.events:
            if event.occurrence_id == event_id:
                return event
        return None

    async def _is_present(
        self,
        event_id: str,
        calendar_id: str,
        window: tuple[datetime, datetime],
    ) -> bool:
        """Readback after a create. A failed readback is not evidence of absence."""
        try:
            return await self._find(event_id, calendar_id, window) is not None
        except FamilyWallError:
            return False
