"""Tests for calendar write wire builders (evtcreate / evtdelete)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from familywall_mcp.errors import MalformedPayloadError
from familywall_mcp.familywall.calendar import (
    build_all_day_event_fields,
    build_delete_event_fields,
    build_timed_event_fields,
    parse_created_event_id,
)

BERLIN = ZoneInfo("Europe/Berlin")


class TestBuildTimedEventFields:
    """Timed events are sent as UTC wall-clock time.

    Live evidence (2026-09-23): evtcreate stored startDate "2026-09-30T14:00:00"
    sent with timeZone=Europe/Berlin as 14:00Z, so a time without an offset is
    read as UTC and the timeZone field does not shift it.
    """

    def test_sends_the_utc_instant(self) -> None:
        fields = build_timed_event_fields(
            title="Zahnarzt",
            start=datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
            end=datetime(2026, 9, 25, 15, 30, tzinfo=BERLIN),
            timezone="Europe/Berlin",
        )
        assert fields["text"] == "Zahnarzt"
        assert fields["startDate"] == "2026-09-25T12:00:00"
        assert fields["endDate"] == "2026-09-25T13:30:00"
        assert fields["timeZone"] == "Europe/Berlin"
        assert fields["allDay"] == "false"

    def test_winter_time_uses_the_winter_offset(self) -> None:
        """CET is UTC+1, so the conversion follows the date, not a fixed offset."""
        fields = build_timed_event_fields(
            title="X",
            start=datetime(2026, 12, 3, 9, 0, tzinfo=BERLIN),
            end=datetime(2026, 12, 3, 10, 0, tzinfo=BERLIN),
            timezone="Europe/Berlin",
        )
        assert fields["startDate"] == "2026-12-03T08:00:00"
        assert fields["endDate"] == "2026-12-03T09:00:00"

    def test_utc_input_is_sent_unchanged(self) -> None:
        fields = build_timed_event_fields(
            title="Call",
            start=datetime(2026, 9, 25, 12, 0, tzinfo=UTC),
            end=datetime(2026, 9, 25, 13, 0, tzinfo=UTC),
            timezone="Europe/Berlin",
        )
        assert fields["startDate"] == "2026-09-25T12:00:00"
        assert fields["endDate"] == "2026-09-25T13:00:00"

    def test_is_single_shared_non_recurring_event(self) -> None:
        """Defaults: shared with the whole family, never recurring."""
        fields = build_timed_event_fields(
            title="X",
            start=datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
            end=datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
            timezone="Europe/Berlin",
        )
        assert fields["partnerScope"] == "Family"
        assert fields["isToAll"] == "true"
        assert fields["recurrency"] == "NONE"
        assert fields["recurrencyEndDate"] == "$empty"
        assert fields["byDay"] == ""
        assert fields["byMonthDay"] == ""

    def test_location_and_description_default_to_empty(self) -> None:
        fields = build_timed_event_fields(
            title="X",
            start=datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
            end=datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
            timezone="Europe/Berlin",
        )
        assert fields["where"] == ""
        assert fields["description"] == ""

    def test_location_and_description_pass_through(self) -> None:
        fields = build_timed_event_fields(
            title="X",
            start=datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
            end=datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
            timezone="Europe/Berlin",
            location="Praxis Dr. M",
            description="Kontrolle",
        )
        assert fields["where"] == "Praxis Dr. M"
        assert fields["description"] == "Kontrolle"

    def test_rejects_naive_datetimes(self) -> None:
        """A naive datetime has no defined instant, so it is never guessed at."""
        with pytest.raises(ValueError):
            build_timed_event_fields(
                title="X",
                start=datetime(2026, 9, 25, 14, 0),
                end=datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
                timezone="Europe/Berlin",
            )


class TestBuildAllDayEventFields:
    """All-day events use the midnight-to-23:59:59 encoding the server returns."""

    def test_single_day(self) -> None:
        fields = build_all_day_event_fields(
            title="Kita geschlossen",
            start_date=date(2026, 9, 25),
            end_date=date(2026, 9, 25),
            timezone="Europe/Berlin",
        )
        assert fields["allDay"] == "true"
        assert fields["startDate"] == "2026-09-25T00:00:00"
        assert fields["endDate"] == "2026-09-25T23:59:59"
        assert fields["recurrency"] == "NONE"
        assert fields["isToAll"] == "true"

    def test_multi_day_end_is_inclusive(self) -> None:
        fields = build_all_day_event_fields(
            title="Urlaub",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 3),
            timezone="Europe/Berlin",
        )
        assert fields["startDate"] == "2026-10-01T00:00:00"
        assert fields["endDate"] == "2026-10-03T23:59:59"


class TestBuildDeleteEventFields:
    def test_fields(self) -> None:
        assert build_delete_event_fields("event/1_2") == {
            "partnerScope": "Family",
            "option": "All",
            "eventId.0": "event/1_2",
        }

    def test_rejects_non_event_id(self) -> None:
        with pytest.raises(ValueError):
            build_delete_event_fields("task/1_2")


class TestParseCreatedEventId:
    def test_reads_event_id(self) -> None:
        assert parse_created_event_id({"eventId": "event/1_2", "text": "X"}) == "event/1_2"

    def test_falls_back_to_meta_id(self) -> None:
        assert parse_created_event_id({"metaId": "event/1_2"}) == "event/1_2"

    @pytest.mark.parametrize(
        "payload",
        [None, "true", [], {}, {"eventId": ""}, {"eventId": "task/1"}, {"eventId": 5}],
    )
    def test_rejects_malformed(self, payload: object) -> None:
        with pytest.raises(MalformedPayloadError):
            parse_created_event_id(payload)


class TestEventUpdateWire:
    """evtupdate is partial: only fields sent are changed (live-verified 2026-09-29)."""

    def test_update_fields_carry_only_the_changes(self) -> None:
        from familywall_mcp.familywall.calendar import build_update_event_fields

        assert build_update_event_fields("event/1_2", {"text": "Neu"}) == {
            "partnerScope": "Family",
            "option": "All",
            "metaId": "event/1_2",
            "text": "Neu",
        }

    def test_update_rejects_non_event_id(self) -> None:
        from familywall_mcp.familywall.calendar import build_update_event_fields

        with pytest.raises(ValueError):
            build_update_event_fields("task/1", {"text": "x"})

    def test_update_requires_a_change(self) -> None:
        from familywall_mcp.familywall.calendar import build_update_event_fields

        with pytest.raises(ValueError):
            build_update_event_fields("event/1_2", {})

    def test_update_refuses_to_override_the_envelope(self) -> None:
        """A change may never smuggle in its own option or target id."""
        from familywall_mcp.familywall.calendar import build_update_event_fields

        for key in ("option", "metaId", "partnerScope", "eventId"):
            with pytest.raises(ValueError):
                build_update_event_fields("event/1_2", {key: "x"})

    def test_utc_wall_clock(self) -> None:
        from familywall_mcp.familywall.calendar import utc_wall_clock

        assert utc_wall_clock(datetime(2026, 10, 7, 14, 30, tzinfo=BERLIN)) == "2026-10-07T12:30:00"
        with pytest.raises(ValueError):
            utc_wall_clock(datetime(2026, 10, 7, 14, 30))

    def test_all_day_wire_bounds(self) -> None:
        from familywall_mcp.familywall.calendar import all_day_wire_bounds

        assert all_day_wire_bounds(date(2026, 10, 1), date(2026, 10, 3)) == (
            "2026-10-01T00:00:00",
            "2026-10-03T23:59:59",
        )

    def test_get_and_option_fields(self) -> None:
        from familywall_mcp.familywall.calendar import build_event_id_fields

        assert build_event_id_fields("event/1_2") == {
            "partnerScope": "Family",
            "eventId": "event/1_2",
        }

    def test_parse_single_event(self) -> None:
        from tests.support.calendar_fixtures import timed_event

        from familywall_mcp.familywall.calendar import parse_single_event

        event = parse_single_event(timed_event())
        assert event.occurrence_id == "evt-timed-001"

    @pytest.mark.parametrize("payload", [None, [], "x", {"eventId": "e"}])
    def test_parse_single_event_rejects_malformed(self, payload: object) -> None:
        from familywall_mcp.familywall.calendar import parse_single_event

        with pytest.raises(MalformedPayloadError):
            parse_single_event(payload)

    def test_parse_event_options(self) -> None:
        from familywall_mcp.familywall.calendar import parse_event_options

        assert parse_event_options(["All"]) == ("All",)
        assert parse_event_options(["All", "OnlyOne", "OnlyAfter"]) == (
            "All",
            "OnlyOne",
            "OnlyAfter",
        )

    @pytest.mark.parametrize("payload", [None, "All", {}, [1], ["All", None]])
    def test_parse_event_options_rejects_malformed(self, payload: object) -> None:
        from familywall_mcp.familywall.calendar import parse_event_options

        with pytest.raises(MalformedPayloadError):
            parse_event_options(payload)


class TestReminders:
    """Reminders replace the whole list on update; $empty clears it (live, 2026-09-29)."""

    def test_reminder_fields_are_indexed_like_the_web_serialiser(self) -> None:
        from familywall_mcp.familywall.calendar import Reminder, reminder_fields

        assert reminder_fields((Reminder(unit="DAY", value=1), Reminder(unit="HOUR", value=2))) == {
            "reminderList.0.reminderType": "SNOOZE",
            "reminderList.0.reminderUnit": "DAY",
            "reminderList.0.reminderValue": "1",
            "reminderList.1.reminderType": "SNOOZE",
            "reminderList.1.reminderUnit": "HOUR",
            "reminderList.1.reminderValue": "2",
        }

    def test_no_reminders_is_an_explicit_empty_list(self) -> None:
        from familywall_mcp.familywall.calendar import reminder_fields

        assert reminder_fields(()) == {"reminderList": "$empty"}

    def test_create_fields_carry_reminders(self) -> None:
        from familywall_mcp.familywall.calendar import Reminder

        fields = build_timed_event_fields(
            title="X",
            start=datetime(2026, 9, 25, 14, 0, tzinfo=BERLIN),
            end=datetime(2026, 9, 25, 15, 0, tzinfo=BERLIN),
            timezone="Europe/Berlin",
            reminders=(Reminder(unit="MINUTE", value=30),),
        )
        assert "reminderList" not in fields
        assert fields["reminderList.0.reminderUnit"] == "MINUTE"
        assert fields["reminderList.0.reminderValue"] == "30"

    def test_create_fields_default_to_no_reminder(self) -> None:
        fields = build_all_day_event_fields(
            title="X", start_date=date(2026, 9, 25), end_date=date(2026, 9, 25), timezone="UTC"
        )
        assert fields["reminderList"] == "$empty"

    @pytest.mark.parametrize(("unit", "value"), [("WEEK", 1), ("DAY", -1)])
    def test_reminder_rejects_bad_values(self, unit: str, value: int) -> None:
        from pydantic import ValidationError

        from familywall_mcp.familywall.calendar import Reminder

        with pytest.raises(ValidationError):
            Reminder(unit=unit, value=value)  # type: ignore[arg-type]

    def test_events_parse_their_reminders(self) -> None:
        from tests.support.calendar_fixtures import timed_event

        from familywall_mcp.familywall.calendar import Reminder, parse_single_event

        raw = {
            **timed_event(),
            "reminderList": [
                {
                    "reminderType": "SNOOZE",
                    "reminderUnit": "DAY",
                    "reminderValue": "1",
                    "localId": "7",
                },
                {"reminderType": "SNOOZE", "reminderUnit": "FORTNIGHT", "reminderValue": "1"},
                "garbage",
            ],
        }
        assert parse_single_event(raw).reminders == (Reminder(unit="DAY", value=1),)

    def test_event_without_reminders(self) -> None:
        from tests.support.calendar_fixtures import timed_event

        from familywall_mcp.familywall.calendar import parse_single_event

        assert parse_single_event(timed_event()).reminders == ()

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "defaultReminderType": "SNOOZE",
                "defaultReminderUnit": "DAY",
                "defaultReminderValue": "1",
            },
            [
                {
                    "defaultReminderType": "SNOOZE",
                    "defaultReminderUnit": "DAY",
                    "defaultReminderValue": "1",
                }
            ],
        ],
    )
    def test_parse_default_reminder(self, payload: object) -> None:
        from familywall_mcp.familywall.calendar import Reminder, parse_default_reminder

        assert parse_default_reminder(payload) == Reminder(unit="DAY", value=1)

    @pytest.mark.parametrize("payload", [None, {}, [], {"defaultReminderUnit": "DAY"}, "x"])
    def test_parse_default_reminder_absent(self, payload: object) -> None:
        from familywall_mcp.familywall.calendar import parse_default_reminder

        assert parse_default_reminder(payload) is None
