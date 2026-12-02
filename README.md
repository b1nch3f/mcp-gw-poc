# MCP Gateway PoC

Everything around the MCP gateway (`../mcp-gateway-service`) needed to run the "reboot R7" flow end to end in k3s.

Design docs: `../runtime_hook/*.design.md`.

| Folder | What | Status |
|---|---|---|
| `deploy/identity` | Keycloak, standing in for Microsoft Entra ID: realm `poc`, employees, the chat UI, agent backend and gateway clients, and token exchange | Running and tested |
| `agent/` | Agent backend (Python, uv): FastAPI + LangGraph, Claude Haiku 5.5 through the Anthropic SDK; pauses for confirmation, passes on signed responses itself, reports real outcomes | Deployed in `agents`; tested with real Haiku |
| `chat-ui/` | Chat page (static, nginx): sign-in with PKCE, chat, approval card from the gateway, real browser passkeys | Deployed; needs a browser test |
| `mcp/` | FastMCP device tools (`get_device`, `reboot_device`, `get_operation_status`) that call BFA over gRPC and pass on the gateway's correlation ID and approver | Running and tested |
| `proto/` | BFA's gRPC contract (`buf generate`) | Done |
| `bfa/` | BFA gRPC service (Go): approver permission checks, one active operation per device, outbox to a Valkey stream | Running and tested |
| `workers/reboot/` | Reboot worker (Go): reads the Valkey stream, runs each reboot at most once, confirms the restart by uptime, records SUCCEEDED / FAILED / UNKNOWN | Running and tested |
| `device-driver/` | Device driver (Rust, russh + axum): sends one reboot over SSH, reports whether it was sent; reads uptime | Running and tested |
| `router-sim/` | OpenWrt 25.12.6 in QEMU (software emulation, no privileges), key-only SSH | Running (R1–R3) |

## Rules for every manifest

- **Nothing is exposed outside the machine.** Services are `ClusterIP` only. Use `kubectl port-forward`, which listens on 127.0.0.1.
- **Every pod sets the `k3s-container` AppArmor profile for the whole pod.** See `../mcp-gateway-service/deploy/dev/apparmor`.

## Identity (Keycloak)

```sh
kubectl apply -f deploy/identity/keycloak.yaml
kubectl -n identity-dev create configmap keycloak-realm --from-file=deploy/identity/realm-poc.json \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n identity-dev port-forward svc/keycloak 8180:8080
python3 deploy/identity/check_tokenflow.py
```

Development-only accounts: employees `alice` / `alice-dev` and `bob` / `bob-dev`; user admin `uma` / `uma-dev`; rule admin `rick` / `rick-dev`; Keycloak admin `admin` / `admin-dev`.

## BFA and the devices MCP server

```sh
# Images (from this folder)
B="buildctl --addr unix:///run/buildkit/buildkitd.sock build --frontend dockerfile.v0"
$B --local context=. --local dockerfile=bfa --output type=image,name=docker.io/local/bfa:dev
(cd mcp && $B --local context=. --local dockerfile=. --output type=image,name=docker.io/local/devices-mcp:dev)

kubectl apply -f deploy/bfa/infra.yaml -f deploy/bfa/bfa.yaml -f deploy/mcp/devices.yaml
```

Access: only the gateway can call the devices MCP server; only that server can call BFA; only BFA and the reboot worker can use BFA's PostgreSQL and Valkey. Checked from a pod in the mesh: direct calls to the MCP server and BFA get 403.

Valkey keeps an append-only file, but on a temporary volume: queued jobs survive a container restart, not a pod replacement.

## End-to-end test

Port-forwards: `istio-system svc/istio-ingressgateway 18080:80`, `mcp-gateway svc/mcp-gateway 18081:8081`, `identity-dev svc/keycloak 8180:8080`, `mcp-servers svc/devices-mcp 18000:8000`.

```sh
cd scripts
python3 register_devices.py      # Rick registers the server and tools at the gateway
uv run --script e2e_reboot.py    # enrol passkeys, reboot R1 with confirmation, check BFA and the queue
```

The test uses software passkeys (`pocauth.SoftPasskey`) that produce real WebAuthn signatures, and waits for the real reboot of router-0 (about 50 seconds).

## Routers, driver and worker

```sh
# Images
B="buildctl --addr unix:///run/buildkit/buildkitd.sock build --frontend dockerfile.v0"
(cd router-sim && $B --local context=. --local dockerfile=. --output type=image,name=docker.io/local/router-sim:dev)
(cd device-driver && $B --local context=. --local dockerfile=. --output type=image,name=docker.io/local/device-driver:dev)
(cd workers/reboot && $B --local context=. --local dockerfile=. --output type=image,name=docker.io/local/reboot-worker:dev)

kubectl apply -f deploy/devices/routers.yaml
kubectl -n bfa create secret generic device-driver-ssh --from-file=driver_ed25519=router-sim/dev-keys/driver_ed25519
kubectl apply -f deploy/devices/driver-worker.yaml
```

- The driver's SSH key in `router-sim/dev-keys` is a development key. Its private half is excluded from git.
- QEMU's translation cache is capped at 64 MiB; without the cap the router pods were killed for using too much memory.
- **Istio checks TCP access rules only when the client sends data.** SSH is server-first, so any pod could open a connection to a router and read its SSH greeting. A Kubernetes NetworkPolicy now allows connections to the routers only from the driver's pods.
- Routers' SSH host keys are not pinned yet: the driver accepts any host key and logs its fingerprint. The connection is inside Istio mTLS.

**Resolving UNKNOWN.** An UNKNOWN operation keeps its device locked until a person checks the device. For now this is a manual database update in BFA, for example after confirming the reboot was never sent:

```sh
kubectl -n bfa exec deploy/bfa-postgres -c postgres -- psql -U bfa -c \
  "UPDATE operations SET status='FAILED', detail='operator check: ...' WHERE correlation_id='ex-...' AND status='UNKNOWN'"
```

## Agent backend

`agent/` reads `ANTHROPIC_API_KEY` from `agent/.env` (readable only by its owner, excluded from git). The model is `claude-haiku-5-5` at effort `low`, called with the official `anthropic` SDK; LangGraph runs the conversation.

- The model sees only the MCP servers' tools. `submit_approval` and `get_execution_result` are called by the backend's own code.
- When a tool returns `PENDING`, the graph pauses (LangGraph interrupt). Each `GET /v1/threads/{id}` checks the action once; when it reaches a final state, the graph resumes and Claude reports the outcome.
- The chat token is checked (audience `agent-backend`, issued to `chat-ui`) and exchanged per request for a gateway token. Tokens are never stored. Conversations are in memory and belong to the employee who started them.

```sh
cd agent && uv run pytest                      # graph tests, no network
# Live, with the port-forwards above and Keycloak's:
(set -a; . ./.env; set +a; AGENT_PORT=18100 AGENT_CLIENT_SECRET=agent-backend-dev-secret uv run agent-backend) &
cd ../scripts && uv run --script e2e_chat.py   # real Haiku: status, reboot with confirmation, refused reboot
```

## Try it in a browser

```sh
cd scripts
./dev-forward.sh            # in one terminal; keep it running
python3 issue_code.py alice # in another: prints Alice's enrolment code
```

1. Open http://localhost:8080 and sign in as `alice` / `alice-dev`.
2. **Register passkey** -> enter the code -> follow the browser's prompt.
3. Ask "What's the status of R1?", then "Please reboot R1".
4. Check the card (it comes from the gateway) and **Confirm with passkey**. The reply arrives when the router is back, about a minute later.

The agent's namespace (`agents`) can reach only the Istio ingress, Keycloak and api.anthropic.com (Istio `Sidecar` + `ServiceEntry`). Checked: the MCP server, BFA, routers, the gateway's UI API and other internet sites are refused.
