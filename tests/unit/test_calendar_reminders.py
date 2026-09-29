"""Tests for reminders on created and updated calendar events."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from tests.unit.test_calendar_write_service import ScriptedTransport, wire_event

from familywall_mcp.errors import TransportError
from familywall_mcp.familywall.calendar import Reminder
from familywall_mcp.models import Principal
from familywall_mcp.services.calendar_writes import CalendarWriteService
from familywall_mcp.services.lists import WriteOutcome
from familywall_mcp.storage.memory import InMemoryReceiptRepository

BERLIN = ZoneInfo("Europe/Berlin")
DAY_1 = Reminder(unit="DAY", value=1)
SETTINGS = {
    "defaultReminderType": "SNOOZE",
    "defaultReminderUnit": "DAY",
    "defaultReminderValue": "1",
}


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


def sent(transport: ScriptedTransport, endpoint: str) -> dict[str, str]:
    return next(fields for name, fields in transport.calls if name == endpoint)


async def create(service: Any, principal: Any, receipts: Any, **kw: Any) -> Any:
    all_day = kw.pop("all_day", False)
    return await service.create_event(
        principal,
        title="Zahnarzt",
        start=date(2026, 10, 1) if all_day else datetime(2026, 10, 1, 14, 0, tzinfo=BERLIN),
        end=date(2026, 10, 1) if all_day else datetime(2026, 10, 1, 15, 0, tzinfo=BERLIN),
        all_day=all_day,
        timezone="Europe/Berlin",
        location=None,
        description=None,
        reminders=kw.pop("reminders", None),
        operation_id=kw.pop("operation_id", "op-1"),
        receipt_repository=receipts,
        family_id="family/1",
        calendar_id="calendar/1",
    )


class TestCreateReminders:
    async def test_timed_event_gets_the_members_own_default(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("settingsgetperfamily", SETTINGS)
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])

        result = await create(service, principal, receipts)

        assert result.reminders == (DAY_1,)
        fields = sent(transport, "evtcreate")
        assert fields["reminderList.0.reminderUnit"] == "DAY"
        assert fields["reminderList.0.reminderValue"] == "1"

    async def test_all_day_event_reminds_at_the_start_of_the_day(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9", all_day="true")])

        result = await create(service, principal, receipts, all_day=True)

        assert result.reminders == (Reminder(unit="MINUTE", value=0),)
        assert "settingsgetperfamily" not in transport.endpoints()

    async def test_unreadable_settings_create_without_a_reminder(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("settingsgetperfamily", TransportError())
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])

        result = await create(service, principal, receipts)

        assert result.outcome is WriteOutcome.CONFIRMED
        assert result.reminders == ()
        assert sent(transport, "evtcreate")["reminderList"] == "$empty"

    async def test_explicit_reminders_skip_the_settings(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])

        result = await create(
            service, principal, receipts, reminders=(Reminder(unit="HOUR", value=2),)
        )

        assert result.reminders == (Reminder(unit="HOUR", value=2),)
        assert "settingsgetperfamily" not in transport.endpoints()
        assert sent(transport, "evtcreate")["reminderList.0.reminderUnit"] == "HOUR"

    async def test_explicitly_no_reminders(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])

        result = await create(service, principal, receipts, reminders=())

        assert result.reminders == ()
        assert sent(transport, "evtcreate")["reminderList"] == "$empty"

    async def test_replay_contacts_nothing_not_even_settings(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("settingsgetperfamily", SETTINGS)
        transport.reply("evtcreate", {"eventId": "event/1_9"})
        transport.reply("evtlistinterval", [wire_event("event/1_9")])
        first = await create(service, principal, receipts)
        calls = len(transport.calls)

        again = await create(service, principal, receipts)

        assert len(transport.calls) == calls
        assert again.reminders == first.reminders


def with_reminders(raw: dict, *pairs: tuple[str, str]) -> dict:
    return {
        **raw,
        "reminderList": [
            {"reminderType": "SNOOZE", "reminderUnit": u, "reminderValue": v} for u, v in pairs
        ],
    }


async def update(service: Any, principal: Any, receipts: Any, **kw: Any) -> Any:
    return await service.update_event(
        principal,
        event_id="event/1_5",
        title=kw.pop("title", None),
        start=None,
        end=None,
        location=None,
        description=None,
        reminders=kw.pop("reminders", None),
        timezone="Europe/Berlin",
        operation_id="upd-1",
        receipt_repository=receipts,
        family_id="family/1",
        calendar_id="calendar/1",
    )


class TestUpdateReminders:
    async def test_setting_reminders_replaces_the_list(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        before = wire_event("event/1_5")
        transport.reply("evtget", before, with_reminders(before, ("DAY", "1")))
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", {})

        result = await update(service, principal, receipts, reminders=(DAY_1,))

        assert result.outcome is WriteOutcome.CONFIRMED
        assert sent(transport, "evtupdate") == {
            "partnerScope": "Family",
            "option": "All",
            "metaId": "event/1_5",
            "reminderList.0.reminderType": "SNOOZE",
            "reminderList.0.reminderUnit": "DAY",
            "reminderList.0.reminderValue": "1",
        }

    async def test_clearing_reminders(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        before = with_reminders(wire_event("event/1_5"), ("MINUTE", "30"))
        transport.reply("evtget", before, wire_event("event/1_5"))
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", {})

        result = await update(service, principal, receipts, reminders=())

        assert result.outcome is WriteOutcome.CONFIRMED
        assert sent(transport, "evtupdate")["reminderList"] == "$empty"

    async def test_unknown_when_readback_shows_other_reminders(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        before = wire_event("event/1_5")
        transport.reply("evtget", before, with_reminders(before, ("MINUTE", "30")))
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", {})

        result = await update(service, principal, receipts, reminders=(DAY_1,))

        assert result.outcome is WriteOutcome.UNKNOWN

    async def test_title_update_sends_no_reminder_fields(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        before = with_reminders(wire_event("event/1_5", text="Alt"), ("DAY", "1"))
        transport.reply("evtget", before, {**before, "text": "Neu"})
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", {})

        await update(service, principal, receipts, title="Neu")

        assert not any(k.startswith("reminderList") for k in sent(transport, "evtupdate"))
