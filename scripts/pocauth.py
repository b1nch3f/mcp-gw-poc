"""Shared helpers for PoC scripts: Keycloak sign-in (as a browser would, with
PKCE), token exchange, HTTP/JSON calls, and a software passkey."""
from __future__ import annotations

import base64
import hashlib
import html
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

KC = os.environ.get("POC_KEYCLOAK", "http://localhost:8180") + "/realms/poc/protocol/openid-connect"
AGENT = os.environ.get("POC_AGENT_ENDPOINT", "http://localhost:18080/mcp")
UI = os.environ.get("POC_GATEWAY_UI", "http://localhost:18081")
ORIGIN = "http://localhost:8080"
RP_ID = "localhost"


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class _LocalhostPolicy(http.cookiejar.DefaultCookiePolicy):
    def return_ok_secure(self, cookie, request):  # browsers send Secure cookies to http://localhost
        return True


def request(method, url, *, form=None, body=None, token=None, basic=None):
    data, headers = None, {}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    if basic:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
    r = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw.decode(errors="replace")[:300]


def login(user: str, password: str, client: str) -> str:
    """Sign in with authorization code + PKCE and return an access token."""
    jar = http.cookiejar.CookieJar(policy=_LocalhostPolicy())
    br = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect)
    verifier = b64url(os.urandom(32))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    redirect = ORIGIN + "/callback"
    page = br.open(KC + "/auth?" + urllib.parse.urlencode({
        "client_id": client, "response_type": "code", "scope": "openid", "redirect_uri": redirect,
        "state": "s", "code_challenge": challenge, "code_challenge_method": "S256"})).read().decode()
    action = html.unescape(re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page).group(1))
    try:
        br.open(action, data=urllib.parse.urlencode({"username": user, "password": password}).encode())
        sys.exit("sign-in did not redirect")
    except urllib.error.HTTPError as e:
        location = e.headers["Location"]
    code = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)["code"][0]
    _, tok = request("POST", KC + "/token", form={"grant_type": "authorization_code", "client_id": client,
                                                  "code": code, "redirect_uri": redirect, "code_verifier": verifier})
    return tok["access_token"]


def exchange_for_gateway(chat_token: str) -> str:
    """What the agent backend does: exchange the employee's chat token for a gateway token."""
    _, tok = request("POST", KC + "/token", form={
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange", "subject_token": chat_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token", "audience": "mcp-gateway"},
        basic=("agent-backend", "agent-backend-dev-secret"))
    return tok["access_token"]


def mcp(server: str, token: str, method: str, params: dict | None = None):
    return request("POST", f"{AGENT}/{server}", token=token,
                   body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def call_tool(server: str, token: str, name: str, args: dict) -> dict:
    _, r = mcp(server, token, "tools/call", {"name": name, "arguments": args})
    return r.get("result") or {"isError": True, "error": r.get("error")}


class SoftPasskey:
    """A software passkey: real P-256 keys, real WebAuthn messages, user verification flag set."""

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric import ec

        self._ec = ec
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.count = 0
        self.user_handle = b""

    def _auth_data(self, flags: int, attested: bytes = b"") -> bytes:
        return hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big") + attested

    def register(self, options: dict) -> dict:
        import cbor2

        pk = options["publicKey"]
        self.user_handle = unb64url(pk["user"]["id"])
        cdj = json.dumps({"type": "webauthn.create", "challenge": pk["challenge"], "origin": ORIGIN,
                          "crossOrigin": False}).encode()
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        attested = bytes(16) + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": self._auth_data(0x01 | 0x04 | 0x40, attested)})
        return {"id": b64url(self.cred_id), "rawId": b64url(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64url(cdj), "attestationObject": b64url(att), "transports": ["internal"]}}

    def sign(self, options: dict) -> dict:
        from cryptography.hazmat.primitives import hashes

        pk = options["publicKey"]
        cdj = json.dumps({"type": "webauthn.get", "challenge": pk["challenge"], "origin": ORIGIN,
                          "crossOrigin": False}).encode()
        self.count += 1
        ad = self._auth_data(0x01 | 0x04)
        sig = self.key.sign(ad + hashlib.sha256(cdj).digest(), self._ec.ECDSA(hashes.SHA256()))
        return {"id": b64url(self.cred_id), "rawId": b64url(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64url(cdj), "authenticatorData": b64url(ad),
                             "signature": b64url(sig), "userHandle": b64url(self.user_handle)}}
