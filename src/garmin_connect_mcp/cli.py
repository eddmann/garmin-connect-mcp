"""Command-line entry point for Garmin Connect MCP."""

import sys


def _configure_stdio() -> None:
    """Force UTF-8 console output so Windows paths with non-ASCII don't explode."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="backslashreplace")


def main() -> None:
    """Run the MCP server or a supported subcommand."""
    _configure_stdio()
    args = sys.argv[1:]

    if not args:
        from .server import main as server_main

        server_main()
        return

    if args == ["auth"]:
        from .scripts.setup_auth import main as auth_main

        auth_main()
        return

    if args[0] in {"-h", "--help", "help"}:
        print("Usage: garmin-connect-mcp [auth]")
        return

    print(f"Unknown command: {args[0]}", file=sys.stderr)
    print("Usage: garmin-connect-mcp [auth]", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
