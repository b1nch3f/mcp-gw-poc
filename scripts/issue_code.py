"""Issue a passkey enrolment code as Uma (user admin). Give the code to the
employee through a trusted channel, never through an agent.

    python3 issue_code.py alice      (needs dev-forward.sh running)
"""
import sys

from pocauth import UI, login, request

PEOPLE = {"alice": "11111111-0000-4000-8000-00000000a11c", "bob": "22222222-0000-4000-8000-000000000b0b"}

who = sys.argv[1] if len(sys.argv) > 1 else "alice"
status, body = request("POST", f"{UI}/admin/enrolment-codes", token=login("uma", "uma-dev", "gateway-ui"),
                       body={"person_id": PEOPLE[who]})
if status != 200:
    sys.exit(f"failed: {status} {body}")
print(f"Enrolment code for {who}: {body['code']}  (expires {body['expires_at']})")
