"""Postgres ledger (T3-09): same interface as ledger.Ledger, G4 table names, row locks.

Reserve and settle lock scope rows through one helper (`_lock`) in the fixed order
global -> month -> team -> agent -> run (deadlock-free). Settle is exactly once:
`UPDATE reservations ... WHERE state='reserved' RETURNING`. Amounts are integer nano-USD.
"""

import hashlib
import hmac
import json
import logging
import threading
import time
import uuid

import psycopg

from .ledger import NANO, TIE, Decision, cap_nano, iso, load_tz, to_public, usd  # noqa: F401
from .ledger import Ledger as _SqliteLedger

log = logging.getLogger("capstop")
SCHEMA_VERSION = 2
ORDER = ["global", "month", "team", "client", "agent", "run"]
KEYS = {"run": "run_id", "agent": "agent_id", "team": "team_id", "month": "period"}

MIGRATIONS = {
    1: [
        (
            "CREATE TABLE scopes (kind TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL DEFAULT '-',"
            " cap_nano BIGINT NULL, spent_nano BIGINT NOT NULL DEFAULT 0, reserved_nano BIGINT NOT NULL DEFAULT 0,"
            " calls BIGINT NOT NULL DEFAULT 0, updated TIMESTAMPTZ, over_cap BOOLEAN NOT NULL DEFAULT false,"
            " agent_id TEXT NULL, provider TEXT NULL, PRIMARY KEY (kind, scope_id, period))"
        ),
        "CREATE INDEX scopes_by_updated ON scopes (kind, updated DESC, scope_id DESC)",
        "INSERT INTO scopes (kind, scope_id, period, updated) VALUES ('global', 'global', '-', now())",
        (
            "CREATE TABLE reservations (reservation_id UUID PRIMARY KEY, instance_id TEXT NOT NULL,"
            " state TEXT NOT NULL CHECK (state IN ('reserved','settled')), amount_nano BIGINT NOT NULL,"
            " settled_nano BIGINT NULL, settle_kind TEXT NULL, scopes JSONB NOT NULL,"
            " created_at TIMESTAMPTZ NOT NULL DEFAULT now(), expires_at TIMESTAMPTZ NOT NULL, settled_at TIMESTAMPTZ NULL)"
        ),
        "CREATE INDEX reservations_open ON reservations (expires_at) WHERE state = 'reserved'",
        (
            "CREATE TABLE instances (instance_id TEXT PRIMARY KEY, last_seen TIMESTAMPTZ NOT NULL,"
            " started_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        ),
        "CREATE TABLE license_state (key TEXT PRIMARY KEY, value TEXT)",
        "CREATE TABLE team_members (agent_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, pos BIGSERIAL)",
        (
            "CREATE TABLE team_months (team_id TEXT NOT NULL, period TEXT NOT NULL,"
            " spent_nano BIGINT NOT NULL DEFAULT 0, PRIMARY KEY (team_id, period))"
        ),
        (
            "CREATE TABLE alerts (id BIGSERIAL PRIMARY KEY, scope TEXT NOT NULL, scope_id TEXT NOT NULL,"
            " period TEXT NOT NULL, threshold INTEGER NOT NULL, spent_nano BIGINT NOT NULL, cap_nano BIGINT,"
            " fired_at DOUBLE PRECISION NOT NULL, UNIQUE (scope, scope_id, period, threshold))"
        ),
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)",
    ],
    2: [
        (
            "CREATE TABLE clients (client_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
            " cap_nano BIGINT NOT NULL, require_token BOOLEAN NOT NULL DEFAULT false,"
            " token_hash TEXT NULL, token_created_at TIMESTAMPTZ NULL,"
            " updated TIMESTAMPTZ NOT NULL DEFAULT now())"
        ),
        (
            "CREATE TABLE client_months (client_id TEXT NOT NULL, period TEXT NOT NULL,"
            " spent_nano BIGINT NOT NULL DEFAULT 0, reserved_nano BIGINT NOT NULL DEFAULT 0,"
            " calls BIGINT NOT NULL DEFAULT 0, over_cap BOOLEAN NOT NULL DEFAULT false,"
            " updated TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (client_id, period))"
        ),
        (
            "CREATE TABLE client_usage (client_id TEXT NOT NULL, usage_date DATE NOT NULL,"
            " provider TEXT NOT NULL, model TEXT NOT NULL,"
            " calls BIGINT NOT NULL DEFAULT 0, input_tokens BIGINT NOT NULL DEFAULT 0,"
            " output_tokens BIGINT NOT NULL DEFAULT 0, cost_nano BIGINT NOT NULL DEFAULT 0,"
            " PRIMARY KEY (client_id, usage_date, provider, model))"
        ),
    ],
}

COLS = (
    "kind, scope_id, period, cap_nano, spent_nano, reserved_nano, calls, over_cap, agent_id, provider,"
    " extract(epoch FROM updated)::float8 AS updated"
)


def shape(r: dict | None) -> dict | None:
    """A scopes row in the SQLite row shape the shared code expects (run_id / agent_id / team_id / period)."""
    if r is None:
        return None
    d = dict(r)
    k = d["kind"]
    if k == "month":
        d["period"] = d["scope_id"]
    elif k in KEYS:
        if k != "run":
            d.pop("agent_id", None)
        d[KEYS[k]] = d["scope_id"]
    d["over_cap"] = int(d["over_cap"])
    return d


class ClockStore:
    """license_clock in the license_state table (G4); errors read as 'no clock'."""

    def __init__(self, ledger):
        self.ledger = ledger

    def get(self) -> float | None:
        try:
            r = self.ledger._q1("SELECT value FROM license_state WHERE key = 'license_clock'")
            return float(r["value"]) if r else None
        except (psycopg.Error, ValueError):
            return None

    def advance(self, now: float) -> None:
        try:
            self.ledger._x(
                "INSERT INTO license_state (key, value) VALUES ('license_clock', %s) ON CONFLICT (key) DO UPDATE"
                " SET value = excluded.value WHERE license_state.value::float8 < excluded.value::float8",
                (repr(now),),
            )
        except psycopg.Error:
            pass


class PgLedger(_SqliteLedger):
    kind = "postgres"
    errors = (psycopg.Error,)

    def __init__(
        self,
        dsn: str,
        timezone: str = "Asia/Calcutta",
        month_cap_usd=None,
        clock=None,
        instance_id: str = "local",
        reservation_ttl_s: float = 900,
        instance_ttl_s: float = 45,
        connect_timeout: int = 3,
    ):
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self.tz = load_tz(timezone)
        self.timezone = timezone
        self.clock = clock or time.time
        self.month_cap_nano = cap_nano(month_cap_usd)
        self.snapshots = None
        self.instance_id = instance_id
        self.reservation_ttl_s = reservation_ttl_s
        self.instance_ttl_s = instance_ttl_s
        self.inflight: set[str] = set()
        self.counters = {"reservation_expired": 0, "settle_skipped_already_settled": 0}
        self.lock = threading.RLock()
        self.max_instances = lambda: 1  # the core caps at 1; ee/multi_instance raises it per license
        self.over_limit = False
        self._registered = False
        self.clock_store = ClockStore(self)
        self._c = None

    # ---- connection
    def _conn(self):
        if self._c is None or self._c.closed or self._c.broken:
            if self._c is not None:
                try:
                    self._c.close()
                except psycopg.Error:
                    pass
            self._c = None
            self._c = psycopg.connect(
                self.dsn,
                autocommit=True,
                connect_timeout=self.connect_timeout,
                row_factory=psycopg.rows.dict_row,
            )
        return self._c

    def _x(self, sql, params=()):
        with self.lock:
            return self._conn().execute(sql, params)

    def _q1(self, sql, params=()):
        return self._x(sql, params).fetchone()

    def _qa(self, sql, params=()):
        return self._x(sql, params).fetchall()

    def close(self):
        if self._c is not None:
            self._c.close()

    # ---- schema
    def schema_version(self) -> int:
        with self.lock:
            c = self._conn()
            if c.execute("SELECT to_regclass('schema_version') AS t").fetchone()["t"] is None:
                return 0
            r = c.execute("SELECT max(version) AS v FROM schema_version").fetchone()
            return r["v"] or 0

    def migrate(self) -> int:
        """Apply pending migrations in one transaction (serialised across instances). -> new version."""
        with self.lock:
            c = self._conn()
            with c.transaction():
                c.execute("SELECT pg_advisory_xact_lock(726354)")
                c.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
                cur = c.execute("SELECT coalesce(max(version), 0) AS v FROM schema_version").fetchone()["v"]
                for v in sorted(MIGRATIONS):
                    if v > cur:
                        for stmt in MIGRATIONS[v]:
                            c.execute(stmt)
                        c.execute("INSERT INTO schema_version (version) VALUES (%s)", (v,))
                        cur = v
            return cur

    def ready_reason(self) -> str | None:
        try:
            if self.schema_version() != SCHEMA_VERSION:
                return "schema_outdated"
        except psycopg.Error:
            return "ledger_unavailable"
        return "license_instance_limit" if self.over_limit else None

    # ---- locking helper (the only place scope rows are locked)
    def _lock(self, c, keys):
        """keys: [(kind, scope_id, period)]; lock in the fixed order; -> {kind: shaped row}."""
        keys = sorted(set(keys), key=lambda k: ORDER.index(k[0]))
        rows = c.execute(
            f"SELECT {COLS} FROM scopes WHERE (kind, scope_id, period) IN"
            f" ({', '.join(['(%s, %s, %s)'] * len(keys))})"
            " ORDER BY array_position(ARRAY['global','month','team','agent','run'], kind) FOR UPDATE",
            [x for k in keys for x in k],
        ).fetchall()
        return {r["kind"]: shape(r) for r in rows}

    @staticmethod
    def _ensure(c, kind, sid, period="-", cap=None, agent_id=None):
        c.execute(
            "INSERT INTO scopes (kind, scope_id, period, cap_nano, agent_id, updated) VALUES (%s, %s, %s, %s, %s,"
            " now()) ON CONFLICT DO NOTHING",
            (kind, sid, period, cap, agent_id),
        )

    def reserve(
        self, run_id, cap_nano_v, amount, global_nano, agent_id=None, agent_cap_nano=None, client_id=None
    ) -> Decision:
        period = self.period_at()
        with self.lock:
            out = self._reserve(
                self._conn(),
                period,
                run_id,
                cap_nano_v,
                amount,
                global_nano,
                agent_id,
                agent_cap_nano,
                client_id,
            )
        if out.reservation_id:
            self.inflight.add(out.reservation_id)
        return out

    def _reserve(
        self, c, period, run_id, cap_nano_v, amount, global_nano, agent_id, agent_cap_nano, client_id=None
    ) -> Decision:
        refused = None
        with c.transaction() as tx:
            # Check 8: caps set through /api/budgets live in Postgres. Read them under the global
            # row lock (first in the fixed order; PUT /api/budgets takes the same lock) so every
            # instance enforces the same values atomically with this reserve.
            c.execute("SELECT 1 FROM scopes WHERE kind = 'global' FOR UPDATE")
            shared = self._apply_shared(self._shared_rows(c))
            if shared.get("global_cap_nano") is not None:
                global_nano = shared["global_cap_nano"]
            self.last_global_nano = global_nano
            c.execute(
                "UPDATE scopes SET cap_nano = %s WHERE kind = 'global' AND cap_nano IS DISTINCT FROM %s",
                (global_nano, global_nano),
            )
            apply_month = self.month_cap_nano is not None
            keys = [("global", "global", "-"), ("run", run_id, "-")]
            self._ensure(c, "run", run_id, cap=cap_nano_v, agent_id=agent_id)
            team_id = None
            if agent_id:
                self._ensure(c, "agent", agent_id, cap=agent_cap_nano)
                if agent_cap_nano is not None:
                    c.execute(
                        "UPDATE scopes SET cap_nano = %s WHERE kind = 'agent' AND scope_id = %s"
                        " AND period = '-' AND cap_nano IS NULL",
                        (agent_cap_nano, agent_id),
                    )
                keys.append(("agent", agent_id, "-"))
                t = c.execute("SELECT team_id FROM team_members WHERE agent_id = %s", (agent_id,)).fetchone()
                if t:
                    team_id = t["team_id"]
                    keys.append(("team", team_id, "-"))
            if apply_month:
                self._ensure(c, "month", period, cap=self.month_cap_nano)
                c.execute(
                    "UPDATE scopes SET cap_nano = %s WHERE kind = 'month' AND scope_id = %s AND period = '-'"
                    " AND cap_nano IS DISTINCT FROM %s",
                    (self.month_cap_nano, period, self.month_cap_nano),
                )
                keys.append(("month", period, "-"))
            rows = self._lock(c, keys)
            client_row = None
            client_head = None
            if client_id:
                crow = c.execute(
                    "SELECT client_id, name, cap_nano FROM clients WHERE client_id = %s FOR SHARE",
                    (client_id,),
                ).fetchone()
                if crow is None:
                    raise KeyError("unknown_client")
                c.execute(
                    "INSERT INTO client_months (client_id, period, updated) VALUES (%s, %s, now())"
                    " ON CONFLICT DO NOTHING",
                    (client_id, period),
                )
                cm = c.execute(
                    "SELECT spent_nano, reserved_nano, calls, over_cap FROM client_months"
                    " WHERE client_id = %s AND period = %s FOR UPDATE",
                    (client_id, period),
                ).fetchone()
                client_row = {
                    "client_id": client_id,
                    "name": crow["name"],
                    "cap_nano": crow["cap_nano"],
                    "spent_nano": cm["spent_nano"],
                    "reserved_nano": cm["reserved_nano"],
                    "calls": cm["calls"],
                    "over_cap": cm["over_cap"],
                    "period": period,
                }
                client_head = crow["cap_nano"] - cm["spent_nano"] - cm["reserved_nano"]
            g = rows["global"]
            global_head = global_nano - g["spent_nano"] - g["reserved_nano"]
            if amount > global_head:
                refused = Decision(False, "global", headroom=global_head, period=period)
                raise psycopg.Rollback(tx)  # nothing written (same as slice 1)
            run, agent, team, month = rows["run"], rows.get("agent"), rows.get("team"), rows.get("month")
            apply_agent = bool(agent and agent["cap_nano"] is not None)

            def head(r):
                return r["cap_nano"] - r["spent_nano"] - r["reserved_nano"]

            scopes = [("run", head(run), bool(run["over_cap"]))]
            if apply_agent:
                scopes.append(("agent", head(agent), bool(agent["over_cap"])))
            if client_row:
                scopes.append(("client", client_head, bool(client_row["over_cap"])))
            if team:
                scopes.append(("team", head(team), bool(team["over_cap"])))
            if apply_month:
                mh = self.month_cap_nano - month["spent_nano"] - month["reserved_nano"]
                scopes.append(("month", mh, bool(month["over_cap"])))
            scopes.append(("global", global_head, False))
            blocked = any(over or amount > h for _n, h, over in scopes)
            tight = min(scopes, key=lambda s: (s[1], TIE[s[0]]))
            d = Decision(
                not blocked,
                tight[0] if blocked else None,
                run=run,
                agent=agent,
                month=month,
                headroom=tight[1],
                period=period,
                apply_agent=apply_agent and not blocked,
                apply_month=apply_month and not blocked,
            )
            d.client = client_row
            d.team = team
            if blocked:
                return d
            touched = [("global", "global"), ("run", run_id)]
            if apply_agent:
                touched.append(("agent", agent_id))
            if team:
                touched.append(("team", team_id))
            if apply_month:
                touched.append(("month", period))
            for kind, sid in touched:
                c.execute(
                    "UPDATE scopes SET reserved_nano = reserved_nano + %s WHERE kind = %s AND scope_id = %s"
                    " AND period = '-'",
                    (amount, kind, sid),
                )
            if client_row:
                c.execute(
                    "UPDATE client_months SET reserved_nano = reserved_nano + %s"
                    " WHERE client_id = %s AND period = %s",
                    (amount, client_id, period),
                )
            rid = str(uuid.uuid4())
            sc = {
                "run_id": run_id,
                "agent_id": agent_id,
                "period": period,
                "apply_agent": apply_agent,
                "apply_month": apply_month,
                "team_id": team_id,
                "client_id": client_id,
            }
            c.execute(
                "INSERT INTO reservations (reservation_id, instance_id, state, amount_nano, scopes, expires_at)"
                " VALUES (%s, %s, 'reserved', %s, %s, now() + make_interval(secs => %s))",
                (rid, self.instance_id, amount, json.dumps(sc), float(self.reservation_ttl_s)),
            )
            d.reservation_id = rid
            d.run = dict(run, reserved_nano=run["reserved_nano"] + amount)
            return d
        return refused

    def settle(self, run_id, reserved, actual, over_cap=False, agent_id=None, period=None, apply_agent=False,
               apply_month=False, team_id=None, client_id=None, provider=None, model=None, input_tokens=0,
               output_tokens=0, reservation_id=None, kind="actual") -> bool:  # fmt: skip
        last = None
        for attempt in range(3):  # exactly-once makes a retry after a lost connection safe (S2)
            try:
                return self._settle(run_id, reserved, actual, over_cap, agent_id, period, apply_agent,
                                    apply_month, team_id, client_id, provider, model, input_tokens,
                                    output_tokens, reservation_id, kind)  # fmt: skip
            except psycopg.OperationalError as e:
                last = e
                time.sleep(0.2 * (attempt + 1))
        raise last

    def _settle(self, run_id, reserved, actual, over, agent_id, period, apply_agent, apply_month, team_id,
                client_id, provider, model, input_tokens, output_tokens, rid, kind) -> bool:  # fmt: skip
        inc = 1 if actual else 0
        over = bool(over)
        with self.lock:
            c = self._conn()
            with c.transaction():
                if rid is not None:
                    self.inflight.discard(rid)
                    hit = c.execute(
                        "UPDATE reservations SET state = 'settled', settled_nano = %s, settle_kind = %s,"
                        " settled_at = now() WHERE reservation_id = %s AND state = 'reserved' RETURNING 1",
                        (actual, kind, rid),
                    ).fetchone()
                    if hit is None:
                        self.counters["settle_skipped_already_settled"] += 1
                        log.info("settle_skipped_already_settled: reservation already settled",
                                 extra={"fields": {"event": "settle_skipped_already_settled", "run_id": run_id}})  # fmt: skip
                        r = c.execute(
                            "SELECT over_cap FROM scopes WHERE kind = 'run' AND scope_id = %s", (run_id,)
                        )
                        r = r.fetchone()
                        return bool(r and r["over_cap"])
                keys = [("global", "global", "-"), ("run", run_id, "-")]
                if agent_id:
                    self._ensure(c, "agent", agent_id)
                    keys.append(("agent", agent_id, "-"))
                if team_id:
                    keys.append(("team", team_id, "-"))
                if period:
                    self._ensure(c, "month", period)
                    keys.append(("month", period, "-"))
                self._lock(c, keys)

                def upd(kind_, sid, with_reserved, cap_sql="cap_nano"):
                    if with_reserved:
                        c.execute(
                            "UPDATE scopes SET reserved_nano = reserved_nano - %s, spent_nano = spent_nano + %s,"
                            f" calls = calls + %s, over_cap = over_cap OR %s OR coalesce(spent_nano + %s > {cap_sql},"
                            " false), updated = now() WHERE kind = %s AND scope_id = %s AND period = '-'",
                            (reserved, actual, inc, over, actual, kind_, sid),
                        )
                    else:
                        c.execute(
                            "UPDATE scopes SET spent_nano = spent_nano + %s, calls = calls + %s, updated = now()"
                            " WHERE kind = %s AND scope_id = %s AND period = '-'",
                            (actual, inc, kind_, sid),
                        )

                c.execute(
                    "UPDATE scopes SET reserved_nano = reserved_nano - %s, spent_nano = spent_nano + %s,"
                    " calls = calls + %s, updated = now() WHERE kind = 'global'",
                    (reserved, actual, inc),
                )
                if period:
                    if apply_month:
                        upd("month", period, True)  # cap_nano on the row is the shared cap set at reserve
                    else:
                        upd("month", period, False)
                if team_id:
                    upd("team", team_id, True)
                    if period:
                        c.execute(
                            "INSERT INTO team_months (team_id, period, spent_nano) VALUES (%s, %s, %s)"
                            " ON CONFLICT (team_id, period) DO UPDATE"
                            " SET spent_nano = team_months.spent_nano + excluded.spent_nano",
                            (team_id, period, actual),
                        )
                if client_id and period:
                    crow = c.execute(
                        "SELECT cap_nano FROM clients WHERE client_id = %s FOR SHARE", (client_id,)
                    ).fetchone()
                    cap_c = crow["cap_nano"] if crow else 0
                    c.execute(
                        "INSERT INTO client_months (client_id, period, updated) VALUES (%s, %s, now())"
                        " ON CONFLICT DO NOTHING",
                        (client_id, period),
                    )
                    c.execute(
                        "UPDATE client_months SET reserved_nano = reserved_nano - %s, spent_nano = spent_nano + %s,"
                        " calls = calls + %s, over_cap = over_cap OR %s OR (spent_nano + %s > %s),"
                        " updated = now() WHERE client_id = %s AND period = %s",
                        (reserved, actual, inc, over, actual, cap_c, client_id, period),
                    )
                    if provider and model and (inc or input_tokens or output_tokens):
                        udate = self.date_at()
                        c.execute(
                            "INSERT INTO client_usage"
                            " (client_id, usage_date, provider, model, calls, input_tokens, output_tokens, cost_nano)"
                            " VALUES (%s, %s, %s, %s, 1, %s, %s, %s)"
                            " ON CONFLICT (client_id, usage_date, provider, model) DO UPDATE SET"
                            " calls = client_usage.calls + 1,"
                            " input_tokens = client_usage.input_tokens + excluded.input_tokens,"
                            " output_tokens = client_usage.output_tokens + excluded.output_tokens,"
                            " cost_nano = client_usage.cost_nano + excluded.cost_nano",
                            (
                                client_id,
                                udate,
                                provider,
                                model,
                                int(input_tokens),
                                int(output_tokens),
                                actual,
                            ),
                        )
                if agent_id:
                    upd("agent", agent_id, apply_agent)
                upd("run", run_id, True)
                r = c.execute("SELECT over_cap FROM scopes WHERE kind = 'run' AND scope_id = %s", (run_id,))
                return bool(r.fetchone()["over_cap"])

    # ---- leases, reaper, liveness (S2, S3)
    def heartbeat(self) -> int:
        with self.lock:
            c = self._conn()
            # S3: a starting process is a new instance even if it reuses an id (a restarted container
            # keeps its hostname); its first upsert resets started_at so it queues behind live ones (check 33).
            c.execute(
                "INSERT INTO instances (instance_id, last_seen) VALUES (%s, now())"
                " ON CONFLICT (instance_id) DO UPDATE SET last_seen = now()"
                + ("" if self._registered else ", started_at = now()"),
                (self.instance_id,),
            )
            self._registered = True
            if self.inflight:
                c.execute(
                    "UPDATE reservations SET expires_at = now() + make_interval(secs => %s)"
                    " WHERE reservation_id = ANY(%s::uuid[]) AND state = 'reserved'",
                    (float(self.reservation_ttl_s), list(self.inflight)),
                )
            self.over_limit = self._over_limit(c)
        return self.reap()

    def reap(self) -> int:
        """Settle reservations past their TTL at their estimate (any live instance; every second)."""
        with self.lock:
            c = self._conn()
            due = c.execute(
                "SELECT reservation_id::text AS id, amount_nano, scopes FROM reservations"
                " WHERE state = 'reserved' AND expires_at < now() ORDER BY expires_at LIMIT 100"
            ).fetchall()
        n = 0
        for r in due:
            sc = r["scopes"]
            skipped = self.counters["settle_skipped_already_settled"]
            self.settle(sc["run_id"], r["amount_nano"], r["amount_nano"], agent_id=sc["agent_id"],
                        period=sc["period"], apply_agent=sc["apply_agent"], apply_month=sc["apply_month"],
                        team_id=sc["team_id"], client_id=sc.get("client_id"), reservation_id=r["id"], kind="expired")  # fmt: skip
            if self.counters["settle_skipped_already_settled"] == skipped:  # another instance did not win
                n += 1
                self.counters["reservation_expired"] += 1
                log.info("reservation_expired run=%s", sc["run_id"],
                         extra={"fields": {"event": "reservation_expired", "run_id": sc["run_id"]}})  # fmt: skip
        return n

    def deregister(self) -> None:
        """Graceful stop: drop this instance's liveness row so a replacement is ready at once."""
        with self.lock:
            self._conn().execute("DELETE FROM instances WHERE instance_id = %s", (self.instance_id,))
        self._registered = False

    def _over_limit(self, c) -> bool:
        """Live instances that started before this one (fresh last_seen only) fill the licensed slots."""
        r = c.execute(
            "SELECT count(*) AS n FROM instances o, instances me WHERE me.instance_id = %s"
            " AND o.instance_id <> me.instance_id AND o.last_seen > now() - make_interval(secs => %s)"
            " AND (o.started_at, o.instance_id) < (me.started_at, me.instance_id)",
            (self.instance_id, float(self.instance_ttl_s)),
        ).fetchone()
        return r["n"] + 1 > self.max_instances()

    def instances_in_use(self) -> int:
        r = self._q1(
            "SELECT count(*) AS n FROM instances WHERE last_seen > now() - make_interval(secs => %s)",
            (float(self.instance_ttl_s),),
        )
        return max(1, r["n"])

    def reservation(self, rid: str):
        r = self._q1(
            "SELECT reservation_id::text AS reservation_id, instance_id, state, amount_nano, settled_nano,"
            " settle_kind, scopes, extract(epoch FROM expires_at)::float8 AS expires_at FROM reservations"
            " WHERE reservation_id = %s",
            (rid,),
        )
        return dict(r) if r else None

    # ---- reads
    def _scope(self, kind, sid):
        return shape(self._q1(f"SELECT {COLS} FROM scopes WHERE kind = %s AND scope_id = %s AND period = '-'",
                              (kind, sid)))  # fmt: skip

    def _get(self, table, key, val):
        kind = {"runs": "run", "agents": "agent", "months": "month", "teams": "team"}[table]
        return self._scope(kind, val)

    def _raw(self, run_id):
        return self._scope("run", run_id)

    def get(self, run_id):
        r = self._scope("run", run_id)
        return to_public(r) if r else None

    def all(self):
        rows = self._qa(f"SELECT {COLS} FROM scopes WHERE kind = 'run' ORDER BY updated DESC")
        return [to_public(shape(r)) for r in rows]

    def get_agent(self, agent_id):
        r = self._scope("agent", agent_id)
        if not r:
            return None
        return {
            "agent_id": r["agent_id"],
            "spent_usd": usd(r["spent_nano"]),
            "reserved_usd": usd(r["reserved_nano"]),
            "cap_usd": usd(r["cap_nano"]) if r["cap_nano"] is not None else None,
            "calls": r["calls"],
            "over_cap": bool(r["over_cap"]),
            "updated": iso(r["updated"]),
        }

    def set_provider(self, run_id, provider):
        self._x(
            "UPDATE scopes SET provider = coalesce(provider, %s) WHERE kind = 'run' AND scope_id = %s",
            (provider, run_id),
        )

    def global_spent_nano(self):
        return self._q1("SELECT spent_nano FROM scopes WHERE kind = 'global'")["spent_nano"]

    def _page(self, kind, limit, cursor, agent_id=None, scoped=False):
        where, params = ["kind = %s", "period = '-'"], [kind]
        if scoped:
            where.append("agent_id = %s")
            params.append(agent_id)
        if cursor:
            obj = self._decode_cursor(cursor)
            if not obj or "u" not in obj or "id" not in obj or obj.get("aid") != agent_id:
                raise ValueError("cursor")
            where.append("(extract(epoch FROM updated)::float8 < %s OR (extract(epoch FROM updated)::float8 = %s"
                         " AND scope_id < %s))")  # fmt: skip
            params += [obj["u"], obj["u"], obj["id"]]
        rows = self._qa(
            f"SELECT {COLS} FROM scopes WHERE {' AND '.join(where)} ORDER BY updated DESC, scope_id DESC LIMIT %s",
            (*params, limit + 1),
        )
        rows = [shape(r) for r in rows]
        nxt = None
        if len(rows) > limit:
            last = rows[limit - 1]
            nxt = self._cursor(last["updated"], last["scope_id"], agent_id)
            rows = rows[:limit]
        return rows, nxt

    def list_runs(self, agent_id=None, limit=100, cursor=None):
        rows, nxt = self._page("run", limit, cursor, agent_id, scoped=agent_id is not None)
        return [self._api_run(r) for r in rows], nxt

    def list_agents(self, limit=100, cursor=None):
        rows, nxt = self._page("agent", limit, cursor)
        return [self.get_agent(r["agent_id"]) for r in rows], nxt

    # ---- alerts / settings
    def record_alert(self, scope, scope_id, period, threshold, spent_nano, cap_nano_v):
        r = self._q1(
            "INSERT INTO alerts (scope, scope_id, period, threshold, spent_nano, cap_nano, fired_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING *",
            (scope, scope_id, period, threshold, spent_nano, cap_nano_v, self.clock()),
        )
        if r is None:
            return None
        return {
            "id": r["id"],
            "scope": r["scope"],
            "scope_id": r["scope_id"],
            "period": r["period"],
            "threshold": r["threshold"],
            "spent_usd": usd(r["spent_nano"]),
            "cap_usd": usd(r["cap_nano"]) if r["cap_nano"] is not None else None,
            "fired_at": iso(r["fired_at"]),
        }

    def list_alerts(self, limit=100, cursor=None):
        where, params = "", []
        if cursor:
            obj = self._decode_cursor(cursor)
            if not obj or "u" not in obj or "id" not in obj:
                raise ValueError("cursor")
            where, params = (
                "WHERE (fired_at < %s OR (fired_at = %s AND id < %s))",
                [obj["u"], obj["u"], obj["id"]],
            )
        rows = self._qa(
            f"SELECT * FROM alerts {where} ORDER BY fired_at DESC, id DESC LIMIT %s", (*params, limit + 1)
        )
        nxt = None
        if len(rows) > limit:
            nxt = self._cursor(rows[limit - 1]["fired_at"], rows[limit - 1]["id"])
            rows = rows[:limit]
        return [
            {
                "scope": r["scope"],
                "scope_id": r["scope_id"],
                "period": r["period"],
                "threshold": r["threshold"],
                "spent_usd": usd(r["spent_nano"]),
                "cap_usd": usd(r["cap_nano"]) if r["cap_nano"] is not None else None,
                "fired_at": iso(r["fired_at"]),
            }
            for r in rows
        ], nxt

    def alert_config(self):
        rows = {
            r["key"]: r["value"]
            for r in self._qa("SELECT key, value FROM settings WHERE key LIKE %s", ("alerts.%",))
        }
        return {
            "webhook_url": rows.get("alerts.webhook_url") or None,
            "desktop": rows.get("alerts.desktop", "0") in ("1", "true", "True"),
        }

    def alert_states(self, run_id, agent_id, period, global_cap_nano, client_id=None):
        out = []
        r = self._scope("run", run_id)
        if r:
            out.append(("run", run_id, run_id, r["spent_nano"], r["cap_nano"]))
        if agent_id:
            a = self._scope("agent", agent_id)
            if a and a["cap_nano"] is not None:
                out.append(("agent", agent_id, agent_id, a["spent_nano"], a["cap_nano"]))
        if client_id and period:
            crow = self._q1("SELECT cap_nano FROM clients WHERE client_id = %s", (client_id,))
            if crow:
                cm = self._q1(
                    "SELECT spent_nano FROM client_months WHERE client_id = %s AND period = %s",
                    (client_id, period),
                )
                out.append(("client", client_id, period, cm["spent_nano"] if cm else 0, crow["cap_nano"]))
        if self.month_cap_nano is not None and period:
            m = self._scope("month", period)
            out.append(("month", period, period, m["spent_nano"] if m else 0, self.month_cap_nano))
        out.append(("global", "global", "global", self.global_spent_nano(), global_cap_nano))
        return out

    def put_alert_config(self, webhook_url, desktop):
        for k, v in (("alerts.webhook_url", webhook_url), ("alerts.desktop", "1" if desktop else "0")):
            self._x(
                "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (k, v),
            )

    # ---- shared budgets (check 8): /api/budgets values every instance must see
    SHARED = ("global_cap_nano", "month_cap_nano", "default_run_cap_usd", "timezone")

    @staticmethod
    def _shared_rows(c) -> dict:
        rows = c.execute("SELECT key, value FROM settings WHERE key LIKE %s", ("budget.%",)).fetchall()
        return {r["key"][7:]: r["value"] for r in rows}

    def _apply_shared(self, rows: dict) -> dict:
        """Adopt stored values; a key never set keeps this instance's startup config."""
        out = {}
        if "month_cap_nano" in rows:
            v = rows["month_cap_nano"]
            self.month_cap_nano = int(v) if v else None
        if rows.get("global_cap_nano"):
            out["global_cap_nano"] = int(rows["global_cap_nano"])
        if rows.get("default_run_cap_usd"):
            out["default_run_cap_usd"] = rows["default_run_cap_usd"]
        if rows.get("timezone") and rows["timezone"] != self.timezone:
            _SqliteLedger.set_timezone(self, rows["timezone"])
        return out

    def shared_budgets(self) -> dict:
        """Refresh month cap / timezone from Postgres; return the stored global and default run caps."""
        with self.lock:
            c = self._conn()
            with c.transaction():
                return self._apply_shared(self._shared_rows(c))

    def put_shared_budgets(self, **values) -> None:
        """Write any of SHARED atomically w.r.t. reserve (same global row lock). None clears a cap."""
        with self.lock:
            c = self._conn()
            with c.transaction():
                c.execute("SELECT 1 FROM scopes WHERE kind = 'global' FOR UPDATE")
                for k, v in values.items():
                    assert k in self.SHARED, k
                    c.execute(
                        "INSERT INTO settings (key, value) VALUES (%s, %s)"
                        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                        ("budget." + k, "" if v is None else str(v)),
                    )
                if "global_cap_nano" in values and values["global_cap_nano"] is not None:
                    c.execute(
                        "UPDATE scopes SET cap_nano = %s WHERE kind = 'global'", (values["global_cap_nano"],)
                    )
                self._apply_shared(self._shared_rows(c))

    def set_month_cap(self, cap_usd) -> None:
        self.put_shared_budgets(month_cap_nano=cap_nano(cap_usd))

    def set_timezone(self, name: str) -> None:
        load_tz(name)
        self.put_shared_budgets(timezone=name)

    def upsert_agent_cap(self, agent_id, cap_usd):
        self._x(
            "INSERT INTO scopes (kind, scope_id, period, cap_nano, updated) VALUES ('agent', %s, '-', %s, now())"
            " ON CONFLICT (kind, scope_id, period) DO UPDATE SET cap_nano = excluded.cap_nano, updated = now()",
            (agent_id, cap_nano(cap_usd)),
        )

    # ---- teams
    def _team_public(self, r):
        period = self.period_at()
        members = [x["agent_id"] for x in self._qa(
            "SELECT agent_id FROM team_members WHERE team_id = %s ORDER BY pos", (r["team_id"],))]  # fmt: skip
        m = self._q1(
            "SELECT spent_nano FROM team_months WHERE team_id = %s AND period = %s", (r["team_id"], period)
        )
        return {
            "team_id": r["team_id"],
            "agent_ids": members,
            "cap_usd": usd(r["cap_nano"]),
            "spent_usd": usd(r["spent_nano"]),
            "period": period,
            "month_spent_usd": usd(m["spent_nano"] if m else 0),
            "calls": r["calls"],
            "over_cap": bool(r["over_cap"]),
            "updated": iso(r["updated"]),
        }

    def get_team(self, team_id):
        r = self._scope("team", team_id)
        return self._team_public(r) if r else None

    def list_teams(self, limit=100, cursor=None):
        rows, nxt = self._page("team", limit, cursor)
        return [self._team_public(r) for r in rows], nxt

    def team_of(self, agent_ids):
        rows = self._qa(
            "SELECT agent_id, team_id FROM team_members WHERE agent_id = ANY(%s)", (list(agent_ids),)
        )
        return {r["agent_id"]: r["team_id"] for r in rows}

    def put_team(self, team_id, cap_nano_val=None, agent_ids=None):
        with self.lock:
            c = self._conn()
            with c.transaction():
                # strictly increasing so the last write sorts first (check 45), as on SQLite
                c.execute(
                    "INSERT INTO scopes (kind, scope_id, period, cap_nano, updated) VALUES ('team', %s, '-', %s,"
                    " greatest(now(), (SELECT max(updated) FROM scopes WHERE kind = 'team') + interval '1 microsecond'))"
                    " ON CONFLICT (kind, scope_id, period) DO UPDATE SET"
                    " cap_nano = coalesce(%s, scopes.cap_nano),"
                    " over_cap = scopes.spent_nano > coalesce(%s, scopes.cap_nano), updated = excluded.updated",
                    (team_id, cap_nano_val, cap_nano_val, cap_nano_val),
                )
                if agent_ids is not None:
                    c.execute("DELETE FROM team_members WHERE team_id = %s", (team_id,))
                    for a in agent_ids:
                        c.execute(
                            "INSERT INTO team_members (agent_id, team_id) VALUES (%s, %s)", (a, team_id)
                        )
            return self._team_public(self._scope("team", team_id))

    # ---- clients
    def _client_public(self, r, period: str) -> dict:
        m = self._q1(
            "SELECT spent_nano, reserved_nano, calls, over_cap FROM client_months"
            " WHERE client_id = %s AND period = %s",
            (r["client_id"], period),
        )
        return {
            "client_id": r["client_id"],
            "name": r["name"],
            "cap_usd": usd(r["cap_nano"]),
            "spent_usd": usd(m["spent_nano"] if m else 0),
            "reserved_usd": usd(m["reserved_nano"] if m else 0),
            "calls": m["calls"] if m else 0,
            "over_cap": bool(m["over_cap"]) if m else False,
            "require_token": bool(r["require_token"]),
            "has_token": bool(r["token_hash"]),
            "period": period,
        }

    def get_client(self, client_id: str, period: str | None = None):
        per = period or self.period_at()
        r = self._q1(
            "SELECT client_id, name, cap_nano, require_token, token_hash,"
            " extract(epoch FROM updated)::float8 AS updated FROM clients WHERE client_id = %s",
            (client_id,),
        )
        return self._client_public(r, per) if r else None

    def has_token_required_client(self) -> bool:
        return self._q1("SELECT 1 FROM clients WHERE require_token = true LIMIT 1") is not None

    def get_client_auth(self, client_id: str):
        r = self._q1(
            "SELECT client_id, require_token, token_hash FROM clients WHERE client_id = %s",
            (client_id,),
        )
        if not r:
            return None
        return {
            "client_id": r["client_id"],
            "require_token": bool(r["require_token"]),
            "has_token": bool(r["token_hash"]),
        }

    def list_clients(self, period: str | None = None, limit=100, cursor=None):
        per = period or self.period_at()
        where, params = [], []
        if cursor:
            ts, ident = self._parse_cursor(cursor)
            where.append(
                "(extract(epoch FROM updated)::float8 < %s"
                " OR (extract(epoch FROM updated)::float8 = %s AND client_id < %s))"
            )
            params.extend([ts, ts, ident])
        w = ("WHERE " + " AND ".join(where)) if where else ""
        rows = self._qa(
            f"SELECT client_id, name, cap_nano, require_token, token_hash,"
            f" extract(epoch FROM updated)::float8 AS updated FROM clients {w}"
            " ORDER BY updated DESC, client_id DESC LIMIT %s",
            (*params, limit + 1),
        )
        nxt = None
        if len(rows) > limit:
            rows = rows[:limit]
            nxt = self._cursor(rows[-1]["updated"], rows[-1]["client_id"])
        return [self._client_public(r, per) for r in rows], nxt

    def put_client(
        self, client_id: str, cap_nano_val=None, name=None, require_token=None, period: str | None = None
    ) -> dict:
        per = period or self.period_at()
        with self.lock:
            c = self._conn()
            with c.transaction():
                cur = c.execute(
                    "SELECT client_id, name, cap_nano, require_token FROM clients WHERE client_id = %s FOR UPDATE",
                    (client_id,),
                ).fetchone()
                if cur is None:
                    c.execute(
                        "INSERT INTO clients (client_id, name, cap_nano, require_token, updated)"
                        " VALUES (%s, %s, %s, %s, now())",
                        (client_id, name or "", cap_nano_val, bool(require_token)),
                    )
                else:
                    new_cap = cur["cap_nano"] if cap_nano_val is None else cap_nano_val
                    new_name = cur["name"] if name is None else name
                    new_req = cur["require_token"] if require_token is None else bool(require_token)
                    c.execute(
                        "UPDATE clients SET name = %s, cap_nano = %s, require_token = %s, updated = now()"
                        " WHERE client_id = %s",
                        (new_name, new_cap, new_req, client_id),
                    )
                    c.execute(
                        "UPDATE client_months SET over_cap = (spent_nano > %s)"
                        " WHERE client_id = %s AND period = %s",
                        (new_cap, client_id, per),
                    )
        return self.get_client(client_id, per)

    def set_client_token(self, client_id: str, token_hash: str) -> float | None:
        r = self._q1(
            "UPDATE clients SET token_hash = %s, token_created_at = now(), updated = now()"
            " WHERE client_id = %s RETURNING extract(epoch FROM token_created_at)::float8 AS ts",
            (token_hash, client_id),
        )
        return r["ts"] if r else None

    def revoke_client_token(self, client_id: str) -> bool:
        r = self._q1(
            "UPDATE clients SET token_hash = NULL, token_created_at = NULL, updated = now()"
            " WHERE client_id = %s RETURNING 1",
            (client_id,),
        )
        return r is not None

    def resolve_client_token(self, raw_token: str) -> dict | None:
        if not raw_token:
            return None
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        rows = self._qa("SELECT client_id, token_hash FROM clients WHERE token_hash IS NOT NULL")
        matched = None
        for r in rows:
            if r["token_hash"] and hmac.compare_digest(r["token_hash"], digest):
                matched = r["client_id"]
        if matched is None:
            return None
        return self.get_client_auth(matched)

    def client_usage_summary(self, client_id: str, date_from: str, date_to: str) -> list[dict]:
        rows = self._qa(
            "SELECT provider, model, SUM(calls)::bigint AS calls, SUM(input_tokens)::bigint AS input_tokens,"
            " SUM(output_tokens)::bigint AS output_tokens, SUM(cost_nano)::bigint AS cost_nano"
            " FROM client_usage"
            " WHERE client_id = %s AND usage_date >= %s::date AND usage_date <= %s::date"
            " GROUP BY provider, model HAVING SUM(calls) > 0"
            " ORDER BY provider ASC, model ASC",
            (client_id, date_from, date_to),
        )
        return [
            {
                "provider": r["provider"],
                "model": r["model"],
                "calls": int(r["calls"]),
                "input_tokens": int(r["input_tokens"]),
                "output_tokens": int(r["output_tokens"]),
                "cost_nano": int(r["cost_nano"]),
            }
            for r in rows
        ]
