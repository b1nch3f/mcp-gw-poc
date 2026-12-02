#!/bin/sh
# Port-forwards for using the PoC from this machine's browser. All listen on
# 127.0.0.1 only. Ctrl-C stops them all.
#
#   http://localhost:8080    chat UI
#   http://localhost:8180    Keycloak (sign-in)
#   http://localhost:18100   agent backend
#   http://localhost:18081   gateway UI API (approval cards, passkeys)
#   http://localhost:18080   Istio ingress (gateway MCP endpoint), for scripts
#
# kubectl port-forward exits for good when one connection breaks (for example
# when the browser cancels a request), so each forward is restarted if it exits.
set -u
export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
pids=""
forward() {
  (
    while :; do
      kubectl -n "$1" port-forward --address 127.0.0.1 "$2" "$3" >/dev/null 2>&1
      echo "$(date +%T) port-forward $2 ($3) stopped; restarting" >&2
      sleep 1
    done
  ) &
  pids="$pids $!"
}
forward chat-ui svc/chat-ui 8080:8080
forward identity-dev svc/keycloak 8180:8080
forward agents svc/agent-backend 18100:8000
forward mcp-gateway svc/mcp-gateway 18081:8081
forward istio-system svc/istio-ingressgateway 18080:80
cleanup() {
  for p in $pids; do pkill -P "$p" 2>/dev/null; kill "$p" 2>/dev/null; done
  exit 0
}
trap cleanup INT TERM
echo "Open http://localhost:8080 (Ctrl-C to stop)"
wait
