"""Slice 3 additions to the fake dashboard: license and teams (SPEC-slice3.md frozen contract).

TEST-ONLY. Keys are minted with a fake signature (SHA-512 of a test secret plus the
payload, 64 bytes), not Ed25519: the fake only has to tell good keys from bad ones.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
from datetime import UTC, datetime

CLOCK = datetime(2026, 11, 10, 0, 0, 0, tzinfo=UTC)  # contract checks' clock
_SECRET = b"capstop-fake-test-only"
KIDS = {"test-2026"}
LICENSE_KEYS = {
    "status",
    "reason",
    "plan",
    "features",
    "kid",
    "expires_at",
    "days_left",
    "max_instances",
    "instances_in_use",
    "source",
}
TEAM_KEYS = {
    "team_id",
    "agent_ids",
    "cap_usd",
    "spent_usd",
    "period",
    "month_spent_usd",
    "calls",
    "over_cap",
    "updated",
}
TEAM_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_BODY = 16 * 1024
FAIL_LIMIT = 10  # failed POST /api/license per minute per peer


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint(
    expires_at="2027-01-01T00:00:00Z",
    plan="team",
    features=("multi_instance", "team_budgets", "signed_webhooks"),
    max_instances=10,
    kid="test-2026",
    aud="capstop",
    v=1,
    issued_at="2026-11-01T00:00:00Z",
    tamper=None,
):
    payload = json.dumps(
        {
            "v": v,
            "kid": kid,
            "aud": aud,
            "lic_id": "lic_test_1",
            "plan": plan,
            "features": list(features),
            "max_instances": max_instances,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "sub": "cus_test_opaque",
        },
        separators=(",", ":"),
    ).encode()
    sig = hashlib.sha512(_SECRET + payload).digest()
    if tamper == "flip_sig":
        sig = bytes([sig[0] ^ 1]) + sig[1:]
    if tamper == "raise_instances":  # payload changed, signature kept
        payload = payload.replace(b'"max_instances":%d' % max_instances, b'"max_instances":1024')
    return f"capstop1.{_b64(payload)}.{_b64(sig)}"


FIXTURES = {
    "valid": lambda: mint("2027-01-01T00:00:00Z"),
    "expiring": lambda: mint("2026-11-20T00:00:00Z"),
    "expired": lambda: mint("2026-11-01T00:00:00Z"),
    "invalid": lambda: mint(tamper="flip_sig"),
    "no_teams": lambda: mint(plan="pro", features=("multi_instance", "signed_webhooks"), max_instances=3),
    "wrong_aud": lambda: mint(aud="other"),
    "raised": lambda: mint(tamper="raise_instances"),
}


def verify(key: str, now=CLOCK):
    """-> (status, reason, claims|None). Claims only when the payload parsed and the signature holds or is merely expired."""
    try:
        parts = key.split(".")
        if len(parts) != 3 or parts[0] != "capstop1":
            return "invalid", "malformed", None
        payload, sig = _unb64(parts[1]), _unb64(parts[2])
        claims = json.loads(payload)
        if not isinstance(claims, dict) or len(sig) != 64:
            return "invalid", "malformed", None
    except Exception:  # noqa: BLE001
        return "invalid", "malformed", None
    if hashlib.sha512(_SECRET + payload).digest() != sig:
        return "invalid", "bad_signature", None
    if claims.get("kid") not in KIDS:
        return "invalid", "unknown_kid", None
    if claims.get("aud") != "capstop":
        return "invalid", "wrong_aud", None
    if claims.get("v") != 1:
        return "invalid", "bad_version", None
    exp = datetime.fromisoformat(claims["expires_at"])
    iss = datetime.fromisoformat(claims["issued_at"])
    if (iss - now).total_seconds() > 300:
        return "invalid", "future_issued_at", None
    if now >= exp:
        return "expired", "expired", claims
    days = (exp - now).total_seconds() / 86400
    return ("expiring" if days <= 14 else "valid"), None, claims


def license_obj(key, source, now=CLOCK):
    base = {
        "status": "none",
        "reason": "not_installed",
        "plan": "free",
        "features": [],
        "kid": None,
        "expires_at": None,
        "days_left": None,
        "max_instances": 1,
        "instances_in_use": 1,
        "source": None,
    }
    if not key:
        return base
    status, reason, claims = verify(key, now)
    out = dict(base, status=status, reason=reason, source=source)
    if claims:
        feats = [
            f
            for f in claims.get("features", [])
            if f in ("multi_instance", "team_budgets", "signed_webhooks")
        ]
        exp = datetime.fromisoformat(claims["expires_at"])
        out.update(
            features=feats,
            kid=claims["kid"],
            expires_at=claims["expires_at"],
            days_left=math.floor((exp - now).total_seconds() / 86400),
        )
        if status in ("valid", "expiring"):
            out.update(plan=claims["plan"], max_instances=claims["max_instances"])
    return out


def seed_teams(n=2, now_iso="2026-11-10T01:50:00Z"):
    teams = {
        "night-crew": {
            "team_id": "night-crew",
            "agent_ids": ["nightly", "inbox"],
            "cap_usd": 30.0,
            "spent_usd": 11.454501,
            "period": None,
            "month_spent_usd": 11.454501,
            "calls": 26,
            "over_cap": False,
            "updated": now_iso,
        },
        "labs": {
            "team_id": "labs",
            "agent_ids": ["research"],
            "cap_usd": 15.0,
            "spent_usd": 15.0004,
            "period": None,
            "month_spent_usd": 3.15,
            "calls": 8,
            "over_cap": True,
            "updated": "2026-11-09T16:04:11Z",
        },
        "<i>x</i>": {
            "team_id": "<img src=x onerror=window.__xss=3>",
            "agent_ids": ["<b>a</b>"],
            "cap_usd": 1.0,
            "spent_usd": 0.0,
            "period": None,
            "month_spent_usd": 0.0,
            "calls": 0,
            "over_cap": False,
            "updated": "2026-11-08T00:00:00Z",
        },
    }
    for i in range(max(0, n - 3)):
        tid = f"t{i:03d}"
        teams[tid] = {
            "team_id": tid,
            "agent_ids": [],
            "cap_usd": 1.0,
            "spent_usd": 0.0,
            "period": None,
            "month_spent_usd": 0.0,
            "calls": 0,
            "over_cap": False,
            "updated": f"2026-11-07T{i // 60 % 24:02d}:{i % 60:02d}:00Z",
        }
    return teams


class Slice3:
    """Mixed into FakeDashboard."""

    def init_slice3(self, license="none", env_license=None, n_teams=3):
        self.license_key = FIXTURES[license]() if license in FIXTURES else None
        self.env_license = env_license  # set -> CAPSTOP_LICENSE wins, POST is 409
        self.teams = seed_teams(n_teams)
        self.license_failures: dict[str, list[float]] = {}
        self.retry_after: int | None = None  # contract gives no Retry-After; tests can turn one on
        self.echo_key = False  # misbehaving-server switch: echo the posted key in every response

    def license_now(self):
        if self.env_license:
            return license_obj(self.env_license, "env")
        return license_obj(self.license_key, "file")

    def team_licensed(self):
        lic = self.license_now()
        return lic["status"] in ("valid", "expiring") and "team_budgets" in lic["features"]

    def license_required(self):
        return self.err(403, "license_required", feature="team_budgets")

    def team_out(self, t):
        return dict(t, period=self.period_now())

    def get_teams(self, req):
        rows = sorted(self.teams.values(), key=lambda t: (t["updated"], t["team_id"]), reverse=True)
        q = req.query
        if "limit" in q and (not q["limit"].isdigit() or not 1 <= int(q["limit"]) <= 1000):
            return self.err(400, "invalid_request", param="limit")
        limit = int(q.get("limit", "100"))
        off = 0
        if "cursor" in q:
            c = _dec(q["cursor"])
            if not isinstance(c, dict) or c.get("n") != "teams" or not isinstance(c.get("o"), int):
                return self.err(400, "invalid_request", param="cursor")
            off = c["o"]
        nxt = _enc({"n": "teams", "a": None, "o": off + limit}) if off + limit < len(rows) else None
        return self.json({"teams": [self.team_out(t) for t in rows[off : off + limit]], "next_cursor": nxt})

    def put_team(self, tid, b):
        if not TEAM_ID.fullmatch(tid):
            return self.err(400, "invalid_request", param="team_id")
        t = self.teams.get(tid)
        new = {}
        if "cap_usd" in b:
            v = b["cap_usd"]
            if not (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0):
                return self.err(400, "invalid_cap")
            if v > self.max_global_cap_usd:
                return self.err(
                    400,
                    "cap_above_ceiling",
                    scope="team",
                    ceiling="max_global_cap_usd",
                    ceiling_usd=self.max_global_cap_usd,
                    team_id=tid,
                )
            new["cap_usd"] = float(v)
        elif t is None:
            return self.err(400, "invalid_request", param="cap_usd")
        if "agent_ids" in b:
            ids = b["agent_ids"]
            if (
                not isinstance(ids, list)
                or len(ids) > 1000
                or len(set(map(str, ids))) != len(ids)
                or any(not isinstance(a, str) or not a or len(a) > 200 for a in ids)
            ):
                return self.err(400, "invalid_request", param="agent_ids")
            for a in ids:
                for other in self.teams.values():
                    if other["team_id"] != tid and a in other["agent_ids"]:
                        return self.err(400, "agent_in_other_team", agent_id=a, team_id=other["team_id"])
            new["agent_ids"] = list(ids)
        if t is None:
            t = self.teams[tid] = {
                "team_id": tid,
                "agent_ids": [],
                "cap_usd": 0.0,
                "spent_usd": 0.0,
                "period": None,
                "month_spent_usd": 0.0,
                "calls": 0,
                "over_cap": False,
                "updated": None,
            }
        t.update(new)
        t["updated"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.json(self.team_out(t))

    # ---- POST /api/license: after token and Origin; then 429, 415, 413, 400, 409, verify ----
    def _fail(self, peer, resp):
        """Count a failed attempt (valid token, invalid or malformed body) toward the 10/min limit."""
        self.license_failures.setdefault(peer, []).append(time.monotonic())
        return resp

    async def post_license(self, req):
        peer = self.peer(req)
        recent = [t for t in self.license_failures.get(peer, []) if time.monotonic() - t < 60]
        self.license_failures[peer] = recent
        if len(recent) >= FAIL_LIMIT:
            r = self.err(429, "rate_limited")
            if self.retry_after is not None:
                r.headers["Retry-After"] = str(self.retry_after)
            return self.echo(r, None)
        if req.content_type != "application/json":
            return self.err(415, "unsupported_media_type")
        raw = await req.content.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            return self.err(413, "payload_too_large")
        try:
            b = json.loads(raw)
        except ValueError:
            return self._fail(peer, self.err(400, "invalid_request"))
        key = b.get("license") if isinstance(b, dict) else None
        if not isinstance(key, str):
            return self._fail(peer, self.err(400, "invalid_request"))
        if self.env_license:
            return self.echo(self.err(409, "license_managed_by_env"), key)
        status, reason, _ = verify(key)
        if status not in ("valid", "expiring"):
            return self._fail(peer, self.echo(self.err(400, "license_invalid", reason=reason), key))
        self.license_key = key
        return self.echo(self.json(self.license_now()), key)

    def echo(self, resp, key):
        """When echo_key is on, a misbehaving server puts the key into the body; the UI must not show it."""
        if not self.echo_key or key is None:
            return resp
        body = json.loads(resp.body)
        body["license"] = key
        if "error" in body:
            body["error"]["detail"] = key
            body["error"]["reason"] = (
                key if body["error"].get("type") == "license_invalid" else body["error"].get("reason")
            )
        else:
            body["kid"] = key
            body["features"] = [*body.get("features", []), key]
        resp.body = json.dumps(body).encode()
        return resp


def _enc(obj) -> str:
    return _b64(json.dumps(obj, separators=(",", ":")).encode())


def _dec(s: str):
    try:
        return json.loads(_unb64(s))
    except Exception:  # noqa: BLE001
        return None
