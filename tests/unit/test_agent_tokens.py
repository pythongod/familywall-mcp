"""Static bearer tokens for agents in hosted mode: configuration, matching, read-only."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from tests.unit.test_oauth_provider import _hosted_config
from tests.unit.test_tools import FakeSessionPool, create_discovered_family, create_registry

from familywall_mcp.auth.provider import (
    DEFAULT_SCOPE,
    READ_ONLY_SCOPE,
    FamilyWallAuthProvider,
)
from familywall_mcp.auth.storage import OAuthSqliteStore
from familywall_mcp.cli import generate_agent_token
from familywall_mcp.config import AppConfig
from familywall_mcp.errors import ConfigurationError
from familywall_mcp.tools.registry import ErrorResponse

TOKEN = "fwa_test-token-for-unit-tests-only"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()


def agent_env(index: int = 1, **overrides: str) -> dict[str, str]:
    env = {
        f"FAMILYWALL_AGENT_{index}_NAME": "hermes",
        f"FAMILYWALL_AGENT_{index}_TOKEN_SHA256": DIGEST,
        f"FAMILYWALL_AGENT_{index}_SUBJECT": "alice",
    }
    env.update(overrides)
    return env


async def provider_for(config: AppConfig, tmp_path: Path) -> FamilyWallAuthProvider:
    store = OAuthSqliteStore(tmp_path / "oauth.sqlite3")
    await store.initialise()
    assert config.public_url is not None
    return FamilyWallAuthProvider(config, store, config.public_url)


class TestAgentConfig:
    def test_agent_parses_read_only_by_default(self) -> None:
        config = _hosted_config(**agent_env())
        assert len(config.agents) == 1
        agent = config.agents[0]
        assert (agent.name, agent.subject, agent.writes) == ("hermes", "alice", False)

    def test_writes_can_be_enabled_per_agent(self) -> None:
        config = _hosted_config(**agent_env(**{"FAMILYWALL_AGENT_1_WRITES": "true"}))
        assert config.agents[0].writes is True

    def test_incomplete_agent_is_refused(self) -> None:
        env = agent_env()
        del env["FAMILYWALL_AGENT_1_SUBJECT"]
        with pytest.raises(ConfigurationError):
            _hosted_config(**env)

    def test_unknown_subject_is_refused(self) -> None:
        with pytest.raises(ConfigurationError):
            _hosted_config(**agent_env(**{"FAMILYWALL_AGENT_1_SUBJECT": "mallory"}))

    def test_malformed_digest_is_refused(self) -> None:
        with pytest.raises(ConfigurationError):
            _hosted_config(**agent_env(**{"FAMILYWALL_AGENT_1_TOKEN_SHA256": "abc"}))

    def test_duplicate_token_is_refused(self) -> None:
        env = {**agent_env(1), **agent_env(2, **{"FAMILYWALL_AGENT_2_NAME": "grok"})}
        with pytest.raises(ConfigurationError):
            _hosted_config(**env)

    def test_config_repr_never_shows_the_digest(self) -> None:
        assert DIGEST not in repr(_hosted_config(**agent_env()))


class TestAgentTokenMatching:
    async def test_matching_token_acts_as_its_subject_read_only(self, tmp_path: Path) -> None:
        provider = await provider_for(_hosted_config(**agent_env()), tmp_path)

        token = await provider.load_access_token(TOKEN)

        assert token is not None
        assert token.subject == "alice"
        assert token.client_id == "agent:hermes"
        assert token.scopes == [DEFAULT_SCOPE, READ_ONLY_SCOPE]
        assert token.resource == "https://mcp.example.invalid/mcp"
        assert token.expires_at is None

    async def test_write_enabled_agent_has_no_read_only_scope(self, tmp_path: Path) -> None:
        config = _hosted_config(**agent_env(**{"FAMILYWALL_AGENT_1_WRITES": "true"}))
        provider = await provider_for(config, tmp_path)

        token = await provider.load_access_token(TOKEN)

        assert token is not None
        assert token.scopes == [DEFAULT_SCOPE]

    async def test_unknown_agent_token_is_rejected(self, tmp_path: Path) -> None:
        provider = await provider_for(_hosted_config(**agent_env()), tmp_path)

        assert await provider.load_access_token("fwa_not-a-configured-token") is None

    async def test_no_agents_means_no_agent_tokens(self, tmp_path: Path) -> None:
        provider = await provider_for(_hosted_config(), tmp_path)

        assert await provider.load_access_token(TOKEN) is None

    def test_generated_token_matches_its_digest(self) -> None:
        token, digest = generate_agent_token()
        assert token.startswith("fwa_")
        assert len(token) > 40
        assert hashlib.sha256(token.encode()).hexdigest() == digest


def _as(scopes: list[str]) -> object:
    return auth_context_var.set(
        AuthenticatedUser(
            AccessToken(token="t", client_id="agent:x", scopes=scopes, subject="alice")
        )
    )


class TestReadOnlyEnforcement:
    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("_add_list_item", ("taskList/1", "Milk")),
            ("_set_list_item_checked", ("task/1", True)),
            ("_create_calendar_event", ("X", "2026-10-06T10:00")),
            ("_delete_calendar_event", ("event/1", "2026-10-06")),
            ("_delete_list", ("taskList/9", "Camping trip")),
        ],
    )
    async def test_read_only_token_cannot_write(self, method: str, args: tuple) -> None:
        registry, pool = create_registry(_writes_on(), create_discovered_family())
        reset = _as([DEFAULT_SCOPE, READ_ONLY_SCOPE])
        try:
            result = await getattr(registry, method)(*args)
        finally:
            auth_context_var.reset(reset)  # type: ignore[arg-type]

        assert isinstance(result, ErrorResponse)
        assert result.error_code == "read_only_token"
        assert pool.calls == []

    async def test_read_only_token_can_still_read(self) -> None:
        registry, _ = create_registry(_writes_on(), create_discovered_family())
        reset = _as([DEFAULT_SCOPE, READ_ONLY_SCOPE])
        try:
            result = await registry._list_shopping_lists()
        finally:
            auth_context_var.reset(reset)  # type: ignore[arg-type]

        assert not isinstance(result, ErrorResponse)

    async def test_status_reports_writes_disabled_for_a_read_only_token(self) -> None:
        registry, _ = create_registry(_writes_on(), create_discovered_family())
        reset = _as([DEFAULT_SCOPE, READ_ONLY_SCOPE])
        try:
            status = await registry._get_connection_status()
        finally:
            auth_context_var.reset(reset)  # type: ignore[arg-type]

        assert not isinstance(status, ErrorResponse)
        assert status.writes_enabled is False

    async def test_status_reports_writes_enabled_for_a_full_token(self) -> None:
        registry, _ = create_registry(_writes_on(), create_discovered_family())
        reset = _as([DEFAULT_SCOPE])
        try:
            status = await registry._get_connection_status()
        finally:
            auth_context_var.reset(reset)  # type: ignore[arg-type]

        assert not isinstance(status, ErrorResponse)
        assert status.writes_enabled is True

    async def test_full_token_can_write(self) -> None:
        registry, pool = create_registry(_writes_on(), create_discovered_family())
        reset = _as([DEFAULT_SCOPE])
        try:
            result = await registry._set_list_item_checked("task/1", True)
        finally:
            auth_context_var.reset(reset)  # type: ignore[arg-type]

        assert not isinstance(result, ErrorResponse)
        assert isinstance(pool, FakeSessionPool)

    async def test_hosted_mode_refuses_writes_without_access_token(self) -> None:
        registry, pool = create_registry(_hosted_writes_on(), create_discovered_family())
        result = await registry._set_list_item_checked("task/1", True)
        assert isinstance(result, ErrorResponse)
        assert result.error_code == "authentication_required"
        assert pool.calls == []


def _writes_on() -> AppConfig:
    from tests.unit.test_tools import _writes_config

    return _writes_config(True)


def _hosted_writes_on() -> AppConfig:
    return _hosted_config(FAMILYWALL_ENABLE_WRITES="true")
