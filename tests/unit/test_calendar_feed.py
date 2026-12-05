"""The read-only iCalendar feed: config, token matching, member filter, rendering, cache."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tests.unit.test_agent_tokens import DIGEST as AGENT_DIGEST
from tests.unit.test_agent_tokens import agent_env
from tests.unit.test_oauth_provider import _hosted_config

from familywall_mcp.cli import generate_feed_token
from familywall_mcp.config import AppConfig
from familywall_mcp.errors import ConfigurationError, TransportError
from familywall_mcp.familywall.calendar import parse_events
from familywall_mcp.familywall.discovery import DiscoveredFamily, FamilyMember
from familywall_mcp.feed import (
    FEED_TOKEN_PREFIX,
    CalendarFeed,
    RedactQueryTokens,
    find_feed,
    render_ics,
)
from familywall_mcp.models import FamilyContext, Principal
from familywall_mcp.services.calendar import CalendarService
from familywall_mcp.services.principal_context import PrincipalContext

TOKEN = "fwf_test-feed-token-for-unit-tests-only"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
NOW = datetime(2026, 9, 14, 8, 0, tzinfo=UTC)


def feed_env(index: int = 1, **overrides: str) -> dict[str, str]:
    env = {
        f"FAMILYWALL_FEED_{index}_NAME": "homepage",
        f"FAMILYWALL_FEED_{index}_TOKEN_SHA256": DIGEST,
        f"FAMILYWALL_FEED_{index}_SUBJECT": "alice",
    }
    env.update(overrides)
    return env


def event(
    event_id: str,
    title: str,
    start: str,
    end: str,
    *,
    all_day: bool = False,
    attendees: list[str] | None = None,
    to_all: bool | None = None,
    **extra: str,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "eventId": event_id,
        "eventMasterId": event_id,
        "occurenceIndex": "0",
        "text": title,
        "startDate": start,
        "endDate": end,
        "allDay": "true" if all_day else "false",
        "timeZone": "Europe/Berlin",
        "recurrency": "NONE",
        "eventType": "UNKNOWN",
        "calendarId": "calendar/1",
    }
    if attendees is not None:
        payload["attendeeIds"] = attendees
    if to_all is not None:
        payload["toAll"] = "true" if to_all else "false"
    payload.update(extra)
    return payload


FAMILY = DiscoveredFamily(
    family_id="family/1",
    family_meta_id="family/1",
    calendar_id="calendar/1",
    name="Test Family",
    members=(
        FamilyMember(
            account_id="acct/1",
            display_name="Alice Smith",
            first_name="Alice",
            timezone="Europe/Berlin",
            is_authenticated_member=True,
        ),
        FamilyMember(
            account_id="acct/2",
            display_name="Bob Smith",
            first_name="Bob",
            timezone="Europe/Berlin",
            is_authenticated_member=False,
        ),
    ),
)

EVENTS = [
    event(
        "e-timed",
        "Dentist, Bob; 2nd visit",
        "2026-09-15T07:30:00.000Z",
        "2026-09-15T08:00:00.000Z",
        attendees=["acct/2"],
        where="Hauptstraße 1",
        description="Line one\nline two",
    ),
    event(
        "e-allday",
        "School trip",
        "2026-09-16T00:00:00.000Z",
        "2026-09-18T23:59:59.000Z",
        all_day=True,
        attendees=["acct/1"],
    ),
    event(
        "e-everyone",
        "Family dinner",
        "2026-09-17T17:00:00.000Z",
        "2026-09-17T19:00:00.000Z",
        to_all=True,
    ),
]


class FakeTransport:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls = 0
        self.error: Exception | None = None

    async def call(self, endpoint: str, fields: Mapping[str, str]) -> object:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload


def make_feed(
    config: AppConfig, transport: FakeTransport, clock: list[datetime]
) -> tuple[TestClient, list[Principal]]:
    loaded: list[Principal] = []

    async def load(principal: Principal) -> PrincipalContext:
        loaded.append(principal)
        return PrincipalContext(
            family_context=FamilyContext(
                account_id="acct/1", family_id="family/1", calendar_id="calendar/1"
            ),
            discovered_family=FAMILY,
            authenticated_member_timezone="Europe/Berlin",
            calendar_service=CalendarService(transport),
        )

    feed = CalendarFeed(config, load, clock=lambda: clock[0])
    app = Starlette(routes=[Route("/calendar.ics", feed.handle)])
    return TestClient(app), loaded


@pytest.fixture
def config() -> AppConfig:
    return _hosted_config(**feed_env())


class TestFeedConfig:
    def test_feed_parses(self, config: AppConfig) -> None:
        assert [(f.name, f.subject) for f in config.feeds] == [("homepage", "alice")]

    def test_incomplete_feed_is_refused(self) -> None:
        env = feed_env()
        del env["FAMILYWALL_FEED_1_SUBJECT"]
        with pytest.raises(ConfigurationError):
            _hosted_config(**env)

    def test_unknown_subject_is_refused(self) -> None:
        with pytest.raises(ConfigurationError):
            _hosted_config(**feed_env(**{"FAMILYWALL_FEED_1_SUBJECT": "mallory"}))

    def test_duplicate_feed_name_is_refused(self) -> None:
        other = hashlib.sha256(b"other").hexdigest()
        env = feed_env() | feed_env(2, **{"FAMILYWALL_FEED_2_TOKEN_SHA256": other})
        with pytest.raises(ConfigurationError):
            _hosted_config(**env)

    def test_token_shared_with_an_agent_is_refused(self) -> None:
        env = agent_env() | feed_env(**{"FAMILYWALL_FEED_1_TOKEN_SHA256": AGENT_DIGEST})
        with pytest.raises(ConfigurationError):
            _hosted_config(**env)

    def test_feed_token_is_not_an_agent(self, config: AppConfig) -> None:
        assert config.agents == ()

    def test_generated_token_matches_its_digest(self) -> None:
        token, digest = generate_feed_token()
        assert token.startswith(FEED_TOKEN_PREFIX)
        assert hashlib.sha256(token.encode()).hexdigest() == digest


class TestTokens:
    def test_right_token_finds_feed(self, config: AppConfig) -> None:
        found = find_feed(config.feeds, TOKEN)
        assert found is not None and found.name == "homepage"

    @pytest.mark.parametrize("token", [None, "", "fwf_wrong"])
    def test_missing_or_wrong_token(self, config: AppConfig, token: str | None) -> None:
        assert find_feed(config.feeds, token) is None


class TestRender:
    def test_timed_all_day_and_escaping(self) -> None:
        events = parse_events(EVENTS).events
        body = render_ics(events, "Test Family", NOW)
        assert body.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n")
        assert body.endswith("END:VCALENDAR\r\n")
        assert "\n" not in body.replace("\r\n", "")
        assert body.count("BEGIN:VEVENT") == 3
        assert "UID:e-timed@familywall-mcp" in body
        assert "DTSTART:20260915T073000Z\r\nDTEND:20260915T080000Z" in body
        assert "SUMMARY:Dentist\\, Bob\\; 2nd visit" in body
        assert "LOCATION:Hauptstraße 1" in body
        assert "DESCRIPTION:Line one\\nline two" in body
        # Inclusive FamilyWall end date becomes iCalendar's exclusive one.
        assert "DTSTART;VALUE=DATE:20260916\r\nDTEND;VALUE=DATE:20260919" in body
        assert "RRULE" not in body

    def test_long_lines_fold_at_75_octets(self) -> None:
        long_title = "Ä" * 100
        events = parse_events(
            [event("e1", long_title, "2026-09-15T07:30:00.000Z", "2026-09-15T08:00:00.000Z")]
        ).events
        body = render_ics(events, "x", NOW)
        lines = body.split("\r\n")
        assert all(len(line.encode()) <= 75 for line in lines)
        summary = next(i for i, line in enumerate(lines) if line.startswith("SUMMARY:"))
        unfolded = lines[summary]
        for line in lines[summary + 1 :]:
            if not line.startswith(" "):
                break
            unfolded += line[1:]
        assert unfolded == f"SUMMARY:{long_title}"


class TestEndpoint:
    def test_family_feed(self, config: AppConfig) -> None:
        transport = FakeTransport(EVENTS)
        client, loaded = make_feed(config, transport, [NOW])
        response = client.get("/calendar.ics", params={"token": TOKEN})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/calendar")
        assert response.text.count("BEGIN:VEVENT") == 3
        assert "X-WR-CALNAME:Test Family" in response.text
        assert [p.subject for p in loaded] == ["alice"]

    @pytest.mark.parametrize("params", [{}, {"token": "fwf_wrong"}])
    def test_bad_token_is_404_without_upstream_call(
        self, config: AppConfig, params: dict[str, str]
    ) -> None:
        transport = FakeTransport(EVENTS)
        client, loaded = make_feed(config, transport, [NOW])
        assert client.get("/calendar.ics", params=params).status_code == 404
        assert transport.calls == 0 and loaded == []

    def test_member_feed_keeps_their_events_and_everyone_events(self, config: AppConfig) -> None:
        client, _ = make_feed(config, FakeTransport(EVENTS), [NOW])
        body = client.get("/calendar.ics", params={"token": TOKEN, "member": "bob"}).text
        assert "UID:e-timed@familywall-mcp" in body
        assert "UID:e-everyone@familywall-mcp" in body
        assert "UID:e-allday@familywall-mcp" not in body
        assert "X-WR-CALNAME:Test Family – Bob" in body

    def test_split_feeds_partition_the_calendar(self, config: AppConfig) -> None:
        shared = event(
            "e-both",
            "Both of us",
            "2026-09-18T10:00:00.000Z",
            "2026-09-18T11:00:00.000Z",
            attendees=["acct/1", "acct/2"],
        )
        nobody = event(
            "e-nobody", "Unassigned", "2026-09-19T10:00:00.000Z", "2026-09-19T11:00:00.000Z"
        )
        former = event(
            "e-former",
            "Left the family",
            "2026-09-20T10:00:00.000Z",
            "2026-09-20T11:00:00.000Z",
            attendees=["acct/9"],
        )
        client, _ = make_feed(config, FakeTransport([*EVENTS, shared, nobody, former]), [NOW])

        def uids(**params: str) -> set[str]:
            body = client.get("/calendar.ics", params={"token": TOKEN, "split": "1", **params}).text
            return {
                line.removeprefix("UID:").removesuffix("@familywall-mcp")
                for line in body.split("\r\n")
                if line.startswith("UID:")
            }

        bob, alice, rest = uids(member="bob"), uids(member="Alice"), uids()
        assert bob == {"e-timed"}
        assert alice == {"e-allday"}
        assert rest == {"e-everyone", "e-both", "e-nobody", "e-former"}

    def test_split_member_feed_is_named_after_the_member(self, config: AppConfig) -> None:
        client, _ = make_feed(config, FakeTransport(EVENTS), [NOW])
        body = client.get(
            "/calendar.ics", params={"token": TOKEN, "member": "bob", "split": "1"}
        ).text
        assert "X-WR-CALNAME:Test Family – Bob" in body

    def test_unknown_member_is_404_after_one_rediscovery(self, config: AppConfig) -> None:
        client, loaded = make_feed(config, FakeTransport(EVENTS), [NOW])
        response = client.get("/calendar.ics", params={"token": TOKEN, "member": "carol"})
        assert response.status_code == 404
        assert len(loaded) == 2

    def test_multi_day_event_appears_once(self, config: AppConfig) -> None:
        client, _ = make_feed(config, FakeTransport(EVENTS), [NOW])
        body = client.get("/calendar.ics", params={"token": TOKEN}).text
        assert body.count("UID:e-allday@familywall-mcp") == 1

    def test_requests_62_days_around_today(self, config: AppConfig) -> None:
        calls: list[dict[str, str]] = []

        class Recording(FakeTransport):
            async def call(self, endpoint: str, fields: Mapping[str, str]) -> object:
                calls.append(dict(fields))
                return await super().call(endpoint, fields)

        client, _ = make_feed(config, Recording(EVENTS), [NOW])
        client.get("/calendar.ics", params={"token": TOKEN})
        assert calls[0]["a00from"].startswith("2026-09-07T00:00:00")
        assert calls[-1]["a00to"].startswith("2026-11-08T00:00:00")

    def test_cache_serves_repeat_requests_then_expires(self, config: AppConfig) -> None:
        transport = FakeTransport(EVENTS)
        clock = [NOW]
        client, _ = make_feed(config, transport, clock)
        client.get("/calendar.ics", params={"token": TOKEN})
        per_fetch = transport.calls
        client.get("/calendar.ics", params={"token": TOKEN})
        assert transport.calls == per_fetch
        clock[0] = NOW + timedelta(minutes=6)
        client.get("/calendar.ics", params={"token": TOKEN})
        assert transport.calls == 2 * per_fetch

    def test_upstream_failure_serves_stale_copy_then_503(self, config: AppConfig) -> None:
        transport = FakeTransport(EVENTS)
        clock = [NOW]
        client, _ = make_feed(config, transport, clock)
        first = client.get("/calendar.ics", params={"token": TOKEN}).text
        transport.error = TransportError()
        clock[0] = NOW + timedelta(minutes=6)
        stale = client.get("/calendar.ics", params={"token": TOKEN})
        assert stale.status_code == 200 and stale.text == first
        fresh = client.get("/calendar.ics", params={"token": TOKEN, "member": "bob"})
        assert fresh.status_code == 503


class TestLogRedaction:
    def test_access_log_args_lose_the_token(self) -> None:
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("192.168.0.123:5000", "GET", f"/calendar.ics?token={TOKEN}&member=bob", "1.1", 200),
            None,
        )
        assert RedactQueryTokens().filter(record)
        message = record.getMessage()
        assert TOKEN not in message
        assert "/calendar.ics?token=[redacted]&member=bob" in message

    def test_plain_message_is_redacted(self) -> None:
        record = logging.LogRecord(
            "x", logging.INFO, __file__, 1, f"GET /calendar.ics?token={TOKEN}", None, None
        )
        RedactQueryTokens().filter(record)
        assert TOKEN not in record.getMessage()
