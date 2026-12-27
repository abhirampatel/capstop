import asyncio
import contextvars
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

import aiohttp
from aiohttp import web

from . import edition
from .alerts import deliver, record_fires
from .dashboard import (
    allowed_hosts,
    allowed_origins,
    ceiling_err,
    host_allowed,
    host_header_matches_url,
    is_loopback_origin,
    is_loopback_peer,
    runs_path,
)
from .dashboard import register as register_dashboard
from .ledger import NANO, Ledger, usd
from .metrics import Metrics
from .netcfg import peer_ip
from .prices import DATED, resolve_price
from .redact import redact_text

log = logging.getLogger("capstop")
# per-request facts for the structured settle line (and metrics): id, start, upstream start, upstream status
REQ: contextvars.ContextVar = contextvars.ContextVar("capstop_req", default=None)


async def _on_upstream_start(_session, _ctx, _params):
    r = REQ.get()
    if r is not None:
        r["up_start"] = time.monotonic()


async def _on_upstream_end(_session, _ctx, params):
    r = REQ.get()
    if r is not None:
        r["status"] = params.response.status


def upstream_trace() -> aiohttp.TraceConfig:
    t = aiohttp.TraceConfig()
    t.on_request_start.append(_on_upstream_start)
    t.on_request_end.append(_on_upstream_end)
    return t


try:
    VERSION = _pkg_version("capstop")
except PackageNotFoundError:  # running from a source tree that was never installed
    VERSION = "0.0.0"


def compact(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def readyz_full(remote: str | None, trusted_proxy) -> bool:
    """Full /readyz (ledger + version) only for a direct loopback peer when no trusted proxy is set."""
    return trusted_proxy is None and is_loopback_peer(remote)


def readyz_payload(full: bool, reason: str | None, ledger: str, version: str) -> dict:
    """Public (non-full) bodies keep reason, but never ledger, version or license fields."""
    if reason:
        return {"status": "not_ready", "reason": reason}
    if full:
        return {"status": "ready", "ledger": ledger, "version": version}
    return {"status": "ready"}


FORWARD_OPENAI = {
    "authorization", "content-type", "accept", "openai-organization", "openai-project", "openai-beta",
    "user-agent", "idempotency-key",
}  # fmt: skip
FORWARD_ANTHROPIC = {
    "authorization", "x-api-key", "anthropic-version", "anthropic-beta", "anthropic-workspace-id",
    "content-type", "accept", "user-agent",
}  # fmt: skip
FORWARD_GEMINI = {"x-goog-api-key", "content-type", "accept", "user-agent"}
PART_TOKENS = 4000
MODEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def valid_model(name: str) -> bool:
    return bool(MODEL_RE.fullmatch(name)) and ".." not in name and name != "."


IMAGE_TYPES = {"image", "document", "image_url", "input_audio"}


def estimate_tokens(text: str) -> int:
    return len(text.encode("utf-8"))  # 1 token per byte: never below the BPE count


def _parts_estimate(parts) -> int:
    n = 0
    if parts is None:
        return 0
    if isinstance(parts, str):
        return estimate_tokens(parts)
    if isinstance(parts, dict):
        parts = [parts]
    if not isinstance(parts, list):
        return estimate_tokens(json.dumps(parts))
    for part in parts:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "file" or (isinstance(part, dict) and ("fileData" in part or "file_data" in part)):
            raise ValueError("unsupported_part")
        if kind in IMAGE_TYPES or (
            isinstance(part, dict) and ("inlineData" in part or "inline_data" in part)
        ):
            n += PART_TOKENS
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            n += estimate_tokens(part["text"])
        else:
            n += estimate_tokens(part if isinstance(part, str) else json.dumps(part))
    return n


def prompt_estimate(body: dict) -> int:
    n = 3
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else m
        n += 4 + _parts_estimate(c if isinstance(c, list) else [c] if c is not None else [])
    if body.get("tools"):
        n += estimate_tokens(json.dumps(body["tools"]))
    return n


def anthropic_prompt_estimate(body: dict) -> int:
    n = _parts_estimate(body.get("system"))
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else m
        n += _parts_estimate(c)
    return n


def gemini_prompt_estimate(body: dict) -> int:
    n = 0
    for c in body.get("contents") or []:
        if isinstance(c, str):
            n += estimate_tokens(c)
        elif isinstance(c, dict):
            n += _parts_estimate(c.get("parts"))
        else:
            n += estimate_tokens(json.dumps(c))
    return n


def err(status: int, type_: str, **extra) -> web.Response:
    return web.json_response({"error": {"type": type_, **extra}}, status=status)


def over_cap_body(run_id: str, row: dict) -> dict:
    return {
        "type": "run_budget_exceeded",
        "scope": "run",
        "run_id": run_id,
        "spent_usd": usd(row["spent_nano"]),
        "cap_usd": usd(row["cap_nano"]),
    }


def scope_error(decision, global_nano: int, month_cap_nano) -> web.Response:
    s = decision.scope
    if s == "global":
        return err(402, "global_budget_exceeded", scope="global", global_cap_usd=usd(global_nano))
    if s == "agent":
        a = decision.agent
        return err(
            402,
            "agent_budget_exceeded",
            scope="agent",
            agent_id=a["agent_id"],
            spent_usd=usd(a["spent_nano"]),
            cap_usd=usd(a["cap_nano"]),
        )
    if s == "client":
        c = decision.client
        return err(
            402,
            "client_budget_exceeded",
            scope="client",
            client_id=c["client_id"],
            spent_usd=usd(c["spent_nano"]),
            cap_usd=usd(c["cap_nano"]),
        )
    if s == "team":
        t = decision.team
        return err(
            402,
            "team_budget_exceeded",
            scope="team",
            team_id=t["team_id"],
            spent_usd=usd(t["spent_nano"]),
            cap_usd=usd(t["cap_nano"]),
        )
    if s == "month":
        m = decision.month
        return err(
            402,
            "month_budget_exceeded",
            scope="month",
            period=decision.period,
            spent_usd=usd(m["spent_nano"] if m else 0),
            cap_usd=usd(month_cap_nano),
        )
    r = decision.run
    return err(
        402,
        "run_budget_exceeded",
        scope="run",
        run_id=r["run_id"],
        spent_usd=usd(r["spent_nano"]),
        cap_usd=usd(r["cap_nano"]),
    )


def pos_int(v, hi: int) -> bool:
    return type(v) is int and 0 < v <= hi


def filter_headers(req: web.Request, allow: set[str]) -> dict:
    return {k: v for k, v in req.headers.items() if k.lower() in allow}


def tok(usage: dict, *keys) -> int:
    n = 0
    for k in keys:
        v = usage.get(k) or 0
        if type(v) is not int:
            raise TypeError(k)
        n += max(0, v)
    return n


# Event separators. Gemini often uses CRLF framing (\r\n\r\n).
_SSE_SEPS = (b"\r\n\r\n", b"\n\n", b"\r\r")


def split_sse(buf: bytes, *, flush: bool = False) -> tuple[list[bytes], bytes]:
    """Pull complete SSE events out of buf. The rest may be a partial event or separator."""
    events = []
    while True:
        found = None
        for sep in _SSE_SEPS:
            i = buf.find(sep)
            if i != -1 and (found is None or i < found[0] or (i == found[0] and len(sep) > found[1])):
                found = (i, len(sep))
        if found is None:
            if flush and buf:
                events.append(buf)
                buf = b""
            return events, buf
        i, n = found
        events.append(buf[:i])
        buf = buf[i + n :]
    return events, buf


async def iter_sse(content):
    """Yield complete SSE events, flushing a trailing partial event at EOF."""
    buf = b""
    async for chunk in content.iter_any():
        buf += chunk
        events, buf = split_sse(buf)
        for ev in events:
            yield ev
    # Blank lines left after the last event are not an event; forwarding them costs a write
    # after the client may already have closed on [DONE] (check 26 flake).
    if buf.strip():
        yield buf


def is_done(raw: bytes) -> bool:
    lines = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    return [x[5:].strip() for x in lines if x.startswith(b"data:")] == [b"[DONE]"]


def parse_sse(raw: bytes):
    ev, data = None, []
    for line in raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"):
        if line.startswith(b"event:"):
            ev = line[6:].strip().decode("utf-8", "replace")
        elif line.startswith(b"data:"):
            data.append(line[5:].lstrip())
    blob = b"\n".join(data)
    try:
        obj = json.loads(blob) if blob and blob != b"[DONE]" else {}
    except ValueError:
        obj = {}
    return ev, obj


def gemini_text_tokens(obj: dict) -> int:
    n = 0
    for c in obj.get("candidates") or []:
        parts = ((c.get("content") or {}).get("parts")) or []
        for p in parts:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                n += estimate_tokens(p["text"])
    return n


def make_app(
    upstream: str,
    ledger: Ledger,
    prices: dict,
    default_cap_usd: float,
    default_max_tokens: int,
    max_cap_usd: float = 10.0,
    global_cap_usd: float = 100.0,
    hosts: frozenset = frozenset({"127.0.0.1", "localhost", "::1"}),
    sock_read: tuple = (120, 600),
    connect_timeout: float = 10,
    reservation_ttl_s: float | None = None,
    anthropic_upstream: str | None = None,
    gemini_upstream: str | None = None,
    allow_remote: bool = False,
    bind_host: str = "127.0.0.1",
    bind_port: int = 8787,
    token: str | None = None,
    max_global_cap_usd: float = 1000.0,
    license_state=None,
    public_origin: str | None = None,
    public_hosts: frozenset = frozenset(),
    trusted_proxy=None,
    embed_token: bool = True,
    metrics: bool = False,
    signed_webhook: tuple | None = None,
    billing=None,
    require_client: bool | None = None,
) -> web.Application:
    stream_timeout = aiohttp.ClientTimeout(total=None, connect=connect_timeout, sock_read=sock_read[0])
    slow_timeout = aiohttp.ClientTimeout(total=None, connect=connect_timeout, sock_read=sock_read[1])
    if reservation_ttl_s is not None:
        ledger.reservation_ttl_s = reservation_ttl_s
    beat_s = min(15.0, ledger.reservation_ttl_s / 3)
    max_cap = Decimal(str(max_cap_usd))
    dash = {
        "default_cap_usd": Decimal(str(default_cap_usd)),
        "max_cap_usd": max_cap,
        "max_global_cap_usd": Decimal(str(max_global_cap_usd)),
        "global_cap_usd": Decimal(str(global_cap_usd)),
        "allow_remote": allow_remote,
        "host": bind_host,
        "port": bind_port,
        "token": token or "",
        "embed_token": embed_token,
        "metrics": Metrics() if metrics else None,
        "license": license_state,
        "origins": allowed_origins(bind_host, bind_port, allow_remote),
        # a non-loopback peer never gets the loopback origins (G7); a specific bind address stays allowed
        "remote_origins": {
            o for o in allowed_origins(bind_host, bind_port, allow_remote) if not is_loopback_origin(o)
        },
        "public_origin": public_origin,
        "trusted_proxy": trusted_proxy,
    }
    host_set = (
        allowed_hosts(bind_host, bind_port, allow_remote) | {h.lower() for h in hosts} | set(public_hosts)
    )
    runs_hidden = bool(public_origin and public_origin.startswith("https:"))
    strict_client = (
        require_client
        if require_client is not None
        else os.environ.get("CAPSTOP_REQUIRE_CLIENT") in ("1", "true", "True")
    )

    def global_nano() -> int:
        return int(dash["global_cap_usd"] * NANO)

    def sync_shared() -> None:
        """Postgres: adopt the /api/budgets values another instance stored (check 8)."""
        if not hasattr(ledger, "shared_budgets"):
            return
        b = ledger.shared_budgets()
        if "global_cap_nano" in b:
            dash["global_cap_usd"] = Decimal(b["global_cap_nano"]) / NANO
        if "default_run_cap_usd" in b:
            dash["default_cap_usd"] = Decimal(b["default_run_cap_usd"])

    dash["sync_shared"] = sync_shared

    pending: list = []
    oai_base = upstream.rstrip("/")
    oai_url = oai_base + ("/chat/completions" if oai_base.endswith("/v1") else "/v1/chat/completions")
    ant_base = (anthropic_upstream or "https://api.anthropic.com").rstrip("/")
    ant_url = ant_base + ("/messages" if ant_base.endswith("/v1") else "/v1/messages")
    gem_base = (gemini_upstream or "https://generativelanguage.googleapis.com").rstrip("/")

    async def license_refresh():
        while True:
            await asyncio.sleep(30)  # A21: pick up a license file written by another instance
            try:
                license_state.refresh()
            except Exception:  # noqa: BLE001 - licensing never takes the proxy down
                log.info("license refresh failed")

    async def heartbeat():
        # heartbeat (lease extension + liveness) every beat_s; the expiry sweep every second so a
        # crashed instance's reservation settles within TTL + 1 s, not TTL + beat_s (check 9)
        tick = min(1.0, beat_s)
        since = 0.0
        while True:
            await asyncio.sleep(tick)
            since += tick
            try:
                if since >= beat_s:
                    since = 0.0
                    ledger.heartbeat()
                else:
                    ledger.reap()
                sync_shared()
            except ledger.errors:
                log.info("reservation heartbeat failed: ledger unavailable")

    if license_state is not None and hasattr(ledger, "max_instances"):
        ledger.max_instances = lambda: edition.max_instances(license_state)
        license_state.instances_in_use = ledger.instances_in_use

    async def startup(app):
        try:
            ledger.heartbeat()  # registers this instance and sets over_limit before the first request
            sync_shared()
        except ledger.errors:
            log.info("ledger unavailable at start")
        app["http"] = aiohttp.ClientSession(
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=None, connect=connect_timeout, sock_read=120),
            trace_configs=[upstream_trace()],
        )
        app["bg"] = [asyncio.ensure_future(heartbeat())]
        if license_state is not None:
            app["bg"].append(asyncio.ensure_future(license_refresh()))

    async def cleanup(app):
        for t in app["bg"]:
            t.cancel()
        await app["http"].close()
        if hasattr(ledger, "deregister"):
            try:
                ledger.deregister()  # a clean stop frees its slot at once; a killed one ages out (S3)
            except ledger.errors:
                log.info("instance deregister failed: ledger unavailable")

    async def read_body(req: web.Request):
        if req.headers.get("Content-Encoding", "identity").strip().lower() not in (
            "identity",
            "gzip",
            "deflate",
        ):
            return None, err(415, "unsupported_content_encoding")
        try:
            raw = await req.read()
        except web.HTTPRequestEntityTooLarge:
            return None, err(413, "request_too_large")
        except Exception:  # noqa: BLE001 (corrupt gzip/deflate body)
            return None, err(415, "unsupported_content_encoding")
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return None, err(400, "invalid_request")
        return body, None

    def parse_scope(req: web.Request):
        run_id = req.headers.get("X-Run-Id", "")[:200]
        if not run_id:
            return None, err(400, "missing_run_id")
        try:
            cap = Decimal(req.headers.get("X-Run-Cap-USD", str(dash["default_cap_usd"])))
        except InvalidOperation:
            cap = Decimal(-1)
        if not cap.is_finite() or cap < 0:
            return None, err(400, "invalid_cap")
        if cap > dash["max_cap_usd"]:
            return None, ceiling_err("run", "max_cap_usd", max_cap)
        agent_id = (req.headers.get("X-Agent-Id") or "")[:200] or None
        agent_cap_nano = None
        if "X-Agent-Cap-USD" in req.headers:
            try:
                acap = Decimal(req.headers.get("X-Agent-Cap-USD"))
            except InvalidOperation:
                acap = Decimal(-1)
            if not acap.is_finite() or acap < 0:
                return None, err(400, "invalid_cap")
            if acap > dash["max_cap_usd"]:
                return None, ceiling_err("agent", "max_cap_usd", max_cap)
            agent_cap_nano = int(acap * NANO)
        raw_cid = req.headers.get("X-Client-Id")
        raw_tok = req.headers.get("X-Client-Token")
        client_id = None
        if raw_cid is not None and not CLIENT_ID_RE.fullmatch(raw_cid):
            return None, err(400, "invalid_client_id")
        try:
            if raw_tok is not None:
                resolved = ledger.resolve_client_token(raw_tok)
                if resolved is None:
                    return None, err(401, "invalid_client_token")
                if raw_cid is not None and raw_cid != resolved["client_id"]:
                    return None, err(403, "client_token_mismatch")
                client_id = resolved["client_id"]
            elif raw_cid is not None:
                auth = ledger.get_client_auth(raw_cid)
                if auth is None:
                    return None, err(400, "unknown_client")
                if auth["require_token"]:
                    return None, err(401, "client_token_required")
                client_id = auth["client_id"]
            elif strict_client or ledger.has_token_required_client():
                return None, err(
                    401,
                    "client_required",
                    message="X-Client-Id or X-Client-Token is required",
                )
        except ledger.errors:
            return None, err(503, "ledger_unavailable")
        return (run_id, int(cap * NANO), agent_id, agent_cap_nano, client_id), None

    client_locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def client_gate(client_id: str | None):
        if client_id is None:
            yield
            return
        lock = client_locks.setdefault(client_id, asyncio.Lock())
        async with lock:
            yield

    def reserve_or_402(scope, worst):
        run_id, cap_nano, agent_id, agent_cap_nano, client_id = scope
        if getattr(ledger, "over_limit", False):  # S3: over the licensed instance count, never forward
            return None, err(503, "license_instance_limit")
        try:
            decision = ledger.reserve(
                run_id,
                cap_nano,
                worst,
                global_nano(),
                agent_id=agent_id,
                agent_cap_nano=agent_cap_nano,
                client_id=client_id,
            )
        except ledger.errors:
            # fail closed: nothing is forwarded when the reservation cannot be recorded (T3-08)
            log.info(
                "ledger unavailable", extra={"fields": {"event": "ledger_unavailable", "run_id": run_id}}
            )
            return None, err(503, "ledger_unavailable")
        if not decision.ok:
            if dash["metrics"]:
                dash["metrics"].refusals[decision.scope] += 1
            log.info("refused run=%s scope=%s worst_usd=%s", run_id, decision.scope, usd(worst))
            cfg = ledger.alert_config()
            for sc, sid, per, spent, capn in ledger.alert_states(
                run_id,
                agent_id,
                decision.period,
                getattr(ledger, "last_global_nano", None) or global_nano(),
                client_id=client_id,
            ):
                pending.extend(record_fires(ledger, sc, sid, per, spent, capn, desktop=cfg["desktop"]))
            gcap = getattr(ledger, "last_global_nano", None) or global_nano()
            return None, scope_error(decision, gcap, ledger.month_cap_nano)
        return decision, None

    def make_settle(
        run_id,
        model,
        worst,
        agent_id,
        period,
        apply_agent,
        apply_month,
        provider,
        team=None,
        client_id=None,
        reservation_id=None,
    ):
        state = {"done": False, "usage": None}

        def settle(actual: int, over: bool = False, input_tokens: int = 0, output_tokens: int = 0):
            if not state["done"]:
                state["done"] = True
                over = ledger.settle(
                    run_id,
                    worst,
                    actual,
                    over,
                    agent_id=agent_id,
                    period=period,
                    apply_agent=apply_agent,
                    apply_month=apply_month,
                    team_id=team["team_id"] if team else None,
                    client_id=client_id,
                    provider=provider,
                    model=model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    reservation_id=reservation_id,
                )
                ledger.set_provider(run_id, provider)
                if dash["metrics"]:
                    dash["metrics"].spend[provider] += actual / NANO
                r = REQ.get() or {}
                t0, up = r.get("t0"), r.get("up_start")
                fields = {
                    "event": "settle",
                    "request_id": r.get("id"),
                    "run_id": run_id,
                    "agent_id": agent_id,
                    "provider": provider,
                    "model": model,
                    "status": r.get("status"),
                    "cost_usd": usd(actual),
                    "overhead_ms": round(((up or time.monotonic()) - t0) * 1000, 3) if t0 else None,
                }
                log.info(
                    "settled run=%s model=%s cost_usd=%s over_cap=%s",
                    run_id,
                    model,
                    usd(actual),
                    over,
                    extra={"fields": fields},
                )
                cfg = ledger.alert_config()
                for sc, sid, per, spent, capn in ledger.alert_states(
                    run_id, agent_id, period, global_nano(), client_id=client_id
                ):
                    pending.extend(record_fires(ledger, sc, sid, per, spent, capn, desktop=cfg["desktop"]))

        return settle, state

    async def chat(req: web.Request):
        body, e = await read_body(req)
        if e:
            return e
        model = body.get("model")
        price = resolve_price(prices, model)
        if price is None:
            return err(400, "unpriced_model", model=str(model)[:100])
        scope, e = parse_scope(req)
        if e:
            return e
        run_id, _cap_nano, agent_id, _ac, client_id = scope
        a, b = body.get("max_completion_tokens"), body.get("max_tokens")
        if a is not None and b is not None and a != b:
            return err(400, "invalid_request", param="max_tokens")
        max_out = default_max_tokens if a is None and b is None else (a if a is not None else b)
        n = body.get("n", 1)
        if not pos_int(max_out, 10**9) or not pos_int(n, 128):
            return err(400, "invalid_request", param="max_tokens/n")
        body.pop("max_tokens", None)
        body["max_completion_tokens"] = max_out
        try:
            n_in = prompt_estimate(body)
        except ValueError:
            return err(400, "unsupported_part", part="file")
        p_in, p_out = price.rates(n_in)
        worst = n_in * p_in + max_out * p_out * n
        async with client_gate(client_id):
            decision, e = reserve_or_402(scope, worst)
            if e:
                return e
            headroom = decision.headroom
            settle, st = make_settle(
                run_id,
                model,
                worst,
                agent_id,
                decision.period,
                decision.apply_agent,
                decision.apply_month,
                "openai",
                team=decision.team,
                client_id=client_id,
                reservation_id=decision.reservation_id,
            )
            headers = filter_headers(req, FORWARD_OPENAI)
            stream = bool(body.get("stream"))
            if stream:
                body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
            resp, out_est = None, 0

            def cost(usage: dict) -> tuple[int, int, int]:
                inp, out = tok(usage, "prompt_tokens"), tok(usage, "completion_tokens")
                return inp * p_in + out * p_out, inp, out

            try:
                async with app["http"].post(
                    oai_url,
                    json=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=stream_timeout if stream else slow_timeout,
                ) as up:
                    if up.status != 200 or not stream:
                        data = await up.read()
                        if up.status == 200:
                            try:
                                c_nano, inp_t, out_t = cost(json.loads(data)["usage"])
                                settle(c_nano, input_tokens=inp_t, output_tokens=out_t)
                            except (ValueError, KeyError, TypeError, AttributeError):
                                settle(worst)
                        else:
                            settle(0)
                        ct = up.headers.get("Content-Type", "application/json")
                        return web.Response(body=data, status=up.status, headers={"Content-Type": ct})
                    resp = web.StreamResponse(
                        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
                    )
                    await resp.prepare(req)
                    async for event in iter_sse(up.content):
                        _ev, d = parse_sse(event)
                        if is_done(event):
                            # Settle before the client can see [DONE]: it may close or read /runs at once.
                            if st["usage"] is not None:
                                settle(
                                    st["usage"][0], input_tokens=st["usage"][1], output_tokens=st["usage"][2]
                                )
                            await resp.write(event + b"\n\n")
                            break
                        if d:
                            chs = d.get("choices") if isinstance(d.get("choices"), list) else []
                            # Usage counts only when terminal: a chunk whose listed choices all finished, or a
                            # choices-less trailer. Any later chunk with choices voids it (e.g. Azure's leading
                            # prompt_filter_results chunk carries a partial usage before the content).
                            if chs:
                                st["usage"] = None
                            if d.get("usage") and (
                                not chs or all(isinstance(c, dict) and c.get("finish_reason") for c in chs)
                            ):
                                try:
                                    st["usage"] = cost(d["usage"])
                                except (TypeError, AttributeError):
                                    pass
                            for ch in d.get("choices") or []:
                                delta = ch.get("delta") or {}
                                tc = delta.get("tool_calls")
                                text = "".join(
                                    v if isinstance(v, str) else ""
                                    for v in (
                                        delta.get(k) for k in ("content", "reasoning_content", "reasoning")
                                    )
                                ) + (json.dumps(tc) if tc else "")
                                out_est += estimate_tokens(text) if text else 0
                            if not st["done"] and n_in * p_in + out_est * p_out > headroom:
                                settle(n_in * p_in + out_est * p_out, over=True)
                                info = over_cap_body(run_id, ledger._raw(run_id))
                                await resp.write(b"data: " + json.dumps({"error": info}).encode() + b"\n\n")
                                return resp
                        await resp.write(event + b"\n\n")
                    if st["usage"] is not None:
                        settle(st["usage"][0], input_tokens=st["usage"][1], output_tokens=st["usage"][2])
                    else:
                        settle(worst)
                    return resp
            except aiohttp.ClientConnectorError as exc:
                settle(0)
                log.info("upstream unavailable: %s", redact_text(str(exc)))
                return err(502, "upstream_unavailable")
            except (aiohttp.ClientError, TimeoutError) as exc:
                settle(max(worst, n_in * p_in + out_est * p_out))
                log.info("upstream error: %s", redact_text(str(exc)))
                return resp if resp is not None and resp.prepared else err(502, "upstream_unavailable")
            finally:
                settle(worst)

    async def messages(req: web.Request):
        body, e = await read_body(req)
        if e:
            return e
        model = body.get("model")
        price = resolve_price(prices, model)
        if price is None:
            return err(400, "unpriced_model", model=str(model)[:100])
        scope, e = parse_scope(req)
        if e:
            return e
        run_id, _cap, agent_id, _ac, client_id = scope
        max_out = body.get("max_tokens")
        if not pos_int(max_out, 10**9):
            return err(400, "invalid_request", param="max_tokens")
        try:
            n_in = anthropic_prompt_estimate(body)
        except ValueError:
            return err(400, "unsupported_part", part="file")
        p_in, p_out = price.rates(n_in)
        worst = n_in * p_in + max_out * p_out
        async with client_gate(client_id):
            decision, e = reserve_or_402(scope, worst)
            if e:
                return e
            headroom = decision.headroom
            settle, st = make_settle(
                run_id,
                model,
                worst,
                agent_id,
                decision.period,
                decision.apply_agent,
                decision.apply_month,
                "anthropic",
                team=decision.team,
                client_id=client_id,
                reservation_id=decision.reservation_id,
            )
            headers = filter_headers(req, FORWARD_ANTHROPIC)
            stream = bool(body.get("stream"))
            resp, out_est = None, 0
            start_usage, delta_usage = {}, {}

            def ant_cost(inp_usage, out_usage) -> tuple[int, int, int]:
                inp = tok(inp_usage, "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                out = tok(out_usage, "output_tokens")
                pi, po = price.rates(inp)
                return inp * pi + out * po, inp, out

            try:
                async with app["http"].post(
                    ant_url,
                    json=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=stream_timeout if stream else slow_timeout,
                ) as up:
                    if up.status != 200 or not stream:
                        data = await up.read()
                        if up.status == 200:
                            try:
                                u = json.loads(data)["usage"]
                                c_nano, inp_t, out_t = ant_cost(u, u)
                                settle(c_nano, input_tokens=inp_t, output_tokens=out_t)
                            except (ValueError, KeyError, TypeError, AttributeError):
                                settle(worst)
                        else:
                            settle(0)
                        ct = up.headers.get("Content-Type", "application/json")
                        return web.Response(body=data, status=up.status, headers={"Content-Type": ct})
                    resp = web.StreamResponse(
                        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
                    )
                    await resp.prepare(req)
                    async for event in iter_sse(up.content):
                        ev, obj = parse_sse(event)
                        typ = ev or (obj.get("type") if isinstance(obj, dict) else None)
                        if typ == "message_start":
                            start_usage = ((obj.get("message") or {}).get("usage")) or {}
                        elif typ == "message_delta":
                            # Output usage counts only on the terminal delta that carries stop_reason.
                            if obj.get("usage") and (obj.get("delta") or {}).get("stop_reason"):
                                delta_usage = obj["usage"]
                        elif typ == "content_block_delta":
                            text = (obj.get("delta") or {}).get("text") or ""
                            if isinstance(text, str) and text:
                                out_est += estimate_tokens(text)
                            if not st["done"] and n_in * p_in + out_est * p_out > headroom:
                                settle(n_in * p_in + out_est * p_out, over=True)
                                info = over_cap_body(run_id, ledger._raw(run_id))
                                await resp.write(
                                    b"event: error\ndata: " + json.dumps({"error": info}).encode() + b"\n\n"
                                )
                                return resp
                        await resp.write(event + b"\n\n")
                    if start_usage and delta_usage:
                        try:
                            c_nano, inp_t, out_t = ant_cost(start_usage, delta_usage)
                            settle(c_nano, input_tokens=inp_t, output_tokens=out_t)
                        except (TypeError, AttributeError):
                            settle(worst)
                    else:
                        settle(worst)
                    return resp
            except aiohttp.ClientConnectorError as exc:
                settle(0)
                log.info("upstream unavailable: %s", redact_text(str(exc)))
                return err(502, "upstream_unavailable")
            except (aiohttp.ClientError, TimeoutError) as exc:
                settle(max(worst, n_in * p_in + out_est * p_out))
                log.info("upstream error: %s", redact_text(str(exc)))
                return resp if resp is not None and resp.prepared else err(502, "upstream_unavailable")
            finally:
                settle(worst)

    async def gemini(req: web.Request):
        tail = req.match_info["tail"]
        if tail.endswith(":streamGenerateContent"):
            method, model = "streamGenerateContent", tail[: -len(":streamGenerateContent")]
        elif tail.endswith(":generateContent"):
            method, model = "generateContent", tail[: -len(":generateContent")]
        else:
            return err(404, "not_found")
        version = "v1beta" if req.path.startswith("/v1beta/") else "v1"
        if not valid_model(model):
            return err(400, "invalid_model", param="model")
        body, e = await read_body(req)
        if e:
            return e
        price = resolve_price(prices, model)
        if price is None:
            return err(400, "unpriced_model", model=str(model)[:100])
        scope, e = parse_scope(req)
        if e:
            return e
        run_id, _cap, agent_id, _ac, client_id = scope
        cfg = body.get("generationConfig") or body.get("generation_config") or {}
        max_out = cfg.get("maxOutputTokens", cfg.get("max_output_tokens", default_max_tokens))
        n = cfg.get("candidateCount", cfg.get("candidate_count", 1))
        if not pos_int(max_out, 10**9) or not pos_int(n, 8):
            return err(400, "invalid_request", param="maxOutputTokens/candidateCount")
        try:
            n_in = gemini_prompt_estimate(body)
        except ValueError:
            return err(400, "unsupported_part", part="file")
        p_in, p_out = price.rates(n_in)
        worst = n_in * p_in + max_out * p_out * n
        async with client_gate(client_id):
            decision, e = reserve_or_402(scope, worst)
            if e:
                return e
            headroom = decision.headroom
            settle, st = make_settle(
                run_id,
                model,
                worst,
                agent_id,
                decision.period,
                decision.apply_agent,
                decision.apply_month,
                "gemini",
                team=decision.team,
                client_id=client_id,
                reservation_id=decision.reservation_id,
            )
            headers = filter_headers(req, FORWARD_GEMINI)
            qkey = req.query.get("key")
            if qkey and not any(k.lower() == "x-goog-api-key" for k in headers):
                headers["x-goog-api-key"] = qkey
            stream = method == "streamGenerateContent"
            alt = req.query.get("alt")
            url = f"{gem_base}/{version}/models/{model}:{method}"
            if alt == "sse":
                url += "?alt=sse"
            resp, out_est = None, 0

            def gem_cost(usage: dict) -> tuple[int, int, int]:
                inp = tok(usage, "promptTokenCount", "toolUsePromptTokenCount")
                out = tok(usage, "candidatesTokenCount", "thoughtsTokenCount")
                pi, po = price.rates(inp)
                return inp * pi + out * po, inp, out

            try:
                async with app["http"].post(
                    url,
                    json=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=stream_timeout if stream else slow_timeout,
                ) as up:
                    if up.status != 200 or not stream:
                        data = await up.read()
                        if up.status == 200:
                            try:
                                c_nano, inp_t, out_t = gem_cost(json.loads(data)["usageMetadata"])
                                settle(c_nano, input_tokens=inp_t, output_tokens=out_t)
                            except (ValueError, KeyError, TypeError, AttributeError):
                                settle(worst)
                        else:
                            settle(0)
                        ct = up.headers.get("Content-Type", "application/json")
                        return web.Response(body=data, status=up.status, headers={"Content-Type": ct})
                    ctype = up.headers.get("Content-Type", "text/event-stream")
                    resp = web.StreamResponse(headers={"Content-Type": ctype, "Cache-Control": "no-cache"})
                    await resp.prepare(req)
                    gem_pending = None
                    gem_finished: set[int] = set()
                    async for event in iter_sse(up.content):
                        _ev, obj = parse_sse(event)
                        if not obj:
                            try:
                                obj = json.loads(event.strip() or b"{}")
                            except ValueError:
                                obj = {}
                        if isinstance(obj, dict):
                            if obj.get("usageMetadata"):
                                try:
                                    gem_pending = gem_cost(obj["usageMetadata"])
                                except (TypeError, AttributeError):
                                    pass
                            # Usage is complete only once every requested candidate index reported finishReason.
                            cands = obj.get("candidates")
                            for c in cands if isinstance(cands, list) else []:
                                if isinstance(c, dict) and c.get("finishReason"):
                                    idx = c.get("index", 0)
                                    if isinstance(idx, int) and 0 <= idx < n:
                                        gem_finished.add(idx)
                            if gem_pending is not None and len(gem_finished) == n:
                                st["usage"] = gem_pending
                            out_est += gemini_text_tokens(obj)
                        if not st["done"] and n_in * p_in + out_est * p_out > headroom:
                            settle(n_in * p_in + out_est * p_out, over=True)
                            info = over_cap_body(run_id, ledger._raw(run_id))
                            await resp.write(b"data: " + json.dumps({"error": info}).encode() + b"\n\n")
                            return resp
                        await resp.write(event + b"\n\n")
                    if st["usage"] is not None:
                        settle(st["usage"][0], input_tokens=st["usage"][1], output_tokens=st["usage"][2])
                    else:
                        settle(worst)
                    return resp
            except aiohttp.ClientConnectorError as exc:
                settle(0)
                log.info("upstream unavailable: %s", redact_text(str(exc)))
                return err(502, "upstream_unavailable")
            except (aiohttp.ClientError, TimeoutError) as exc:
                settle(max(worst, n_in * p_in + out_est * p_out))
                log.info("upstream error: %s", redact_text(str(exc)))
                return resp if resp is not None and resp.prepared else err(502, "upstream_unavailable")
            finally:
                settle(worst)

    def runs_not_public(req) -> bool:
        """S9: no unauthenticated /runs on a public (https or trusted-proxy) deployment."""
        if not (runs_hidden or (trusted_proxy is not None and peer_ip(req.remote) == trusted_proxy)):
            return False
        return runs_path(req.raw_path)

    async def run(req: web.Request):
        r = ledger.get(req.match_info["id"])
        return web.json_response(r) if r else err(404, "run_not_found")

    @web.middleware
    async def host_check(req, handler):
        REQ.set({"id": uuid.uuid4().hex, "t0": time.monotonic(), "up_start": None, "status": None})
        if runs_not_public(req):
            return err(404, "not_found")
        # L-A: trust the Host header, not req.host (absolute-form URIs overwrite that)
        raw = (req.headers.get("Host") or "").strip().lower()
        if not raw:
            raw = (req.host or "").strip().lower()
        if not host_allowed(raw, host_set):
            return err(421, "misdirected_request")
        if req.headers.get("Host") and not host_header_matches_url(raw, req.url.host, req.url.port):
            return err(421, "misdirected_request")
        return await handler(req)

    def model_label(model) -> str:
        """S7: a priced id or the fixed value 'unpriced' (bounded cardinality)."""
        if isinstance(model, str) and resolve_price(prices, model) is not None:
            m = DATED.fullmatch(model)
            return m.group(1) if model not in prices and m else model
        return "unpriced"

    @web.middleware
    async def measure(req, handler):
        m = dash["metrics"]
        if m is None or not req.path.startswith(("/v1/", "/v1beta/")):
            return await handler(req)
        status = 500
        try:
            resp = await handler(req)
            status = resp.status
            return resp
        except web.HTTPException as e:
            status = e.status
            raise
        finally:
            path = req.path
            if path == "/v1/messages":
                provider, model = "anthropic", None
            elif path.startswith(("/v1beta/models/", "/v1/models/")):
                provider, model = "gemini", path.split("/models/", 1)[1].split(":", 1)[0]
            else:
                provider, model = "openai", None
            if model is None:
                try:  # the handler already read the body; aiohttp returns the cached bytes
                    model = json.loads(await req.read()).get("model")
                except Exception:  # noqa: BLE001 - unreadable or non-JSON body -> 'unpriced'
                    model = None
            m.requests[(provider, model_label(model), str(status))] += 1
            r = REQ.get() or {}
            if r.get("up_start") and r.get("t0"):
                m.overhead.observe(r["up_start"] - r["t0"])
                m.upstream.observe(time.monotonic() - r["up_start"], (("provider", provider),))

    def send_signed(payloads):
        """T3-14 (paid): signed copies of the alert events, in the background with retries."""
        mod = edition.module("signed_webhooks", license_state)
        if mod is None:
            if not dash.get("signed_warned"):
                dash["signed_warned"] = True
                log.info(
                    "signed webhook not sent: license_required feature=signed_webhooks",
                    extra={"fields": {"event": "license_required", "feature": "signed_webhooks"}},
                )
            return
        task = asyncio.ensure_future(mod.deliver(signed_webhook[0], signed_webhook[1], payloads))
        bg_sends.add(task)
        task.add_done_callback(bg_sends.discard)

    bg_sends: set = set()

    @web.middleware
    async def flush_alerts(req, handler):
        try:
            return await handler(req)
        finally:
            if pending:
                sent, pending[:] = pending[:], []
                await deliver(ledger.alert_config()["webhook_url"], sent)
                if signed_webhook:
                    send_signed(sent)

    app = web.Application(client_max_size=32 * 1024 * 1024, middlewares=[host_check, measure, flush_alerts])
    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/messages", messages)
    app.router.add_route("POST", r"/v1beta/models/{tail:.+}", gemini)
    app.router.add_route("POST", r"/v1/models/{tail:.+}", gemini)
    app.router.add_get("/runs/{id}", run)

    async def healthz(_req: web.Request):
        return web.Response(body=compact({"status": "ok"}), content_type="application/json")

    async def readyz(req: web.Request):
        reason = ledger.ready_reason() or dash.get("not_ready")
        # L5: ledger/version only on loopback with no proxy; reason stays on every not-ready body
        body = readyz_payload(readyz_full(req.remote, trusted_proxy), reason, ledger.kind, VERSION)
        status = 503 if reason else 200
        return web.Response(status=status, body=compact(body), content_type="application/json")

    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", readyz)
    if dash["token"]:
        register_dashboard(app, ledger, dash)
    if billing is not None:  # T3-15: vendor-only routes; absent (404) unless CAPSTOP_BILLING=on
        billing(app)
    return app
