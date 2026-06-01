"""Stdio transport entry point for local usage."""

import os
from pathlib import Path

from dotenv import load_dotenv

from .server import create_mcp_server


def main():
    """Run the MCP server with stdio transport."""
    # Load .env from the project root (parent of this package directory).
    project_root = Path(__file__).parent.parent
    load_dotenv(project_root / ".env")

    if not os.getenv("SLACK_BOT_TOKEN"):
        raise RuntimeError(
            "SLACK_BOT_TOKEN environment variable not set. "
            "Copy .env.example to .env and add your xoxb- bot token."
        )

    create_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
