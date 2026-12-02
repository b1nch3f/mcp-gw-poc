# /// script
# requires-python = ">=3.12"
# dependencies = ["cryptography>=44", "cbor2>=5.6"]
# ///
"""End-to-end chat test: the agent backend (real Claude Haiku) + gateway + passkey + reboot.

Needs the agent backend at POC_AGENT_API (default http://localhost:18100) and the
port-forwards used by e2e_reboot.py (ingress 18080, gateway UI 18081, Keycloak 8180).
"""
import os
import sys
import time

from pocauth import UI, SoftPasskey, login, request

AGENT_API = os.environ.get("POC_AGENT_API", "http://localhost:18100")
ALICE = "11111111-0000-4000-8000-00000000a11c"
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f"  [{detail}]"))


def say(chat, thread, text):
    s, v = request("POST", f"{AGENT_API}/v1/threads/{thread}/messages", token=chat, body={"text": text})
    if s != 200:
        sys.exit(f"send failed: {s} {v}")
    return v


def last_assistant(view):
    texts = [e["text"] for e in view["transcript"] if e.get("role") == "assistant"]
    return texts[-1] if texts else ""


def confirm_and_wait(chat, ui, key, thread, view, timeout=240):
    ex = view["waiting_for"]["execution_id"]
    s, card = request("GET", f"{UI}/ui/requests/{ex}", token=ui)
    shown = card.get("arguments", {}).get("device_id")
    s, v = request("POST", f"{AGENT_API}/v1/threads/{thread}/approval", token=chat,
                   body={"execution_id": ex, "credential": key.sign(card["public_key"])})
    approved = s == 200
    deadline = time.time() + timeout
    while time.time() < deadline:
        s, v = request("GET", f"{AGENT_API}/v1/threads/{thread}", token=chat)
        if not v.get("waiting_for"):
            return shown, approved, v
        time.sleep(3)
    return shown, approved, v


def main():
    uma = login("uma", "uma-dev", "gateway-ui")
    _, b = request("POST", f"{UI}/admin/enrolment-codes", token=uma, body={"person_id": ALICE})
    ui = login("alice", "alice-dev", "gateway-ui")
    _, b = request("POST", f"{UI}/ui/enrolment/begin", token=ui, body={"code": b["code"]})
    key = SoftPasskey()
    s, _ = request("POST", f"{UI}/ui/enrolment/finish", token=ui,
                   body={"session_id": b["session_id"], "credential": key.register(b["options"])})
    check("alice has a passkey", s == 200)

    chat = login("alice", "alice-dev", "chat-ui")
    s, v = request("POST", f"{AGENT_API}/v1/threads", token=chat)
    thread = v["thread_id"]
    s, other = request("GET", f"{AGENT_API}/v1/threads/{thread}", token=login("bob", "bob-dev", "chat-ui"))
    check("bob cannot open alice's conversation", s == 404, s)
    s, _ = request("POST", f"{AGENT_API}/v1/threads", token=ui)
    check("a gateway-ui token is refused by the agent backend", s == 401, s)

    v = say(chat, thread, "What's the status of router R1?")
    tools = [e["name"] for e in v["transcript"] if e.get("role") == "tool"]
    print("   claude:", last_assistant(v))
    check("Claude looked R1 up with get_device", "get_device" in tools, tools)
    check("Claude answered from the result", "online" in last_assistant(v).lower(), last_assistant(v))

    v = say(chat, thread, "Please reboot R1.")
    print("   claude:", last_assistant(v))
    check("the reboot is waiting for alice's confirmation", bool(v.get("waiting_for")), v.get("waiting_for"))
    if v.get("waiting_for"):
        shown, approved, v = confirm_and_wait(chat, ui, key, thread, v)
        check("the approval card (from the gateway) shows R1", shown == "R1", shown)
        check("the agent passed on alice's signed confirmation", approved)
        outcome = [e for e in v["transcript"] if e.get("role") == "outcome"]
        check("the action finished SUCCEEDED", outcome and outcome[-1]["status"] == "SUCCEEDED", outcome)
        print("   claude:", last_assistant(v))
        check("Claude reports the reboot finished", any(w in last_assistant(v).lower() for w in ("back online", "succeeded", "rebooted", "complete")), last_assistant(v))

    v = say(chat, thread, "Now reboot R3 as well.")
    print("   claude:", last_assistant(v))
    if v.get("waiting_for"):
        _, _, v = confirm_and_wait(chat, ui, key, thread, v, timeout=60)
        outcome = [e for e in v["transcript"] if e.get("role") == "outcome"]
        check("BFA refuses R3 for alice: FAILED", outcome and outcome[-1]["status"] == "FAILED", outcome)
        reply = last_assistant(v).lower()
        print("   claude:", last_assistant(v))
        check("Claude does not claim R3 was rebooted", "fail" in reply or "not" in reply or "permission" in reply, reply)
    else:
        check("the R3 request reached confirmation", False, "no pending action")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
