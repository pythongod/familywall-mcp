"""Tests for calendar event creation and deletion."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from familywall_mcp.errors import FamilyWallError, TransportError
from familywall_mcp.models import Principal
from familywall_mcp.services.calendar_writes import CalendarWriteService
from familywall_mcp.services.lists import WriteOutcome
from familywall_mcp.storage.memory import InMemoryReceiptRepository

BERLIN = ZoneInfo("Europe/Berlin")
FAMILY = "family/1"
CALENDAR = "calendar/1"


def wire_event(
    event_id: str,
    *,
    text: str = "Termin",
    master_id: str | None = None,
    occurrence_index: str = "0",
    recurrency: str = "NONE",
    rrule: str | None = None,
    exception_of: str | None = None,
    start: str = "2026-09-25T12:00:00.000Z",
    end: str = "2026-09-25T13:00:00.000Z",
    all_day: str = "false",
) -> dict[str, Any]:
    """A wire-format event as evtlistinterval returns it."""
    event: dict[str, Any] = {
        "eventId": event_id,
        "eventMasterId": master_id or event_id,
        "occurenceIndex": occurrence_index,
        "text": text,
        "startDate": start,
        "endDate": end,
        "allDay": all_day,
        "recurrency": recurrency,
        "calendarId": CALENDAR,
    }
    if rrule is not None:
        event["rrule"] = rrule
    if exception_of is not None:
        event["recurrencyExceptionOfId"] = exception_of
    return event


class ScriptedTransport:
    """Records calls; replies from a per-endpoint queue (the last reply repeats)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.replies: dict[str, list[object]] = {}

    def reply(self, endpoint: str, *responses: object) -> None:
        self.replies[endpoint] = list(responses)

    async def call(self, endpoint: str, fields: dict[str, str]) -> object:
        self.calls.append((endpoint, dict(fields)))
        queue = self.replies.get(endpoint)
        if not queue:
            raise AssertionError(f"Unexpected call: {endpoint} {fields}")
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(response, Exception):
            raise response
        return response

    def endpoints(self) -> list[str]:
        return [endpoint for endpoint, _ in self.calls]


@pytest.fixture
def transport() -> ScriptedTransport:
    return ScriptedTransport()


@pytest.fixture
def service(transport: ScriptedTransport) -> CalendarWriteService:
    return CalendarWriteService(transport)


@pytest.fixture
def receipts() -> InMemoryReceiptRepository:
    return InMemoryReceiptRepository()


@pytest.fixture
def principal() -> Principal:
    return Principal(subject="jack")


async def create_timed(
    service: CalendarWriteService,
    principal: Principal,
    receipts: InMemoryReceiptRepository,
    *,
    operation_id: str = "op-1",
    title: str = "Zahnarzt",
    start: datetime | None = None,
    end: datetime | None = None,
) -> Any:
    return await service.create_event(
        principal,
        title=title,
        start=start or datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
        end=end or datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
        all_day=False,
        timezone="Europe/Berlin",
        location=None,
        description=None,
        reminders=(),  # default resolution is covered in test_calendar_reminders.py
        operation_id=operation_id,
        receipt_repository=receipts,
        family_id=FAMILY,
        calendar_id=CALENDAR,
    )


class TestCreateEvent:
    async def test_confirmed_when_readback_finds_event(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9", text="Zahnarzt")])

        result = await create_timed(service, principal, receipts)

        assert result.outcome is WriteOutcome.CONFIRMED
        assert result.event_id == "event/1_9"
        assert transport.endpoints() == ["evtcreate", "evtlistinterval"]
        sent = transport.calls[0][1]
        assert sent["startDate"] == "2026-09-25T12:00:00"
        assert sent["timeZone"] == "Europe/Berlin"
        assert sent["recurrency"] == "NONE"

    async def test_acknowledged_when_readback_misses_event(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [])

        result = await create_timed(service, principal, receipts)

        assert result.outcome is WriteOutcome.ACKNOWLEDGED
        assert result.event_id == "event/1_9"

    async def test_acknowledged_when_readback_itself_fails(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        """The create went through; a failed confirmation must not claim otherwise."""
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", TransportError())

        result = await create_timed(service, principal, receipts)

        assert result.outcome is WriteOutcome.ACKNOWLEDGED
        assert result.event_id == "event/1_9"

    async def test_unknown_on_transport_error_and_never_retried(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", TransportError())

        result = await create_timed(service, principal, receipts)

        assert result.outcome is WriteOutcome.UNKNOWN
        assert result.event_id is None
        assert transport.endpoints() == ["evtcreate"]

    async def test_unknown_when_response_has_no_event_id(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", "true")

        result = await create_timed(service, principal, receipts)

        assert result.outcome is WriteOutcome.UNKNOWN
        assert transport.endpoints() == ["evtcreate"]

    async def test_replay_with_same_key_sends_nothing(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        """A retried create must not produce a second event."""
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])
        first = await create_timed(service, principal, receipts)
        calls_after_first = len(transport.calls)

        second = await create_timed(service, principal, receipts)

        assert len(transport.calls) == calls_after_first
        assert second.outcome is first.outcome
        assert second.event_id == "event/1_9"

    async def test_replay_after_unknown_stays_unknown_without_resending(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", TransportError())
        await create_timed(service, principal, receipts)

        again = await create_timed(service, principal, receipts)

        assert again.outcome is WriteOutcome.UNKNOWN
        assert transport.endpoints() == ["evtcreate"]

    async def test_same_key_different_content_conflicts(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])
        await create_timed(service, principal, receipts)

        with pytest.raises(FamilyWallError) as exc:
            await create_timed(service, principal, receipts, title="Anderer Termin")
        assert exc.value.info.code == "operation_id_conflict"

    async def test_end_before_start_is_refused_with_zero_calls(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        with pytest.raises(FamilyWallError) as exc:
            await create_timed(
                service,
                principal,
                receipts,
                start=datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
                end=datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
            )
        assert exc.value.info.code == "invalid_event"
        assert transport.calls == []

    async def test_blank_title_is_refused_with_zero_calls(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        with pytest.raises(FamilyWallError) as exc:
            await create_timed(service, principal, receipts, title="   ")
        assert exc.value.info.code == "invalid_event"
        assert transport.calls == []

    async def test_all_day_event(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_7"})
        transport.reply(
            "evtlistinterval",
            [
                wire_event(
                    "event/1_7",
                    all_day="true",
                    start="2026-10-01T00:00:00.000Z",
                    end="2026-10-03T23:59:59.000Z",
                )
            ],
        )

        result = await service.create_event(
            principal,
            title="Urlaub",
            start=date(2026, 10, 1),
            end=date(2026, 10, 3),
            all_day=True,
            timezone="Europe/Berlin",
            location=None,
            description=None,
            operation_id="op-allday",
            receipt_repository=receipts,
            family_id=FAMILY,
            calendar_id=CALENDAR,
        )

        assert result.outcome is WriteOutcome.CONFIRMED
        sent = transport.calls[0][1]
        assert sent["allDay"] == "true"
        assert sent["startDate"] == "2026-10-01T00:00:00"
        assert sent["endDate"] == "2026-10-03T23:59:59"


async def delete(
    service: CalendarWriteService,
    principal: Principal,
    receipts: InMemoryReceiptRepository,
    event_id: str,
    *,
    operation_id: str = "del-1",
) -> Any:
    return await service.delete_event(
        principal,
        event_id=event_id,
        on_date=date(2026, 9, 25),
        timezone="Europe/Berlin",
        operation_id=operation_id,
        receipt_repository=receipts,
        family_id=FAMILY,
        calendar_id=CALENDAR,
    )


class TestDeleteEvent:
    async def test_single_event_is_deleted_and_confirmed(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_5")], [])
        transport.reply("evtdelete", "true")
        transport.reply("evtdeleteoption", ["All"])

        result = await delete(service, principal, receipts, "event/1_5")

        assert result.outcome is WriteOutcome.CONFIRMED
        assert transport.endpoints() == [
            "evtlistinterval",
            "evtdeleteoption",
            "evtdelete",
            "evtlistinterval",
        ]
        assert transport.calls[1][1] == {"partnerScope": "Family", "eventId": "event/1_5"}
        assert transport.calls[2][1] == {
            "partnerScope": "Family",
            "option": "All",
            "eventId.0": "event/1_5",
        }

    async def test_lookup_covers_the_whole_local_day(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_5")], [])
        transport.reply("evtdelete", "true")
        transport.reply("evtdeleteoption", ["All"])

        await delete(service, principal, receipts, "event/1_5")

        lookup = transport.calls[0][1]
        assert lookup["a00from"] == "2026-09-25T00:00:00+02:00"
        assert lookup["a00to"] == "2026-09-26T00:00:00+02:00"

    async def test_recurring_occurrence_is_refused_before_any_delete(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        """option=All would take the whole series, so a series is never deleted."""
        transport.reply(
            "evtlistinterval",
            [
                wire_event(
                    "event/1_8_46",
                    master_id="event/1_8",
                    occurrence_index="46",
                    recurrency="WEEKLY",
                    rrule="FREQ=WEEKLY;INTERVAL=1;BYDAY=SA",
                )
            ],
        )

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, "event/1_8_46")

        assert exc.value.info.code == "recurring_event_delete_unsupported"
        assert "evtdelete" not in transport.endpoints()

    async def test_first_occurrence_of_series_is_refused(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        """Occurrence 0 shares its id with the master; recurrence must still be detected."""
        transport.reply(
            "evtlistinterval",
            [wire_event("event/1_8", recurrency="WEEKLY", rrule="FREQ=WEEKLY")],
        )

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, "event/1_8")

        assert exc.value.info.code == "recurring_event_delete_unsupported"
        assert "evtdelete" not in transport.endpoints()

    async def test_series_exception_is_refused(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply(
            "evtlistinterval",
            [wire_event("event/1_3", exception_of="event/1_8")],
        )

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, "event/1_3")

        assert exc.value.info.code == "recurring_event_delete_unsupported"
        assert "evtdelete" not in transport.endpoints()

    async def test_event_not_on_that_day_is_refused(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_other")])

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, "event/1_5")

        assert exc.value.info.code == "event_not_found"
        assert "evtdelete" not in transport.endpoints()

    async def test_malformed_id_is_refused_with_zero_calls(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, "task/1_5")

        assert exc.value.info.code == "invalid_event"
        assert transport.calls == []

    async def test_unknown_when_event_still_present_after_delete(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        """A delete that did not take effect is never reported as confirmed."""
        transport.reply("evtlistinterval", [wire_event("event/1_5")])
        transport.reply("evtdelete", "false")
        transport.reply("evtdeleteoption", ["All"])

        result = await delete(service, principal, receipts, "event/1_5")

        assert result.outcome is WriteOutcome.UNKNOWN

    async def test_unknown_on_transport_error(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_5")])
        transport.reply("evtdelete", TransportError())
        transport.reply("evtdeleteoption", ["All"])

        result = await delete(service, principal, receipts, "event/1_5")

        assert result.outcome is WriteOutcome.UNKNOWN
        assert transport.endpoints() == ["evtlistinterval", "evtdeleteoption", "evtdelete"]

    async def test_replay_with_same_key_sends_nothing(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_5")], [])
        transport.reply("evtdelete", "true")
        transport.reply("evtdeleteoption", ["All"])
        await delete(service, principal, receipts, "event/1_5")
        calls_after_first = len(transport.calls)

        again = await delete(service, principal, receipts, "event/1_5")

        assert again.outcome is WriteOutcome.CONFIRMED
        assert len(transport.calls) == calls_after_first


class TestDeleteServerOptionCheck:
    """The server's own option list is a second, independent single-event check."""

    async def test_event_the_server_calls_a_series_is_refused(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_5")])
        transport.reply("evtdeleteoption", ["All", "OnlyAfter", "OnlyOne"])

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, "event/1_5")

        assert exc.value.info.code == "recurring_event_delete_unsupported"
        assert "evtdelete" not in transport.endpoints()

    async def test_client_detected_series_is_refused_without_asking_the_server(
        self,
        service: CalendarWriteService,
        transport: ScriptedTransport,
        principal: Principal,
        receipts: InMemoryReceiptRepository,
    ) -> None:
        transport.reply(
            "evtlistinterval",
            [wire_event("event/1_8", recurrency="WEEKLY", rrule="FREQ=WEEKLY")],
        )

        with pytest.raises(FamilyWallError):
            await delete(service, principal, receipts, "event/1_8")

        assert transport.endpoints() == ["evtlistinterval"]
