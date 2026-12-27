"""Dashboard /api/* and /ui routes (T2-10)."""

import hmac
import json
import posixpath
import re
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote

from aiohttp import web

from . import edition
from .alerts import InvalidWebhook, validate_webhook_url
from .ledger import cap_nano, load_tz, usd, valid_period
from .netcfg import peer_ip
from .ui import CONTENT_TYPES, SECURITY_HEADERS, asset_path, render_index

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
WILDCARD_BINDS = {"0.0.0.0", "::", "*"}


def err(status: int, type_: str, **extra) -> web.Response:
    return web.json_response({"error": {"type": type_, **extra}}, status=status)


def ceiling_err(scope: str, which: str, ceiling, agent_id=None, team_id=None, client_id=None) -> web.Response:
    extra = {"scope": scope, "ceiling": which, "ceiling_usd": float(ceiling)}
    if agent_id is not None:
        extra["agent_id"] = agent_id
    if team_id is not None:
        extra["team_id"] = team_id
    if client_id is not None:
        extra["client_id"] = client_id
    return err(400, "cap_above_ceiling", **extra)


def parse_host_header(raw: str) -> tuple[str, int | None] | None:
    """Split a Host header into (name, port). None if the port is not numeric or brackets are bad."""
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    if raw.startswith("["):
        close = raw.find("]")
        if close < 1:
            return None
        host = raw[: close + 1]
        rest = raw[close + 1 :]
        if not rest:
            return host, None
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return None
    if raw.count(":") == 1:
        host, port = raw.split(":")
        if not host or not port.isdigit():
            return None
        return host, int(port)
    return raw, None  # name, IPv4, or bare IPv6 without a port


def _bare_host(name: str) -> str:
    name = (name or "").lower()
    return name[1:-1] if name.startswith("[") and name.endswith("]") else name


def host_allowed(raw: str, host_set: set[str]) -> bool:
    """True if the Host header is a listed host[:port] (never a wildcard bind, never a suffix).

    A header with a port must match host:port in the set (L-B: the bare name alone is not enough).
    A header without a port may still match the bare name.
    """
    parsed = parse_host_header(raw)
    if parsed is None:
        return False
    host, port = parsed
    bare = _bare_host(host)
    if host in WILDCARD_BINDS or bare in WILDCARD_BINDS:
        return False
    if port is not None:
        return f"{host}:{port}" in host_set or (bare != host and f"{bare}:{port}" in host_set)
    return host in host_set or bare in host_set


def host_header_matches_url(host_header: str, url_host: str | None, url_port: int | None) -> bool:
    """False when an absolute-form request-URI names a different host than the Host header (L-A)."""
    if not url_host:
        return True
    parsed = parse_host_header(host_header)
    if parsed is None:
        return False
    h, p = parsed
    if _bare_host(h) != _bare_host(url_host):
        return False
    return not (p is not None and url_port is not None and p != url_port)


def team_path_invalid(path: str, raw_path: str = "") -> bool:
    """True when a /api/teams/{id} path has a slash in the id (including a %2f in the raw path)."""
    for pth in (path, unquote(raw_path.split("?", 1)[0])):
        if pth.startswith("/api/teams/"):
            ident = pth[len("/api/teams/") :].rstrip("/")
            if "/" in ident:
                return True
    raw = raw_path.split("?", 1)[0].lower()
    return "/api/teams/" in raw and "%2f" in raw


def client_path_invalid(raw_path: str = "") -> bool:
    raw = raw_path.split("?", 1)[0].lower()
    return "/api/clients/" in raw and "%2f" in raw


def allowed_hosts(bind: str, port: int, allow_remote: bool) -> set[str]:
    names = {"127.0.0.1", "localhost", "[::1]", "::1"}
    out = set()
    for n in names:
        out.add(n)
        out.add(f"{n}:{port}")
        if n == "[::1]":
            out.add(f"[::1]:{port}")
    if allow_remote and bind not in WILDCARD_BINDS:
        out.add(bind.lower())
        out.add(f"{bind.lower()}:{port}")
    return {h.lower() for h in out}


def allowed_origins(bind: str, port: int, allow_remote: bool, scheme: str = "http") -> set[str]:
    origins = {
        f"{scheme}://127.0.0.1:{port}",
        f"{scheme}://localhost:{port}",
        f"{scheme}://[::1]:{port}",
    }
    if allow_remote and bind not in WILDCARD_BINDS:
        origins.add(f"{scheme}://{bind}:{port}")
    return {o.lower() for o in origins}


def is_loopback_origin(origin: str) -> bool:
    host = origin.split("://", 1)[-1].rsplit(":", 1)[0]
    return host in {"127.0.0.1", "localhost", "[::1]"}


def origin_allowed(state: dict, origin: str, remote: str | None) -> bool:
    """S1 Origin rule (G6/G7), chosen by the TCP peer, never by X-Forwarded-*."""
    public = state.get("public_origin")
    proxy = state.get("trusted_proxy")
    if proxy is not None and peer_ip(remote) == proxy:
        return origin == public  # via the trusted proxy: only the public origin
    if is_loopback_peer(remote):
        return origin == public or origin in state["origins"]
    if proxy is not None:
        return False  # public origin only from the proxy or a direct loopback peer
    return origin == public or origin in state["remote_origins"]


def runs_path(raw_path: str) -> bool:
    """True for /runs and /runs/* after case folding, %-decoding and dot/slash normalisation (S9)."""
    raw = re.sub("/+", "/", "/" + unquote(raw_path.split("?", 1)[0]).lower())
    return any(p == "/runs" or p.startswith("/runs/") for p in (raw, posixpath.normpath(raw)))


def host_name(raw: str) -> str:
    raw = raw.strip().lower()
    if raw.startswith("["):
        host = raw.rsplit("]", 1)[0] + "]"
        return host
    return raw.split(":")[0]


def is_loopback_host(raw: str, port: int) -> bool:
    h = raw.strip().lower()
    if h.startswith("["):
        name, _, rest = h.partition("]")
        name = name + "]"
        p = rest[1:] if rest.startswith(":") else ""
    else:
        if ":" in h:
            name, p = h.rsplit(":", 1)
            if not p.isdigit():
                name, p = h, ""
        else:
            name, p = h, ""
    if name not in {"127.0.0.1", "localhost", "[::1]", "::1"}:
        return False
    return (not p) or int(p) == port or (int(p) == 80 and port == 80)


def is_loopback_peer(ip: str | None) -> bool:
    if not ip:
        return False
    ip = ip.split("%")[0]
    if ip.startswith("::ffff:"):
        ip = ip.split("::ffff:")[-1]
    if ip == "::1":
        return True
    parts = ip.split(".")
    return len(parts) == 4 and parts[0] == "127" and all(p.isdigit() and int(p) <= 255 for p in parts)


def h1_embed(req: web.Request, allow_remote: bool, port: int) -> bool:
    if allow_remote:
        return False
    if not is_loopback_peer(req.remote):
        return False
    return is_loopback_host(req.headers.get("Host") or req.host or "", port)


def parse_origin(value: str | None) -> str | None:
    if not value or value.lower() == "null":
        return None
    # Referer may be a full URL
    try:
        from urllib.parse import urlsplit

        p = urlsplit(value)
        if not p.scheme or not p.netloc:
            return None
        return f"{p.scheme}://{p.netloc}".lower()
    except ValueError:
        return None


def parse_cap(val) -> Decimal:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError("invalid_cap")  # noqa: TRY004
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError) as e:
        raise ValueError("invalid_cap") from e
    if not d.is_finite() or d < 0:
        raise ValueError("invalid_cap")
    return d


def parse_limit(req) -> int:
    raw = req.query.get("limit")
    if raw is None or raw == "":
        return 100
    try:
        n = int(raw)
    except ValueError as e:
        raise ValueError("limit") from e
    if n < 1 or n > 1000:
        raise ValueError("limit")
    return n


API_GET = {
    "/api/status",
    "/api/runs",
    "/api/agents",
    "/api/month",
    "/api/budgets",
    "/api/alerts",
    "/api/alerts/config",
}
API_PUT = {"/api/budgets", "/api/alerts/config"}
LICENSE_BODY_MAX = 16 * 1024


def paid_feature(path: str) -> str | None:
    """The license claim a dashboard path needs (Slice 3 / Agency paid gate), or None."""
    if path == "/api/teams" or path.startswith("/api/teams/"):
        return "team_budgets"
    if path == "/api/clients" or path.startswith("/api/clients/"):
        if path.endswith("/export.csv"):
            return "rebill_export"
        return "client_budgets"
    return None


class FailureLimiter:
    """At most `limit` failures per peer in a sliding `window` seconds."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = {}

    def _recent(self, peer: str) -> deque:
        q = self.hits.setdefault(peer or "-", deque())
        cut = time.monotonic() - self.window
        while q and q[0] < cut:
            q.popleft()
        return q

    def blocked(self, peer: str) -> bool:
        return len(self._recent(peer)) >= self.limit

    def fail(self, peer: str) -> None:
        self._recent(peer).append(time.monotonic())


def api_methods(path: str) -> set[str]:
    """Allowed methods for a dashboard path; empty set means unknown /api/*."""
    methods: set[str] = set()
    if path in API_GET or (
        path.startswith(("/api/runs/", "/api/agents/")) and path not in {"/api/runs/", "/api/agents/"}
    ):
        methods.add("GET")
    if path in API_PUT:
        methods.add("PUT")
    if path == "/api/license":
        methods |= {"GET", "POST"}
    if path == "/api/teams":
        methods.add("GET")
    if path.startswith("/api/teams/") and "/" not in path[len("/api/teams/") :] and path != "/api/teams/":
        methods |= {"GET", "PUT"}
    if path == "/api/clients":
        methods.add("GET")
    if path.startswith("/api/clients/") and path != "/api/clients/":
        rest = path[len("/api/clients/") :]
        if "/" not in rest:
            methods |= {"GET", "PUT"}
        else:
            parts = rest.split("/")
            if len(parts) == 2 and parts[0]:
                if parts[1] == "token":
                    methods |= {"POST", "DELETE"}
                elif parts[1] == "export.csv":
                    methods.add("GET")
    return methods


def register(app: web.Application, ledger, state: dict) -> None:
    async def ui_index(req: web.Request):
        # a shared CAPSTOP_DASHBOARD_TOKEN is operator-distributed and never embedded (check 49);
        # S1: public/container mode (public origin or trusted proxy set) never embeds either
        public = state.get("public_origin") or state.get("trusted_proxy") is not None
        embed = (
            state.get("embed_token", True)
            and not public
            and h1_embed(req, state["allow_remote"], state["port"])
        )
        tok = state["token"] if embed else None
        return web.Response(body=render_index(tok), content_type="text/html", charset="utf-8")

    async def ui_asset(req: web.Request):
        p = asset_path(req.match_info["p"])
        if p is None:
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Content-Type": CONTENT_TYPES[p.suffix]})

    def presented_token(req) -> str | None:
        got = None
        auth = req.headers.get("Authorization")
        if auth and auth.lower().startswith("bearer "):
            got = auth[7:].strip()
        hdr = req.headers.get("X-Capstop-Token")
        if hdr:
            got = hdr
        return got or None

    def token_ok(req) -> bool:
        got = presented_token(req)
        if got is None:
            return False
        # L3: aiohttp decodes header bytes with surrogateescape; encode back the same way (no TypeError/500)
        return hmac.compare_digest(
            got.encode("utf-8", "surrogateescape"), state["token"].encode("utf-8", "surrogateescape")
        )

    def reject_token(req):
        if token_failures.blocked(req.remote):
            return err(429, "rate_limited")
        token_failures.fail(req.remote)
        got = presented_token(req)
        # L3: a non-ASCII token is a normal auth failure, not a 500, and is 401 not 403
        if got is not None and not got.isascii():
            return err(401, "unauthorized")
        return err(403, "forbidden")

    def origin_ok(req) -> bool:
        raw = req.headers.get("Origin")
        if raw is None:
            raw = req.headers.get("Referer")
        origin = parse_origin(raw)
        if origin is None:
            return False
        return origin_allowed(state, origin, req.remote)

    @web.middleware
    async def api_guard(req, handler):
        path = req.path
        is_api = path.startswith("/api/")
        is_ui = path == "/ui" or path.startswith("/ui/")

        def attach(resp):
            if is_api or is_ui:
                for k, v in SECURITY_HEADERS.items():
                    resp.headers.setdefault(k, v)
            return resp

        allowed = api_methods(path) if is_api else None
        if is_ui and req.method == "OPTIONS":
            return attach(err(405, "method_not_allowed"))
        if is_api:
            if req.method == "OPTIONS" or (allowed and req.method not in allowed):
                return attach(err(405, "method_not_allowed"))
            if not token_ok(req):
                # T3-08: a peer guessing the dashboard token gets 429 past 10 failures a second
                return attach(reject_token(req))
            if team_path_invalid(path, req.raw_path):
                return attach(err(400, "invalid_request", param="team_id"))
            if client_path_invalid(req.raw_path):
                return attach(err(400, "invalid_client_id"))
            if not allowed:
                return attach(err(404, "not_found"))
            feature = paid_feature(path)
            if feature and edition.module(feature, state.get("license")) is None:
                return attach(err(403, "license_required", feature=feature))
            if req.method in {"PUT", "POST", "PATCH", "DELETE"}:
                if not origin_ok(req):
                    return attach(err(403, "forbidden"))
                if path == "/api/license" and license_failures.blocked(req.remote):
                    return attach(err(429, "rate_limited"))
                ct = (req.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ct != "application/json":
                    return attach(err(415, "unsupported_media_type"))
        try:
            resp = await handler(req)
        except web.HTTPException as e:
            attach(e)
            raise
        return attach(resp)

    license_failures = FailureLimiter(10, 60.0)
    token_failures = FailureLimiter(10, 1.0)

    async def api_license_get(_req):
        lic = state.get("license")
        if lic is None:
            return err(404, "not_found")
        return web.json_response(lic.describe())

    async def api_license_post(req):
        lic = state.get("license")
        if lic is None:
            return err(404, "not_found")
        if (req.content_length or 0) > LICENSE_BODY_MAX:
            return err(413, "payload_too_large")
        raw = await req.read()
        if len(raw) > LICENSE_BODY_MAX:
            return err(413, "payload_too_large")
        if lic.env_token:
            return err(409, "license_managed_by_env")
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        token = body.get("license") if isinstance(body, dict) else None
        if not isinstance(token, str):
            license_failures.fail(req.remote)
            return err(400, "invalid_request")
        res = lic.evaluate(token)
        if not res.active:
            license_failures.fail(req.remote)
            return err(400, "license_invalid", reason=res.reason)
        lic.install(token)
        return web.json_response(lic.describe())

    def team_handler(name):
        async def handler(req):
            mod = edition.module("team_budgets", state.get("license"))
            if mod is None:
                return err(403, "license_required", feature="team_budgets")
            return await getattr(mod, name)(req, ledger, state)

        return handler

    def ee_handler(feature, name):
        async def handler(req):
            mod = edition.module(feature, state.get("license"))
            if mod is None:
                return err(403, "license_required", feature=feature)
            return await getattr(mod, name)(req, ledger, state)

        return handler

    def budgets_body():
        return {
            "timezone": ledger.timezone,
            "default_run_cap_usd": float(state["default_cap_usd"]),
            "global_cap_usd": float(state["global_cap_usd"]),
            "month": ledger.get_month(),
            "agents": ledger.all_agents(),
        }

    async def metrics_get(req):
        """T3-12: token-gated like /api (same 403 body, same bad-token 429)."""
        if not token_ok(req):
            return reject_token(req)
        lic = state.get("license")
        plan = lic.describe()["plan"] if lic is not None else "free"
        body = state["metrics"].render(
            ledger_kind=ledger.kind,
            ledger_up=ledger.ready_reason() != "ledger_unavailable",
            expired=ledger.counters["reservation_expired"],
            plan=plan,
        )
        return web.Response(
            text=body, content_type="text/plain", charset="utf-8", headers={"Cache-Control": "no-store"}
        )

    async def api_status(_req):
        return web.json_response(
            {
                "host": state["host"],
                "port": state["port"],
                "timezone": ledger.timezone,
                "providers": ["openai", "anthropic", "gemini"],
                "allow_remote": state["allow_remote"],
                "max_cap_usd": float(state["max_cap_usd"]),
                "max_global_cap_usd": float(state["max_global_cap_usd"]),
                "global_spent_usd": usd(ledger.global_spent_nano()),
                "global_cap_usd": float(state["global_cap_usd"]),
            }
        )

    async def api_runs(req):
        try:
            limit = parse_limit(req)
        except ValueError:
            return err(400, "invalid_request", param="limit")
        agent_id = req.query.get("agent_id")
        cursor = req.query.get("cursor")
        try:
            rows, nxt = ledger.list_runs(agent_id=agent_id, limit=limit, cursor=cursor)
        except ValueError:
            return err(400, "invalid_request", param="cursor")
        return web.json_response({"runs": rows, "next_cursor": nxt})

    async def api_run(req):
        r = ledger.api_run(req.match_info["id"])
        return web.json_response(r) if r else err(404, "run_not_found")

    async def api_agents(req):
        try:
            limit = parse_limit(req)
        except ValueError:
            return err(400, "invalid_request", param="limit")
        cursor = req.query.get("cursor")
        try:
            rows, nxt = ledger.list_agents(limit=limit, cursor=cursor)
        except ValueError:
            return err(400, "invalid_request", param="cursor")
        return web.json_response({"agents": rows, "next_cursor": nxt})

    async def api_agent(req):
        a = ledger.get_agent(req.match_info["id"])
        return web.json_response(a) if a else err(404, "agent_not_found")

    async def api_month(req):
        period = req.query.get("period")
        if period is None:
            period = ledger.period_at()
        elif not valid_period(period):
            return err(400, "invalid_request", param="period")
        return web.json_response(ledger.get_month(period))

    def sync_shared():
        if state.get("sync_shared"):
            try:
                state["sync_shared"]()
            except ledger.errors:
                pass

    async def api_budgets_get(_req):
        sync_shared()
        return web.json_response(budgets_body())

    async def api_budgets_put(req):
        try:
            body = await req.json()
        except (json.JSONDecodeError, ValueError):
            return err(400, "invalid_request")
        if not isinstance(body, dict):
            return err(400, "invalid_request")
        # ignore ceiling fields
        body = {k: v for k, v in body.items() if k not in {"max_cap_usd", "max_global_cap_usd"}}
        try:
            tz = body.get("timezone")
            if tz is not None:
                load_tz(tz)
            default_run = parse_cap(body["default_run_cap_usd"]) if "default_run_cap_usd" in body else None
            global_cap = parse_cap(body["global_cap_usd"]) if "global_cap_usd" in body else None
            month_set = "month_cap_usd" in body
            month_cap = body.get("month_cap_usd")
            if month_set and month_cap is not None:
                month_cap = parse_cap(month_cap)
            agents = body.get("agents")
            if agents is not None:
                if not isinstance(agents, list):
                    raise ValueError("invalid_cap")
                parsed = []
                for a in agents:
                    if not isinstance(a, dict) or "agent_id" not in a or "cap_usd" not in a:
                        raise ValueError("invalid_cap")
                    parsed.append((str(a["agent_id"])[:200], parse_cap(a["cap_usd"])))
                agents = parsed
        except ValueError as e:
            if str(e).startswith("invalid_timezone") or (tz is not None and "timezone" in body):
                try:
                    load_tz(body["timezone"])
                except ValueError:
                    return err(400, "invalid_timezone")
            return err(400, "invalid_cap")
        except Exception:  # noqa: BLE001
            return err(400, "invalid_cap")

        # timezone already validated
        if tz is not None:
            try:
                load_tz(tz)
            except ValueError:
                return err(400, "invalid_timezone")

        max_run, max_glob = state["max_cap_usd"], state["max_global_cap_usd"]
        if default_run is not None and default_run > max_run:
            return ceiling_err("run", "max_cap_usd", max_run)
        if global_cap is not None and global_cap > max_glob:
            return ceiling_err("global", "max_global_cap_usd", max_glob)
        if month_set and month_cap is not None and month_cap > max_glob:
            return ceiling_err("month", "max_global_cap_usd", max_glob)
        if agents:
            for aid, c in agents:
                if c > max_glob:
                    return ceiling_err("agent", "max_global_cap_usd", max_glob, agent_id=aid)

        # apply atomically (single lock region)
        if hasattr(ledger, "put_shared_budgets"):
            # Postgres: one transaction under the global row lock that every reserve takes (check 8)
            shared = {}
            if tz is not None:
                shared["timezone"] = tz
            if default_run is not None:
                shared["default_run_cap_usd"] = str(default_run)
            if global_cap is not None:
                shared["global_cap_nano"] = cap_nano(global_cap)
            if month_set:
                shared["month_cap_nano"] = None if month_cap is None else cap_nano(month_cap)
            if shared:
                ledger.put_shared_budgets(**shared)
        else:
            if tz is not None:
                ledger.set_timezone(tz)
            if month_set:
                ledger.set_month_cap(None if month_cap is None else float(month_cap))
        if default_run is not None:
            state["default_cap_usd"] = default_run
        if global_cap is not None:
            state["global_cap_usd"] = global_cap
        if agents:
            for aid, c in agents:
                ledger.upsert_agent_cap(aid, float(c))
        return web.json_response(budgets_body())

    async def api_alerts(req):
        try:
            limit = parse_limit(req)
        except ValueError:
            return err(400, "invalid_request", param="limit")
        cursor = req.query.get("cursor")
        try:
            rows, nxt = ledger.list_alerts(limit=limit, cursor=cursor)
        except ValueError:
            return err(400, "invalid_request", param="cursor")
        return web.json_response({"alerts": rows, "next_cursor": nxt})

    async def api_alerts_config_get(_req):
        return web.json_response(ledger.alert_config())

    async def api_alerts_config_put(req):
        try:
            body = await req.json()
        except (json.JSONDecodeError, ValueError):
            return err(400, "invalid_request")
        if not isinstance(body, dict):
            return err(400, "invalid_request")
        cur = ledger.alert_config()
        desktop = cur["desktop"]
        if "desktop" in body:
            if not isinstance(body["desktop"], bool):
                return err(400, "invalid_request", param="desktop")
            desktop = body["desktop"]
        webhook = cur["webhook_url"]
        if "webhook_url" in body:
            webhook = body["webhook_url"]
            if webhook is None:
                pass
            elif not isinstance(webhook, str) or webhook == "":
                return err(400, "invalid_webhook_url")
            else:
                try:
                    validate_webhook_url(webhook)
                except InvalidWebhook:
                    return err(400, "invalid_webhook_url")
        ledger.put_alert_config(webhook, desktop)
        return web.json_response(ledger.alert_config())

    app.middlewares.append(api_guard)
    app.router.add_get("/ui", ui_index)
    app.router.add_get("/ui/assets/{p:.+}", ui_asset)
    app.router.add_get("/api/status", api_status)
    if state.get("metrics") is not None:
        app.router.add_get("/metrics", metrics_get)
    app.router.add_get("/api/runs", api_runs)
    app.router.add_get("/api/runs/{id}", api_run)
    app.router.add_get("/api/agents", api_agents)
    app.router.add_get("/api/agents/{id}", api_agent)
    app.router.add_get("/api/month", api_month)
    app.router.add_get("/api/budgets", api_budgets_get)
    app.router.add_put("/api/budgets", api_budgets_put)
    app.router.add_get("/api/alerts", api_alerts)
    app.router.add_get("/api/alerts/config", api_alerts_config_get)
    app.router.add_put("/api/alerts/config", api_alerts_config_put)
    app.router.add_get("/api/license", api_license_get)
    app.router.add_post("/api/license", api_license_post)
    app.router.add_get("/api/teams", team_handler("list_teams"))
    app.router.add_get("/api/teams/{id}", team_handler("get_team"))
    app.router.add_put("/api/teams/{id}", team_handler("put_team"))
    app.router.add_get("/api/clients", ee_handler("client_budgets", "list_clients"))
    app.router.add_get("/api/clients/{id}", ee_handler("client_budgets", "get_client"))
    app.router.add_put("/api/clients/{id}", ee_handler("client_budgets", "put_client"))
    app.router.add_post("/api/clients/{id}/token", ee_handler("client_budgets", "post_client_token"))
    app.router.add_delete("/api/clients/{id}/token", ee_handler("client_budgets", "delete_client_token"))
    app.router.add_get("/api/clients/{id}/export.csv", ee_handler("rebill_export", "export_client_csv"))
