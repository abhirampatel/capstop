"""TEST FIXTURE SUPPORT ONLY. Builds a Stripe-Signature header for fixture payloads.

Scheme (docs.stripe.com/webhooks, "Verify webhook signatures manually"):
v1 = hex(HMAC-SHA256(key=endpoint_secret, msg=f"{t}.{raw_body}")); header "t=<t>,v1=<sig>[,v1=<sig2>...]".
The secret below is fake and only used by tests. Stdlib only.
"""

import hashlib
import hmac

TEST_SECRET = "whsec_test_fixture"  # fake; matches SPEC-slice3 billing checks


def v1(payload: bytes, secret: str, t: int) -> str:
    msg = str(t).encode() + b"." + payload
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def sign(
    payload: bytes, secret: str = TEST_SECRET, t: int = 0, *, extra_secrets=(), v0: str | None = None
) -> str:
    """Return a Stripe-Signature header value. extra_secrets adds one v1 per secret
    (secret rotation); v0 adds a fake test-scheme signature that verifiers must ignore."""
    parts = [f"t={t}"] + [f"v1={v1(payload, s, t)}" for s in (secret, *extra_secrets)]
    if v0 is not None:
        parts.append(f"v0={v0}")
    return ",".join(parts)
