# SPDX-License-Identifier: LicenseRef-Capstop-Commercial
"""T3-15 billing (vendor-only, CAPSTOP_BILLING=on): Stripe Checkout + signed webhook -> license (S4, G3, G4).

No Stripe SDK: the Checkout client is a plain form POST that tests swap for a mock, and the
`Stripe-Signature` header is verified by hand on the raw bytes before any JSON parsing.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .. import ed25519
from .. import license as L
from ..netcfg import ConfigError
from ..token import _reason as unsafe_file_reason

log = logging.getLogger("capstop.billing")

STRIPE_VERSION = "2026-10-28.endive"
DEFAULT_API_BASE = "https://api.stripe.com"
MAX_BODY = 1024 * 1024
TOLERANCE_S = 300
GRACE_S = 7 * 86400  # A15: one billing period + 7 days, signed into expires_at
DEFAULT_PERIOD_S = 31 * 86400  # checkout events carry no period
PLANS = {
    "pro": (["multi_instance", "signed_webhooks"], 3),
    "team": (["multi_instance", "signed_webhooks", "team_budgets"], 10),
}
LIVE_KEY = re.compile(r"^(?:sk|rk|pk)_live_")  # secret, restricted and publishable live keys
BAD_SIG = {"error": {"type": "invalid_signature"}}
NO_STORE = {"Cache-Control": "no-store"}

SQLITE_DDL = (
    (
        "CREATE TABLE IF NOT EXISTS billing_events (event_id TEXT PRIMARY KEY, object_id TEXT NOT NULL,"
        " event_type TEXT NOT NULL, license_id TEXT NULL, outcome TEXT NOT NULL, received_at TEXT NOT NULL,"
        " UNIQUE(object_id, event_type))"
    ),
    (
        "CREATE TABLE IF NOT EXISTS licenses (license_id TEXT PRIMARY KEY, kid TEXT NOT NULL, plan TEXT NOT NULL,"
        " features TEXT NOT NULL, max_instances INTEGER NOT NULL, sub TEXT NOT NULL, session_id TEXT NULL,"
        " invoice_id TEXT NULL, issued_at TEXT NOT NULL, expires_at TEXT NOT NULL, token TEXT NOT NULL)"
    ),
)
PG_DDL = tuple(d.replace("received_at TEXT", "received_at TIMESTAMPTZ").replace(
    "issued_at TEXT NOT NULL, expires_at TEXT", "issued_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ")
    for d in SQLITE_DDL)  # fmt: skip


def iso(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# ---------------------------------------------------------------- config (one-line refusals)
def validate(cfg: dict) -> dict:
    """-> settings for make_routes. Raises ConfigError (one line, never echoing a secret)."""
    for key, var in (("stripe_secret_key", "CAPSTOP_STRIPE_SECRET_KEY"),
                     ("stripe_publishable_key", "CAPSTOP_STRIPE_PUBLISHABLE_KEY")):  # fmt: skip
        v = cfg.get(key) or ""
        if LIVE_KEY.match(v):
            raise ConfigError(f"{var}: live Stripe keys are refused in slice 3 (test keys only)")
    base = (cfg.get("stripe_api_base") or DEFAULT_API_BASE).rstrip("/")
    p = urlsplit(base)
    loop = p.scheme == "http" and p.hostname in ("127.0.0.1", "::1", "localhost")
    if not (p.scheme == "https" and p.hostname) and not loop or p.username or p.password:
        raise ConfigError("CAPSTOP_STRIPE_API_BASE must be https, or http on loopback (127.0.0.1)")
    secret = cfg.get("stripe_webhook_secret")
    if not secret:
        raise ConfigError("CAPSTOP_STRIPE_WEBHOOK_SECRET is required with CAPSTOP_BILLING=on")
    prices = {k: cfg.get(f"stripe_price_{k}") for k in PLANS}
    if not any(prices.values()):
        raise ConfigError(
            "CAPSTOP_STRIPE_PRICE_PRO or CAPSTOP_STRIPE_PRICE_TEAM is required with CAPSTOP_BILLING=on"
        )
    seed, kid = load_signing_key(cfg.get("license_signing_key_file"))
    bind = cfg.get("host") or "127.0.0.1"
    if bind in ("0.0.0.0", "::", "*"):
        bind = "127.0.0.1"
    shown = f"[{bind}]" if ":" in bind and not bind.startswith("[") else bind
    listen = f"{shown}:{cfg.get('port') or 8787}"
    return {"api_base": base, "secret_key": cfg.get("stripe_secret_key"), "webhook_secret": secret,
            "prices": {k: v for k, v in prices.items() if v}, "seed": seed, "kid": kid,
            "public_origin": cfg.get("public_origin"), "listen": listen}  # fmt: skip


def load_signing_key(path: str | None) -> tuple[bytes, str]:
    var = "CAPSTOP_LICENSE_SIGNING_KEY_FILE"
    if not path:
        raise ConfigError(f"{var} is required with CAPSTOP_BILLING=on")
    if not os.path.exists(path):
        raise ConfigError(f"{var}: file not found")
    why = unsafe_file_reason(path)
    if why:
        raise ConfigError(f"{var}: unsafe file ({why})")
    try:
        with open(path) as f:
            body = "".join(x for x in f.read().splitlines() if x and not x.startswith("-----"))
        seed = base64.b64decode(body)[-32:]
        if len(seed) != 32:
            raise ValueError
        pub = ed25519.public_key(seed).hex()
    except (OSError, ValueError, UnicodeDecodeError):
        raise ConfigError(f"{var}: not an Ed25519 private key (PEM)") from None
    known = L.kids()  # release builds never accept the test kids (their private key is public)
    kid = next((k for k, v in known.items() if v == pub), None)
    if kid is None:
        raise ConfigError(f"{var}: key matches no embedded kid")
    return seed, kid


# ---------------------------------------------------------------- signature (S4)
def verify_signature(header: str | None, raw: bytes, secret: str, now: float) -> bool:
    if not header or len(header) > 4096:
        return False
    t, v1s = None, []
    for item in header.split(","):
        k, _, v = item.strip().partition("=")
        if k == "t":
            t = v
        elif k == "v1":
            v1s.append(v)
    if t is None or not t.isdigit() or not v1s:
        return False
    if abs(now - int(t)) > TOLERANCE_S:
        return False
    want = hmac.new(secret.encode(), t.encode() + b"." + raw, hashlib.sha256).hexdigest()
    ok = False
    for v in v1s:  # any v1 (rotation); compare all to keep timing flat
        ok |= hmac.compare_digest(v.encode(), want.encode())
    return ok


# ---------------------------------------------------------------- store (G4 tables, one transaction)
class Store:
    def __init__(self, sqlite_path: str | None = None, dsn: str | None = None):
        self.lock = threading.Lock()
        self.pg = dsn is not None
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            self._psycopg = psycopg
            self.c = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
            for d in PG_DDL:
                self.c.execute(d)
        else:
            self.c = sqlite3.connect(sqlite_path, isolation_level=None, check_same_thread=False, timeout=30)
            self.c.row_factory = sqlite3.Row
            for d in SQLITE_DDL:
                self.c.execute(d)

    def _q(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def _x(self, sql, params=()):
        return self.c.execute(self._q(sql), params)

    def _ts(self, ts: float):
        return datetime.fromtimestamp(ts, tz=UTC) if self.pg else iso(ts)

    def record(self, event_id, object_id, event_type, outcome, issue=None):
        """-> (license_id | None, replay). issue() -> license row dict, called only for a new object."""
        with self.lock:
            if self.pg:
                with self.c.transaction():
                    self._x("SELECT pg_advisory_xact_lock(hashtext(?))", (f"{object_id}\x00{event_type}",))
                    return self._record(event_id, object_id, event_type, outcome, issue)
            self.c.execute("BEGIN IMMEDIATE")
            try:
                out = self._record(event_id, object_id, event_type, outcome, issue)
                self.c.execute("COMMIT")
                return out
            except BaseException:
                self.c.execute("ROLLBACK")
                raise

    def _record(self, event_id, object_id, event_type, outcome, issue):
        r = self._x("SELECT license_id FROM billing_events WHERE event_id = ?", (event_id,)).fetchone()
        if r is not None:
            return r["license_id"], True
        r = self._x("SELECT license_id FROM billing_events WHERE object_id = ? AND event_type = ?",
                    (object_id, event_type)).fetchone()  # fmt: skip
        if r is not None:  # Stripe may send two Event objects for one object: same answer, no new row
            return r["license_id"], True
        lic = issue() if issue else None
        now = time.time()
        if lic:
            self._x(
                "INSERT INTO licenses (license_id, kid, plan, features, max_instances, sub, session_id, invoice_id,"
                " issued_at, expires_at, token) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (lic["license_id"], lic["kid"], lic["plan"], json.dumps(lic["features"]), lic["max_instances"],
                 lic["sub"], lic["session_id"], lic["invoice_id"], self._ts(lic["issued_ts"]),
                 self._ts(lic["expires_ts"]), lic["token"]),
            )  # fmt: skip
        self._x(
            "INSERT INTO billing_events (event_id, object_id, event_type, license_id, outcome, received_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, object_id, event_type, lic["license_id"] if lic else None,
             "issued" if lic else outcome, self._ts(now)),
        )  # fmt: skip
        return (lic["license_id"] if lic else None), False

    def license_for_session(self, session_id: str):
        with self.lock:
            r = self._x("SELECT license_id, sub FROM licenses WHERE session_id = ? ORDER BY issued_at DESC LIMIT 1",
                        (session_id,)).fetchone()  # fmt: skip
            if r is None:
                return None
            # the newest key for that subscriber, so a renewal (invoice.paid) is fetchable the same way
            return self._x(
                "SELECT license_id, plan, expires_at, token FROM licenses WHERE sub = ?"
                " ORDER BY expires_at DESC, issued_at DESC LIMIT 1", (r["sub"],)).fetchone()  # fmt: skip


# ---------------------------------------------------------------- issuance
def plan_of(prices: dict, price_id) -> str | None:
    for plan, pid in prices.items():
        if price_id == pid:
            return plan
    return None


def mint(
    settings: dict, plan: str, sub: str, period_end: float | None, session_id=None, invoice_id=None
) -> dict:
    now = time.time()
    exp = max(period_end or 0, now + DEFAULT_PERIOD_S if period_end is None else 0) + GRACE_S
    feats, mi = PLANS[plan]
    lid = "lic_" + uuid.uuid4().hex
    payload = {"v": 1, "kid": settings["kid"], "aud": "capstop", "lic_id": lid, "plan": plan,
               "features": feats, "max_instances": mi, "issued_at": iso(now), "expires_at": iso(exp),
               "sub": sub}  # fmt: skip
    pb = json.dumps(payload, separators=(",", ":")).encode()
    token = f"capstop1.{b64u(pb)}.{b64u(ed25519.sign(settings['seed'], pb))}"
    return {"license_id": lid, "kid": settings["kid"], "plan": plan, "features": feats, "max_instances": mi,
            "sub": sub, "session_id": session_id, "invoice_id": invoice_id, "issued_ts": now,
            "expires_ts": exp, "token": token}  # fmt: skip


def no_license(reason: str, event_type: str):
    log.info("billing_no_license reason=%s event_type=%s", reason, event_type,
             extra={"fields": {"event": "billing_no_license", "reason": reason, "event_type": event_type}})  # fmt: skip


def interpret(settings: dict, ev: dict):
    """-> (object_id, outcome, issue_fn | None, reason | None). Ignores amounts, metadata.plan and every URL."""
    etype = ev.get("type")
    obj = (ev.get("data") or {}).get("object") or {}
    oid = obj.get("id") if isinstance(obj.get("id"), str) else ""
    prices = settings["prices"]
    sub = obj.get("customer") if isinstance(obj.get("customer"), str) else (oid or "unknown")
    if etype == "checkout.session.completed":
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        pid = meta.get("capstop_price_id")
        if not pid:
            return oid, "no_license", None, "missing_price_id"
        plan = plan_of(prices, pid)
        if plan is None:
            return oid, "no_license", None, "unallowlisted_price_id"
        return oid, "issued", lambda: mint(settings, plan, sub, None, session_id=oid), None
    if etype == "invoice.paid":
        lines = ((obj.get("lines") or {}).get("data")) or []
        seen, plan, end = False, None, None
        for ln in lines if isinstance(lines, list) else []:
            try:
                pid = ln["pricing"]["price_details"]["price"]
            except (KeyError, TypeError):
                continue
            seen = True
            p = plan_of(prices, pid)
            if p and (plan is None or p == "team"):
                plan = p
                pe = (ln.get("period") or {}).get("end")
                end = float(pe) if isinstance(pe, int | float) and not isinstance(pe, bool) else None
        if not seen:
            return oid, "no_license", None, "missing_price_id"
        if plan is None:
            return oid, "no_license", None, "unallowlisted_price_id"
        return oid, "issued", lambda: mint(settings, plan, sub, end, invoice_id=oid), None
    return oid, "ignored", None, None


# ---------------------------------------------------------------- Checkout client (swappable)
async def stripe_create_session(base: str, secret_key: str | None, form: list) -> dict:
    """POST /v1/checkout/sessions as a form. trust_env=False: no proxy, no ~/.netrc."""
    headers = {"Stripe-Version": STRIPE_VERSION, "Content-Type": "application/x-www-form-urlencoded"}
    if secret_key:
        headers["Authorization"] = f"Bearer {secret_key}"
    from urllib.parse import urlencode

    async with (
        aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=15)) as s,
        s.post(
            base + "/v1/checkout/sessions", data=urlencode(form), headers=headers, allow_redirects=False
        ) as r,
    ):
        body = await r.content.read(64 * 1024)
        if r.status != 200:
            raise RuntimeError(f"stripe status {r.status}")
        return json.loads(body)


def checkout_origin(settings: dict, req) -> str:
    """PUBLIC_ORIGIN, else the validated Host header, else the listen address. Never req.host (L-A)."""
    origin = settings.get("public_origin")
    if origin:
        return origin.rstrip("/")
    raw = (req.headers.get("Host") or "").strip()
    if raw:
        return f"{req.scheme}://{raw}"
    return f"{req.scheme}://{settings.get('listen') or '127.0.0.1'}"


def make_routes(app: web.Application, settings: dict, store: Store, create=stripe_create_session) -> None:
    def err(status, etype, headers=None):
        return web.json_response({"error": {"type": etype}}, status=status, headers=headers)

    async def webhook(req: web.Request):
        if req.content_length is not None and req.content_length > MAX_BODY:
            return err(413, "payload_too_large")
        raw = b""
        async for chunk in req.content.iter_chunked(
            64 * 1024
        ):  # read to EOF; read() returns a partial buffer
            raw += chunk
            if len(raw) > MAX_BODY:
                return err(413, "payload_too_large")
        if not verify_signature(
            req.headers.get("Stripe-Signature"), raw, settings["webhook_secret"], time.time()
        ):
            return web.json_response(BAD_SIG, status=400)
        try:
            ev = json.loads(raw)
            if (
                not isinstance(ev, dict)
                or not isinstance(ev.get("id"), str)
                or not isinstance(ev.get("type"), str)
            ):
                raise TypeError
        except (ValueError, TypeError):
            return err(400, "invalid_request")
        oid, outcome, issue, reason = interpret(settings, ev)
        lid, replay = await asyncio.get_running_loop().run_in_executor(
            None, store.record, ev["id"], oid, ev["type"], outcome, issue
        )
        if reason and not replay:
            no_license(reason, ev["type"])
        elif lid and not replay:
            log.info("billing license issued event_type=%s", ev["type"],
                     extra={"fields": {"event": "billing_license_issued", "event_type": ev["type"]}})  # fmt: skip
        return web.json_response({"received": True, "license_id": lid})

    async def checkout(req: web.Request):
        try:
            body = await req.json()
        except (ValueError, json.JSONDecodeError):
            return err(400, "invalid_request")
        plan = body.get("plan") if isinstance(body, dict) else None
        price = settings["prices"].get(plan) if isinstance(plan, str) else None
        if price is None:  # client price_id / price / metadata are never read (A19)
            return err(400, "invalid_plan")
        origin = checkout_origin(settings, req)
        form = [("mode", "subscription"), ("line_items[0][price]", price), ("line_items[0][quantity]", "1"),
                ("metadata[capstop_price_id]", price),
                ("success_url", origin.rstrip("/") + "/billing/success?session_id={CHECKOUT_SESSION_ID}"),
                ("cancel_url", origin.rstrip("/") + "/billing/cancelled")]  # fmt: skip
        try:
            s = await create(settings["api_base"], settings["secret_key"], form)
            url = s["url"]
            if not isinstance(url, str) or not url.startswith("https://"):
                raise ValueError
        except Exception:  # noqa: BLE001 - never echo Stripe's error (may carry ids)
            log.info("billing checkout failed", extra={"fields": {"event": "billing_checkout_failed"}})
            return err(502, "checkout_failed")
        return web.json_response({"url": url}, headers=NO_STORE)

    async def license_get(req: web.Request):
        sid = req.query.get("session_id")
        if not sid or len(sid) > 255:
            return err(400, "invalid_request", headers=NO_STORE)
        r = await asyncio.get_running_loop().run_in_executor(None, store.license_for_session, sid)
        if r is None:
            return err(404, "not_found", headers=NO_STORE)
        exp = r["expires_at"]
        exp = exp.strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(exp, datetime) else exp
        return web.json_response({"license_id": r["license_id"], "plan": r["plan"], "expires_at": exp,
                                  "license": r["token"]}, headers=NO_STORE)  # fmt: skip

    app.router.add_post("/billing/webhook", webhook)
    app.router.add_post("/billing/checkout", checkout)
    app.router.add_get("/billing/license", license_get)
