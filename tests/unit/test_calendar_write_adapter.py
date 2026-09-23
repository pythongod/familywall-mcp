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
