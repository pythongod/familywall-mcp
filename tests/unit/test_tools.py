"""Tests for the MCP tools registry and tool implementations."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from familywall_mcp.config import AppConfig
from familywall_mcp.errors import UpstreamRejectedError
from familywall_mcp.familywall.calendar import CalendarEvent, TimedSpan
from familywall_mcp.familywall.discovery import DiscoveredFamily, FamilyMember
from familywall_mcp.models import FamilyContext, Principal
from familywall_mcp.services.principal_context import FixedContextResolver, PrincipalContext
from familywall_mcp.storage.memory import InMemoryReceiptRepository
from familywall_mcp.tools.registry import (
    AddListItemResponse,
    CreateCalendarEventResponse,
    ErrorResponse,
    GetListItemsResponse,
    ListFamilyMembersResponse,
    SetCalendarEventAttendeesResponse,
    SetListItemAssigneesResponse,
    ToolRegistry,
)


class FakeSessionPool:
    """Minimal fake SessionPool for testing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], str]] = []
        self.created_items: dict[str, dict[str, object]] = {}  # metaId -> item info
        self.created_events: list[dict[str, str]] = []  # evtcreate forms, in order

    async def call(
        self,
        principal: Principal,
        endpoint: str,
        fields: dict[str, str],
        read_write: str,
    ) -> object:
        """Record the call and return a synthetic result."""
        self.calls.append((principal.subject, endpoint, fields, read_write))
        if endpoint == "taskgettasklists":
            return {
                "taskLists": [
                    {
                        "metaId": "taskList/1",
                        "name": "Shopping",
                        "taskListType": "SHOPPING_LIST",
                        "totalTaskNumber": 5,
                        "remainingTaskNumber": 3,
                    }
                ]
            }
        elif endpoint == "tasklist":
            # Check if this is a lookup by list ID
            list_id = fields.get("a00listId", "")
            # Return items that were created/updated in this list
            items = []
            for item_id, item_info in self.created_items.items():
                if item_info.get("taskListId") == list_id:
                    items.append(
                        {
                            "metaId": item_id,
                            "text": item_info.get("text", "Item"),
                            "complete": "false",
                            "taskListId": list_id,
                            "assigneeIds": item_info.get("assigneeIds", []),
                            "toAll": item_info.get("toAll", "true"),
                        }
                    )
            # Always include at least one item for test compatibility
            if not items:
                items = [
                    {
                        "metaId": "task/1",
                        "text": "Milk",
                        "complete": "false",
                        "taskListId": list_id or "taskList/1",
                    }
                ]
            return {"listItems": items}
        elif endpoint == "taskcreate":
            item_id = "task/2"
            text = fields.get("a00text", "Item")
            # Record the created item as being in the default list initially
            self.created_items[item_id] = {
                "text": text,
                "taskListId": "taskList/default",
            }
            return {
                "metaId": item_id,
                "text": text,
                "taskListId": "taskList/default",
            }
        elif endpoint == "taskcreate2":
            item_id = "task/2"
            text = fields.get("text", "Item")
            list_id = fields.get("taskListId", "taskList/default")
            self.created_items[item_id] = {
                "text": text,
                "taskListId": list_id,
                "assigneeIds": _assignee_ids_from_fields(fields),
                "toAll": fields.get("toAll", "false"),
            }
            return {
                "metaId": item_id,
                "text": text,
                "taskListId": list_id,
            }
        elif endpoint == "taskmove":
            # Move the item to the target list
            task_id = fields.get("a00taskId", "")
            target_list_id = fields.get("a00taskListId", "")
            if task_id in self.created_items:
                self.created_items[task_id]["taskListId"] = target_list_id
            return {"ok": True}
        elif endpoint == "taskupdate2":
            task_id = fields.get("taskId", "")
            if task_id in self.created_items:
                self.created_items[task_id]["assigneeIds"] = _assignee_ids_from_fields(fields)
                self.created_items[task_id]["toAll"] = fields.get("toAll", "false")
            return {"ok": True}
        elif endpoint == "taskmark":
            return {"ok": True}
        elif endpoint == "evtcreate":
            self.created_events.append(fields)
            return {"eventId": f"event/{len(self.created_events)}", "text": fields["text"]}
        elif endpoint == "evtupdate":
            index = int(fields["metaId"].rsplit("/", 1)[-1]) - 1
            form = self.created_events[index]
            for key in [k for k in form if k.startswith("attendee.")]:
                del form[key]
            for key, value in fields.items():
                if key == "isToAll" or key.startswith("attendee."):
                    form[key] = value
            return {"eventId": fields["metaId"], "text": form["text"]}
        elif endpoint == "evtlistinterval":
            return [
                _stored_event(f"event/{index}", form)
                for index, form in enumerate(self.created_events, start=1)
            ]
        return {"synthetic": "result"}

    async def aclose(self) -> None:
        """Close the pool."""
        pass


def _assignee_ids_from_fields(fields: dict[str, str]) -> list[str]:
    """Extract the ordered assignee.N account IDs from a taskcreate2/taskupdate2 form."""
    ids = []
    index = 0
    while f"assignee.{index}" in fields:
        ids.append(fields[f"assignee.{index}"])
        index += 1
    return ids


def _stored_event(event_id: str, form: dict[str, str]) -> dict[str, object]:
    """How an evtcreate form reads back: instants re-stamped in UTC, and the
    attendee/reminder fields mirrored back exactly as sent."""

    all_day = form.get("allDay", "false") == "true"

    def utc(value: str) -> str:
        if all_day:  # all-day bounds are offset-less and read back verbatim
            return f"{value}.000Z"
        return datetime.fromisoformat(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    reminders = []
    while f"reminderList.{len(reminders)}.reminderType" in form:
        prefix = f"reminderList.{len(reminders)}."
        reminders.append(
            {
                "localId": f"reminder-{len(reminders) + 1}",
                "reminderType": form[prefix + "reminderType"],
                "reminderUnit": form[prefix + "reminderUnit"],
                "reminderValue": form[prefix + "reminderValue"],
            }
        )

    attendee_ids = []
    index = 0
    while f"attendee.{index}.accountId" in form:
        attendee_ids.append(form[f"attendee.{index}.accountId"])
        index += 1

    return {
        "eventId": event_id,
        "eventMasterId": event_id,
        "occurenceIndex": "0",
        "text": form["text"],
        "startDate": utc(form["startDate"]),
        "endDate": utc(form["endDate"]),
        "allDay": "true" if all_day else "false",
        "timeZone": form["timeZone"],
        "recurrency": form["recurrency"],
        "eventType": "UNKNOWN",
        "calendarId": "calendar/1",
        "where": form["where"],
        "description": form["description"],
        "attendeeIds": [] if form["isToAll"] == "true" else attendee_ids,
        "toAll": form["isToAll"],
        "editable": "true",
        "reminderList": reminders,
    }


def _existing_event_form() -> dict[str, str]:
    """An evtcreate-shaped form for an already-existing, safe-to-update event,
    for tests that pre-populate ``pool.created_events`` rather than creating
    one through the tool. Read back by ``_stored_event`` as "event/1"."""
    return {
        "text": "Dentist",
        "startDate": "2026-10-06T10:00:00+11:00",
        "endDate": "2026-10-06T11:00:00+11:00",
        "timeZone": "Australia/Sydney",
        "where": "",
        "description": "",
        "isToAll": "true",
        "attendee.0.accountId": "acct/1",
        "attendee.1.accountId": "acct/2",
        "recurrency": "NONE",
        "reminderList.0.reminderType": "SNOOZE",
        "reminderList.0.reminderUnit": "MINUTE",
        "reminderList.0.reminderValue": "30",
    }


class FakeCalendarService:
    """Fake CalendarService for testing."""

    async def get_week_overview(
        self,
        reference_date: object,
        timezone: str,
        calendar_id: str,
        week_starts_on: str = "monday",
    ) -> object:
        """Return a fake week overview."""
        from familywall_mcp.services.calendar import DayAgenda, WeekOverview

        today = date.today()
        return WeekOverview(
            range_start=datetime.now(tz=UTC),
            range_end=datetime.now(tz=UTC),
            timezone=timezone,
            days=tuple(DayAgenda(day=today, events=()) for _ in range(7)),
            total_events=0,
            complete=True,
            notes=(),
        )

    async def get_range_overview(
        self,
        start_date: date,
        end_date: date,
        timezone: str,
        calendar_id: str,
    ) -> object:
        """Return a fake range overview with one empty agenda per day."""
        from familywall_mcp.services.calendar import DayAgenda, WeekOverview

        if end_date < start_date:
            raise ValueError("end before start")
        days = (end_date - start_date).days + 1
        return WeekOverview(
            range_start=datetime.now(tz=UTC),
            range_end=datetime.now(tz=UTC),
            timezone=timezone,
            days=tuple(
                DayAgenda(day=start_date + timedelta(days=i), events=()) for i in range(days)
            ),
            total_events=0,
            complete=True,
            notes=(),
        )


def create_discovered_family() -> DiscoveredFamily:
    """Create a fake discovered family with authenticated member."""
    return DiscoveredFamily(
        family_id="family/1",
        family_meta_id="family/1",
        calendar_id="calendar/1",
        name="The Test Family",
        members=(
            FamilyMember(
                account_id="acct/1",
                display_name="Test Member",
                first_name="Test",
                timezone="Australia/Sydney",
                is_authenticated_member=True,
            ),
            FamilyMember(
                account_id="acct/2",
                display_name="Other Member",
                first_name="Other",
                timezone="Europe/London",
                is_authenticated_member=False,
            ),
        ),
    )


def create_family_with_ambiguous_members() -> DiscoveredFamily:
    """A family where two members share a first name, for an ambiguous_member case."""
    return DiscoveredFamily(
        family_id="family/1",
        family_meta_id="family/1",
        calendar_id="calendar/1",
        name="The Test Family",
        members=(
            FamilyMember(
                account_id="acct/1",
                display_name="Jordan Alex",
                first_name="Jordan",
                timezone="Australia/Sydney",
                is_authenticated_member=True,
            ),
            FamilyMember(
                account_id="acct/2",
                display_name="Jordan Robin",
                first_name="Jordan",
                timezone="Europe/London",
                is_authenticated_member=False,
            ),
        ),
    )


def _refreshed_family_payload() -> dict[str, object]:
    """The raw accgetallfamily payload once a new member ('Jordan Lee') exists.

    ``family_id: "1"`` (not the fixture's "family/1") so the parsed
    ``calendar_id`` still comes out as "calendar/1", matching the hardcoded
    ``calendarId`` in ``_stored_event`` above.
    """
    return {
        "family_id": "1",
        "metaId": "family/1",
        "name": "The Test Family",
        "members": [
            {
                "accountId": "acct/1",
                "name": "Test Member",
                "firstName": "Test",
                "timeZone": "Australia/Sydney",
                "isloggedaccount": "true",
            },
            {
                "accountId": "acct/2",
                "name": "Other Member",
                "firstName": "Other",
                "timeZone": "Europe/London",
                "isloggedaccount": "false",
            },
            {
                "accountId": "acct/3",
                "name": "Jordan Lee",
                "firstName": "Jordan",
                "timeZone": "Europe/London",
                "isloggedaccount": "false",
            },
        ],
    }


class FakeSessionPoolWithDiscoveryRefresh(FakeSessionPool):
    """A FakeSessionPool whose accgetallfamily answers with a richer family,
    for testing ContextResolver.refresh() (C9, C10)."""

    def __init__(self, refreshed_payload: dict[str, object]) -> None:
        super().__init__()
        self.refreshed_payload = refreshed_payload
        self.discovery_calls = 0

    async def call(
        self, principal: Principal, endpoint: str, fields: dict[str, str], read_write: str
    ) -> object:
        if endpoint == "accgetallfamily":
            self.calls.append((principal.subject, endpoint, dict(fields), read_write))
            self.discovery_calls += 1
            return self.refreshed_payload
        return await super().call(principal, endpoint, fields, read_write)


def create_registry(
    config: AppConfig,
    discovered_family: DiscoveredFamily,
    enable_writes: bool = False,
) -> tuple[ToolRegistry, FakeSessionPool]:
    """Factory for creating a ToolRegistry with test dependencies.

    Returns a tuple of (registry, pool) so tests can inspect pool.calls.
    """
    pool = FakeSessionPool()
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1",
        family_id="family/1",
        calendar_id="calendar/1",
    )

    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered_family,
        authenticated_member_timezone=discovered_family.members[0].timezone or "UTC",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore
        context_resolver=FixedContextResolver(principal, context),
        receipt_repository=InMemoryReceiptRepository(),
    )
    return registry, pool


@pytest.mark.asyncio
async def test_get_connection_status_returns_real_family_name() -> None:
    """get_connection_status returns real family name from discovery."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
            "FAMILYWALL_ENABLE_WRITES": "false",
        }
    )
    discovered = create_discovered_family()
    registry, _ = create_registry(config, discovered)

    result = await registry._get_connection_status()

    assert isinstance(result, object)
    assert result.family_name == "The Test Family"
    assert result.member_count == 2
    assert result.authenticated_member_timezone == "Australia/Sydney"
    assert result.writes_enabled is False


@pytest.mark.asyncio
async def test_list_shopping_lists_names_family() -> None:
    """Criterion 6: list_shopping_lists issues taskgettasklists with read mode."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
        }
    )
    discovered = create_discovered_family()
    registry, pool = create_registry(config, discovered)

    result = await registry._list_shopping_lists()

    assert isinstance(result, object)
    assert result.family_name == "The Test Family"
    assert len(result.lists) > 0
    # Assert on the recorded pool calls
    assert len(pool.calls) == 1
    subject, endpoint, fields, read_write = pool.calls[0]
    assert endpoint == "taskgettasklists"
    assert read_write == "read"


@pytest.mark.asyncio
async def test_get_list_items_names_family() -> None:
    """Criterion 7: get_list_items issues tasklist with a00listId and read mode."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
        }
    )
    discovered = create_discovered_family()
    registry, pool = create_registry(config, discovered)

    result = await registry._get_list_items("taskList/1")

    assert isinstance(result, object)
    assert result.family_name == "The Test Family"
    # Assert on the recorded pool calls
    assert len(pool.calls) == 1
    subject, endpoint, fields, read_write = pool.calls[0]
    assert endpoint == "tasklist"
    assert fields.get("a00listId") == "taskList/1"
    assert read_write == "read"


@pytest.mark.asyncio
async def test_get_week_overview_uses_discovered_timezone_fallback() -> None:
    """get_week_overview with no timezone resolves to discovered member timezone."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
        }
    )
    discovered = create_discovered_family()
    registry, _ = create_registry(config, discovered)

    result = await registry._get_week_overview(reference_date=None, timezone=None)

    assert isinstance(result, object)
    assert result.family_name == "The Test Family"
    assert result.resolved_timezone == "Australia/Sydney"


@pytest.mark.asyncio
async def test_get_week_overview_rejects_invalid_reference_date() -> None:
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
        }
    )
    registry, _ = create_registry(config, create_discovered_family())

    result = await registry._get_week_overview(reference_date="not-a-date")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_argument"


@pytest.mark.asyncio
async def test_add_list_item_refused_when_writes_disabled() -> None:
    """Criterion 10 / F6: add_list_item refuses with zero recorded pool calls
    when writes_disabled."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
            "FAMILYWALL_ENABLE_WRITES": "false",
        }
    )
    discovered = create_discovered_family()
    registry, pool = create_registry(config, discovered, enable_writes=False)

    result = await registry._add_list_item("Test Item")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    # Zero pool calls when writes are disabled
    assert len(pool.calls) == 0


@pytest.mark.asyncio
async def test_set_list_item_checked_refused_when_writes_disabled() -> None:
    """Criterion 10: set_list_item_checked refuses with zero pool calls when disabled."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
            "FAMILYWALL_ENABLE_WRITES": "false",
        }
    )
    discovered = create_discovered_family()
    registry, pool = create_registry(config, discovered, enable_writes=False)

    result = await registry._set_list_item_checked("task/1", True)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    # Zero pool calls when writes are disabled
    assert len(pool.calls) == 0


@pytest.mark.asyncio
async def test_set_list_item_checked_verifies_and_marks() -> None:
    """Criterion 9: set_list_item_checked verifies membership before marking."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
            "FAMILYWALL_ENABLE_WRITES": "true",
        }
    )
    discovered = create_discovered_family()
    pool = FakeSessionPool()
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1",
        family_id="family/1",
        calendar_id="calendar/1",
    )
    receipt_repo = InMemoryReceiptRepository()

    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore
        context_resolver=FixedContextResolver(
            principal,
            PrincipalContext(
                family_context=family_context,
                discovered_family=discovered,
                authenticated_member_timezone="Australia/Sydney",
                calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
            ),
        ),
        receipt_repository=receipt_repo,
    )

    # Call set_list_item_checked
    result = await registry._set_list_item_checked("task/1", True, idempotency_key="op-123")

    assert result.family_name == "The Test Family"
    assert result.outcome == "confirmed"

    # Verify the recorded pool calls:
    # 1. taskgettasklists for list access verification
    # 2. tasklist for list access verification
    # 3. taskmark for marking the item
    endpoint_calls = [call[1] for call in pool.calls]
    assert "taskgettasklists" in endpoint_calls
    assert "tasklist" in endpoint_calls
    assert "taskmark" in endpoint_calls

    # Verify taskmark call has a00complete as string "true"
    taskmark_calls = [call for call in pool.calls if call[1] == "taskmark"]
    assert len(taskmark_calls) == 1
    _, _, fields, read_write = taskmark_calls[0]
    assert fields.get("a00complete") == "true"
    assert read_write == "write"


@pytest.mark.asyncio
async def test_error_response_is_safe() -> None:
    """Error responses contain only safe fields."""
    response = ErrorResponse(
        error_code="test_code",
        error_message="A test error.",
        error_recovery="Try again.",
    )

    assert response.error_code == "test_code"
    assert response.error_message == "A test error."
    assert response.error_recovery == "Try again."
    assert "token" not in str(response).lower()
    assert "cookie" not in str(response).lower()


@pytest.mark.asyncio
async def test_add_list_item_with_idempotency_uses_receipt_repo() -> None:
    """Criterion 8 / F2: add_list_item issues one taskcreate2 (no taskmove),
    then a readback, with write mode."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
            "FAMILYWALL_ENABLE_WRITES": "true",
        }
    )
    discovered = create_discovered_family()
    pool = FakeSessionPool()
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1",
        family_id="family/1",
        calendar_id="calendar/1",
    )
    receipt_repo = InMemoryReceiptRepository()

    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore
        context_resolver=FixedContextResolver(
            principal,
            PrincipalContext(
                family_context=family_context,
                discovered_family=discovered,
                authenticated_member_timezone="Australia/Sydney",
                calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
            ),
        ),
        receipt_repository=receipt_repo,
    )

    # First call with idempotency key
    result1 = await registry._add_list_item(
        "Milk",
        list_id="taskList/1",
        idempotency_key="test-key-123",
    )

    assert result1.family_name == "The Test Family"
    assert result1.outcome == "confirmed"

    # Verify the recorded pool calls for the add flow:
    # 1. taskgettasklists for list selection
    # 2. taskcreate2 for item creation, directly in the target list
    # 3. tasklist for readback
    # No taskmove is ever sent (ADR 0003 supersedes ADR 0002's create-then-move).
    endpoint_calls = [call[1] for call in pool.calls]
    assert "taskgettasklists" in endpoint_calls
    assert "taskcreate2" in endpoint_calls
    assert "taskmove" not in endpoint_calls
    assert "tasklist" in endpoint_calls

    # Verify write mode for the create
    for _subject, endpoint, _fields, read_write in pool.calls:
        if endpoint == "taskcreate2":
            assert read_write == "write", f"{endpoint} should use write mode"

    # Verify receipt was stored
    receipt = await receipt_repo.get(principal, "test-key-123")
    assert receipt is not None


def _writes_config(enabled: bool) -> AppConfig:
    return AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
            "FAMILYWALL_ENABLE_WRITES": "true" if enabled else "false",
        }
    )


def _config(enable_writes: bool) -> AppConfig:
    return _writes_config(enable_writes)


def _sent(pool: FakeSessionPool, endpoint: str) -> dict[str, str]:
    """The fields of the first call to ``endpoint``."""
    return next(call[2] for call in pool.calls if call[1] == endpoint)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("discovered", "assigned_to", "expected_code"),
    [
        (create_discovered_family(), ["   "], "invalid_member_name"),
        (create_family_with_ambiguous_members(), ["Jordan"], "ambiguous_member"),
    ],
    ids=["invalid_member_name", "ambiguous_member"],
)
async def test_f6_add_list_item_ambiguous_or_invalid_name_never_refreshes(
    discovered: DiscoveredFamily, assigned_to: list[str], expected_code: str
) -> None:
    """F6: writes enabled, but an invalid or ambiguous name gives zero calls,
    without ever calling refresh()."""
    config = _writes_config(True)
    pool = FakeSessionPoolWithDiscoveryRefresh(_refreshed_family_payload())
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered,
        authenticated_member_timezone="Australia/Sydney",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore[arg-type]
        context_resolver=FixedContextResolver(principal, context, pool),  # type: ignore[arg-type]
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._add_list_item("Bread", assigned_to=assigned_to)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == expected_code
    assert pool.calls == []
    assert pool.discovery_calls == 0


@pytest.mark.asyncio
async def test_f6_add_list_item_unknown_member_refreshes_once() -> None:
    """F6: an unknown name triggers exactly one discovery refresh, then the
    second lookup uses the refreshed family."""
    config = _writes_config(True)
    discovered = create_discovered_family()
    pool = FakeSessionPoolWithDiscoveryRefresh(_refreshed_family_payload())
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered,
        authenticated_member_timezone="Australia/Sydney",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore[arg-type]
        context_resolver=FixedContextResolver(principal, context, pool),  # type: ignore[arg-type]
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._add_list_item(
        "Bread", assigned_to=["Jordan"], idempotency_key="op-jordan-list"
    )

    assert isinstance(result, AddListItemResponse)
    assert result.assigned_to == ("Jordan Lee",)
    assert result.assigned_to_everyone is False
    assert pool.discovery_calls == 1
    endpoint_calls = [call[1] for call in pool.calls]
    assert endpoint_calls.count("accgetallfamily") == 1
    assignee_ids = _assignee_ids_from_fields(
        next(fields for _, endpoint, fields, _ in pool.calls if endpoint == "taskcreate2")
    )
    assert assignee_ids == ["acct/3"]


@pytest.mark.asyncio
async def test_f13_add_list_item_response_names_and_no_account_id_leak() -> None:
    """F13: add_list_item's response reports names/everyone correctly and never
    leaks an account ID, for both everyone and named assignment."""
    registry, _pool = create_registry(_writes_config(True), create_discovered_family())

    everyone_result = await registry._add_list_item(
        "Milk", list_id="taskList/1", idempotency_key="op-everyone-list"
    )
    named_result = await registry._add_list_item(
        "Bread",
        list_id="taskList/1",
        assigned_to=["Test Member"],
        idempotency_key="op-named-list",
    )

    assert isinstance(everyone_result, AddListItemResponse)
    assert everyone_result.assigned_to == ("Test Member", "Other Member")
    assert everyone_result.assigned_to_everyone is True

    assert isinstance(named_result, AddListItemResponse)
    assert named_result.assigned_to == ("Test Member",)
    assert named_result.assigned_to_everyone is False

    for result in (everyone_result, named_result):
        serialised = result.model_dump_json()
        assert "acct/1" not in serialised
        assert "acct/2" not in serialised


@pytest.mark.asyncio
async def test_f13_set_list_item_assignees_response_names_and_no_account_id_leak() -> None:
    """F13: set_list_item_assignees' response reports names/everyone correctly
    and never leaks an account ID."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())
    pool.created_items["task/501"] = {"text": "Pack lunch", "taskListId": "taskList/1"}

    result = await registry._set_list_item_assignees(
        "task/501", assigned_to=["Test Member"], idempotency_key="op-set-assignees"
    )

    assert isinstance(result, SetListItemAssigneesResponse)
    assert result.item_id == "task/501"
    assert result.assigned_to == ("Test Member",)
    assert result.assigned_to_everyone is False

    serialised = result.model_dump_json()
    assert "acct/1" not in serialised
    assert "acct/2" not in serialised


@pytest.mark.asyncio
async def test_set_list_item_assignees_refused_when_writes_disabled() -> None:
    """set_list_item_assignees refuses with zero recorded pool calls when
    writes_disabled."""
    registry, pool = create_registry(_writes_config(False), create_discovered_family())

    result = await registry._set_list_item_assignees("task/1", assigned_to=["Test Member"])

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


async def test_create_calendar_event_refused_when_writes_disabled() -> None:
    registry, pool = create_registry(_config(False), create_discovered_family())

    result = await registry._create_calendar_event("Zahnarzt", "2026-09-25T14:00")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


@pytest.mark.asyncio
async def test_set_list_item_assignees_foreign_item_refused() -> None:
    """F8 (tool layer): a foreign item is refused via UnsupportedConfigurationError,
    surfaced as an ErrorResponse, with no taskupdate2 sent."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())
    # No item "task/999" was ever created/registered in pool.created_items, so
    # the ownership scan in set_item_assignees will not find it.

    result = await registry._set_list_item_assignees("task/999", assigned_to=["Test Member"])

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "unsupported_configuration"
    update_calls = [c for c in pool.calls if c[1] == "taskupdate2"]
    assert update_calls == []


@pytest.mark.asyncio
async def test_create_calendar_event_is_blocked_by_the_write_gate() -> None:
    """With writes disabled, nothing is resolved or sent."""
    registry, pool = create_registry(_writes_config(False), create_discovered_family())

    result = await registry._create_calendar_event(
        "Dentist", "2026-10-06T10:00", "2026-10-06T11:00"
    )

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


async def test_delete_calendar_event_refused_when_writes_disabled() -> None:
    registry, pool = create_registry(_config(False), create_discovered_family())

    result = await registry._delete_calendar_event("event/1_5", "2026-09-25")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


@pytest.mark.asyncio
async def test_c15_create_calendar_event_defaults_to_everyone() -> None:
    """C15: omitting assigned_to now means everyone (the old self-only default
    was PR #9's, superseded by decision 1). Local times default to the
    member's zone; create and readback use write mode."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._create_calendar_event(
        "Dentist",
        "2026-10-06T10:00",
        "2026-10-06T11:00",
        location="Main St",
        idempotency_key="op-cal-1",
    )

    assert isinstance(result, CreateCalendarEventResponse)
    assert result.outcome == "confirmed"
    assert result.event_id == "event/1"
    assert result.assigned_to == ("Test Member", "Other Member")
    assert result.assigned_to_everyone is True
    assert result.timezone == "Australia/Sydney"
    assert result.start == "2026-10-06T10:00:00+11:00"
    assert result.end == "2026-10-06T11:00:00+11:00"
    assert [(call[1], call[3]) for call in pool.calls] == [
        ("settingsgetperfamily", "write"),  # the member's default reminder
        ("evtcreate", "write"),
        ("evtlistinterval", "write"),
    ]
    form = _sent(pool, "evtcreate")
    assert form["isToAll"] == "true"
    assert form["attendee.0.accountId"] == "acct/1"
    assert form["attendee.1.accountId"] == "acct/2"
    assert "Test Member" not in form.values()
    assert "Other Member" not in form.values()


@pytest.mark.asyncio
async def test_c15_naming_only_the_signed_in_member_sends_the_single_attendee_form() -> None:
    """C15: naming only the signed-in member still sends the single-attendee
    form (isToAll=false, one attendee.0.accountId) that PR #9 verified live."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._create_calendar_event(
        "Dentist",
        "2026-10-06T10:00",
        "2026-10-06T11:00",
        assigned_to=["Test Member"],
        idempotency_key="op-self-only",
    )

    assert isinstance(result, CreateCalendarEventResponse)
    assert result.outcome == "confirmed"
    assert result.assigned_to == ("Test Member",)
    assert result.assigned_to_everyone is False

    form = _sent(pool, "evtcreate")
    assert form["isToAll"] == "false"
    assert form["attendee.0.accountId"] == "acct/1"
    assert not any(key.startswith("attendee.1") for key in form)


@pytest.mark.asyncio
async def test_create_calendar_event_all_day_with_attendees_and_reminders() -> None:
    """An all-day event carries the attendee form and the requested reminders,
    and is confirmed by a readback of its dates."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._create_calendar_event(
        "Kita geschlossen",
        "2026-10-06",
        "2026-10-07",
        all_day=True,
        assigned_to=["Test Member"],
        reminders=["2 hours"],
    )

    assert isinstance(result, CreateCalendarEventResponse)
    assert result.outcome == "confirmed"
    assert result.all_day is True
    assert (result.start, result.end) == ("2026-10-06", "2026-10-07")
    assert result.reminders == ("2 HOUR",)
    assert "settingsgetperfamily" not in [call[1] for call in pool.calls]
    form = _sent(pool, "evtcreate")
    assert form["allDay"] == "true"
    assert form["startDate"] == "2026-10-06T00:00:00"
    assert form["endDate"] == "2026-10-07T23:59:59"
    assert form["isToAll"] == "false"
    assert form["reminderList.0.reminderUnit"] == "HOUR"


@pytest.mark.asyncio
async def test_create_calendar_event_uses_the_members_default_reminder() -> None:
    class SettingsPool(FakeSessionPool):
        async def call(
            self, principal: Principal, endpoint: str, fields: dict[str, str], read_write: str
        ) -> object:
            if endpoint == "settingsgetperfamily":
                self.calls.append((principal.subject, endpoint, fields, read_write))
                return {"defaultReminderUnit": "DAY", "defaultReminderValue": "1"}
            return await super().call(principal, endpoint, fields, read_write)

    registry, _ = create_registry(_writes_config(True), create_discovered_family())
    pool = SettingsPool()
    registry._session_pool = pool  # type: ignore[assignment]

    result = await registry._create_calendar_event("Dentist", "2026-10-06T10:00")

    assert isinstance(result, CreateCalendarEventResponse)
    assert result.outcome == "confirmed"
    assert result.end == "2026-10-06T11:00:00+11:00"  # one hour by default
    assert result.reminders == ("1 DAY",)
    assert _sent(pool, "evtcreate")["reminderList.0.reminderUnit"] == "DAY"


@pytest.mark.asyncio
async def test_create_calendar_event_honours_an_explicit_timezone() -> None:
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._create_calendar_event(
        "Call", "2026-10-06T10:00", "2026-10-06T10:30", timezone="Europe/London"
    )

    assert isinstance(result, CreateCalendarEventResponse)
    assert result.outcome == "confirmed"
    assert _sent(pool, "evtcreate")["startDate"] == "2026-10-06T10:00:00+01:00"
    assert _sent(pool, "evtcreate")["timeZone"] == "Europe/London"


@pytest.mark.asyncio
async def test_create_calendar_event_replays_an_idempotency_key() -> None:
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    first = await registry._create_calendar_event(
        "Dentist", "2026-10-06T10:00", "2026-10-06T11:00", idempotency_key="op-cal-1"
    )
    calls_after_first = len(pool.calls)
    second = await registry._create_calendar_event(
        "Dentist", "2026-10-06T10:00", "2026-10-06T11:00", idempotency_key="op-cal-1"
    )

    assert isinstance(second, CreateCalendarEventResponse)
    assert second.outcome == first.outcome == "confirmed"
    assert len(pool.calls) == calls_after_first
    assert len(pool.created_events) == 1


@pytest.mark.asyncio
async def test_c8_unknown_member_with_no_refresh_available() -> None:
    """C8: stdio has no session pool to refresh discovery with, so an unknown
    name fails immediately, with zero upstream calls."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._create_calendar_event(
        "Dentist", "2026-10-06T10:00", "2026-10-06T11:00", assigned_to=["Jordan"]
    )

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "unknown_member"
    assert pool.calls == []


@pytest.mark.asyncio
async def test_c9_unknown_member_found_after_one_refresh() -> None:
    """C9: an unknown name that a discovery refresh does find succeeds after
    exactly one refresh, and the second lookup uses the refreshed family."""
    config = _writes_config(True)
    discovered = create_discovered_family()
    pool = FakeSessionPoolWithDiscoveryRefresh(_refreshed_family_payload())
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered,
        authenticated_member_timezone="Australia/Sydney",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore[arg-type]
        context_resolver=FixedContextResolver(principal, context, pool),  # type: ignore[arg-type]
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._create_calendar_event(
        "Dentist",
        "2026-10-06T10:00",
        "2026-10-06T11:00",
        assigned_to=["Jordan"],
        idempotency_key="op-jordan",
    )

    assert isinstance(result, CreateCalendarEventResponse)
    assert result.outcome == "confirmed"
    assert result.assigned_to == ("Jordan Lee",)
    assert result.assigned_to_everyone is False
    assert pool.discovery_calls == 1

    endpoint_calls = [call[1] for call in pool.calls]
    assert endpoint_calls.count("accgetallfamily") == 1
    evtcreate_fields = next(
        fields for _, endpoint, fields, _ in pool.calls if endpoint == "evtcreate"
    )
    assert evtcreate_fields["isToAll"] == "false"
    assert evtcreate_fields["attendee.0.accountId"] == "acct/3"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("discovered", "assigned_to", "expected_code"),
    [
        (create_discovered_family(), ["   "], "invalid_member_name"),
        (create_family_with_ambiguous_members(), ["Jordan"], "ambiguous_member"),
    ],
    ids=["invalid_member_name", "ambiguous_member"],
)
async def test_c10_ambiguous_or_invalid_name_never_refreshes(
    discovered: DiscoveredFamily, assigned_to: list[str], expected_code: str
) -> None:
    """C10: an ambiguous or invalid name is refused without ever calling
    refresh(), unlike unknown_member (C9). Uses a pool that would record a
    discovery call if refresh() were (incorrectly) attempted."""
    config = _writes_config(True)
    pool = FakeSessionPoolWithDiscoveryRefresh(_refreshed_family_payload())
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered,
        authenticated_member_timezone="Australia/Sydney",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore[arg-type]
        context_resolver=FixedContextResolver(principal, context, pool),  # type: ignore[arg-type]
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._create_calendar_event(
        "Dentist", "2026-10-06T10:00", "2026-10-06T11:00", assigned_to=assigned_to
    )

    assert isinstance(result, ErrorResponse)
    assert result.error_code == expected_code
    assert pool.calls == []
    assert pool.discovery_calls == 0


@pytest.mark.asyncio
async def test_c12_response_names_and_no_account_id_leak() -> None:
    """C12: assigned_to/assigned_to_everyone are correct for both modes, and
    no account ID ever appears in the serialised response."""
    registry, _pool = create_registry(_writes_config(True), create_discovered_family())

    everyone_result = await registry._create_calendar_event(
        "Family dinner",
        "2026-10-06T18:00",
        "2026-10-06T19:00",
        idempotency_key="op-everyone",
    )
    named_result = await registry._create_calendar_event(
        "Dentist",
        "2026-10-07T10:00",
        "2026-10-07T11:00",
        assigned_to=["Test Member"],
        idempotency_key="op-named",
    )

    assert isinstance(everyone_result, CreateCalendarEventResponse)
    assert everyone_result.assigned_to == ("Test Member", "Other Member")
    assert everyone_result.assigned_to_everyone is True

    assert isinstance(named_result, CreateCalendarEventResponse)
    assert named_result.assigned_to == ("Test Member",)
    assert named_result.assigned_to_everyone is False

    for result in (everyone_result, named_result):
        serialised = result.model_dump_json()
        assert "acct/1" not in serialised
        assert "acct/2" not in serialised


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "start", "end", "timezone"),
    [
        ("Dentist", "2026-10-06T11:00", "2026-10-06T10:00", None),  # end before start
        ("Dentist", "2026-10-04T02:30", "2026-10-04T04:00", None),  # Sydney DST gap
        ("Dentist", "2026-10-06", "2026-10-07", None),  # all-day
        ("Dentist", "2026-10-06T10:00", "2026-10-06T11:00", "Mars/Base"),  # unknown zone
        ("   ", "2026-10-06T10:00", "2026-10-06T11:00", None),  # blank title
        ("Dentist", "tomorrow", "2026-10-06T11:00", None),  # unparseable
    ],
)
async def test_create_calendar_event_rejects_invalid_input_before_any_call(
    title: str, start: str, end: str, timezone: str | None
) -> None:
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._create_calendar_event(title, start, end, timezone=timezone)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_event"
    assert pool.calls == []


@pytest.mark.asyncio
async def test_create_calendar_event_reports_a_refused_create() -> None:
    class RefusingPool(FakeSessionPool):
        async def call(
            self, principal: Principal, endpoint: str, fields: dict[str, str], read_write: str
        ) -> object:
            if endpoint == "evtcreate":
                self.calls.append((principal.subject, endpoint, fields, read_write))
                raise UpstreamRejectedError()
            return await super().call(principal, endpoint, fields, read_write)

    registry, _ = create_registry(_writes_config(True), create_discovered_family())
    pool = RefusingPool()
    registry._session_pool = pool  # type: ignore[assignment]

    result = await registry._create_calendar_event(
        "Dentist", "2026-10-06T10:00", "2026-10-06T11:00"
    )

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "upstream_rejected"
    assert [call[1] for call in pool.calls if call[1] != "settingsgetperfamily"] == ["evtcreate"]


@pytest.mark.asyncio
async def test_create_calendar_event_is_registered_as_a_write_tool() -> None:
    from mcp.server import MCPServer

    registry, _ = create_registry(_writes_config(True), create_discovered_family())
    server = MCPServer(name="test")
    registry.register_tools(server)

    tools = {tool.name: tool for tool in await server.list_tools()}

    tool = tools["create_calendar_event"]
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.input_schema["required"] == ["title", "start"]


@pytest.mark.asyncio
async def test_e2_set_calendar_event_attendees_is_blocked_by_the_write_gate() -> None:
    """E2: with writes disabled, nothing is looked up or sent."""
    registry, pool = create_registry(_writes_config(False), create_discovered_family())

    result = await registry._set_calendar_event_attendees("event/1", "2026-10-06")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


@pytest.mark.parametrize(
    ("start", "end", "all_day"),
    [
        ("not-a-date", None, False),
        ("2026-09-25", None, False),  # timed event needs a time
        ("2026-09-25T14:00", None, True),  # all-day event takes a bare date
        ("2026-09-25T14:00", "2026-09-25", False),
    ],
)
async def test_create_calendar_event_rejects_bad_times_with_zero_calls(
    start: str, end: str | None, all_day: bool
) -> None:
    registry, pool = create_registry(_config(True), create_discovered_family())

    result = await registry._create_calendar_event("X", start, end=end, all_day=all_day)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_event"
    assert pool.calls == []


async def test_delete_calendar_event_rejects_bad_date_with_zero_calls() -> None:
    registry, pool = create_registry(_config(True), create_discovered_family())

    result = await registry._delete_calendar_event("event/1_5", "25.09.2026")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_argument"
    assert pool.calls == []


def _parsed(raw: dict) -> object:
    from familywall_mcp.familywall.calendar import parse_events

    return parse_events([raw]).events[0]


def test_event_view_timed_event_in_local_time() -> None:
    from tests.support.calendar_fixtures import timed_event

    from familywall_mcp.tools.registry import _event_view

    view = _event_view(_parsed(timed_event()), "Europe/Berlin", create_discovered_family())

    assert view == {
        "occurrence_id": "evt-timed-001",
        "title": "Team standup",
        "all_day": False,
        "start": "2026-09-14T11:30:00+02:00",
        "end": "2026-09-14T12:00:00+02:00",
        "location": None,
        "description": None,
        "recurring": False,
        "reminders": [],
        "color": None,
        "assigned_to": [],
        "assigned_to_everyone": None,
        "unresolved_members": 0,
    }


def test_event_view_all_day_event_uses_dates() -> None:
    from tests.support.calendar_fixtures import multiday_all_day_event

    from familywall_mcp.tools.registry import _event_view

    view = _event_view(
        _parsed(multiday_all_day_event()), "Europe/Berlin", create_discovered_family()
    )

    assert view["all_day"] is True
    assert view["start"] == "2026-09-20"
    assert view["end"] == "2026-09-23"


def test_event_view_carries_location_description_and_recurrence() -> None:
    from tests.support.calendar_fixtures import timed_event

    from familywall_mcp.tools.registry import _event_view

    raw = {
        **timed_event(),
        "where": "Praxis",
        "description": "Kontrolle",
        "recurrency": "WEEKLY",
        "rrule": "FREQ=WEEKLY",
    }
    view = _event_view(_parsed(raw), "Europe/Berlin", create_discovered_family())

    assert view["location"] == "Praxis"
    assert view["description"] == "Kontrolle"
    assert view["recurring"] is True


def test_event_view_blank_location_is_none() -> None:
    from tests.support.calendar_fixtures import timed_event

    from familywall_mcp.tools.registry import _event_view

    view = _event_view(
        _parsed({**timed_event(), "where": "", "description": ""}),
        "UTC",
        create_discovered_family(),
    )

    assert view["location"] is None
    assert view["description"] is None


async def test_get_calendar_events_single_day_default() -> None:
    registry, _ = create_registry(_config(False), create_discovered_family())

    result = await registry._get_calendar_events("2026-09-28")

    assert not isinstance(result, ErrorResponse)
    assert [d["day"] for d in result.days] == ["2026-09-28"]
    assert result.resolved_timezone == "Australia/Sydney"


async def test_get_calendar_events_range() -> None:
    registry, _ = create_registry(_config(False), create_discovered_family())

    result = await registry._get_calendar_events("2026-10-01", "2026-10-03")

    assert not isinstance(result, ErrorResponse)
    assert [d["day"] for d in result.days] == ["2026-10-01", "2026-10-02", "2026-10-03"]


@pytest.mark.parametrize(
    ("start", "end"),
    [("01.10.2026", None), ("2026-10-01T10:00", None), ("2026-10-03", "2026-10-01")],
)
async def test_get_calendar_events_rejects_bad_input_with_zero_calls(
    start: str, end: str | None
) -> None:
    registry, pool = create_registry(_config(False), create_discovered_family())

    result = await registry._get_calendar_events(start, end)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_argument"
    assert pool.calls == []


async def test_update_calendar_event_refused_when_writes_disabled() -> None:
    registry, pool = create_registry(_config(False), create_discovered_family())

    result = await registry._update_calendar_event("event/1_5", title="Neu")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


@pytest.mark.asyncio
async def test_e3_invalid_date_gives_zero_calls() -> None:
    """E3: an unparseable date is rejected before any call."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())

    result = await registry._set_calendar_event_attendees("event/1", "not-a-date")

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_request"
    assert pool.calls == []


@pytest.mark.asyncio
async def test_set_calendar_event_attendees_confirms_and_sends_no_account_id() -> None:
    """Happy path through the tool: lookup, evtupdate, confirm readback."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())
    pool.created_events.append(_existing_event_form())

    result = await registry._set_calendar_event_attendees(
        "event/1", "2026-10-06", assigned_to=["Test Member"], idempotency_key="op-set-1"
    )

    assert isinstance(result, SetCalendarEventAttendeesResponse)
    assert result.outcome == "confirmed"
    assert result.event_id == "event/1"
    assert result.assigned_to == ("Test Member",)
    assert result.assigned_to_everyone is False
    assert [(call[1], call[3]) for call in pool.calls] == [
        ("evtlistinterval", "write"),
        ("evtupdate", "write"),
        ("evtlistinterval", "write"),
    ]
    _, update_fields = pool.calls[1][1], pool.calls[1][2]
    assert update_fields["isToAll"] == "false"
    assert update_fields["attendee.0.accountId"] == "acct/1"
    assert not any(key.startswith("attendee.1") for key in update_fields)


@pytest.mark.asyncio
async def test_e13_set_calendar_event_attendees_response_has_no_account_id() -> None:
    """E13: the serialised response contains no synthetic account ID."""
    registry, pool = create_registry(_writes_config(True), create_discovered_family())
    pool.created_events.append(_existing_event_form())

    result = await registry._set_calendar_event_attendees(
        "event/1", "2026-10-06", idempotency_key="op-e13"
    )

    assert isinstance(result, SetCalendarEventAttendeesResponse)
    assert result.outcome == "confirmed"
    serialised = result.model_dump_json()
    assert "acct/1" not in serialised
    assert "acct/2" not in serialised


@pytest.mark.asyncio
async def test_e11_unknown_member_found_after_one_refresh_for_set_attendees() -> None:
    """E11: an unknown name refreshes discovery exactly once, then the second
    lookup uses the refreshed family."""
    config = _writes_config(True)
    discovered = create_discovered_family()
    pool = FakeSessionPoolWithDiscoveryRefresh(_refreshed_family_payload())
    pool.created_events.append(_existing_event_form())
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered,
        authenticated_member_timezone="Australia/Sydney",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore[arg-type]
        context_resolver=FixedContextResolver(principal, context, pool),  # type: ignore[arg-type]
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._set_calendar_event_attendees(
        "event/1", "2026-10-06", assigned_to=["Jordan"], idempotency_key="op-jordan-set"
    )

    assert isinstance(result, SetCalendarEventAttendeesResponse)
    assert result.outcome == "confirmed"
    assert result.assigned_to == ("Jordan Lee",)
    assert result.assigned_to_everyone is False
    assert pool.discovery_calls == 1

    endpoint_calls = [call[1] for call in pool.calls]
    assert endpoint_calls.count("accgetallfamily") == 1
    evtupdate_fields = next(
        fields for _, endpoint, fields, _ in pool.calls if endpoint == "evtupdate"
    )
    assert evtupdate_fields["isToAll"] == "false"
    assert evtupdate_fields["attendee.0.accountId"] == "acct/3"


@pytest.mark.asyncio
async def test_e11_ambiguous_name_never_refreshes_for_set_attendees() -> None:
    """E11: an ambiguous name never refreshes and makes zero upstream calls."""
    config = _writes_config(True)
    discovered = create_family_with_ambiguous_members()
    pool = FakeSessionPoolWithDiscoveryRefresh(_refreshed_family_payload())
    pool.created_events.append(_existing_event_form())
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    context = PrincipalContext(
        family_context=family_context,
        discovered_family=discovered,
        authenticated_member_timezone="Australia/Sydney",
        calendar_service=FakeCalendarService(),  # type: ignore[arg-type]
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore[arg-type]
        context_resolver=FixedContextResolver(principal, context, pool),  # type: ignore[arg-type]
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._set_calendar_event_attendees(
        "event/1", "2026-10-06", assigned_to=["Jordan"]
    )

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "ambiguous_member"
    assert pool.calls == []
    assert pool.discovery_calls == 0


@pytest.mark.asyncio
async def test_set_calendar_event_attendees_is_registered_as_a_write_tool() -> None:
    from mcp.server import MCPServer

    registry, _ = create_registry(_writes_config(True), create_discovered_family())
    server = MCPServer(name="test")
    registry.register_tools(server)

    tools = {tool.name: tool for tool in await server.list_tools()}

    tool = tools["set_calendar_event_attendees"]
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.input_schema["required"] == ["event_id", "date"]


@pytest.mark.asyncio
async def test_t17_list_family_members_zero_calls_is_you_and_no_account_id() -> None:
    """T17: list_family_members makes zero pool calls, reports is_you correctly, and
    never leaks an account ID in its serialised response."""
    config = AppConfig.from_env(
        {
            "FAMILYWALL_LOCAL_SUBJECT": "test-local-user",
            "FAMILYWALL_MODE": "stdio",
        }
    )
    discovered = create_discovered_family()
    registry, pool = create_registry(config, discovered)

    result = await registry._list_family_members()

    assert isinstance(result, ListFamilyMembersResponse)
    assert result.family_name == "The Test Family"
    assert len(pool.calls) == 0

    assert [m.display_name for m in result.members] == ["Test Member", "Other Member"]
    assert [m.first_name for m in result.members] == ["Test", "Other"]
    assert [m.is_you for m in result.members] == [True, False]

    serialised = result.model_dump_json()
    assert "acct/1" not in serialised
    assert "acct/2" not in serialised


def _synthetic_event(attendee_ids: tuple[str, ...], to_all: bool | None) -> CalendarEvent:
    """A synthetic timed event carrying only the assignment fields under test."""
    return CalendarEvent(
        occurrence_id="event/synthetic-1",
        series_id="event/synthetic-1",
        occurrence_index=0,
        title="Family dinner",
        span=TimedSpan(
            start=datetime(2026, 9, 14, 18, 0, tzinfo=UTC),
            end=datetime(2026, 9, 14, 19, 0, tzinfo=UTC),
        ),
        raw_start="2026-09-14T18:00:00.000Z",
        raw_end="2026-09-14T19:00:00.000Z",
        event_type="UNKNOWN",
        calendar_id="calendar/1",
        event_timezone="Australia/Sydney",
        location=None,
        description=None,
        recurrence_rule=None,
        is_recurring=False,
        is_series_exception=False,
        attendee_ids=attendee_ids,
        to_all=to_all,
        editable=True,
    )


class FakeCalendarServiceWithEvent(FakeCalendarService):
    """A FakeCalendarService whose week overview carries one synthetic event."""

    def __init__(self, event: CalendarEvent) -> None:
        self._event = event

    async def get_week_overview(
        self,
        reference_date: object,
        timezone: str,
        calendar_id: str,
        week_starts_on: str = "monday",
    ) -> object:
        from familywall_mcp.services.calendar import DayAgenda, WeekOverview

        today = date.today()
        days = tuple(
            DayAgenda(day=today, events=(self._event,) if index == 0 else ()) for index in range(7)
        )
        return WeekOverview(
            range_start=datetime.now(tz=UTC),
            range_end=datetime.now(tz=UTC),
            timezone=timezone,
            days=days,
            total_events=1,
            complete=True,
            notes=(),
        )


@pytest.mark.asyncio
async def test_t18_get_week_overview_maps_assignment_to_names_and_counts_unresolved() -> None:
    """T18: get_week_overview event entries map attendee IDs to names, pass through the
    everyone flag, count unresolved IDs, and never leak an account ID."""
    config = AppConfig.from_env(
        {"FAMILYWALL_LOCAL_SUBJECT": "test-local-user", "FAMILYWALL_MODE": "stdio"}
    )
    discovered = create_discovered_family()
    event = _synthetic_event(attendee_ids=("acct/1", "acct/unknown"), to_all=False)

    pool = FakeSessionPool()
    principal = Principal(subject="test-subject")
    family_context = FamilyContext(
        account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
    )
    registry = ToolRegistry(
        config=config,
        session_pool=pool,  # type: ignore
        context_resolver=FixedContextResolver(
            principal,
            PrincipalContext(
                family_context=family_context,
                discovered_family=discovered,
                authenticated_member_timezone="Australia/Sydney",
                calendar_service=FakeCalendarServiceWithEvent(event),  # type: ignore[arg-type]
            ),
        ),
        receipt_repository=InMemoryReceiptRepository(),
    )

    result = await registry._get_week_overview(reference_date=None, timezone=None)

    day_with_event = next(day for day in result.days if day["events"])
    event_view = day_with_event["events"][0]
    assert event_view["assigned_to"] == ["Test Member"]
    assert event_view["assigned_to_everyone"] is False
    assert event_view["unresolved_members"] == 1

    serialised = result.model_dump_json()
    assert "acct/1" not in serialised
    assert "acct/unknown" not in serialised


class FakeSessionPoolWithAssignedItem(FakeSessionPool):
    """A FakeSessionPool whose tasklist response carries one assigned item."""

    async def call(
        self, principal: Principal, endpoint: str, fields: dict[str, str], read_write: str
    ) -> object:
        if endpoint == "tasklist":
            self.calls.append((principal.subject, endpoint, fields, read_write))
            return {
                "listItems": [
                    {
                        "metaId": "task/501",
                        "taskListId": fields.get("a00listId", "taskList/1"),
                        "text": "Pack lunch",
                        "complete": "false",
                        "assigneeIds": ["acct/1", "acct/unknown"],
                        "toAll": "false",
                    }
                ]
            }
        return await super().call(principal, endpoint, fields, read_write)


@pytest.mark.asyncio
async def test_t18_get_list_items_maps_assignment_to_names_and_counts_unresolved() -> None:
    """T18: get_list_items items map assignee IDs to names, pass through the everyone
    flag, count unresolved IDs, and never leak an account ID."""
    config = AppConfig.from_env(
        {"FAMILYWALL_LOCAL_SUBJECT": "test-local-user", "FAMILYWALL_MODE": "stdio"}
    )
    discovered = create_discovered_family()
    registry, _pool = create_registry(config, discovered)
    registry._session_pool = FakeSessionPoolWithAssignedItem()  # type: ignore[assignment]

    result = await registry._get_list_items("taskList/1")

    assert isinstance(result, GetListItemsResponse)
    item = result.items[0]
    assert item.assigned_to == ("Test Member",)
    assert item.assigned_to_everyone is False
    assert item.unresolved_members == 1

    serialised = result.model_dump_json()
    assert "acct/1" not in serialised
    assert "acct/unknown" not in serialised


@pytest.mark.parametrize("start", ["07.10.2026", "2026-10-07 14:00x", "morgen"])
async def test_update_calendar_event_rejects_bad_times_with_zero_calls(start: str) -> None:
    registry, pool = create_registry(_config(True), create_discovered_family())

    result = await registry._update_calendar_event("event/1_5", start=start)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_argument"
    assert pool.calls == []


def test_update_time_argument_accepts_dates_and_local_times() -> None:
    from familywall_mcp.tools.registry import _parse_date_or_time

    assert _parse_date_or_time("2026-10-07", "Europe/Berlin") == date(2026, 10, 7)
    parsed = _parse_date_or_time("2026-10-07T14:30", "Europe/Berlin")
    assert isinstance(parsed, datetime)
    assert parsed.isoformat() == "2026-10-07T14:30:00+02:00"


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("_update_list_item", ("task/1", "Neu")),
        ("_delete_list_item", ("task/1", "Milch")),
        ("_delete_list", ("taskList/9", "Camping trip (1)")),
        ("_create_list", ("Holiday packing",)),
        ("_move_list_item", ("task/1", "taskList/2")),
    ],
)
async def test_list_edit_tools_refused_when_writes_disabled(method: str, args: tuple) -> None:
    registry, pool = create_registry(_config(False), create_discovered_family())

    result = await getattr(registry, method)(*args)

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "writes_disabled"
    assert pool.calls == []


def test_parse_reminders_accepts_common_spellings() -> None:
    from familywall_mcp.familywall.calendar import Reminder
    from familywall_mcp.tools.registry import _parse_reminders

    assert _parse_reminders(["30 MINUTE", "2 hours", "1 day", "0 minutes"]) == (
        Reminder(unit="MINUTE", value=30),
        Reminder(unit="HOUR", value=2),
        Reminder(unit="DAY", value=1),
        Reminder(unit="MINUTE", value=0),
    )
    assert _parse_reminders([]) == ()


@pytest.mark.parametrize("bad", ["soon", "1 week", "-5 minutes", "minutes 30", ""])
def test_parse_reminders_rejects_unknown_forms(bad: str) -> None:
    from familywall_mcp.tools.registry import _parse_reminders

    with pytest.raises(ValueError):
        _parse_reminders([bad])


async def test_create_calendar_event_rejects_bad_reminder_with_zero_calls() -> None:
    registry, pool = create_registry(_config(True), create_discovered_family())

    result = await registry._create_calendar_event("X", "2026-10-01T14:00", reminders=["bald"])

    assert isinstance(result, ErrorResponse)
    assert result.error_code == "invalid_event"
    assert pool.calls == []


def test_event_view_lists_reminders() -> None:
    from tests.support.calendar_fixtures import timed_event

    from familywall_mcp.tools.registry import _event_view

    raw = {
        **timed_event(),
        "reminderList": [{"reminderType": "SNOOZE", "reminderUnit": "DAY", "reminderValue": "1"}],
    }
    assert _event_view(_parsed(raw), "UTC", create_discovered_family())["reminders"] == ["1 DAY"]
