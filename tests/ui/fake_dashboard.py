"""Fake Capstop dashboard API (docs/dashboard-api.md frozen v2) for UI tests.

Frontend-only stand-in until Backend's T2-10 lands. It is NOT the backend:
it reproduces the documented contract (shapes, cursor pagination, token,
Host/Origin rules, H1 embed, H9 headers, 415, ceilings) closely enough for
Playwright to drive /ui. Serves /ui via capstop.ui.render_index.

Run by hand:  python3 -m tests.ui.fake_dashboard --port 8799 [--allow-remote --host 127.0.0.2] [--scenario empty|over]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import copy
import hmac
import ipaddress
import json
import math
import secrets
import sys
import threading
from datetime import UTC, datetime, timedelta
from typing import ClassVar
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import web

from capstop.ui import CONTENT_TYPES, SECURITY_HEADERS, asset_path, render_index
from tests.ui.fake_slice3 import Slice3

LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
WILDCARDS = ("0.0.0.0", "::", "*")
WARNING = (
    "WARNING: bound off-loopback; the dashboard token will not be embedded; "
    "/runs and /ui are reachable on this address"
)
FORBIDDEN = json.dumps({"error": {"type": "forbidden"}}).encode()
NOW = datetime(2026, 11, 10, 2, 0, 0, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def r9(x: float) -> float:
    return round(x, 9)


def seed(scenario: str = "normal", n_runs: int = 250) -> dict:
    tzname = "Asia/Calcutta"
    agents = [
        {
            "agent_id": "nightly",
            "spent_usd": 10.4,
            "cap_usd": 20.0,
            "calls": 22,
            "over_cap": False,
            "updated": iso(NOW - timedelta(minutes=8)),
        },
        {
            "agent_id": "research",
            "spent_usd": 3.15,
            "cap_usd": 10.0,
            "calls": 8,
            "over_cap": False,
            "updated": iso(NOW - timedelta(hours=10)),
        },
        {
            "agent_id": "inbox",
            "spent_usd": 1.054501,
            "cap_usd": 5.0,
            "calls": 4,
            "over_cap": False,
            "updated": iso(NOW - timedelta(days=1, hours=16)),
        },
        # hostile id: must render as text, never HTML
        {
            "agent_id": '<img src=x onerror="window.__xss=1">',
            "spent_usd": 0.0001,
            "cap_usd": 1.0,
            "calls": 1,
            "over_cap": False,
            "updated": iso(NOW - timedelta(days=2)),
        },
    ]
    providers = ["openai", "anthropic", "gemini"]
    runs = []
    for i in range(n_runs):
        ag = agents[i % 3]["agent_id"]
        runs.append(
            {
                "run_id": f"{ag}-{n_runs - i:03d}",
                "agent_id": ag,
                "provider": providers[i % 3],
                "spent_usd": r9(0.00045 * (i % 7 + 1)),
                "cap_usd": 1.0,
                "calls": i % 7 + 1,
                "over_cap": False,
                "updated": iso(NOW - timedelta(minutes=10 + i)),
            }
        )
    runs.insert(
        3,
        {
            "run_id": "adhoc-1",
            "agent_id": None,
            "provider": "openai",
            "spent_usd": 0.00045,
            "cap_usd": 1.0,
            "calls": 1,
            "over_cap": False,
            "updated": iso(NOW - timedelta(minutes=10 + 2, seconds=30)),
        },
    )
    runs.insert(
        5,
        {
            "run_id": "<script>window.__xss=2</script>",
            "agent_id": "<b>bold</b>",
            "provider": "openai",
            "spent_usd": 0.0002,
            "cap_usd": 1.0,
            "calls": 1,
            "over_cap": False,
            "updated": iso(NOW - timedelta(minutes=10 + 4, seconds=30)),
        },
    )
    alerts = []
    for i in range(130):
        alerts.append(
            {
                "scope": "run",
                "scope_id": f"eval-{i}",
                "period": f"eval-{i}",
                "threshold": (50, 80, 100)[i % 3],
                "spent_usd": 0.84,
                "cap_usd": 1.0,
                "fired_at": iso(NOW - timedelta(hours=i + 1)),
            }
        )
    alerts.insert(
        0,
        {
            "scope": "agent",
            "scope_id": "nightly",
            "period": "nightly",
            "threshold": 50,
            "spent_usd": 10.0018,
            "cap_usd": 20.0,
            "fired_at": iso(NOW - timedelta(minutes=30)),
        },
    )
    month = {"spent_usd": 14.604951, "updated": iso(NOW - timedelta(minutes=8))}
    st = {
        "timezone": tzname,
        "default_run_cap_usd": 1.0,
        "global_cap_usd": 100.0,
        "month_cap_usd": 50.0,
        "global_spent_usd": 27.418002,
        "agents": agents,
        "runs": runs,
        "alerts": alerts,
        "month": month,
        "alert_config": {"webhook_url": None, "desktop": False},
    }
    if scenario == "empty":
        st.update(
            agents=[], runs=[], alerts=[], month={"spent_usd": 0.0, "updated": None}, global_spent_usd=0.0
        )
    elif scenario == "over":
        st["month"] = {"spent_usd": 50.0012, "updated": iso(NOW - timedelta(minutes=1))}
        agents[0].update(spent_usd=20.0008, over_cap=True)
        runs[0].update(spent_usd=1.00045, over_cap=True)
        st["global_spent_usd"] = 100.0
    return st


def _enc(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode().rstrip("=")


def _dec(s: str):
    try:
        return json.loads(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)))
    except Exception:  # noqa: BLE001
        return None


class FakeDashboard(Slice3):
    def __init__(
        self,
        port=0,
        host="127.0.0.1",
        allow_remote=False,
        token=None,
        scenario="normal",
        max_cap_usd=10.0,
        max_global_cap_usd=1000.0,
        n_runs=250,
        license="none",
        env_license=None,
        n_teams=3,
    ):
        self.port, self.bind, self.allow_remote = port, host, allow_remote
        self.token = token or secrets.token_urlsafe(32)
        self.max_cap_usd, self.max_global_cap_usd = max_cap_usd, max_global_cap_usd
        self.state = seed(scenario, n_runs)
        self.requests: list[dict] = []
        self.peer_override: str | None = None  # tests: pretend the TCP peer is this IP
        self._runner = None
        self._loop = None
        self.init_slice3(license, env_license, n_teams)

    def json(self, obj, status=200):
        return web.json_response(obj, status=status)

    # ---- host / origin sets (built at start, never from the request) ----
    def hosts(self):
        h = set(LOOPBACK_NAMES)
        if self.allow_remote and self.bind not in WILDCARDS:
            h.add(f"[{self.bind}]" if ":" in self.bind else self.bind)
        return h

    def origins(self):
        return {f"http://{h}:{self.port}" for h in self.hosts()}

    # ---- helpers ----
    def err(self, status, type_, **extra):
        return web.json_response({"error": {"type": type_, **extra}}, status=status)

    def forbidden(self):
        return web.Response(status=403, body=FORBIDDEN, content_type="application/json")

    def peer(self, req):
        return self.peer_override or req.remote or ""

    def h1_embed(self, req) -> bool:
        if self.allow_remote:
            return False
        try:
            ip = ipaddress.ip_address(self.peer(req))
        except ValueError:
            return False
        if not ip.is_loopback:
            return False
        return req.headers.get("Host", "") in {f"{n}:{self.port}" for n in LOOPBACK_NAMES}

    def token_ok(self, req) -> bool:
        auth = req.headers.get("Authorization", "")
        cand = auth[7:] if auth.startswith("Bearer ") else req.headers.get("X-Capstop-Token", "")
        return bool(cand) and hmac.compare_digest(cand.encode(), self.token.encode())

    def origin_ok(self, req) -> bool:
        o = req.headers.get("Origin")
        if o is not None:
            return o != "null" and o in self.origins()
        ref = req.headers.get("Referer")
        if not ref:
            return False
        u = urlsplit(ref)
        return f"{u.scheme}://{u.netloc}" in self.origins()

    def period_now(self):
        return datetime.now(UTC).astimezone(ZoneInfo(self.state["timezone"])).strftime("%Y-%m")

    def month_obj(self, period):
        cur = period == self.period_now()
        m = self.state["month"] if cur else {"spent_usd": 0.0, "updated": None}
        cap = self.state["month_cap_usd"]
        return {
            "period": period,
            "timezone": self.state["timezone"],
            "spent_usd": m["spent_usd"],
            "cap_usd": cap,
            "over_cap": bool(cur and cap is not None and m["spent_usd"] >= cap and m["spent_usd"] > 0),
            "updated": m["updated"],
        }

    def sorted_rows(self, name):
        rows = self.state[name]
        if name == "runs":
            return sorted(rows, key=lambda r: (r["updated"], r["run_id"]), reverse=True)
        if name == "agents":
            return sorted(rows, key=lambda r: (r["updated"], r["agent_id"]), reverse=True)
        return list(rows)  # alerts: insertion order is fired_at desc

    def page(self, req, name):
        q = req.query
        try:
            limit = int(q.get("limit", "100"))
        except ValueError:
            return None, self.err(400, "invalid_request", param="limit")
        if not 1 <= limit <= 1000 or ("limit" in q and not q["limit"].isdigit()):
            return None, self.err(400, "invalid_request", param="limit")
        agent = q.get("agent_id") if name == "runs" else None
        rows = self.sorted_rows(name)
        if agent is not None:
            rows = [r for r in rows if r["agent_id"] == agent]
        off = 0
        if "cursor" in q:
            c = _dec(q["cursor"])
            if (
                not isinstance(c, dict)
                or c.get("n") != name
                or c.get("a") != agent
                or not isinstance(c.get("o"), int)
            ):
                return None, self.err(400, "invalid_request", param="cursor")
            off = c["o"]
        chunk = rows[off : off + limit]
        nxt = _enc({"n": name, "a": agent, "o": off + limit}) if off + limit < len(rows) else None
        return {name: chunk, "next_cursor": nxt}, None

    def budgets(self):
        s = self.state
        return {
            "timezone": s["timezone"],
            "default_run_cap_usd": s["default_run_cap_usd"],
            "global_cap_usd": s["global_cap_usd"],
            "month": self.month_obj(self.period_now()),
            "agents": self.sorted_rows("agents"),
        }

    # ---- app ----
    def app(self):
        @web.middleware
        async def mw(req, handler):
            self.requests.append({"method": req.method, "path": req.path_qs, "headers": dict(req.headers)})
            if req.headers.get("Host", "") not in {f"{h}:{self.port}" for h in self.hosts()} | self.hosts():
                resp = self.err(421, "misdirected_request")
            else:
                try:
                    resp = await handler(req)
                except web.HTTPException as e:
                    resp = self.err(e.status, "not_found" if e.status == 404 else "method_not_allowed")
            for k, v in SECURITY_HEADERS.items():
                resp.headers[k] = v
            return resp

        app = web.Application(middlewares=[mw])
        app.router.add_get("/ui", self.ui)
        app.router.add_get("/ui/assets/{name:.+}", self.asset)
        app.router.add_route("*", "/api/{tail:.*}", self.api)
        return app

    async def ui(self, req):
        body = render_index(self.token if self.h1_embed(req) else None)
        return web.Response(body=body, content_type="text/html", charset="utf-8")

    async def asset(self, req):
        p = asset_path(req.match_info["name"])
        if p is None:
            return self.err(404, "not_found")
        return web.Response(body=p.read_bytes(), headers={"Content-Type": CONTENT_TYPES[p.suffix]})

    ROUTES: ClassVar[dict[str, tuple[str, ...]]] = {
        "status": ("GET",),
        "runs": ("GET",),
        "agents": ("GET",),
        "month": ("GET",),
        "budgets": ("GET", "PUT"),
        "alerts": ("GET",),
        "alerts/config": ("GET", "PUT"),
    }

    async def api(self, req):
        tail = req.match_info["tail"]
        if tail == "teams" or tail.startswith("teams/"):
            return await self.api_teams(req, tail)
        if tail == "license":
            return await self.api_license(req)
        known = tail in self.ROUTES or tail.startswith(("runs/", "agents/"))
        if not known:
            return self.err(404, "not_found")
        allowed = self.ROUTES.get(tail, ("GET",))
        if req.method not in allowed:
            return self.err(405, "method_not_allowed")
        if not self.token_ok(req):
            return self.forbidden()
        if req.method != "GET":
            if not self.origin_ok(req):
                return self.forbidden()
            if req.content_type != "application/json":
                return self.err(415, "unsupported_media_type")
            try:
                body = json.loads(await req.text())
            except ValueError:
                return self.err(400, "invalid_request")
            if not isinstance(body, dict):
                return self.err(400, "invalid_request")
            return self.put_budgets(body) if tail == "budgets" else self.put_alerts(body)
        return self.api_read(req, tail)

    # slice 3 pipeline: 421 (middleware), token 403, license 403, Origin 403, 415, 413, 400
    async def api_teams(self, req, tail):
        item = tail.partition("/")[2] if "/" in tail else None
        allowed = ("GET",) if item is None else ("GET", "PUT")
        if req.method not in allowed:
            return self.err(405, "method_not_allowed")
        if not self.token_ok(req):
            return self.forbidden()
        if not self.team_licensed():
            return self.license_required()
        if req.method == "GET":
            if item is None:
                return self.get_teams(req)
            t = self.teams.get(item)
            return self.json(self.team_out(t)) if t else self.err(404, "team_not_found")
        if not self.origin_ok(req):
            return self.forbidden()
        if req.content_type != "application/json":
            return self.err(415, "unsupported_media_type")
        raw = await req.content.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return self.err(413, "payload_too_large")
        try:
            body = json.loads(raw)
        except ValueError:
            return self.err(400, "invalid_request")
        if not isinstance(body, dict):
            return self.err(400, "invalid_request")
        return self.put_team(item, body)

    async def api_license(self, req):
        if req.method not in ("GET", "POST"):
            return self.err(405, "method_not_allowed")
        if not self.token_ok(req):
            return self.forbidden()
        if req.method == "GET":
            return self.json(self.license_now())
        if not self.origin_ok(req):
            return self.forbidden()
        return await self.post_license(req)

    def api_read(self, req, tail):
        s = self.state
        if tail == "status":
            return web.json_response(
                {
                    "host": self.bind,
                    "port": self.port,
                    "timezone": s["timezone"],
                    "providers": ["openai", "anthropic", "gemini"],
                    "allow_remote": self.allow_remote,
                    "max_cap_usd": self.max_cap_usd,
                    "max_global_cap_usd": self.max_global_cap_usd,
                    "global_spent_usd": s["global_spent_usd"],
                    "global_cap_usd": s["global_cap_usd"],
                }
            )
        if tail in ("runs", "agents", "alerts"):
            data, e = self.page(req, tail)
            return e or web.json_response(data)
        if tail.startswith(("runs/", "agents/")):
            kind, _, ident = tail.partition("/")
            key = "run_id" if kind == "runs" else "agent_id"
            hit = next((r for r in s[kind] if r[key] == ident), None)
            return web.json_response(hit) if hit else self.err(404, f"{kind[:-1]}_not_found")
        if tail == "month":
            p = req.query.get("period") or self.period_now()
            if (
                len(p) != 7
                or p[4] != "-"
                or not (p[:4].isdigit() and p[5:].isdigit())
                or not 1 <= int(p[5:]) <= 12
            ):
                return self.err(400, "invalid_request", param="period")
            return web.json_response(self.month_obj(p))
        if tail == "budgets":
            return web.json_response(self.budgets())
        if tail == "alerts/config":
            return web.json_response(s["alert_config"])
        return self.err(404, "not_found")

    def put_budgets(self, b):
        s = self.state

        def cap(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0

        new = {}
        if "timezone" in b:
            try:
                ZoneInfo(str(b["timezone"]))
                new["timezone"] = str(b["timezone"])
            except (ZoneInfoNotFoundError, ValueError):
                return self.err(400, "invalid_timezone")
        checks = [
            ("default_run_cap_usd", "run", "max_cap_usd", self.max_cap_usd),
            ("global_cap_usd", "global", "max_global_cap_usd", self.max_global_cap_usd),
        ]
        for field, scope, cname, ceil in checks:
            if field in b:
                if not cap(b[field]):
                    return self.err(400, "invalid_cap")
                if b[field] > ceil:
                    return self.err(400, "cap_above_ceiling", scope=scope, ceiling=cname, ceiling_usd=ceil)
                new[field] = float(b[field])
        if "month_cap_usd" in b:
            v = b["month_cap_usd"]
            if v is not None and not cap(v):
                return self.err(400, "invalid_cap")
            if v is not None and v > self.max_global_cap_usd:
                return self.err(
                    400,
                    "cap_above_ceiling",
                    scope="month",
                    ceiling="max_global_cap_usd",
                    ceiling_usd=self.max_global_cap_usd,
                )
            new["month_cap_usd"] = None if v is None else float(v)
        agents = []
        if "agents" in b:
            if not isinstance(b["agents"], list):
                return self.err(400, "invalid_request")
            for a in b["agents"]:
                if not isinstance(a, dict) or not isinstance(a.get("agent_id"), str) or not a["agent_id"]:
                    return self.err(400, "invalid_request")
                if not cap(a.get("cap_usd")):
                    return self.err(400, "invalid_cap")
                if a["cap_usd"] > self.max_global_cap_usd:
                    return self.err(
                        400,
                        "cap_above_ceiling",
                        scope="agent",
                        ceiling="max_global_cap_usd",
                        ceiling_usd=self.max_global_cap_usd,
                        agent_id=a["agent_id"][:200],
                    )
                agents.append((a["agent_id"][:200], float(a["cap_usd"])))
        # all-or-nothing: apply only after every check passed (max_* fields are ignored)
        s.update(new)
        for aid, c in agents:
            hit = next((x for x in s["agents"] if x["agent_id"] == aid), None)
            if hit:
                hit["cap_usd"] = c
            else:
                s["agents"].append(
                    {
                        "agent_id": aid,
                        "spent_usd": 0.0,
                        "cap_usd": c,
                        "calls": 0,
                        "over_cap": False,
                        "updated": iso(datetime.now(UTC)),
                    }
                )
        return web.json_response(self.budgets())

    def put_alerts(self, b):
        url = b.get("webhook_url")
        desk = b.get("desktop", False)
        if not isinstance(desk, bool):
            return self.err(400, "invalid_request")
        if url is not None:
            if not isinstance(url, str):
                return self.err(400, "invalid_webhook_url")
            u = urlsplit(url)
            host = u.hostname or ""
            ok = (
                u.scheme == "https"
                and host
                and "@" not in u.netloc
                and host != "localhost"
                and not _is_blocked_literal(host)
            ) or (
                u.scheme == "http"
                and "@" not in u.netloc
                and u.netloc.split("]")[0].rsplit(":", 1)[0] in ("127.0.0.1", "[::1")
            )
            if not ok:
                return self.err(400, "invalid_webhook_url")
        self.state["alert_config"] = {"webhook_url": url, "desktop": desk}
        return web.json_response(self.state["alert_config"])

    # ---- lifecycle (background thread for tests) ----
    def start(self):
        ready = threading.Event()

        def run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._runner = web.AppRunner(self.app(), access_log=None)
            self._loop.run_until_complete(self._runner.setup())
            site = web.TCPSite(
                self._runner, self.bind if self.bind not in WILDCARDS else "0.0.0.0", self.port
            )
            self._loop.run_until_complete(site.start())
            if not self.port:
                self.port = self._runner.addresses[0][1]
            ready.set()
            self._loop.run_forever()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        ready.wait(10)
        return self

    def stop(self):
        """Close the listening socket, then stop the loop (so clients see a refused connection)."""
        if self._loop and self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop)
            with contextlib.suppress(Exception):
                fut.result(5)
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def snapshot(self):
        return copy.deepcopy(
            {k: self.state[k] for k in ("default_run_cap_usd", "global_cap_usd", "month_cap_usd", "timezone")}
            | {"agents": {a["agent_id"]: a["cap_usd"] for a in self.state["agents"]}}
        )


def _is_blocked_literal(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return not ip.is_global


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--allow-remote", action="store_true")
    ap.add_argument("--scenario", default="normal", choices=["normal", "empty", "over"])
    ap.add_argument("--token")
    a = ap.parse_args(argv)
    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.allow_remote:
        sys.exit("non-loopback bind needs --allow-remote")
    f = FakeDashboard(a.port, a.host, a.allow_remote, a.token, a.scenario)
    print(f"fake dashboard token: {f.token}", file=sys.stderr)
    if a.allow_remote:
        print(WARNING, file=sys.stderr)
    f.start()
    print(f"open http://127.0.0.1:{f.port}/ui", file=sys.stderr)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        f.stop()


if __name__ == "__main__":
    main()
