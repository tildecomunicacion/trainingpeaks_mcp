"""CLI entry point for TrainingPeaks MCP Server."""

import sys
from tp_mcp.server import run_server

def main() -> int:
    """Main CLI entry point.

    Starts the MCP server directly. This ensures that even if the IDE launches
    the command without any arguments or with arbitrary flags, the server starts
    up immediately on standard I/O instead of printing help messages to stdout.
    """
    return run_server()

if __name__ == "__main__":
    sys.exit(main())
