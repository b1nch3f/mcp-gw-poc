"""Register the devices MCP server and its tools at the gateway, as Rick (rule admin).

Input schemas come from the MCP server itself (tools/list), read through a
port-forward to the server: kubectl -n mcp-servers port-forward svc/devices-mcp 18000:8000
"""
import json
import sys
import urllib.request

from pocauth import UI, login, request

MCP_URL = "http://localhost:18000/mcp"
IN_CLUSTER_URL = "http://devices-mcp.mcp-servers.svc.cluster.local:8000/mcp"

SETTINGS = {
    "reboot_device": {"setting": "REQUIRE_APPROVAL", "allowed_agents": ["agent-backend"],
                      "expiry_seconds": 600, "poll_interval_seconds": 5},
    "get_device": {"setting": "ALLOW", "allowed_agents": ["agent-backend"]},
    # Used only by the gateway to track PROCESSING actions; no agent may call it.
    "get_operation_status": {"setting": "ALLOW", "allowed_agents": []},
}


def tools_list():
    def post(body, session=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if session:
            headers["Mcp-Session-Id"] = session
        req = urllib.request.Request(MCP_URL, data=json.dumps(body).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req) as r:
            return r.headers.get("Mcp-Session-Id"), json.loads(r.read() or b"null")

    session, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                  "clientInfo": {"name": "register", "version": "1"}}})
    _, r = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    return {t["name"]: t for t in r["result"]["tools"]}


def main():
    tools = tools_list()
    rick = login("rick", "rick-dev", "gateway-ui")
    s, b = request("PUT", f"{UI}/admin/servers/devices", token=rick, body={"url": IN_CLUSTER_URL})
    print("server devices:", s, b)
    ok = s == 200
    for name, settings in SETTINGS.items():
        t = tools[name]
        s, b = request("PUT", f"{UI}/admin/servers/devices/tools/{name}", token=rick, body={
            "description": t.get("description", name), "input_schema": t["inputSchema"], **settings})
        print(f"tool {name}:", s, b)
        ok = ok and s == 200
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
