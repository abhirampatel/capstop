#!/usr/bin/env python3
"""Print a TEST license token for the multi load test (plan team, multi_instance, max_instances 3).

Signed with the key file from --key PATH or CAPSTOP_LICENSE_SIGNING_KEY_FILE (PKCS#8 Ed25519 PEM or
base64 body, or a 64-char hex seed). With neither, an ephemeral keypair is generated and its public
key hex goes to stderr. kid test-1, so it is valid only where test-1 maps to that public key. Stdout goes straight into .env.loadtest
(mode 600) and is never printed to a terminal or log by run.sh.
"""

import base64
import json
import os
import sys
from datetime import UTC, datetime, timedelta

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, BACKEND)
from capstop.ed25519 import public_key, sign  # pure-python RFC 8032, stdlib only


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def load_seed(path: str) -> bytes:
    with open(path) as f:
        text = f.read().strip()
    if len(text) == 64 and all(c in "0123456789abcdefABCDEF" for c in text):
        return bytes.fromhex(text)
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("-----")]
    der = base64.b64decode("".join(lines))
    if len(der) != 48 or not der.startswith(bytes.fromhex("302e020100300506032b657004220420")):
        raise SystemExit("mklicense: TEST key is not a PKCS#8 Ed25519 private key")
    return der[16:]


now = datetime.now(UTC).replace(microsecond=0)
payload = {
    "v": 1, "kid": "test-1", "aud": "capstop", "lic_id": "lic_loadtest_fixture", "plan": "team",
    "features": ["multi_instance", "team_budgets"], "max_instances": 3,
    "issued_at": (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "expires_at": (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "sub": "cust_loadtest_opaque",
}  # fmt: skip
pb = json.dumps(payload, separators=(",", ":")).encode()
args = sys.argv[1:]
if args[:1] == ["--key"] and len(args) == 2:
    key_path = args[1]
elif not args:
    key_path = os.environ.get("CAPSTOP_LICENSE_SIGNING_KEY_FILE")
else:
    raise SystemExit("usage: mklicense.py [--key PATH]")
if key_path:
    seed = load_seed(key_path)
else:
    seed = os.urandom(32)
    print(f"mklicense: ephemeral test-1 public key {public_key(seed).hex()}", file=sys.stderr)
sys.stdout.write(f"capstop1.{b64u(pb)}.{b64u(sign(seed, pb))}")
