"""Console entry point for the FamilyWall MCP server."""

from __future__ import annotations

import argparse
import asyncio
import sys

from familywall_mcp import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="familywall-mcp",
        description="FamilyWall MCP server with family calendar and list management.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command")
    serve = subparsers.add_parser("serve", help="start the MCP server on stdio")
    serve.add_argument("--mode", choices=("stdio", "hosted"), help="optional mode override")
    subparsers.add_parser(
        "agent-token",
        help="generate a static agent token and the SHA-256 digest to configure",
    )
    subparsers.add_parser(
        "feed-token",
        help="generate a calendar feed token and the SHA-256 digest to configure",
    )
    return parser


def generate_agent_token() -> tuple[str, str]:
    """A new agent token and its SHA-256 hex digest (for FAMILYWALL_AGENT_<N>_TOKEN_SHA256)."""
    import hashlib
    import secrets

    from .auth.provider import AGENT_TOKEN_PREFIX

    token = f"{AGENT_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return token, hashlib.sha256(token.encode()).hexdigest()


def generate_feed_token() -> tuple[str, str]:
    """A new feed token and its SHA-256 hex digest (for FAMILYWALL_FEED_<N>_TOKEN_SHA256)."""
    import hashlib
    import secrets

    from .feed import FEED_TOKEN_PREFIX

    token = f"{FEED_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return token, hashlib.sha256(token.encode()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    """Main entry point for the CLI.

    Args:
        argv: Command-line arguments (defaults to sys.argv[1:]).

    Returns:
        Exit code.
    """
    args = build_parser().parse_args(argv)
    if args.command == "agent-token":
        # The token goes only to the agent; configure only the digest.
        token, digest = generate_agent_token()
        print(f"token={token}")
        print(f"sha256={digest}")
        return 0
    if args.command == "feed-token":
        # The token goes only into the feed URL; configure only the digest.
        token, digest = generate_feed_token()
        print(f"token={token}")
        print(f"sha256={digest}")
        return 0
    if args.command != "serve":
        build_parser().print_help()
        return 0

    # Import and run the server
    try:
        from .server import run_server

        return asyncio.run(run_server())
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"fatal error: {exc}", file=sys.stderr)
        return 1
