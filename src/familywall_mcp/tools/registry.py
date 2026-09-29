"""MCP tool registry and implementations."""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from familywall_mcp.config import AppConfig
from familywall_mcp.errors import FamilyWallError
from familywall_mcp.familywall.calendar import CalendarEvent, Reminder, TimedSpan
from familywall_mcp.interfaces import ReceiptRepository
from familywall_mcp.models import DomainModel, Principal
from familywall_mcp.services.calendar import WeekOverview
from familywall_mcp.services.calendar_writes import CalendarWriteService
from familywall_mcp.services.list_edits import ListEditService, ListWriteResult
from familywall_mcp.services.lists import ListService
from familywall_mcp.services.principal_context import ContextResolver
from familywall_mcp.services.session import SessionPool
from familywall_mcp.services.transport import read_transport, write_transport


class ConnectionStatusResponse(DomainModel):
    """Response from get_connection_status."""

    family_name: str
    member_count: int
    authenticated_member_timezone: str
    writes_enabled: bool


class ShoppingListSummary(DomainModel):
    """Summary of a shopping list in list_shopping_lists response."""

    list_id: str
    name: str
    type_raw: str
    total_items: int | None
    remaining_items: int | None


class ListShoppingListsResponse(DomainModel):
    """Response from list_shopping_lists."""

    family_name: str
    lists: tuple[ShoppingListSummary, ...]


class ListItemResponse(DomainModel):
    """An item in the GetListItemsResponse."""

    item_id: str
    text: str
    completed: bool
    description: str | None


class GetListItemsResponse(DomainModel):
    """Response from get_list_items."""

    family_name: str
    list_id: str
    items: tuple[ListItemResponse, ...]


class GetWeekOverviewResponse(DomainModel):
    """Response from get_week_overview."""

    family_name: str
    resolved_timezone: str
    week_start: str
    week_end: str
    total_events: int
    complete: bool
    notes: tuple[str, ...]
    days: tuple[object, ...]  # Contains DayAgenda objects


class GetCalendarEventsResponse(DomainModel):
    """Response from get_calendar_events."""

    family_name: str
    resolved_timezone: str
    range_start: str
    range_end: str
    total_events: int
    complete: bool
    notes: tuple[str, ...]
    days: tuple[object, ...]


class AddListItemResponse(DomainModel):
    """Response from add_list_item."""

    family_name: str
    outcome: str
    item_id: str | None
    # Populated if and only if outcome is misfiled:
    actual_list_id: str | None = None  # where the item actually is
    # Populated if and only if outcome is misfiled:
    requested_list_id: str | None = None  # where it was supposed to go


class SetListItemCheckedResponse(DomainModel):
    """Response from set_list_item_checked."""

    family_name: str
    outcome: str


class ListWriteResponse(DomainModel):
    """Response from update_list_item, delete_list_item and delete_list."""

    family_name: str
    outcome: str


class CalendarEventWriteResponse(DomainModel):
    """Response from create_calendar_event and delete_calendar_event."""

    family_name: str
    outcome: str
    event_id: str | None
    reminders: tuple[str, ...] | None = None


class ErrorResponse(DomainModel):
    """Safe error response from any tool."""

    error_code: str
    error_message: str
    error_recovery: str


class ToolRegistry:
    """Registry of MCP tools for FamilyWall.

    Holds service instances and tool implementations, registering them with the
    MCP server for discovery and invocation.
    """

    def __init__(
        self,
        config: AppConfig,
        session_pool: SessionPool,
        context_resolver: ContextResolver,
        receipt_repository: ReceiptRepository,
    ) -> None:
        """Initialize the tool registry.

        Args:
            config: Application configuration.
            session_pool: The session pool for making API calls.
            context_resolver: Resolves the current principal and its discovery
                context for each tool call. In stdio mode this is a fixed
                pair built once at startup; in hosted mode it reads the
                per-request access token, so one process can safely serve
                several concurrently-logged-in users without leaking one
                user's family/list data into another's tool call.
            receipt_repository: The receipt repository for idempotency tracking.
        """
        self._config = config
        self._session_pool = session_pool
        self._context_resolver = context_resolver
        self._receipt_repository = receipt_repository

    def register_tools(self, server: MCPServer) -> None:
        """Register all tools with the MCP server.

        This method must be called before starting the server.

        Args:
            server: The MCP server to register tools with.
        """
        # Read tools
        server.tool(
            name="get_connection_status",
            description="Get the connection status and authenticated member's timezone.",
            annotations=ToolAnnotations(read_only_hint=True),
        )(self._get_connection_status)

        server.tool(
            name="list_shopping_lists",
            description="List all shopping lists accessible to the authenticated user.",
            annotations=ToolAnnotations(read_only_hint=True),
        )(self._list_shopping_lists)

        server.tool(
            name="get_list_items",
            description="Get the items in a specific shopping list.",
            annotations=ToolAnnotations(read_only_hint=True),
        )(self._get_list_items)

        server.tool(
            name="get_week_overview",
            description=(
                "Get a weekly calendar overview. Each event has its local start and "
                "end (dates for all-day events), location, description, and whether "
                "it belongs to a recurring series."
            ),
            annotations=ToolAnnotations(read_only_hint=True),
        )(self._get_week_overview)

        server.tool(
            name="get_calendar_events",
            description=(
                "Get calendar events for one day or an inclusive range of days "
                "('YYYY-MM-DD'; end_date defaults to start_date, at most 62 days), "
                "grouped by local day, with the same event details as "
                "get_week_overview."
            ),
            annotations=ToolAnnotations(read_only_hint=True),
        )(self._get_calendar_events)

        # Write tools
        server.tool(
            name="add_list_item",
            description=(
                "Add an item to a shopping list. Without idempotency_key, retries "
                "will create duplicate items."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._add_list_item)

        server.tool(
            name="set_list_item_checked",
            description="Mark a list item as checked or unchecked.",
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._set_list_item_checked)

        server.tool(
            name="update_list_item",
            description=(
                "Change the text of a list item by its item_id. Its checked state, "
                "list, category, due date and everything else stay as they are."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._update_list_item)

        server.tool(
            name="delete_list_item",
            description=(
                "Delete one list item by its item_id. There is no undo, so expected_text "
                "must repeat the item's current text; a mismatch deletes nothing."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True),
        )(self._delete_list_item)

        server.tool(
            name="delete_list",
            description=(
                "Delete a whole list, including all its items, by its list_id. There "
                "is no undo, so expected_name must repeat the list's current name; a "
                "mismatch deletes nothing. FamilyWall's built-in shopping and to-do "
                "lists are refused."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True),
        )(self._delete_list)

        server.tool(
            name="create_calendar_event",
            description=(
                "Create a single, non-recurring event on the family calendar, shared "
                "with the whole family. Timed event: start and optional end as local "
                "'YYYY-MM-DDTHH:MM' in the member's timezone (end defaults to one hour "
                "later). All-day event: all_day=true with start and optional inclusive "
                "end as 'YYYY-MM-DD'. Without reminders the event gets what the "
                "FamilyWall app would give it: the member's own default reminder for a "
                "timed event, a reminder at the start of the day for an all-day one. "
                "reminders takes values like '30 minutes', '2 hours', '1 day'; an empty "
                "list means no reminder. Pass an idempotency_key so a retry cannot "
                "create a duplicate event."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._create_calendar_event)

        server.tool(
            name="update_calendar_event",
            description=(
                "Change the title, time, location or description of a single, "
                "non-recurring calendar event, by its occurrence_id. Only the given "
                "fields change; reminders, attendees and everything else stay as they "
                "are. For a timed event give start/end as local 'YYYY-MM-DDTHH:MM'; "
                "for an all-day event as 'YYYY-MM-DD'. A new start without a new end "
                "moves the event and keeps its length. An empty string clears the "
                "location or description. reminders replaces all reminders (values like "
                "'30 minutes', '1 day'; an empty list removes them). Events in a "
                "recurring series are refused without being touched."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._update_calendar_event)

        server.tool(
            name="delete_calendar_event",
            description=(
                "Delete a single, non-recurring calendar event. Takes the event's "
                "occurrence_id from get_week_overview and the day it is on "
                "('YYYY-MM-DD'). Events that belong to a recurring series are refused "
                "without being touched, because the delete could remove the entire "
                "series."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True),
        )(self._delete_calendar_event)

    async def _get_connection_status(self) -> ConnectionStatusResponse | ErrorResponse:
        """Get the connection status and authenticated member's timezone.

        Returns:
            ConnectionStatusResponse with family details and write status, or an error.
        """
        try:
            _principal, ctx = await self._context_resolver.resolve()
            return ConnectionStatusResponse(
                family_name=ctx.discovered_family.name,
                member_count=len(ctx.discovered_family.members),
                authenticated_member_timezone=ctx.authenticated_member_timezone,
                writes_enabled=self._config.enable_writes,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _list_shopping_lists(self) -> ListShoppingListsResponse | ErrorResponse:
        """List all shopping lists."""
        try:
            principal, ctx = await self._context_resolver.resolve()
            transport = read_transport(self._session_pool, principal)
            service = ListService(transport)
            lists = await service.list_accessible_lists(principal)

            summaries = tuple(
                ShoppingListSummary(
                    list_id=lst.list_id,
                    name=lst.name,
                    type_raw=lst.type_raw,
                    total_items=lst.total_items,
                    remaining_items=lst.remaining_items,
                )
                for lst in lists
            )
            return ListShoppingListsResponse(
                family_name=ctx.discovered_family.name,
                lists=summaries,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _get_list_items(self, list_id: str) -> GetListItemsResponse | ErrorResponse:
        """Get items in a list."""
        try:
            principal, ctx = await self._context_resolver.resolve()
            transport = read_transport(self._session_pool, principal)
            service = ListService(transport)
            items = await service.get_list_items(principal, list_id)

            item_responses = tuple(
                ListItemResponse(
                    item_id=item.item_id,
                    text=item.text,
                    completed=item.completed,
                    description=item.description,
                )
                for item in items
            )
            return GetListItemsResponse(
                family_name=ctx.discovered_family.name,
                list_id=list_id,
                items=item_responses,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _get_week_overview(
        self,
        reference_date: str | None = None,
        timezone: str | None = None,
        week_starts_on: Literal["monday", "sunday"] = "monday",
    ) -> GetWeekOverviewResponse | ErrorResponse:
        """Get a weekly calendar overview."""
        try:
            _principal, ctx = await self._context_resolver.resolve()
            # Parse reference_date or use today
            ref_date = date.fromisoformat(reference_date) if reference_date else date.today()

            # Use provided timezone or fall back to authenticated member's timezone
            resolved_timezone = timezone or ctx.authenticated_member_timezone

            overview = await ctx.calendar_service.get_week_overview(
                reference_date=ref_date,
                timezone=resolved_timezone,
                calendar_id=ctx.family_context.calendar_id,
                week_starts_on=week_starts_on,
            )

            return GetWeekOverviewResponse(
                family_name=ctx.discovered_family.name,
                resolved_timezone=overview.timezone,
                week_start=overview.range_start.isoformat(),
                week_end=overview.range_end.isoformat(),
                total_events=overview.total_events,
                complete=overview.complete,
                notes=overview.notes,
                days=_day_views(overview, resolved_timezone),
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _get_calendar_events(
        self,
        start_date: str,
        end_date: str | None = None,
    ) -> GetCalendarEventsResponse | ErrorResponse:
        """Get calendar events for an inclusive range of local days."""
        try:
            first = _parse_date(start_date)
            last = _parse_date(end_date) if end_date else first
        except ValueError as exc:
            return _invalid_range(str(exc))
        if last < first:
            return _invalid_range("The range ends before it starts.")

        try:
            _principal, ctx = await self._context_resolver.resolve()
            timezone = ctx.authenticated_member_timezone
            try:
                overview = await ctx.calendar_service.get_range_overview(
                    first, last, timezone, ctx.family_context.calendar_id
                )
            except ValueError as exc:
                return _invalid_range(str(exc))
            return GetCalendarEventsResponse(
                family_name=ctx.discovered_family.name,
                resolved_timezone=overview.timezone,
                range_start=overview.range_start.isoformat(),
                range_end=overview.range_end.isoformat(),
                total_events=overview.total_events,
                complete=overview.complete,
                notes=overview.notes,
                days=_day_views(overview, overview.timezone),
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _add_list_item(
        self,
        text: str,
        list_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> AddListItemResponse | ErrorResponse:
        """Add an item to a list (via create-then-move).

        Creates the item in the default list, then moves it to the requested list if needed.
        The operation is non-atomic: if create succeeds but move fails, the item exists in
        the default list and a 'misfiled' outcome is returned. No automatic retry or delete
        is performed.

        If writes are disabled, returns an error response with zero upstream calls.

        Args:
            text: The item text.
            list_id: Optional list ID to add to; if not provided, uses default or only list.
            idempotency_key: Optional operation ID for idempotency; generates UUID if not provided.

        Returns:
            AddListItemResponse on success, or ErrorResponse on failure.
        """
        # Write gate: check if writes are enabled BEFORE any upstream call
        if not self._config.enable_writes:
            return ErrorResponse(
                error_code="writes_disabled",
                error_message="Write operations are disabled.",
                error_recovery="Set FAMILYWALL_ENABLE_WRITES=true to enable writes.",
            )

        try:
            principal, ctx = await self._context_resolver.resolve()
            transport = write_transport(self._session_pool, principal)
            service = ListService(transport)

            # Select list
            selection = await service.select_list(principal, explicit_list_id=list_id)
            if selection.resolved is None:
                # Ambiguous or no eligible list; return candidates without writing
                return ErrorResponse(
                    error_code="ambiguous_list_selection",
                    error_message="Could not determine which list to add to.",
                    error_recovery="Specify a list_id parameter.",
                )

            # Generate operation ID if not provided
            operation_id = idempotency_key or str(uuid.uuid4())

            # Add the item
            result, _items = await service.add_item(
                principal,
                selection.resolved.list_id,
                text,
                operation_id,
                self._receipt_repository,
                ctx.family_context.family_id,
            )

            return AddListItemResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                item_id=result.item_id,
                actual_list_id=result.actual_list_id,
                requested_list_id=result.requested_list_id,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _set_list_item_checked(
        self,
        item_id: str,
        checked: bool,
        idempotency_key: str | None = None,
    ) -> SetListItemCheckedResponse | ErrorResponse:
        """Mark an item as checked or unchecked.

        If writes are disabled, returns an error response with zero upstream calls.

        Args:
            item_id: The item metaId (task/...).
            checked: Whether the item is complete.
            idempotency_key: Optional operation ID for idempotency; generates UUID if not provided.

        Returns:
            SetListItemCheckedResponse on success, or ErrorResponse on failure.
        """
        # Write gate: check if writes are enabled BEFORE any upstream call
        if not self._config.enable_writes:
            return ErrorResponse(
                error_code="writes_disabled",
                error_message="Write operations are disabled.",
                error_recovery="Set FAMILYWALL_ENABLE_WRITES=true to enable writes.",
            )

        try:
            principal, ctx = await self._context_resolver.resolve()
            transport = write_transport(self._session_pool, principal)
            service = ListService(transport)

            # Generate operation ID if not provided
            operation_id = idempotency_key or str(uuid.uuid4())

            # Mark the item
            result = await service.set_item_checked(
                principal,
                item_id,
                checked,
                operation_id,
                self._receipt_repository,
                ctx.family_context.family_id,
            )

            return SetListItemCheckedResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _update_list_item(
        self,
        item_id: str,
        text: str,
        idempotency_key: str | None = None,
    ) -> ListWriteResponse | ErrorResponse:
        """Change a list item's text. Zero upstream calls when writes are disabled."""
        if not self._config.enable_writes:
            return _writes_disabled()
        return await self._list_edit(
            lambda service, principal, op_id, family_id: service.update_item_text(
                principal, item_id, text, op_id, self._receipt_repository, family_id
            ),
            idempotency_key,
        )

    async def _delete_list_item(
        self,
        item_id: str,
        expected_text: str,
        idempotency_key: str | None = None,
    ) -> ListWriteResponse | ErrorResponse:
        """Delete one list item. Zero upstream calls when writes are disabled."""
        if not self._config.enable_writes:
            return _writes_disabled()
        return await self._list_edit(
            lambda service, principal, op_id, family_id: service.delete_item(
                principal, item_id, expected_text, op_id, self._receipt_repository, family_id
            ),
            idempotency_key,
        )

    async def _delete_list(
        self,
        list_id: str,
        expected_name: str,
        idempotency_key: str | None = None,
    ) -> ListWriteResponse | ErrorResponse:
        """Delete a whole list. Zero upstream calls when writes are disabled."""
        if not self._config.enable_writes:
            return _writes_disabled()
        return await self._list_edit(
            lambda service, principal, op_id, family_id: service.delete_list(
                principal, list_id, expected_name, op_id, self._receipt_repository, family_id
            ),
            idempotency_key,
        )

    async def _list_edit(
        self,
        operation: Callable[[ListEditService, Principal, str, str], Awaitable[ListWriteResult]],
        idempotency_key: str | None,
    ) -> ListWriteResponse | ErrorResponse:
        try:
            principal, ctx = await self._context_resolver.resolve()
            service = ListEditService(write_transport(self._session_pool, principal))
            result = await operation(
                service,
                principal,
                idempotency_key or str(uuid.uuid4()),
                ctx.family_context.family_id,
            )
            return ListWriteResponse(
                family_name=ctx.discovered_family.name, outcome=result.outcome.value
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _create_calendar_event(
        self,
        title: str,
        start: str,
        end: str | None = None,
        all_day: bool = False,
        location: str | None = None,
        description: str | None = None,
        reminders: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> CalendarEventWriteResponse | ErrorResponse:
        """Create one non-recurring family calendar event.

        If writes are disabled, returns an error response with zero upstream calls.
        """
        if not self._config.enable_writes:
            return _writes_disabled()

        try:
            principal, ctx = await self._context_resolver.resolve()
            timezone = ctx.authenticated_member_timezone
            try:
                start_at, end_at = _parse_event_times(start, end, all_day, timezone)
                wanted = _parse_reminders(reminders) if reminders is not None else None
            except ValueError as exc:
                return ErrorResponse(
                    error_code="invalid_argument",
                    error_message=str(exc),
                    error_recovery=(
                        "Use 'YYYY-MM-DDTHH:MM' for timed events, or all_day=true "
                        "with 'YYYY-MM-DD'."
                    ),
                )

            service = CalendarWriteService(write_transport(self._session_pool, principal))
            result = await service.create_event(
                principal,
                title=title,
                start=start_at,
                end=end_at,
                all_day=all_day,
                timezone=timezone,
                location=location,
                description=description,
                reminders=wanted,
                operation_id=idempotency_key or str(uuid.uuid4()),
                receipt_repository=self._receipt_repository,
                family_id=ctx.family_context.family_id,
                calendar_id=ctx.family_context.calendar_id,
            )
            return CalendarEventWriteResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                event_id=result.event_id,
                reminders=(
                    tuple(r.label() for r in result.reminders)
                    if result.reminders is not None
                    else None
                ),
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _update_calendar_event(
        self,
        event_id: str,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        location: str | None = None,
        description: str | None = None,
        reminders: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> CalendarEventWriteResponse | ErrorResponse:
        """Change fields of one single, non-recurring family calendar event.

        If writes are disabled, returns an error response with zero upstream calls.
        """
        if not self._config.enable_writes:
            return _writes_disabled()

        try:
            principal, ctx = await self._context_resolver.resolve()
            timezone = ctx.authenticated_member_timezone
            try:
                new_start = _parse_date_or_time(start, timezone) if start else None
                new_end = _parse_date_or_time(end, timezone) if end else None
                new_reminders = _parse_reminders(reminders) if reminders is not None else None
            except ValueError as exc:
                return ErrorResponse(
                    error_code="invalid_argument",
                    error_message=str(exc),
                    error_recovery=(
                        "Use 'YYYY-MM-DDTHH:MM' for a timed event, 'YYYY-MM-DD' for an "
                        "all-day event."
                    ),
                )

            service = CalendarWriteService(write_transport(self._session_pool, principal))
            result = await service.update_event(
                principal,
                event_id=event_id,
                title=title,
                start=new_start,
                end=new_end,
                location=location,
                description=description,
                reminders=new_reminders,
                timezone=timezone,
                operation_id=idempotency_key or str(uuid.uuid4()),
                receipt_repository=self._receipt_repository,
                family_id=ctx.family_context.family_id,
                calendar_id=ctx.family_context.calendar_id,
            )
            return CalendarEventWriteResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                event_id=result.event_id,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _delete_calendar_event(
        self,
        event_id: str,
        date: str,
        idempotency_key: str | None = None,
    ) -> CalendarEventWriteResponse | ErrorResponse:
        """Delete one single, non-recurring family calendar event.

        If writes are disabled, returns an error response with zero upstream calls.
        """
        if not self._config.enable_writes:
            return _writes_disabled()

        try:
            on_date = _parse_date(date)
        except ValueError as exc:
            return ErrorResponse(
                error_code="invalid_argument",
                error_message=str(exc),
                error_recovery="Give the day the event is on as 'YYYY-MM-DD'.",
            )

        try:
            principal, ctx = await self._context_resolver.resolve()
            service = CalendarWriteService(write_transport(self._session_pool, principal))
            result = await service.delete_event(
                principal,
                event_id=event_id,
                on_date=on_date,
                timezone=ctx.authenticated_member_timezone,
                operation_id=idempotency_key or str(uuid.uuid4()),
                receipt_repository=self._receipt_repository,
                family_id=ctx.family_context.family_id,
                calendar_id=ctx.family_context.calendar_id,
            )
            return CalendarEventWriteResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                event_id=result.event_id,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )


def _writes_disabled() -> ErrorResponse:
    return ErrorResponse(
        error_code="writes_disabled",
        error_message="Write operations are disabled.",
        error_recovery="Set FAMILYWALL_ENABLE_WRITES=true to enable writes.",
    )


def _parse_date(value: str) -> date:
    """Parse a bare 'YYYY-MM-DD' date."""
    if "T" in value:
        raise ValueError(f"Expected a date without a time, got {value!r}.")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Expected a 'YYYY-MM-DD' date, got {value!r}.") from exc


def _parse_local_datetime(value: str, timezone: str) -> datetime:
    """Parse 'YYYY-MM-DDTHH:MM[:SS]'; a value without an offset is local time."""
    if "T" not in value:
        raise ValueError(f"Expected a date and time, got {value!r}.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Expected 'YYYY-MM-DDTHH:MM', got {value!r}.") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=ZoneInfo(timezone))


_REMINDER_UNITS = {
    "minute": "MINUTE",
    "minutes": "MINUTE",
    "min": "MINUTE",
    "m": "MINUTE",
    "hour": "HOUR",
    "hours": "HOUR",
    "h": "HOUR",
    "day": "DAY",
    "days": "DAY",
    "d": "DAY",
}
_REMINDER = re.compile(r"^\s*(\d+)\s*([a-z]+)\s*$", re.IGNORECASE)


def _parse_reminders(values: list[str]) -> tuple[Reminder, ...]:
    """Parse reminders like '30 minutes', '2 h' or '1 day'."""
    parsed: list[Reminder] = []
    for value in values:
        match = _REMINDER.match(value)
        unit = _REMINDER_UNITS.get(match.group(2).lower()) if match else None
        if match is None or unit is None:
            raise ValueError(
                f"Expected a reminder like '30 minutes', '2 hours' or '1 day', got {value!r}."
            )
        parsed.append(Reminder(unit=unit, value=int(match.group(1))))  # type: ignore[arg-type]
    return tuple(parsed)


def _parse_date_or_time(value: str, timezone: str) -> date | datetime:
    """A bare date for all-day events, or a local date and time for timed ones."""
    return _parse_local_datetime(value, timezone) if "T" in value else _parse_date(value)


def _parse_event_times(
    start: str,
    end: str | None,
    all_day: bool,
    timezone: str,
) -> tuple[datetime | date, datetime | date]:
    """Turn tool arguments into the service's typed start and end."""
    if all_day:
        start_date = _parse_date(start)
        return start_date, _parse_date(end) if end else start_date
    start_at = _parse_local_datetime(start, timezone)
    end_at = _parse_local_datetime(end, timezone) if end else start_at + timedelta(hours=1)
    return start_at, end_at


def _invalid_range(message: str) -> ErrorResponse:
    return ErrorResponse(
        error_code="invalid_argument",
        error_message=message,
        error_recovery="Give dates as 'YYYY-MM-DD', at most 62 days apart.",
    )


def _event_view(event: CalendarEvent, timezone: str) -> dict[str, object]:
    """Render one event for tool output, in the member's local time."""
    if isinstance(event.span, TimedSpan):
        zone = ZoneInfo(timezone)
        start = event.span.start.astimezone(zone).isoformat()
        end = event.span.end.astimezone(zone).isoformat()
        all_day = False
    else:
        start = event.span.start_date.isoformat()
        end = event.span.end_date.isoformat()
        all_day = True
    return {
        "occurrence_id": event.occurrence_id,
        "title": event.title,
        "all_day": all_day,
        "start": start,
        "end": end,
        "location": event.location or None,
        "description": event.description or None,
        "recurring": event.is_recurring or event.is_series_exception,
        "reminders": [r.label() for r in event.reminders],
    }


def _day_views(overview: WeekOverview, timezone: str) -> tuple[object, ...]:
    return tuple(
        {
            "day": str(day_agenda.day),
            "events": [_event_view(evt, timezone) for evt in day_agenda.events],
        }
        for day_agenda in overview.days
    )
