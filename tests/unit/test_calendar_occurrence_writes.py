"""Tests for deleting and updating a single occurrence of a recurring series."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from tests.unit.test_calendar_write_service import CALENDAR, FAMILY, ScriptedTransport, wire_event

from familywall_mcp.errors import FamilyWallError
from familywall_mcp.models import Principal
from familywall_mcp.services.calendar_writes import CalendarWriteService
from familywall_mcp.services.lists import WriteOutcome
from familywall_mcp.storage.memory import InMemoryReceiptRepository

OCCURRENCE = "event/1_8_2"
SERIES_OPTIONS = ["All", "OnlyAfter", "OnlyOne"]


def occurrence(**overrides: Any) -> dict[str, Any]:
    raw = wire_event(
        OCCURRENCE,
        text="Training",
        master_id="event/1_8",
        occurrence_index="2",
        recurrency="WEEKLY",
        rrule="FREQ=WEEKLY;INTERVAL=1;BYDAY=FR",
    )
    raw.update(overrides)
    return raw


def exception_event(**overrides: Any) -> dict[str, Any]:
    """How an occurrence reads back after an OnlyOne update: its own event."""
    raw = wire_event("event/1_9", text="Training", exception_of="event/1_8")
    raw.update(overrides)
    return raw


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
    return Principal(subject="test-subject")


async def delete(service: Any, principal: Any, receipts: Any, **kw: Any) -> Any:
    return await service.delete_event(
        principal,
        event_id=kw.pop("event_id", OCCURRENCE),
        on_date=date(2026, 9, 25),
        timezone="Europe/Berlin",
        operation_id=kw.pop("operation_id", "del-1"),
        receipt_repository=receipts,
        family_id=FAMILY,
        calendar_id=CALENDAR,
        only_this_occurrence=kw.pop("only_this_occurrence", True),
    )


async def update(service: Any, principal: Any, receipts: Any, **kw: Any) -> Any:
    return await service.update_event(
        principal,
        event_id=kw.pop("event_id", OCCURRENCE),
        title=kw.pop("title", None),
        start=None,
        end=None,
        location=kw.pop("location", None),
        description=None,
        timezone="Europe/Berlin",
        operation_id=kw.pop("operation_id", "upd-1"),
        receipt_repository=receipts,
        family_id=FAMILY,
        calendar_id=CALENDAR,
        only_this_occurrence=kw.pop("only_this_occurrence", True),
    )


def sent(transport: ScriptedTransport, endpoint: str) -> dict[str, str]:
    return next(fields for name, fields in transport.calls if name == endpoint)


class TestDeleteOccurrence:
    async def test_only_this_occurrence_is_deleted_with_only_one(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtlistinterval", [occurrence()], [])
        transport.reply("evtdeleteoption", SERIES_OPTIONS)
        transport.reply("evtdelete", "true")

        result = await delete(service, principal, receipts)

        assert result.outcome is WriteOutcome.CONFIRMED
        assert sent(transport, "evtdelete") == {
            "partnerScope": "Family",
            "option": "OnlyOne",
            "eventId.0": OCCURRENCE,
        }

    async def test_occurrence_still_refused_without_the_flag(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtlistinterval", [occurrence()])

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, only_this_occurrence=False)

        assert exc.value.info.code == "recurring_event_delete_unsupported"
        assert "only_this_occurrence" in exc.value.info.recovery
        assert transport.endpoints() == ["evtlistinterval"]

    async def test_refused_when_the_server_does_not_offer_only_one(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtlistinterval", [occurrence()])
        transport.reply("evtdeleteoption", ["All"])

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts)

        assert exc.value.info.code == "recurring_event_delete_unsupported"
        assert "evtdelete" not in transport.endpoints()

    async def test_series_exception_is_refused_even_with_the_flag(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtlistinterval", [exception_event(eventId=OCCURRENCE)])

        with pytest.raises(FamilyWallError):
            await delete(service, principal, receipts)

        assert "evtdelete" not in transport.endpoints()

    async def test_single_event_with_the_flag_is_deleted_as_a_single_event(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtlistinterval", [wire_event("event/1_5")], [])
        transport.reply("evtdeleteoption", ["All"])
        transport.reply("evtdelete", "true")

        result = await delete(service, principal, receipts, event_id="event/1_5")

        assert result.outcome is WriteOutcome.CONFIRMED
        assert sent(transport, "evtdelete")["option"] == "All"

    async def test_flag_is_part_of_the_idempotency_key(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtlistinterval", [occurrence()], [])
        transport.reply("evtdeleteoption", SERIES_OPTIONS)
        transport.reply("evtdelete", "true")
        await delete(service, principal, receipts)

        with pytest.raises(FamilyWallError) as exc:
            await delete(service, principal, receipts, only_this_occurrence=False)

        assert exc.value.info.code == "operation_id_conflict"


class TestUpdateOccurrence:
    async def test_only_this_occurrence_follows_it_to_its_new_id(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        changed = exception_event(text="Training (verlegt)")
        transport.reply("evtget", occurrence(), changed)
        transport.reply("evtupdateoption", ["All", "OnlyOne"])
        transport.reply("evtupdate", changed)

        result = await update(service, principal, receipts, title="Training (verlegt)")

        assert result.outcome is WriteOutcome.CONFIRMED
        assert result.event_id == "event/1_9"
        assert sent(transport, "evtupdate") == {
            "partnerScope": "Family",
            "option": "OnlyOne",
            "metaId": OCCURRENCE,
            "text": "Training (verlegt)",
        }
        # The confirming re-read targets the new event, not the old occurrence.
        assert transport.calls[-1] == ("evtget", {"partnerScope": "Family", "eventId": "event/1_9"})

    async def test_occurrence_update_still_refused_without_the_flag(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtget", occurrence())

        with pytest.raises(FamilyWallError) as exc:
            await update(service, principal, receipts, title="X", only_this_occurrence=False)

        assert exc.value.info.code == "recurring_event_update_unsupported"
        assert "evtupdate" not in transport.endpoints()

    async def test_unparseable_update_response_is_acknowledged(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtget", occurrence())
        transport.reply("evtupdateoption", ["All", "OnlyOne"])
        transport.reply("evtupdate", "true")

        result = await update(service, principal, receipts, title="X")

        assert result.outcome is WriteOutcome.ACKNOWLEDGED
        assert transport.endpoints().count("evtget") == 1
