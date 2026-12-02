"""Exercise the PoC identity flow against Keycloak on http://localhost:8180.

Run with a port-forward:  kubectl -n identity-dev port-forward svc/keycloak 8180:8080
Set TOKENS_OUT=<file> to save the three tokens for the gateway's integration test.

1. Alice signs in to chat-ui (authorization code + PKCE), as a browser would.
2. agent-backend exchanges her token for one meant for mcp-gateway.
3. agent-backend gets its own token (client credentials), as a background agent.
"""
import base64, hashlib, html, http.cookiejar, json, os, re, sys, urllib.parse, urllib.request

KC = "http://localhost:8180/realms/poc/protocol/openid-connect"
REDIRECT = "http://localhost:8080/callback"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class LocalhostPolicy(http.cookiejar.DefaultCookiePolicy):
    """Browsers treat http://localhost as secure and send Secure cookies to it."""
    def return_ok_secure(self, cookie, request):
        return True


jar = http.cookiejar.CookieJar(policy=LocalhostPolicy())
browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def claims(tok):
    part = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def post(url, data, auth=None):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode())
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{url} -> {e.code}: {e.read().decode()}")


def summary(label, tok):
    c = claims(tok)
    keep = {k: c.get(k) for k in ("iss", "sub", "preferred_username", "azp", "aud", "exp")}
    print(f"{label}: {json.dumps(keep)}")
    return c


# 1. Browser sign-in with PKCE
verifier = b64url(os.urandom(32))
challenge = b64url(hashlib.sha256(verifier.encode()).digest())
auth_url = KC + "/auth?" + urllib.parse.urlencode({
    "client_id": "chat-ui", "response_type": "code", "scope": "openid",
    "redirect_uri": REDIRECT, "state": "s1",
    "code_challenge": challenge, "code_challenge_method": "S256",
})
page = browser.open(auth_url).read().decode()
action = html.unescape(re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page).group(1))
try:
    browser.open(action, data=urllib.parse.urlencode({"username": "alice", "password": "alice-dev"}).encode())
    sys.exit("login did not redirect")
except urllib.error.HTTPError as e:
    location = e.headers["Location"]
    if not location:
        body = e.read().decode(errors="replace")
        msg = re.findall(r'(?:kc-feedback-text|alert-error|instruction)[^>]*>([^<]+)', body)
        sys.exit(f"login returned {e.code}: {msg[:3] or body[:400]}")
code = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)["code"][0]
chat = post(KC + "/token", {
    "grant_type": "authorization_code", "client_id": "chat-ui", "code": code,
    "redirect_uri": REDIRECT, "code_verifier": verifier,
})["access_token"]
c1 = summary("1. chat-ui token for alice", chat)

# 2. Token exchange by agent-backend
exch = post(KC + "/token", {
    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
    "subject_token": chat,
    "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
    "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
    "audience": "mcp-gateway",
}, auth=("agent-backend", "agent-backend-dev-secret"))["access_token"]
c2 = summary("2. exchanged token for the gateway", exch)

# 3. Background agent token
svc = post(KC + "/token", {"grant_type": "client_credentials"},
           auth=("agent-backend", "agent-backend-dev-secret"))["access_token"]
c3 = summary("3. agent-backend's own token", svc)

aud = lambda c: c["aud"] if isinstance(c["aud"], list) else [c["aud"]]
checks = {
    "chat token is for agent-backend": "agent-backend" in aud(c1),
    "chat token is NOT for mcp-gateway": "mcp-gateway" not in aud(c1),
    "exchanged token is for mcp-gateway": "mcp-gateway" in aud(c2),
    "exchanged token names alice": c2["sub"] == c1["sub"],
    "exchanged token names agent-backend as azp": c2["azp"] == "agent-backend",
    "service token is for mcp-gateway": "mcp-gateway" in aud(c3),
    "service token is not alice": c3["sub"] != c1["sub"],
    "issuer is fixed to localhost:8180": c1["iss"] == c2["iss"] == "http://localhost:8180/realms/poc",
}
out = os.environ.get("TOKENS_OUT")
if out:
    with open(out, "w") as f:
        json.dump({"chat": chat, "exchanged": exch, "service": svc}, f)
    os.chmod(out, 0o600)

for k, v in checks.items():
    print(("PASS " if v else "FAIL ") + k)
sys.exit(0 if all(checks.values()) else 1)
