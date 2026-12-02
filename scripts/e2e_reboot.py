# /// script
# requires-python = ">=3.12"
# dependencies = ["cryptography>=44", "cbor2>=5.6"]
# ///
"""End-to-end "reboot R1" through the deployed PoC, with software passkeys.

Port-forwards: Istio ingress 18080, gateway UI API 18081, Keycloak 8180.
Run:  uv run --script e2e_reboot.py
"""
import subprocess
import sys
import time

from pocauth import UI, SoftPasskey, call_tool, exchange_for_gateway, login, mcp, request

ALICE = "11111111-0000-4000-8000-00000000a11c"
BOB = "22222222-0000-4000-8000-000000000b0b"
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f"  [{detail}]"))


def kubectl(*args):
    return subprocess.run(["kubectl", *args], capture_output=True, text=True).stdout.strip()


def enrol(uma_ui, person_id, user, password):
    s, b = request("POST", f"{UI}/admin/enrolment-codes", token=uma_ui, body={"person_id": person_id})
    code = b["code"]
    ui = login(user, password, "gateway-ui")
    s, b = request("POST", f"{UI}/ui/enrolment/begin", token=ui, body={"code": code})
    key = SoftPasskey()
    s, b = request("POST", f"{UI}/ui/enrolment/finish", token=ui,
                   body={"session_id": b["session_id"], "credential": key.register(b["options"])})
    check(f"{user} enrols a passkey with a code from the user admin", s == 200, b)
    return key, ui


def request_and_confirm(agent, ui, key, device):
    r = call_tool("devices", agent, "reboot_device", {"device_id": device})
    sc = r.get("structuredContent", {})
    ex = sc.get("execution_id")
    s, card = request("GET", f"{UI}/ui/requests/{ex}", token=ui)
    shown = card.get("arguments", {}).get("device_id") if isinstance(card, dict) else None
    cred = key.sign(card["public_key"])
    r = call_tool("devices", agent, "submit_approval", {"execution_id": ex, "credential": cred})
    return ex, sc.get("status"), shown, r


def wait_final(agent, ex, want, seconds=20):
    deadline = time.time() + seconds
    st = None
    while time.time() < deadline:
        r = call_tool("devices", agent, "get_execution_result", {"execution_id": ex})
        st = r.get("structuredContent", {}).get("status")
        if st in want:
            return st, r
        time.sleep(1)
    return st, r


def main():
    uma = login("uma", "uma-dev", "gateway-ui")
    alice_key, alice_ui = enrol(uma, ALICE, "alice", "alice-dev")
    bob_key, bob_ui = enrol(uma, BOB, "bob", "bob-dev")
    alice = exchange_for_gateway(login("alice", "alice-dev", "chat-ui"))
    bob = exchange_for_gateway(login("bob", "bob-dev", "chat-ui"))

    s, b = mcp("devices", alice, "tools/list")
    names = [t["name"] for t in b["result"]["tools"]]
    check("agent sees get_device and reboot_device, not get_operation_status",
          "reboot_device" in names and "get_device" in names and "get_operation_status" not in names, names)
    r = call_tool("devices", alice, "get_device", {"device_id": "R1"})
    check("get_device (ALLOW) runs straight through to BFA", r.get("structuredContent", {}).get("device_id") == "R1", r)

    # 1. Alice reboots R1.
    ex, first, shown, approval = request_and_confirm(alice, alice_ui, alice_key, "R1")
    check("reboot_device is PENDING until confirmed", first == "PENDING")
    check("the approval card shows R1, from the gateway's stored request", shown == "R1", shown)
    check("submit_approval with Alice's passkey is accepted", not approval.get("isError"), approval)
    st, r = wait_final(alice, ex, {"PROCESSING", "SUCCEEDED", "FAILED", "UNKNOWN"})
    check("the gateway sent it through the MCP server to BFA: PROCESSING", st == "PROCESSING", r)
    op = kubectl("-n", "bfa", "exec", "deploy/bfa-postgres", "-c", "postgres", "--", "psql", "-U", "bfa", "-tAc",
                 f"select status||' '||resource_id||' '||approver_id from operations where correlation_id='{ex}'")
    check("BFA recorded the operation with Alice as approver", op == f"PROCESSING R1 {ALICE}", op)
    stream = kubectl("-n", "bfa", "exec", "deploy/valkey", "-c", "valkey", "--", "valkey-cli", "--no-auth-warning",
                     "-a", "valkey-dev", "XRANGE", "device.reboot", "-", "+")
    check("the reboot job reached the Valkey stream", ex in stream)

    # 2. Alice asks again while R1 is still rebooting.
    ex2, _, _, approval2 = request_and_confirm(alice, alice_ui, alice_key, "R1")
    st2, r2 = wait_final(alice, ex2, {"FAILED", "SUCCEEDED", "UNKNOWN"})
    check("a second reboot of busy R1 fails after confirmation (device busy)", st2 == "FAILED", r2)

    # 3. Bob may not reboot R2.
    ex3, _, _, _ = request_and_confirm(bob, bob_ui, bob_key, "R2")
    st3, r3 = wait_final(bob, ex3, {"FAILED", "SUCCEEDED", "UNKNOWN"})
    check("Bob's confirmed reboot of R2 fails: BFA checks the approver's permission", st3 == "FAILED", r3)

    # 4. Bob cannot use Alice's request.
    r = call_tool("devices", bob, "get_execution_result", {"execution_id": ex})
    check("Bob cannot see Alice's request", r.get("structuredContent", {}).get("status") == "NOT_FOUND", r)

    # 5. The worker reboots R1 through the Rust driver; the gateway's tracker records the outcome.
    st, r = wait_final(alice, ex, {"SUCCEEDED", "FAILED", "UNKNOWN"}, seconds=240)
    check("the gateway records SUCCEEDED once the router is back", st == "SUCCEEDED", r)
    op = kubectl("-n", "bfa", "exec", "deploy/bfa-postgres", "-c", "postgres", "--", "psql", "-U", "bfa", "-tAc",
                 f"select status||' | '||detail from operations where correlation_id='{ex}'")
    check("BFA recorded the reboot as SUCCEEDED", op.startswith("SUCCEEDED | rebooted; back online"), op)
    r = call_tool("devices", alice, "get_device", {"device_id": "R1"})
    check("R1 is online again", r.get("structuredContent", {}).get("device_status") == "online", r)
    boot = kubectl("-n", "routers", "logs", "router-0", "-c", "openwrt", "--since=6m")
    check("router-0's console shows a restart", "reboot: Restarting system" in boot)

    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
