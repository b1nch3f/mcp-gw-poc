"""Chat agent backend for the MCP gateway PoC (agent_architecture.design.md §4)."""


def main() -> None:
    import uvicorn

    from agent_backend.config import settings

    uvicorn.run("agent_backend.app:app", host=settings.host, port=settings.port)
