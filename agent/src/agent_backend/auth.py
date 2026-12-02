"""Employee identity (agent_architecture.design.md §7.2).

The chat UI sends a token meant only for this backend. The backend checks it,
then exchanges it at the identity provider for a token that works only at the
MCP gateway. Tokens are used for one request and never stored.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import jwt

from agent_backend.config import settings


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Employee:
    subject: str
    username: str
    chat_token: str


_jwks = jwt.PyJWKClient(f"{settings.keycloak_url}/protocol/openid-connect/certs", cache_keys=True)


def verify_chat_token(authorization: str | None) -> Employee:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthError("sign in required")
    token = authorization[7:].strip()
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256", "ES256", "PS256"], audience=settings.client_id,
                            issuer=settings.issuer, options={"require": ["exp", "sub", "aud", "iss"]})
    except jwt.PyJWTError as e:
        raise AuthError(f"invalid token: {e}") from None
    if claims.get("azp") != settings.chat_client_id:
        raise AuthError("token was not issued to the chat UI")
    return Employee(subject=claims["sub"], username=claims.get("preferred_username", ""), chat_token=token)


async def gateway_token(employee: Employee) -> str:
    """Exchange the employee's chat token for a gateway token (Entra on-behalf-of in production)."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            f"{settings.keycloak_url}/protocol/openid-connect/token",
            auth=(settings.client_id, settings.client_secret),
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": employee.chat_token,
                "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "audience": settings.gateway_audience,
            },
        )
    if r.status_code != 200:
        raise AuthError(f"token exchange failed: HTTP {r.status_code}")
    return r.json()["access_token"]
