"""Tests for creating lists and moving items between lists."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_calendar_write_service import ScriptedTransport
from tests.unit.test_list_edit_service import a_list, an_item, items_reply, lists_reply

from familywall_mcp.errors import FamilyWallError, TransportError, UnsupportedConfigurationError
from familywall_mcp.familywall.lists import ListType
from familywall_mcp.models import Principal
from familywall_mcp.services.list_edits import ListEditService
from familywall_mcp.services.lists import WriteOutcome
from familywall_mcp.storage.memory import InMemoryReceiptRepository

SOURCE = "taskList/1"
TARGET = "taskList/2"
ITEM = "task/1"


@pytest.fixture
def transport() -> ScriptedTransport:
    return ScriptedTransport()


@pytest.fixture
def service(transport: ScriptedTransport) -> ListEditService:
    return ListEditService(transport)


@pytest.fixture
def receipts() -> InMemoryReceiptRepository:
    return InMemoryReceiptRepository()


@pytest.fixture
def principal() -> Principal:
    return Principal(subject="test-subject")


def sent(transport: ScriptedTransport, endpoint: str) -> dict[str, str]:
    return next(fields for name, fields in transport.calls if name == endpoint)


async def create(service: Any, principal: Any, receipts: Any, **kw: Any) -> Any:
    return await service.create_list(
        principal,
        kw.pop("name", "Urlaub packen"),
        kw.pop("list_type", ListType.TODOS),
        kw.pop("operation_id", "new-1"),
        receipts,
        "family/1",
    )


async def move(service: Any, principal: Any, receipts: Any, **kw: Any) -> Any:
    return await service.move_item(
        principal,
        kw.pop("item_id", ITEM),
        kw.pop("target", TARGET),
        kw.pop("operation_id", "mv-1"),
        receipts,
        "family/1",
    )


class TestCreateList:
    async def test_created_list_is_confirmed_by_a_reread(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("taskcreatelist", a_list(TARGET, "Urlaub packen"))
        transport.reply("taskgettasklists", lists_reply(a_list(TARGET, "Urlaub packen")))

        result = await create(service, principal, receipts)

        assert result.outcome is WriteOutcome.CONFIRMED
        assert result.list_id == TARGET
        assert sent(transport, "taskcreatelist") == {
            "partnerScope": "Family",
            "a00name": "Urlaub packen",
            "a00taskListType": "TODOS",
        }

    async def test_shopping_list_type(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("taskcreatelist", a_list(TARGET, "Baumarkt"))
        transport.reply("taskgettasklists", lists_reply(a_list(TARGET, "Baumarkt")))

        await create(service, principal, receipts, name="Baumarkt", list_type=ListType.SHOPPING)

        assert sent(transport, "taskcreatelist")["a00taskListType"] == "SHOPPING_LIST"

    async def test_blank_name_is_refused_with_zero_calls(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        with pytest.raises(FamilyWallError) as exc:
            await create(service, principal, receipts, name="   ")

        assert exc.value.info.code == "invalid_item"
        assert transport.calls == []

    async def test_lost_create_is_unknown_and_replays_without_resending(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("taskcreatelist", TransportError())

        first = await create(service, principal, receipts)
        again = await create(service, principal, receipts)

        assert first.outcome is WriteOutcome.UNKNOWN
        assert again.outcome is WriteOutcome.UNKNOWN
        assert transport.endpoints().count("taskcreatelist") == 1

    async def test_named_list_missing_from_reread_is_acknowledged(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("taskcreatelist", a_list(TARGET, "Urlaub packen"))
        transport.reply("taskgettasklists", lists_reply())

        result = await create(service, principal, receipts)

        assert result.outcome is WriteOutcome.ACKNOWLEDGED
        assert result.list_id == TARGET


class TestMoveItem:
    def lists(self, transport: ScriptedTransport) -> None:
        transport.reply("taskgettasklists", lists_reply(a_list(SOURCE), a_list(TARGET, "Andere")))

    async def test_moved_item_is_confirmed_in_the_target_list(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        self.lists(transport)
        transport.reply(
            "tasklist",
            items_reply(an_item(ITEM, list_id=SOURCE)),
            items_reply(an_item(ITEM, list_id=TARGET)),
        )
        transport.reply("taskmove", {"ok": True})

        result = await move(service, principal, receipts)

        assert result.outcome is WriteOutcome.CONFIRMED
        assert sent(transport, "taskmove") == {
            "partnerScope": "Family",
            "a00taskId": ITEM,
            "a00taskListId": TARGET,
        }

    async def test_inaccessible_target_is_refused_before_any_move(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        transport.reply("taskgettasklists", lists_reply(a_list(SOURCE)))
        transport.reply("tasklist", items_reply(an_item(ITEM, list_id=SOURCE)))

        with pytest.raises(UnsupportedConfigurationError):
            await move(service, principal, receipts, target="taskList/999")

        assert "taskmove" not in transport.endpoints()

    async def test_move_into_its_own_list_is_refused(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        self.lists(transport)
        transport.reply("tasklist", items_reply(an_item(ITEM, list_id=SOURCE)))

        with pytest.raises(FamilyWallError) as exc:
            await move(service, principal, receipts, target=SOURCE)

        assert exc.value.info.code == "invalid_item"
        assert "taskmove" not in transport.endpoints()

    async def test_malformed_ids_are_refused_with_zero_calls(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        with pytest.raises(FamilyWallError):
            await move(service, principal, receipts, item_id="taskList/1")

        assert transport.calls == []

    async def test_item_not_in_the_target_after_move_is_unknown(
        self, service: Any, transport: ScriptedTransport, principal: Any, receipts: Any
    ) -> None:
        self.lists(transport)
        transport.reply(
            "tasklist",
            items_reply(an_item(ITEM, list_id=SOURCE)),
            items_reply(),
        )
        transport.reply("taskmove", {"ok": True})

        result = await move(service, principal, receipts)

        assert result.outcome is WriteOutcome.UNKNOWN
