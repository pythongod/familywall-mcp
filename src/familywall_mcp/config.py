"""Explicit local/hosted configuration with fail-closed hosted startup."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from .errors import ConfigurationError, ErrorInfo
from .models import Principal

# Hard cap on numbered FAMILYWALL_USER_<N>_* env vars scanned by from_env.
# This deployment is for a small, operator-configured household, not a
# general multi-tenant service; a generous-but-bounded cap keeps a typo'd
# gap-free sequence from scanning indefinitely.
MAX_HOSTED_USERS = 20
MAX_AGENTS = 20
MAX_FEEDS = 20

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


class RuntimeMode(StrEnum):
    STDIO = "stdio"
    HOSTED = "hosted"


class HostedUser(BaseModel):
    """One operator-configured hosted-mode account: an MCP login mapped to
    that person's own FamilyWall credentials.

    Both credential pairs are supplied directly via environment variables
    (FAMILYWALL_USER_<N>_*) by the operator for a small, trusted group of
    invited users. There is no self-service signup, invitation flow, or
    encrypted-at-rest credential database; see
    docs/decisions/0002-simplified-hosted-auth.md for the rationale.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    mcp_username: str = Field(min_length=1, max_length=100)
    mcp_password: SecretStr = Field(repr=False)
    familywall_email: str = Field(min_length=1, max_length=320)
    familywall_password: SecretStr = Field(repr=False)

    @field_validator("mcp_username")
    @classmethod
    def mcp_username_is_safe(cls, value: str) -> str:
        if not _USERNAME_RE.match(value):
            raise ValueError(
                "mcp_username must be 1-100 characters of letters, digits, '.', '_' or '-'"
            )
        return value


class AgentToken(BaseModel):
    """A static bearer token for an automated client (an agent) in hosted mode.

    Agents cannot complete the interactive OAuth login, so each one gets its
    own long random token instead. Only the token's SHA-256 digest is
    configured (FAMILYWALL_AGENT_<N>_TOKEN_SHA256); the token itself is shown
    once when generated and never stored by this service. The token acts as
    the configured hosted user ``subject`` and is read-only unless ``writes``
    is set.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    subject: str = Field(min_length=1, max_length=100)
    writes: bool = False


class FeedToken(BaseModel):
    """A static token for the read-only iCalendar feed (``/calendar.ics``).

    Calendar clients can only carry a secret in the URL, so feeds get their
    own tokens, separate from agent tokens: a feed token never authenticates
    ``/mcp``. Only the SHA-256 digest is configured
    (FAMILYWALL_FEED_<N>_TOKEN_SHA256). The feed reads the calendar of the
    configured hosted user ``subject``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    subject: str = Field(min_length=1, max_length=100)


class AppConfig(BaseModel):
    """Application settings. Construct with ``from_env`` to load environment safely."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: RuntimeMode = RuntimeMode.STDIO
    public_url: str | None = None
    port: int = 8000
    auth_secret_key: SecretStr | None = Field(default=None, repr=False)
    local_subject: str | None = None
    database_path: str = "data/familywall.sqlite3"
    familywall_base_url: str = "https://familywall.example.invalid"
    familywall_email: str | None = None
    familywall_password: SecretStr | None = Field(default=None, repr=False)
    enable_writes: bool = False
    hosted_users: tuple[HostedUser, ...] = ()
    agents: tuple[AgentToken, ...] = ()
    feeds: tuple[FeedToken, ...] = ()
    allowed_redirect_uri_hosts: frozenset[str] = frozenset()
    trust_proxy: bool = False

    @field_validator("public_url")
    @classmethod
    def public_url_is_absolute_https(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("public_url must be an absolute HTTPS URL")
        return value.rstrip("/")

    @field_validator("enable_writes", "trust_proxy", mode="before")
    @classmethod
    def parse_strict_bool(cls, value: object) -> bool:
        """Parse a strict boolean from a string environment variable.

        Only the exact strings 'true' and 'false' (case-insensitive) are valid.
        Anything else — including '1', 'yes', 'TRUE ' (with whitespace), empty
        string, or 'maybe' — raises ValueError.

        Args:
            value: The value from the environment or test (already a bool if set
                programmatically, or a string if from environment).

        Returns:
            The parsed boolean value.

        Raises:
            ValueError: If the string is not exactly 'true' or 'false'.
        """
        if isinstance(value, bool):
            return value
        if not isinstance(value, str):
            raise ValueError(f"value must be a string or bool, not {type(value).__name__}")
        lower = value.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
        raise ValueError(
            f"value must be exactly 'true' or 'false' (case-insensitive); got {value!r}"
        )

    @model_validator(mode="after")
    def validate_mode(self) -> AppConfig:
        if self.mode is RuntimeMode.HOSTED:
            missing = [
                name
                for name, value in (
                    ("PUBLIC_URL", self.public_url),
                    ("AUTH_SECRET_KEY", self.auth_secret_key),
                )
                if value is None or (isinstance(value, SecretStr) and not value.get_secret_value())
            ]
            if missing:
                raise ConfigurationError(
                    ErrorInfo(
                        "hosted_configuration_missing",
                        "Hosted mode is missing required configuration.",
                        "Set the required hosted settings and try again.",
                    )
                )
            assert self.auth_secret_key is not None
            if len(self.auth_secret_key.get_secret_value()) < 32:
                raise ConfigurationError(
                    ErrorInfo(
                        "hosted_key_too_short",
                        "Hosted authentication key does not meet the minimum length.",
                        "Use a randomly generated key of at least 32 characters.",
                    )
                )
            if not self.hosted_users:
                raise ConfigurationError(
                    ErrorInfo(
                        "hosted_users_missing",
                        "Hosted mode requires at least one configured user.",
                        "Set FAMILYWALL_USER_1_MCP_USERNAME and related variables.",
                    )
                )
            if not self.allowed_redirect_uri_hosts:
                raise ConfigurationError(
                    ErrorInfo(
                        "hosted_redirect_hosts_missing",
                        "Hosted mode requires an allowlist of OAuth redirect hosts.",
                        "Set FAMILYWALL_ALLOWED_REDIRECT_URI_HOSTS to the hosts "
                        "clients may redirect to (for example claude.ai,chatgpt.com).",
                    )
                )
            seen: set[str] = set()
            for user in self.hosted_users:
                normalized = user.mcp_username.lower()
                if normalized in seen:
                    raise ConfigurationError(
                        ErrorInfo(
                            "hosted_users_duplicate_username",
                            "Two configured hosted users share the same MCP username.",
                            "Give each FAMILYWALL_USER_<N>_MCP_USERNAME a unique value.",
                        )
                    )
                seen.add(normalized)
            names: set[str] = set()
            digests: set[str] = set()
            for agent in self.agents:
                if self.find_hosted_user(agent.subject) is None:
                    raise ConfigurationError(
                        ErrorInfo(
                            "agent_subject_unknown",
                            f"Agent '{agent.name}' acts as a user that is not configured.",
                            "Set FAMILYWALL_AGENT_<N>_SUBJECT to a configured MCP username.",
                        )
                    )
                if agent.name.lower() in names or agent.token_sha256 in digests:
                    raise ConfigurationError(
                        ErrorInfo(
                            "agent_duplicate",
                            "Two configured agents share a name or a token.",
                            "Give each agent its own name and its own token.",
                        )
                    )
                names.add(agent.name.lower())
                digests.add(agent.token_sha256)
            feed_names: set[str] = set()
            for feed in self.feeds:
                if self.find_hosted_user(feed.subject) is None:
                    raise ConfigurationError(
                        ErrorInfo(
                            "feed_subject_unknown",
                            f"Feed '{feed.name}' reads a user that is not configured.",
                            "Set FAMILYWALL_FEED_<N>_SUBJECT to a configured MCP username.",
                        )
                    )
                # An agent digest here would let one token open both /mcp and the feed.
                if feed.name.lower() in feed_names or feed.token_sha256 in digests:
                    raise ConfigurationError(
                        ErrorInfo(
                            "feed_duplicate",
                            "Two configured feeds or agents share a name or a token.",
                            "Give each feed its own name and its own token.",
                        )
                    )
                feed_names.add(feed.name.lower())
                digests.add(feed.token_sha256)
        elif self.local_subject is None or not self.local_subject.strip():
            raise ConfigurationError(
                ErrorInfo(
                    "stdio_principal_missing",
                    "Stdio mode requires an explicit local principal.",
                    "Set LOCAL_SUBJECT before starting the local process.",
                )
            )
        return self

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> AppConfig:
        """Load only documented ``FAMILYWALL_`` variables; values are never logged."""
        values = os.environ if environ is None else environ
        raw: dict[str, object] = {
            "mode": values.get("FAMILYWALL_MODE", RuntimeMode.STDIO),
            "public_url": values.get("FAMILYWALL_PUBLIC_URL"),
            "port": values.get("FAMILYWALL_PORT", "8000"),
            "auth_secret_key": values.get("FAMILYWALL_AUTH_SECRET_KEY"),
            "local_subject": values.get("FAMILYWALL_LOCAL_SUBJECT"),
            "database_path": values.get("FAMILYWALL_DATABASE_PATH", "data/familywall.sqlite3"),
            "familywall_base_url": values.get(
                "FAMILYWALL_BASE_URL", "https://familywall.example.invalid"
            ),
            "familywall_email": values.get("FAMILYWALL_EMAIL"),
            "familywall_password": values.get("FAMILYWALL_PASSWORD"),
            "enable_writes": values.get("FAMILYWALL_ENABLE_WRITES", "false"),
            "hosted_users": _parse_hosted_users(values),
            "agents": _parse_agents(values),
            "feeds": _parse_feeds(values),
            "allowed_redirect_uri_hosts": _parse_allowed_redirect_uri_hosts(values),
            "trust_proxy": values.get("FAMILYWALL_TRUST_PROXY", "false"),
        }
        try:
            return cls.model_validate(raw)
        except ConfigurationError:
            raise
        except ValueError as exc:
            raise ConfigurationError() from exc

    def require_familywall_credentials(self) -> tuple[str, str]:
        """Return the FamilyWall email and password, or raise ConfigurationError.

        Returns:
            A tuple of (email, password).

        Raises:
            ConfigurationError: If either email or password is missing.
        """
        if not self.familywall_email:
            raise ConfigurationError(
                ErrorInfo(
                    "familywall_email_missing",
                    "FAMILYWALL_EMAIL is required.",
                    "Set FAMILYWALL_EMAIL and try again.",
                )
            )
        if not self.familywall_password:
            raise ConfigurationError(
                ErrorInfo(
                    "familywall_password_missing",
                    "FAMILYWALL_PASSWORD is required.",
                    "Set FAMILYWALL_PASSWORD and try again.",
                )
            )
        return self.familywall_email, self.familywall_password.get_secret_value()

    def local_principal(self) -> Principal:
        if self.mode is not RuntimeMode.STDIO or self.local_subject is None:
            raise ConfigurationError()
        return Principal(subject=self.local_subject)

    def find_hosted_user(self, mcp_username: str) -> HostedUser | None:
        """Return the configured hosted user matching ``mcp_username`` (case-insensitive)."""
        normalized = mcp_username.lower()
        for user in self.hosted_users:
            if user.mcp_username.lower() == normalized:
                return user
        return None


def _parse_hosted_users(values: Mapping[str, str]) -> tuple[dict[str, object], ...]:
    """Parse ``FAMILYWALL_USER_<N>_*`` variables for N = 1.. up to MAX_HOSTED_USERS.

    Numbering must be contiguous starting at 1; the scan stops at the first
    gap. A partially-configured slot (some but not all four fields set)
    raises ConfigurationError rather than silently skipping it.
    """
    users: list[dict[str, object]] = []
    for index in range(1, MAX_HOSTED_USERS + 1):
        prefix = f"FAMILYWALL_USER_{index}_"
        fields: dict[str, object] = {
            "mcp_username": values.get(f"{prefix}MCP_USERNAME"),
            "mcp_password": values.get(f"{prefix}MCP_PASSWORD"),
            "familywall_email": values.get(f"{prefix}FW_EMAIL"),
            "familywall_password": values.get(f"{prefix}FW_PASSWORD"),
        }
        present = [name for name, value in fields.items() if value]
        if not present:
            break
        if len(present) != len(fields):
            missing = sorted(set(fields) - set(present))
            raise ConfigurationError(
                ErrorInfo(
                    "hosted_user_incomplete",
                    f"{prefix}* is missing required fields: {', '.join(missing)}.",
                    f"Set all of {prefix}MCP_USERNAME, {prefix}MCP_PASSWORD, "
                    f"{prefix}FW_EMAIL, {prefix}FW_PASSWORD.",
                )
            )
        users.append(fields)
    return tuple(users)


def _parse_agents(values: Mapping[str, str]) -> tuple[dict[str, object], ...]:
    """Parse ``FAMILYWALL_AGENT_<N>_*`` variables for N = 1.. up to MAX_AGENTS.

    Numbering is contiguous from 1; the scan stops at the first slot with no
    fields. NAME, TOKEN_SHA256 and SUBJECT are required; WRITES defaults to
    false. A partially configured slot raises ConfigurationError.
    """
    agents: list[dict[str, object]] = []
    for index in range(1, MAX_AGENTS + 1):
        prefix = f"FAMILYWALL_AGENT_{index}_"
        fields: dict[str, object] = {
            "name": values.get(f"{prefix}NAME"),
            "token_sha256": values.get(f"{prefix}TOKEN_SHA256"),
            "subject": values.get(f"{prefix}SUBJECT"),
        }
        present = [name for name, value in fields.items() if value]
        if not present:
            break
        if len(present) != len(fields):
            missing = sorted(set(fields) - set(present))
            raise ConfigurationError(
                ErrorInfo(
                    "agent_incomplete",
                    f"{prefix}* is missing required fields: {', '.join(missing)}.",
                    f"Set all of {prefix}NAME, {prefix}TOKEN_SHA256, {prefix}SUBJECT.",
                )
            )
        fields["token_sha256"] = str(fields["token_sha256"]).strip().lower()
        fields["writes"] = values.get(f"{prefix}WRITES", "false")
        agents.append(fields)
    return tuple(agents)


def _parse_feeds(values: Mapping[str, str]) -> tuple[dict[str, object], ...]:
    """Parse ``FAMILYWALL_FEED_<N>_*`` variables for N = 1.. up to MAX_FEEDS.

    Numbering is contiguous from 1, as for agents. NAME, TOKEN_SHA256 and
    SUBJECT are all required; a partially configured slot raises
    ConfigurationError.
    """
    feeds: list[dict[str, object]] = []
    for index in range(1, MAX_FEEDS + 1):
        prefix = f"FAMILYWALL_FEED_{index}_"
        fields: dict[str, object] = {
            "name": values.get(f"{prefix}NAME"),
            "token_sha256": values.get(f"{prefix}TOKEN_SHA256"),
            "subject": values.get(f"{prefix}SUBJECT"),
        }
        present = [name for name, value in fields.items() if value]
        if not present:
            break
        if len(present) != len(fields):
            missing = sorted(set(fields) - set(present))
            raise ConfigurationError(
                ErrorInfo(
                    "feed_incomplete",
                    f"{prefix}* is missing required fields: {', '.join(missing)}.",
                    f"Set all of {prefix}NAME, {prefix}TOKEN_SHA256, {prefix}SUBJECT.",
                )
            )
        fields["token_sha256"] = str(fields["token_sha256"]).strip().lower()
        feeds.append(fields)
    return tuple(feeds)


def _parse_allowed_redirect_uri_hosts(values: Mapping[str, str]) -> frozenset[str]:
    raw = values.get("FAMILYWALL_ALLOWED_REDIRECT_URI_HOSTS", "")
    return frozenset(host.strip() for host in raw.split(",") if host.strip())
