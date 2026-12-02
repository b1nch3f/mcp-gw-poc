"""Settings from environment variables."""

import os
from dataclasses import dataclass, field


def _env(key: str, default: str) -> str:
    return os.environ.get(key, default)


@dataclass(frozen=True)
class Settings:
    host: str = _env("AGENT_HOST", "0.0.0.0")
    port: int = int(_env("AGENT_PORT", "8000"))
    # Keycloak (stand-in for Entra ID). Tokens carry the public issuer; keys and
    # token exchange use the in-cluster address.
    issuer: str = _env("AGENT_OIDC_ISSUER", "http://localhost:8180/realms/poc")
    keycloak_url: str = _env("AGENT_KEYCLOAK_URL", "http://localhost:8180/realms/poc")
    client_id: str = _env("AGENT_CLIENT_ID", "agent-backend")
    client_secret: str = _env("AGENT_CLIENT_SECRET", "")
    chat_client_id: str = _env("AGENT_CHAT_CLIENT_ID", "chat-ui")
    gateway_audience: str = _env("AGENT_GATEWAY_AUDIENCE", "mcp-gateway")
    # MCP gateway, reached through the Istio ingress.
    gateway_url: str = _env("AGENT_GATEWAY_URL", "http://localhost:18080")
    servers: tuple[str, ...] = field(default_factory=lambda: tuple(_env("AGENT_MCP_SERVERS", "devices").split(",")))
    allowed_origin: str = _env("AGENT_ALLOWED_ORIGIN", "http://localhost:8080")
    # Claude
    model: str = _env("AGENT_MODEL", "claude-haiku-5-5")
    effort: str = _env("AGENT_EFFORT", "low")


settings = Settings()
