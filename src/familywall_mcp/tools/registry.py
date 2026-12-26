"""MCP tool registry and implementations."""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from datetime import date as date_
from typing import Literal
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from familywall_mcp.auth.provider import READ_ONLY_SCOPE
from familywall_mcp.config import AppConfig, RuntimeMode
from familywall_mcp.errors import FamilyWallError
from familywall_mcp.familywall.calendar import (
    CalendarEvent,
    Reminder,
    TimedSpan,
    typed_reminders,
)
from familywall_mcp.familywall.discovery import DiscoveredFamily
from familywall_mcp.familywall.lists import ListItem, ListType
from familywall_mcp.interfaces import ReceiptRepository
from familywall_mcp.models import DomainModel, Principal
from familywall_mcp.services.calendar import (
    CalendarService,
    NewAllDayEvent,
    NewTimedEvent,
    WeekOverview,
)
from familywall_mcp.services.calendar_writes import CalendarWriteService
from familywall_mcp.services.list_edits import ListEditService, ListWriteResult
from familywall_mcp.services.lists import ListService
from familywall_mcp.services.members import (
    MemberSelectionError,
    ResolvedAssignment,
    describe_assignment,
    resolve_members,
)
from familywall_mcp.services.principal_context import ContextResolver, PrincipalContext
from familywall_mcp.services.ranges import resolve_event_time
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
    assigned_to: tuple[str, ...]
    assigned_to_everyone: bool | None
    unresolved_members: int


class GetListItemsResponse(DomainModel):
    """Response from get_list_items."""

    family_name: str
    list_id: str
    items: tuple[ListItemResponse, ...]


class FamilyMemberView(DomainModel):
    """A family member as shown by list_family_members. Never an account ID."""

    display_name: str
    first_name: str | None
    is_you: bool


class ListFamilyMembersResponse(DomainModel):
    """Response from list_family_members."""

    family_name: str
    members: tuple[FamilyMemberView, ...]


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
    assigned_to: tuple[str, ...] = ()
    """Display names only, never account IDs; every member's name for everyone."""
    assigned_to_everyone: bool = False
    # Populated if and only if outcome is mismatched:
    mismatched_fields: tuple[str, ...] = ()


class SetListItemCheckedResponse(DomainModel):
    """Response from set_list_item_checked."""

    family_name: str
    outcome: str


class SetListItemAssigneesResponse(DomainModel):
    """Response from set_list_item_assignees."""

    family_name: str
    outcome: str
    item_id: str
    assigned_to: tuple[str, ...]
    """Display names only, never account IDs; every member's name for everyone."""
    assigned_to_everyone: bool
    # Populated if and only if outcome is mismatched:
    mismatched_fields: tuple[str, ...] = ()


class ListWriteResponse(DomainModel):
    """Response from the list edit, move, create and delete tools."""

    family_name: str
    outcome: str
    list_id: str | None = None
    """For create_list: the new list's id."""


class CreateCalendarEventResponse(DomainModel):
    """Response from create_calendar_event."""

    family_name: str
    outcome: str
    event_id: str | None
    assigned_to: tuple[str, ...]
    """Display names only, never account IDs; every member's name for everyone."""
    assigned_to_everyone: bool
    timezone: str
    all_day: bool = False
    start: str  # local ISO datetime as requested, or a date for an all-day event
    end: str  # exclusive end; for an all-day event the inclusive last day
    reminders: tuple[str, ...] | None = None
    """The reminders sent, after resolving the member's default."""
    # Populated if and only if outcome is mismatched:
    mismatched_fields: tuple[str, ...] = ()
    actual_start: str | None = None  # what the readback shows
    actual_end: str | None = None


class SetCalendarEventAttendeesResponse(DomainModel):
    """Response from set_calendar_event_attendees."""

    family_name: str
    outcome: str
    event_id: str
    assigned_to: tuple[str, ...]
    """Display names only, never account IDs; every member's name for everyone."""
    assigned_to_everyone: bool
    # Populated if and only if outcome is mismatched:
    mismatched_fields: tuple[str, ...] = ()


class CalendarEventWriteResponse(DomainModel):
    """Response from update_calendar_event and delete_calendar_event."""

    family_name: str
    outcome: str
    event_id: str | None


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
            description=(
                "Get the connection status and authenticated member's timezone. "
                "writes_enabled says whether this client may change anything; it is "
                "false for read-only access."
            ),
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
            name="list_family_members",
            description=(
                "List the family's members: display name, first name and which one is "
                "you. Never returns account IDs. Use the exact display or first name shown "
                "here when naming who a calendar event or list item is assigned to."
            ),
            annotations=ToolAnnotations(read_only_hint=True),
        )(self._list_family_members)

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
                "Add an item to a shopping list, assigned per assigned_to (member "
                "names exactly as list_family_members shows them; omit it, or pass "
                "an empty list, to assign everyone). Without idempotency_key, "
                "retries will create duplicate items."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._add_list_item)

        server.tool(
            name="set_list_item_checked",
            description="Mark a list item as checked or unchecked.",
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._set_list_item_checked)

        server.tool(
            name="set_list_item_assignees",
            description=(
                "Change only who an existing list item is assigned to. assigned_to "
                "takes member names exactly as list_family_members shows them; omit "
                "it, or pass an empty list, to assign everyone. Nothing else about "
                "the item (its text, description, checked state, list, due date or "
                "reminder) is touched. Without idempotency_key, a retry simply "
                "resends the same assignment."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._set_list_item_assignees)

        server.tool(
            name="update_list_item",
            description=(
                "Change the text and/or description of a list item by its item_id; "
                "give at least one. An empty description clears it. Its checked "
                "state, list, category, due date and everything else stay as they are."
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
            name="create_list",
            description=(
                "Create a new, empty list with the given name. kind is 'todo' "
                "(default) or 'shopping'. Returns the new list_id. Pass an "
                "idempotency_key so a retry cannot create a duplicate list."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._create_list)

        server.tool(
            name="move_list_item",
            description=(
                "Move a list item, by its item_id, to another list (target_list_id "
                "from list_shopping_lists). Its text, checked state and everything "
                "else stay as they are."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._move_list_item)

        server.tool(
            name="create_calendar_event",
            description=(
                "Create one non-recurring event on the family calendar. assigned_to "
                "takes member names exactly as list_family_members shows them (display "
                "or first name); omit it, or pass an empty list, to assign everyone in "
                "the family. Timed event: start and optional end (default: one hour "
                "later) as local times such as 2026-10-06T10:00 in timezone (default: "
                "the member's FamilyWall timezone), or RFC 3339 times with an offset. "
                "All-day event: all_day=true with start and optional inclusive end as "
                "YYYY-MM-DD. Without reminders the event gets what the FamilyWall apps "
                "would give it: the member's own default reminder for a timed event, a "
                "reminder at the start of the day for an all-day one. reminders takes "
                "values like '30 minutes', '2 hours', '1 day'; an empty list means no "
                "reminder. Recurring events are not supported. Outcome is confirmed only "
                "when a readback matches the request; mismatched means the event exists "
                "but differs. Without idempotency_key, retries will create duplicate "
                "events."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._create_calendar_event)

        server.tool(
            name="set_calendar_event_attendees",
            description=(
                "Change only who an existing, ordinary, one-off, timed family-calendar "
                "event is assigned to; nothing else about the event changes. event_id is "
                "the occurrence_id from get_week_overview, and date is that event's local "
                "date (YYYY-MM-DD) in your FamilyWall timezone. assigned_to takes member "
                "names exactly as list_family_members shows them; omit it, or pass an "
                "empty list, to assign everyone. An unknown name triggers one refresh of "
                "the cached family list before failing. All-day events, recurring events "
                "and series exceptions are refused, as is any event this account cannot "
                "edit. Outcome is confirmed only when a readback shows the new attendees "
                "and every other field unchanged; mismatched means something else also "
                "changed. Without idempotency_key, retries will conflict rather than "
                "resend."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._set_calendar_event_attendees)

        server.tool(
            name="update_calendar_event",
            description=(
                "Change the title, time, location, description, reminders or colour "
                "of a calendar event, by its occurrence_id. Only the given fields change; "
                "attendees and everything else stay as they are. For a timed event give "
                "start/end as local 'YYYY-MM-DDTHH:MM'; for an all-day event as "
                "'YYYY-MM-DD'. A new start without a new end moves the event and keeps "
                "its length. An empty string clears the location or description. "
                "reminders replaces all reminders (values like '30 minutes', '1 day'; an "
                "empty list removes them). color takes an entry of the family's "
                "FamilyWall palette: a custom name, a built-in colour name such as "
                "PEACH, FLAMINGO, SAGE, TANGERINE, BASIL, GRAPHITE, LAVENDER, "
                "BLUEBERRY, PEACOCK, MOCHA, HIBISCUS, PALE_PURPLE or ONYX, or its hex "
                "code; an unknown name is refused with the available ones listed, and "
                "an empty string removes the colour. An occurrence of a recurring series is "
                "refused unless only_this_occurrence=true, which changes just that "
                "occurrence (it becomes its own event with a new event_id, returned); "
                "the rest of the series is never changed."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
        )(self._update_calendar_event)

        server.tool(
            name="delete_calendar_event",
            description=(
                "Delete a calendar event. Takes the event's occurrence_id from "
                "get_week_overview and the day it is on ('YYYY-MM-DD'). An occurrence of "
                "a recurring series is refused unless only_this_occurrence=true, which "
                "deletes just that occurrence; a whole series is never deleted."
            ),
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True),
        )(self._delete_calendar_event)

    def _write_refusal(self) -> ErrorResponse | None:
        """Why a write must be refused before any upstream call, or None to allow it.

        Writes need the server-wide gate, and, in hosted mode, a token without
        the read-only scope that read-only agent tokens carry. Hosted mode also
        refuses when no access token is in context: fail closed rather than
        treating a missing token as a full-privilege caller.
        """
        if not self._config.enable_writes:
            return _writes_disabled()
        token = get_access_token()
        if self._config.mode is RuntimeMode.HOSTED and token is None:
            return ErrorResponse(
                error_code="authentication_required",
                error_message="Write operations require an authenticated client.",
                error_recovery="Sign in again and retry the request.",
            )
        if token is not None and READ_ONLY_SCOPE in token.scopes:
            return ErrorResponse(
                error_code="read_only_token",
                error_message="This client's access is read-only; nothing was changed.",
                error_recovery="Ask the person to make this change themselves.",
            )
        return None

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
                # Per caller: a read-only agent token cannot write even when the
                # server-wide gate is open.
                writes_enabled=self._write_refusal() is None,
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

            item_responses = tuple(_list_item_view(item, ctx.discovered_family) for item in items)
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
            ref_date = _parse_date(reference_date) if reference_date else date.today()
        except ValueError as exc:
            return _invalid_range(str(exc))

        try:
            _principal, ctx = await self._context_resolver.resolve()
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
                days=_day_views(overview, resolved_timezone, ctx.discovered_family),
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
                days=_day_views(overview, overview.timezone, ctx.discovered_family),
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _list_family_members(self) -> ListFamilyMembersResponse | ErrorResponse:
        """List family members' names and which one is you.

        Uses only the cached discovery context; makes zero upstream calls.

        Returns:
            ListFamilyMembersResponse with members in discovery order, or an error.
        """
        try:
            _principal, ctx = await self._context_resolver.resolve()
            members = tuple(
                FamilyMemberView(
                    display_name=member.display_name,
                    first_name=member.first_name,
                    is_you=member.is_authenticated_member,
                )
                for member in ctx.discovered_family.members
            )
            return ListFamilyMembersResponse(
                family_name=ctx.discovered_family.name,
                members=members,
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
        assigned_to: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> AddListItemResponse | ErrorResponse:
        """Add an item directly to a list in one taskcreate2 call, assigned per
        ``assigned_to``.

        Superseded create-then-move (ADR 0002; see ADR 0003): a single
        taskcreate2 carries the target list and the assignment, so no taskmove
        is ever sent. ``misfiled`` remains only as a detected outcome, when the
        create response itself names a different list.

        If writes are disabled, returns an error response with zero upstream
        calls. ``assigned_to`` is resolved against the cached family discovery
        (refreshing once on an unknown name) before list selection, any receipt
        or any write.

        Args:
            text: The item text.
            list_id: Optional list ID to add to; if not provided, uses default or only list.
            assigned_to: Member names to assign, exactly as list_family_members shows
                them. ``None`` or ``[]`` means everyone.
            idempotency_key: Optional operation ID for idempotency; generates UUID if not provided.

        Returns:
            AddListItemResponse on success, or ErrorResponse on failure.
        """
        # Write gate: check if writes are enabled BEFORE any upstream call
        if (refusal := self._write_refusal()) is not None:
            return refusal

        try:
            principal, ctx = await self._context_resolver.resolve()
            principal, ctx, assignment = await self._resolve_assignment(principal, ctx, assigned_to)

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
                assignment,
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
                assigned_to=assignment.display_names,
                assigned_to_everyone=assignment.to_all,
                mismatched_fields=result.mismatched_fields,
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
        if (refusal := self._write_refusal()) is not None:
            return refusal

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

    async def _set_list_item_assignees(
        self,
        item_id: str,
        assigned_to: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> SetListItemAssigneesResponse | ErrorResponse:
        """Change only who ``item_id`` is assigned to.

        Verifies the item belongs to an accessible list before writing (a
        security requirement: the underlying endpoint sends no list ID, so the
        server cannot enforce list membership). Nothing else about the item is
        touched. If writes are disabled, returns an error response with zero
        upstream calls. ``assigned_to`` is resolved against the cached family
        discovery (refreshing once on an unknown name) before any write.

        Args:
            item_id: The item metaId (task/...).
            assigned_to: Member names to assign, exactly as list_family_members shows
                them. ``None`` or ``[]`` means everyone.
            idempotency_key: Optional operation ID for idempotency; generates UUID if not provided.

        Returns:
            SetListItemAssigneesResponse on success, or ErrorResponse on failure.
        """
        # Write gate: check if writes are enabled BEFORE any upstream call
        if (refusal := self._write_refusal()) is not None:
            return refusal

        try:
            principal, ctx = await self._context_resolver.resolve()
            principal, ctx, assignment = await self._resolve_assignment(principal, ctx, assigned_to)

            transport = write_transport(self._session_pool, principal)
            service = ListService(transport)

            # Generate operation ID if not provided
            operation_id = idempotency_key or str(uuid.uuid4())

            result = await service.set_item_assignees(
                principal,
                item_id,
                assignment,
                operation_id,
                self._receipt_repository,
                ctx.family_context.family_id,
            )

            return SetListItemAssigneesResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                item_id=item_id,
                assigned_to=assignment.display_names,
                assigned_to_everyone=assignment.to_all,
                mismatched_fields=result.mismatched_fields,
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
        text: str | None = None,
        description: str | None = None,
        idempotency_key: str | None = None,
    ) -> ListWriteResponse | ErrorResponse:
        """Change a list item's text and/or description.

        Zero upstream calls when writes are disabled.
        """
        if (refusal := self._write_refusal()) is not None:
            return refusal
        return await self._list_edit(
            lambda service, principal, op_id, family_id: service.update_item(
                principal,
                item_id,
                text,
                description,
                op_id,
                self._receipt_repository,
                family_id,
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
        if (refusal := self._write_refusal()) is not None:
            return refusal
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
        if (refusal := self._write_refusal()) is not None:
            return refusal
        return await self._list_edit(
            lambda service, principal, op_id, family_id: service.delete_list(
                principal, list_id, expected_name, op_id, self._receipt_repository, family_id
            ),
            idempotency_key,
        )

    async def _create_list(
        self,
        name: str,
        kind: Literal["todo", "shopping"] = "todo",
        idempotency_key: str | None = None,
    ) -> ListWriteResponse | ErrorResponse:
        """Create a list. Zero upstream calls when writes are disabled."""
        if (refusal := self._write_refusal()) is not None:
            return refusal
        list_type = ListType.SHOPPING if kind == "shopping" else ListType.TODOS
        try:
            principal, ctx = await self._context_resolver.resolve()
            service = ListEditService(write_transport(self._session_pool, principal))
            result = await service.create_list(
                principal,
                name,
                list_type,
                idempotency_key or str(uuid.uuid4()),
                self._receipt_repository,
                ctx.family_context.family_id,
            )
            return ListWriteResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                list_id=result.list_id,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _move_list_item(
        self,
        item_id: str,
        target_list_id: str,
        idempotency_key: str | None = None,
    ) -> ListWriteResponse | ErrorResponse:
        """Move a list item. Zero upstream calls when writes are disabled."""
        if (refusal := self._write_refusal()) is not None:
            return refusal
        return await self._list_edit(
            lambda service, principal, op_id, family_id: service.move_item(
                principal, item_id, target_list_id, op_id, self._receipt_repository, family_id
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
        timezone: str | None = None,
        location: str | None = None,
        description: str | None = None,
        assigned_to: list[str] | None = None,
        reminders: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> CreateCalendarEventResponse | ErrorResponse:
        """Create one event on the family calendar, assigned per ``assigned_to``.

        If writes are disabled, returns an error response with zero upstream calls.
        Invalid input is rejected before any write.

        Args:
            title: The event title.
            start: Local datetime in ``timezone``, or an RFC 3339 datetime with
                offset; a ``YYYY-MM-DD`` date when ``all_day``.
            end: Exclusive end, in the same forms as ``start``; defaults to one
                hour after ``start``. For an all-day event the inclusive last day,
                defaulting to ``start``.
            all_day: Whether this is an all-day event.
            timezone: IANA timezone; defaults to the authenticated member's timezone.
            location: Optional location.
            description: Optional description.
            assigned_to: Member names to assign, exactly as list_family_members shows
                them. ``None`` or ``[]`` means everyone. Resolved against the cached
                family discovery before any write; a name unknown to that cache
                triggers exactly one discovery refresh and a second resolution
                attempt (never for an ambiguous or otherwise invalid name).
            reminders: Values like ``"30 minutes"``; ``None`` for the member's
                default, ``[]`` for none.
            idempotency_key: Optional operation ID for idempotency; generates UUID if not provided.

        Returns:
            CreateCalendarEventResponse on success, or ErrorResponse on failure.
        """
        # Write gate: check if writes are enabled BEFORE any upstream call
        if (refusal := self._write_refusal()) is not None:
            return refusal

        try:
            principal, ctx = await self._context_resolver.resolve()
            resolved_timezone = timezone or ctx.authenticated_member_timezone

            request: NewTimedEvent | NewAllDayEvent
            try:
                wanted = _parse_reminders(reminders) if reminders is not None else None
                if all_day:
                    start_date = _parse_date(start)
                    request = NewAllDayEvent(
                        title=title,
                        start_date=start_date,
                        end_date=_parse_date(end) if end else start_date,
                        timezone=resolved_timezone,
                        location=location,
                        description=description,
                    )
                else:
                    start_at = resolve_event_time(start, resolved_timezone)
                    request = NewTimedEvent(
                        title=title,
                        start=start_at,
                        end=(
                            resolve_event_time(end, resolved_timezone)
                            if end
                            else start_at + timedelta(hours=1)
                        ),
                        timezone=resolved_timezone,
                        location=location,
                        description=description,
                    )
            except ValidationError as exc:
                return _invalid_event("; ".join(error["msg"] for error in exc.errors()))
            except ValueError as exc:
                return _invalid_event(str(exc))

            principal, ctx, assignment = await self._resolve_assignment(principal, ctx, assigned_to)

            transport = write_transport(self._session_pool, principal)
            service = CalendarService(transport)

            # Generate operation ID if not provided
            operation_id = idempotency_key or str(uuid.uuid4())

            result = await service.create_event(
                principal,
                request,
                assignment,
                operation_id,
                self._receipt_repository,
                ctx.family_context,
                reminders=wanted,
            )

            if isinstance(request, NewAllDayEvent):
                start_view, end_view = request.start_date.isoformat(), request.end_date.isoformat()
            else:
                start_view, end_view = request.start.isoformat(), request.end.isoformat()
            return CreateCalendarEventResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                event_id=result.event_id,
                assigned_to=assignment.display_names,
                assigned_to_everyone=assignment.to_all,
                timezone=request.timezone,
                all_day=all_day,
                start=start_view,
                end=end_view,
                reminders=(
                    tuple(r.label() for r in result.reminders)
                    if result.reminders is not None
                    else None
                ),
                mismatched_fields=result.mismatched_fields,
                actual_start=result.actual_start,
                actual_end=result.actual_end,
            )
        except FamilyWallError as exc:
            return ErrorResponse(
                error_code=exc.info.code,
                error_message=exc.info.message,
                error_recovery=exc.info.recovery,
            )

    async def _set_calendar_event_attendees(
        self,
        event_id: str,
        date: str,
        assigned_to: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> SetCalendarEventAttendeesResponse | ErrorResponse:
        """Change only who an existing, safe-to-update event is assigned to.

        If writes are disabled, returns an error response with zero upstream calls.
        An unparseable ``date`` is rejected before any call.

        Args:
            event_id: The occurrence_id, e.g. from get_week_overview.
            date: The event's local date (``YYYY-MM-DD``) in the authenticated
                member's FamilyWall timezone.
            assigned_to: Member names to assign, exactly as list_family_members shows
                them. ``None`` or ``[]`` means everyone. Resolved the same
                refresh-once-on-unknown-name way, and at the same point (before any
                lookup, receipt or write), as ``create_calendar_event``'s
                ``assigned_to``.
            idempotency_key: Optional operation ID for idempotency; generates UUID if
                not provided.

        Returns:
            SetCalendarEventAttendeesResponse on success, or ErrorResponse on failure
            (including ``event_not_found`` if no event with ``event_id`` exists on
            that local day, and ``unsupported_event`` if the event is not an
            ordinary, one-off, timed, editable event on the family calendar).
        """
        # Write gate: check if writes are enabled BEFORE any upstream call
        if (refusal := self._write_refusal()) is not None:
            return refusal

        try:
            local_day = date_.fromisoformat(date)
        except ValueError:
            return ErrorResponse(
                error_code="invalid_request",
                error_message="The date could not be parsed.",
                error_recovery="Use an ISO local date, e.g. 2026-10-06.",
            )

        try:
            principal, ctx = await self._context_resolver.resolve()
            principal, ctx, assignment = await self._resolve_assignment(principal, ctx, assigned_to)

            transport = write_transport(self._session_pool, principal)
            service = CalendarService(transport)

            # Generate operation ID if not provided
            operation_id = idempotency_key or str(uuid.uuid4())

            result = await service.set_event_attendees(
                principal,
                event_id,
                local_day,
                ctx.authenticated_member_timezone,
                assignment,
                operation_id,
                self._receipt_repository,
                ctx.family_context,
            )

            return SetCalendarEventAttendeesResponse(
                family_name=ctx.discovered_family.name,
                outcome=result.outcome.value,
                event_id=result.event_id,
                assigned_to=assignment.display_names,
                assigned_to_everyone=assignment.to_all,
                mismatched_fields=result.mismatched_fields,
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
        color: str | None = None,
        only_this_occurrence: bool = False,
        idempotency_key: str | None = None,
    ) -> CalendarEventWriteResponse | ErrorResponse:
        """Change fields of one family calendar event, or of one series occurrence.

        If writes are disabled, returns an error response with zero upstream calls.
        """
        if (refusal := self._write_refusal()) is not None:
            return refusal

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
                color=color,
                only_this_occurrence=only_this_occurrence,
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
        only_this_occurrence: bool = False,
        idempotency_key: str | None = None,
    ) -> CalendarEventWriteResponse | ErrorResponse:
        """Delete one family calendar event, or one occurrence of a series.

        If writes are disabled, returns an error response with zero upstream calls.
        """
        if (refusal := self._write_refusal()) is not None:
            return refusal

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
                only_this_occurrence=only_this_occurrence,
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

    async def _resolve_assignment(
        self,
        principal: Principal,
        ctx: PrincipalContext,
        assigned_to: list[str] | None,
    ) -> tuple[Principal, PrincipalContext, ResolvedAssignment]:
        """Resolve ``assigned_to`` against the cached family, refreshing once.

        Shared by ``create_calendar_event`` and ``set_calendar_event_attendees``;
        callers must run this before any lookup, receipt or write. A name unknown
        to the cached family list triggers exactly one discovery refresh (the
        cached list may simply be stale) and a second resolution attempt; a
        second failure of any kind propagates. An ambiguous or otherwise invalid
        name never refreshes and makes zero upstream calls.

        Args:
            principal: The current principal, from ``context_resolver.resolve()``.
            ctx: The current principal's context, from the same call.
            assigned_to: Member names to resolve, or ``None``/``[]`` for everyone.

        Returns:
            The (possibly refreshed) principal, context and resolved assignment.

        Raises:
            MemberSelectionError: For an unknown name that a refresh still can't
                find, or immediately for an ambiguous or otherwise invalid name.
        """
        try:
            assignment = resolve_members(assigned_to, ctx.discovered_family)
        except MemberSelectionError as exc:
            if exc.info.code != "unknown_member":
                raise
            # The cached family list may simply be stale: refresh discovery
            # once and try again. A second failure (of any kind) propagates.
            principal, ctx = await self._context_resolver.refresh()
            assignment = resolve_members(assigned_to, ctx.discovered_family)
        return principal, ctx, assignment


def _invalid_event(detail: str) -> ErrorResponse:
    """Describe a rejected event request; nothing was sent upstream."""
    return ErrorResponse(
        error_code="invalid_event",
        error_message="The event details are not valid; no event was created.",
        error_recovery=f"Correct the request and try again ({detail}).",
    )


def _list_item_view(item: ListItem, family: DiscoveredFamily) -> ListItemResponse:
    """Build one get_list_items response item, with assignment shown as names only."""
    assignment = describe_assignment(item.assignee_ids, item.to_all, family)
    return ListItemResponse(
        item_id=item.item_id,
        text=item.text,
        completed=item.completed,
        description=item.description,
        assigned_to=assignment.names,
        assigned_to_everyone=assignment.everyone,
        unresolved_members=assignment.unresolved,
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


def _event_view(event: CalendarEvent, timezone: str, family: DiscoveredFamily) -> dict[str, object]:
    """Render one event in the member's local time, with assignment as names only."""
    if isinstance(event.span, TimedSpan):
        zone = ZoneInfo(timezone)
        start = event.span.start.astimezone(zone).isoformat()
        end = event.span.end.astimezone(zone).isoformat()
        all_day = False
    else:
        start = event.span.start_date.isoformat()
        end = event.span.end_date.isoformat()
        all_day = True
    assignment = describe_assignment(event.attendee_ids, event.to_all, family)
    return {
        "occurrence_id": event.occurrence_id,
        "title": event.title,
        "all_day": all_day,
        "start": start,
        "end": end,
        "location": event.location or None,
        "description": event.description or None,
        "recurring": event.is_recurring or event.is_series_exception,
        "reminders": [r.label() for r in typed_reminders(event.reminders)],
        "color": event.color_name or event.color,
        "assigned_to": list(assignment.names),
        "assigned_to_everyone": assignment.everyone,
        "unresolved_members": assignment.unresolved,
    }


def _day_views(
    overview: WeekOverview, timezone: str, family: DiscoveredFamily
) -> tuple[object, ...]:
    return tuple(
        {
            "day": str(day_agenda.day),
            "events": [_event_view(evt, timezone, family) for evt in day_agenda.events],
        }
        for day_agenda in overview.days
    )
