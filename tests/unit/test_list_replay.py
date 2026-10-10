"""A write whose outcome was never established must replay as UNKNOWN, not as success."""

from __future__ import annotations

import pytest
from tests.unit.test_calendar_write_service import ScriptedTransport

from familywall_mcp.errors import TransportError
from familywall_mcp.models import Principal
from familywall_mcp.services.lists import ListService, WriteOutcome
from familywall_mcp.services.members import ResolvedAssignment
from familywall_mcp.storage.memory import InMemoryReceiptRepository

LISTS = {"taskLists": [{"metaId": "taskList/1", "name": "L", "taskListType": "SHOPPING_LIST"}]}
ITEMS = {
    "listItems": [
        {"metaId": "task/1", "text": "Milch", "complete": "false", "taskListId": "taskList/1"}
    ]
}


@pytest.fixture
def transport() -> ScriptedTransport:
    return ScriptedTransport()


@pytest.fixture
def service(transport: ScriptedTransport) -> ListService:
    return ListService(transport)


async def test_check_off_that_failed_in_transit_replays_as_unknown(
    service: ListService, transport: ScriptedTransport
) -> None:
    transport.reply("taskgettasklists", LISTS)
    transport.reply("tasklist", ITEMS)
    transport.reply("taskmark", TransportError())
    receipts, principal = InMemoryReceiptRepository(), Principal(subject="test-subject")

    first = await service.set_item_checked(principal, "task/1", True, "op", receipts, "family/1")
    marks_sent = transport.endpoints().count("taskmark")
    again = await service.set_item_checked(principal, "task/1", True, "op", receipts, "family/1")

    assert first.outcome is WriteOutcome.UNKNOWN
    assert again.outcome is WriteOutcome.UNKNOWN  # was CONFIRMED: nothing had been confirmed
    assert transport.endpoints().count("taskmark") == marks_sent


async def test_add_that_failed_in_transit_replays_as_unknown(
    service: ListService, transport: ScriptedTransport
) -> None:
    transport.reply("taskgettasklists", LISTS)
    transport.reply("tasklist", ITEMS)
    transport.reply("taskcreate2", TransportError())
    receipts, principal = InMemoryReceiptRepository(), Principal(subject="test-subject")
    everyone = ResolvedAssignment(
        to_all=True, account_ids=("acc-1",), display_names=("Test Member",)
    )

    first, _ = await service.add_item(
        principal, "taskList/1", "Brot", everyone, "op", receipts, "family/1"
    )
    creates_sent = transport.endpoints().count("taskcreate2")
    again, _ = await service.add_item(
        principal, "taskList/1", "Brot", everyone, "op", receipts, "family/1"
    )

    assert first.outcome is WriteOutcome.UNKNOWN
    assert again.outcome is WriteOutcome.UNKNOWN  # never ACKNOWLEDGED: the server never said ok
    assert transport.endpoints().count("taskcreate2") == creates_sent
