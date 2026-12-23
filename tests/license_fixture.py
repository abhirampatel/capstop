"""Ephemeral TEST license keypair, generated fresh per test process. Never a production key.

No private key is committed. Tests that need the test kid accepted patch the generated public key
in place of capstop.license._TEST_IMAGE_KIDS (in-process) or into a copied package (subprocess).
"""

import base64
import json
import os

from capstop import ed25519

KID = "test-1"


SEED = os.urandom(32)
PUB = ed25519.public_key(SEED)
KEYS = {KID: PUB.hex()}


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def payload(**over):
    pl = {
        "v": 1, "kid": KID, "aud": "capstop", "lic_id": "lic_test", "plan": "team",
        "features": ["multi_instance", "team_budgets", "signed_webhooks"], "max_instances": 3,
        "issued_at": "2026-01-01T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z", "sub": "cust_test",
    }  # fmt: skip
    pl.update(over)
    return pl


def token(seed: bytes = SEED, raw: bytes | None = None, **over) -> str:
    pb = raw if raw is not None else json.dumps(payload(**over), separators=(",", ":")).encode()
    return f"capstop1.{b64u(pb)}.{b64u(ed25519.sign(seed, pb))}"


def write_seed_file(path) -> str:
    """Write SEED as a mode-0600 base64 PKCS#8 body (the format billing's key loader reads)."""
    der = bytes.fromhex("302e020100300506032b657004220420") + SEED
    with open(path, "w") as f:
        f.write(base64.b64encode(der).decode() + "\n")
    os.chmod(path, 0o600)
    return str(path)
