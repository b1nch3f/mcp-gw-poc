"""Device tools for the MCP gateway PoC."""


def main() -> None:
    from devices_mcp.server import run

    run()
