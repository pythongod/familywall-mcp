"""Tests for event colours: reading them, the palette, and setting one on update."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_calendar_write_service import ScriptedTransport, wire_event

from familywall_mcp.errors import FamilyWallError, MalformedPayloadError
from familywall_mcp.familywall.calendar import (
    PaletteColor,
    parse_color_list,
    parse_events,
    resolve_palette_color,
)
from familywall_mcp.models import Principal
from familywall_mcp.services.calendar_writes import CalendarWriteService
from familywall_mcp.services.lists import WriteOutcome
from familywall_mcp.storage.memory import InMemoryReceiptRepository

EVENT = "event/1_5"

# Synthetic palette in the live colorlist shape.
PALETTE_WIRE: list[dict[str, Any]] = [
    {"cc": "#D50000", "metaId": "color/1_-2", "name": "Holidays", "sortingIndex": "1000000"},
    {"cc": "#E67C73", "metaId": "color/1_-4", "colorSystem": "FLAMINGO", "sortingIndex": "2"},
    {"cc": "#675E94", "metaId": "color/1_-14", "colorSystem": "PALE_PURPLE", "sortingIndex": "3"},
    {"cc": "#FFB07C", "metaId": "color/1_-16", "colorSystem": "PEACH", "sortingIndex": "4"},
]

PEACH_INFO = {"cc": "#FFB07C", "colorSystem": "PEACH", "metaId": "color/1_-16"}


def colored(**overrides: Any) -> dict[str, Any]:
    raw = wire_event(
        EVENT, text="Holiday", start="2026-10-07T12:00:00.000Z", end="2026-10-07T13:00:00.000Z"
    )
    raw.update(overrides)
    return raw


class TestReadEventColor:
    def test_color_and_system_name(self) -> None:
        event = parse_events([colored(color="#ffb07c", colorInfo=PEACH_INFO)]).events[0]
        assert event.color == "#FFB07C"
        assert event.color_name == "PEACH"

    def test_custom_name_wins_over_system_name(self) -> None:
        info = {"cc": "#D50000", "name": "Holidays", "colorSystem": "TOMATO"}
        event = parse_events([colored(color="#D50000", colorInfo=info)]).events[0]
        assert event.color_name == "Holidays"

    def test_absent_color(self) -> None:
        event = parse_events([colored()]).events[0]
        assert event.color is None
        assert event.color_name is None

    def test_malformed_color_never_skips_the_event(self) -> None:
        parsed = parse_events([colored(color=7, colorInfo="x")])
        assert parsed.skipped == 0
        assert parsed.events[0].color is None


class TestPalette:
    def test_parses_system_and_custom_entries(self) -> None:
        palette = parse_color_list(PALETTE_WIRE)
        assert palette[0] == PaletteColor(hex="#D50000", system_name=None, name="Holidays")
        assert palette[3] == PaletteColor(hex="#FFB07C", system_name="PEACH", name=None)

    def test_skips_entries_without_a_hex_code(self) -> None:
        palette = parse_color_list([{"cc": "red"}, {"name": "x"}, "junk", *PALETTE_WIRE[:1]])
        assert [c.hex for c in palette] == ["#D50000"]

    def test_rejects_a_non_list(self) -> None:
        with pytest.raises(MalformedPayloadError):
            parse_color_list({"cc": "#FFB07C"})

    @pytest.mark.parametrize(
        ("wanted", "expected"),
        [
            ("PEACH", "#FFB07C"),
            ("peach", "#FFB07C"),
            ("pale purple", "#675E94"),
            ("Pale_Purple", "#675E94"),
            ("holidays", "#D50000"),
            ("#ffb07c", "#FFB07C"),
        ],
    )
    def test_resolves_by_name_or_hex(self, wanted: str, expected: str) -> None:
        assert resolve_palette_color(parse_color_list(PALETTE_WIRE), wanted).hex == expected

    def test_unknown_name_lists_the_palette(self) -> None:
        with pytest.raises(ValueError, match="Available: Holidays, FLAMINGO, PALE_PURPLE, PEACH"):
            resolve_palette_color(parse_color_list(PALETTE_WIRE), "Pfirsich")

    def test_ambiguous_name_is_refused(self) -> None:
        palette = parse_color_list(
            [{"cc": "#111111", "name": "Work"}, {"cc": "#222222", "name": "work"}]
        )
        with pytest.raises(ValueError, match="More than one"):
            resolve_palette_color(palette, "Work")


@pytest.fixture
def transport() -> ScriptedTransport:
    return ScriptedTransport()


async def set_color(transport: ScriptedTransport, color: str) -> Any:
    return await CalendarWriteService(transport).update_event(
        Principal(subject="test-subject"),
        event_id=EVENT,
        title=None,
        start=None,
        end=None,
        location=None,
        description=None,
        color=color,
        timezone="Europe/Berlin",
        operation_id="color-1",
        receipt_repository=InMemoryReceiptRepository(),
        family_id="family/1",
        calendar_id="calendar/1",
    )


def sent_update(transport: ScriptedTransport) -> dict[str, str]:
    return next(fields for endpoint, fields in transport.calls if endpoint == "evtupdate")


class TestUpdateColor:
    async def test_sends_the_palette_hex_and_confirms(self, transport: ScriptedTransport) -> None:
        after = colored(color="#FFB07C", colorInfo=PEACH_INFO)
        transport.reply("colorlist", PALETTE_WIRE)
        transport.reply("evtget", colored(), after)
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", after)

        result = await set_color(transport, "peach")

        assert result.outcome is WriteOutcome.CONFIRMED
        assert transport.endpoints() == [
            "colorlist",
            "evtget",
            "evtupdateoption",
            "evtupdate",
            "evtget",
        ]
        assert sent_update(transport) == {
            "partnerScope": "Family",
            "option": "All",
            "metaId": EVENT,
            "color": "#FFB07C",
        }

    async def test_empty_string_clears_without_reading_the_palette(
        self, transport: ScriptedTransport
    ) -> None:
        transport.reply("evtget", colored(color="#FFB07C", colorInfo=PEACH_INFO), colored())
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", colored())

        result = await set_color(transport, "")

        assert result.outcome is WriteOutcome.CONFIRMED
        assert "colorlist" not in transport.endpoints()
        assert sent_update(transport)["color"] == ""

    async def test_unknown_colour_sends_no_update(self, transport: ScriptedTransport) -> None:
        transport.reply("colorlist", PALETTE_WIRE)

        with pytest.raises(FamilyWallError) as exc:
            await set_color(transport, "Pfirsich")

        assert exc.value.info.code == "invalid_event"
        assert "PEACH" in exc.value.info.message
        assert transport.endpoints() == ["colorlist"]

    async def test_readback_with_another_colour_is_unknown(
        self, transport: ScriptedTransport
    ) -> None:
        transport.reply("colorlist", PALETTE_WIRE)
        transport.reply("evtget", colored(), colored(color="#E67C73"))
        transport.reply("evtupdateoption", ["All"])
        transport.reply("evtupdate", colored(color="#E67C73"))

        result = await set_color(transport, "PEACH")

        assert result.outcome is WriteOutcome.UNKNOWN
