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
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

NANO = 1_000_000_000
log = logging.getLogger("capstop")
SCHEMA_VERSION = 5  # PRAGMA user_version once _migrate has run
PERIOD_RE = re.compile(r"^(\d{4})-(\d{2})$")
TIE = {"run": 0, "agent": 1, "client": 2, "team": 3, "month": 4, "global": 5}

# Asia/Calcutta is the IANA alias for Asia/Kolkata; some tzdata builds ship only one of them.
_ALIASES = {"Asia/Calcutta": "Asia/Kolkata", "Asia/Kolkata": "Asia/Calcutta"}


def load_tz(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        alt = _ALIASES.get(name)
        if alt:
            try:
                return ZoneInfo(alt)
            except ZoneInfoNotFoundError:
                pass
        raise ValueError(f"invalid_timezone: {name}") from None


def usd(nano: int) -> float:
    return round(nano / NANO, 9)


def to_public(r: dict) -> dict:
    return {
        "run_id": r["run_id"],
        "spent_usd": usd(r["spent_nano"]),
        "cap_usd": usd(r["cap_nano"]),
        "calls": r["calls"],
        "over_cap": bool(r["over_cap"]),
    }


def iso(ts) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def cap_nano(usd_val) -> int | None:
    if usd_val is None:
        return None
    return int(Decimal(str(usd_val)) * NANO)


class Decision:
    __slots__ = (
        "agent", "apply_agent", "apply_month", "client", "headroom", "month", "ok", "period", "reservation_id", "run",
        "scope", "team",
    )  # fmt: skip

    def __init__(
        self,
        ok,
        scope=None,
        run=None,
        agent=None,
        month=None,
        headroom=0,
        period=None,
        apply_agent=False,
        apply_month=False,
    ):
        self.ok, self.scope, self.run, self.agent, self.month = ok, scope, run, agent, month
        self.headroom, self.period = headroom, period
        self.apply_agent, self.apply_month = apply_agent, apply_month
        self.client = None
        self.team = None  # team row when the agent's team cap applies (team_budgets)
        self.reservation_id = None


class Ledger:
    kind = "sqlite"
    errors = (sqlite3.Error,)  # any of these from reserve -> 503 ledger_unavailable (fail closed)

    def __init__(
        self,
        path: str,
        timezone: str = "Asia/Calcutta",
        month_cap_usd=None,
        clock=None,
        instance_id: str = "local",
        reservation_ttl_s: float = 900,
    ):
        self.instance_id = instance_id
        self.reservation_ttl_s = reservation_ttl_s
        self.inflight: set[str] = set()
        self.counters = {"reservation_expired": 0, "settle_skipped_already_settled": 0}
        self.tz = load_tz(timezone)
        self.timezone = timezone
        self.clock = clock or time.time
        self.month_cap_nano = cap_nano(month_cap_usd)
        self.snapshots = None
        old = os.umask(0o077)
        try:
            self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            self.db.execute("PRAGMA journal_mode=WAL")
        finally:
            os.umask(old)
        for f in (path, path + "-wal", path + "-shm"):
            if path != ":memory:" and os.path.exists(f):
                os.chmod(f, 0o600)
        self.lock = threading.Lock()
        self._migrate()
        self._apply_shared(self._shared_rows())

    def _migrate(self):
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, cap_nano INTEGER NOT NULL,"
            " spent_nano INTEGER NOT NULL DEFAULT 0, reserved_nano INTEGER NOT NULL DEFAULT 0,"
            " calls INTEGER NOT NULL DEFAULT 0, over_cap INTEGER NOT NULL DEFAULT 0, updated REAL)"
        )
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        if "agent_id" not in cols:
            self.db.execute("ALTER TABLE runs ADD COLUMN agent_id TEXT")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS agents (agent_id TEXT PRIMARY KEY, cap_nano INTEGER,"
            " spent_nano INTEGER NOT NULL DEFAULT 0, reserved_nano INTEGER NOT NULL DEFAULT 0,"
            " calls INTEGER NOT NULL DEFAULT 0, over_cap INTEGER NOT NULL DEFAULT 0, updated REAL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS months (period TEXT PRIMARY KEY,"
            " spent_nano INTEGER NOT NULL DEFAULT 0, reserved_nano INTEGER NOT NULL DEFAULT 0,"
            " calls INTEGER NOT NULL DEFAULT 0, over_cap INTEGER NOT NULL DEFAULT 0, updated REAL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS teams (team_id TEXT PRIMARY KEY, cap_nano INTEGER NOT NULL,"
            " spent_nano INTEGER NOT NULL DEFAULT 0, reserved_nano INTEGER NOT NULL DEFAULT 0,"
            " calls INTEGER NOT NULL DEFAULT 0, over_cap INTEGER NOT NULL DEFAULT 0, updated REAL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS team_members (agent_id TEXT PRIMARY KEY, team_id TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS team_months (team_id TEXT NOT NULL, period TEXT NOT NULL,"
            " spent_nano INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (team_id, period))"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
            " cap_nano INTEGER NOT NULL, require_token INTEGER NOT NULL DEFAULT 0,"
            " token_hash TEXT, token_created_at REAL, updated REAL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS client_months (client_id TEXT NOT NULL, period TEXT NOT NULL,"
            " spent_nano INTEGER NOT NULL DEFAULT 0, reserved_nano INTEGER NOT NULL DEFAULT 0,"
            " calls INTEGER NOT NULL DEFAULT 0, over_cap INTEGER NOT NULL DEFAULT 0, updated REAL,"
            " PRIMARY KEY (client_id, period))"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS client_usage (client_id TEXT NOT NULL, usage_date TEXT NOT NULL,"
            " provider TEXT NOT NULL, model TEXT NOT NULL,"
            " calls INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,"
            " output_tokens INTEGER NOT NULL DEFAULT 0, cost_nano INTEGER NOT NULL DEFAULT 0,"
            " PRIMARY KEY (client_id, usage_date, provider, model))"
        )
        # T3-08 state machine (G4): reserved -> settled exactly once; settle_kind actual | expired
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS reservations (reservation_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL,"
            " state TEXT NOT NULL CHECK (state IN ('reserved', 'settled')),"
            " amount_nano INTEGER NOT NULL, settled_nano INTEGER, settle_kind TEXT, scopes TEXT NOT NULL,"
            " created_at REAL NOT NULL, expires_at REAL NOT NULL, settled_at REAL)"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS reservations_open ON reservations (state, expires_at)")
        # single-process SQLite: nothing from a previous process can still settle -> charge the estimate (S2)
        with self.lock:
            for (rid,) in self.db.execute(
                "SELECT reservation_id FROM reservations WHERE state = 'reserved'"
            ).fetchall():
                self._expire(rid)
        for table in ("runs", "agents", "months", "teams", "client_months"):
            self.db.execute(f"UPDATE {table} SET reserved_nano = 0")
        rcols = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        if "provider" not in rcols:
            self.db.execute("ALTER TABLE runs ADD COLUMN provider TEXT")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS alerts ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "scope TEXT NOT NULL, scope_id TEXT NOT NULL, period TEXT NOT NULL,"
            "threshold INTEGER NOT NULL, spent_nano INTEGER NOT NULL, cap_nano INTEGER,"
            "fired_at REAL NOT NULL,"
            "UNIQUE(scope, scope_id, period, threshold))"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def ready_reason(self) -> str | None:
        """None when the ledger answers with the current schema, else a /readyz reason."""
        try:
            with self.lock:
                v = self.db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error:
            return "ledger_unavailable"
        return None if v == SCHEMA_VERSION else "schema_outdated"

    def period_at(self, ts=None) -> str:
        return datetime.fromtimestamp(ts if ts is not None else self.clock(), tz=self.tz).strftime("%Y-%m")

    def date_at(self, ts=None) -> str:
        return datetime.fromtimestamp(ts if ts is not None else self.clock(), tz=self.tz).strftime("%Y-%m-%d")

    def _row(self, cur, r):
        return dict(zip([c[0] for c in cur.description], r)) if r else None

    def _get(self, table, key, val):
        cur = self.db.execute(f"SELECT * FROM {table} WHERE {key} = ?", (val,))
        return self._row(cur, cur.fetchone())

    def _snap(self):
        if self.snapshots is None:
            return
        shot = []
        for table, key, cap in (
            ("runs", "run_id", lambda r: r["cap_nano"]),
            ("agents", "agent_id", lambda r: r["cap_nano"]),
            ("months", "period", lambda r: self.month_cap_nano),
        ):
            cur = self.db.execute(f"SELECT * FROM {table}")
            names = [c[0] for c in cur.description]
            for row in cur.fetchall():
                r = dict(zip(names, row))
                c = cap(r)
                used = r["spent_nano"] + r["reserved_nano"]
                shot.append((table, r[key], used, c))
        self.snapshots.append(shot)

    def reserve(
        self,
        run_id: str,
        cap_nano: int,
        amount: int,
        global_nano: int,
        agent_id=None,
        agent_cap_nano=None,
        client_id=None,
    ) -> Decision:
        period = self.period_at()
        now = self.clock()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                total = self.db.execute(
                    "SELECT COALESCE(SUM(spent_nano + reserved_nano), 0) FROM runs"
                ).fetchone()[0]
                global_head = global_nano - total
                if total + amount > global_nano:
                    # nothing written (same as slice 1)
                    self.db.execute("COMMIT")
                    self._snap()
                    return Decision(False, "global", headroom=global_head, period=period)

                self.db.execute(
                    "INSERT OR IGNORE INTO runs (run_id, cap_nano, agent_id, updated) VALUES (?, ?, ?, ?)",
                    (run_id, cap_nano, agent_id, now),
                )
                run = self._get("runs", "run_id", run_id)
                run_head = run["cap_nano"] - run["spent_nano"] - run["reserved_nano"]

                agent = None
                apply_agent = False
                agent_head = None
                if agent_id:
                    self.db.execute(
                        "INSERT OR IGNORE INTO agents (agent_id, cap_nano, updated) VALUES (?, ?, ?)",
                        (agent_id, agent_cap_nano, now),
                    )
                    if agent_cap_nano is not None:
                        # header sets cap only when still null
                        self.db.execute(
                            "UPDATE agents SET cap_nano = ? WHERE agent_id = ? AND cap_nano IS NULL",
                            (agent_cap_nano, agent_id),
                        )
                    agent = self._get("agents", "agent_id", agent_id)
                    if agent["cap_nano"] is not None:
                        apply_agent = True
                        agent_head = agent["cap_nano"] - agent["spent_nano"] - agent["reserved_nano"]

                client_row = None
                client_head = None
                if client_id:
                    crow = self._get("clients", "client_id", client_id)
                    if crow is None:
                        raise KeyError("unknown_client")
                    self.db.execute(
                        "INSERT OR IGNORE INTO client_months (client_id, period, updated) VALUES (?, ?, ?)",
                        (client_id, period, now),
                    )
                    cur = self.db.execute(
                        "SELECT * FROM client_months WHERE client_id = ? AND period = ?",
                        (client_id, period),
                    )
                    cm = self._row(cur, cur.fetchone())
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

                team = None
                if agent_id:
                    team = self.db.execute(
                        "SELECT t.* FROM team_members m JOIN teams t ON t.team_id = m.team_id WHERE m.agent_id = ?",
                        (agent_id,),
                    ).fetchone()
                    if team:
                        names = [c[0] for c in self.db.execute("SELECT * FROM teams LIMIT 0").description]
                        team = dict(zip(names, team))

                month = None
                apply_month = self.month_cap_nano is not None
                month_head = None
                if apply_month:
                    self.db.execute(
                        "INSERT OR IGNORE INTO months (period, updated) VALUES (?, ?)", (period, now)
                    )
                    month = self._get("months", "period", period)
                    month_head = self.month_cap_nano - month["spent_nano"] - month["reserved_nano"]

                scopes = [("run", run_head, run, bool(run["over_cap"]))]
                if apply_agent:
                    scopes.append(("agent", agent_head, agent, bool(agent["over_cap"])))
                if client_row:
                    scopes.append(("client", client_head, client_row, bool(client_row["over_cap"])))
                if team:
                    team_head = team["cap_nano"] - team["spent_nano"] - team["reserved_nano"]
                    scopes.append(("team", team_head, team, bool(team["over_cap"])))
                if apply_month:
                    scopes.append(("month", month_head, month, bool(month["over_cap"])))
                scopes.append(("global", global_head, None, False))

                blocked = any(over or amount > h for _n, h, _row, over in scopes)
                tightest = min(scopes, key=lambda s: (s[1], TIE[s[0]]))
                headroom = tightest[1]
                if blocked:
                    self.db.execute("COMMIT")
                    self._snap()
                    d = Decision(
                        False,
                        tightest[0],
                        run=run,
                        agent=agent,
                        month=month,
                        headroom=headroom,
                        period=period,
                    )
                    d.client = client_row
                    d.team = team
                    return d

                self.db.execute(
                    "UPDATE runs SET reserved_nano = reserved_nano + ? WHERE run_id = ?", (amount, run_id)
                )
                if apply_agent:
                    self.db.execute(
                        "UPDATE agents SET reserved_nano = reserved_nano + ? WHERE agent_id = ?",
                        (amount, agent_id),
                    )
                if apply_month:
                    self.db.execute(
                        "UPDATE months SET reserved_nano = reserved_nano + ? WHERE period = ?",
                        (amount, period),
                    )
                if client_row:
                    self.db.execute(
                        "UPDATE client_months SET reserved_nano = reserved_nano + ? WHERE client_id = ? AND period = ?",
                        (amount, client_id, period),
                    )
                if team:
                    self.db.execute(
                        "UPDATE teams SET reserved_nano = reserved_nano + ? WHERE team_id = ?",
                        (amount, team["team_id"]),
                    )
                rid = uuid.uuid4().hex
                scopes_json = json.dumps(
                    {
                        "run_id": run_id,
                        "agent_id": agent_id,
                        "period": period,
                        "apply_agent": apply_agent,
                        "apply_month": apply_month,
                        "team_id": team["team_id"] if team else None,
                        "client_id": client_id,
                    }
                )
                self.db.execute(
                    "INSERT INTO reservations (reservation_id, instance_id, state, amount_nano, scopes, created_at,"
                    " expires_at) VALUES (?, ?, 'reserved', ?, ?, ?, ?)",
                    (rid, self.instance_id, amount, scopes_json, now, now + self.reservation_ttl_s),
                )
                self.db.execute("COMMIT")
                self.inflight.add(rid)
                self._snap()
                d = Decision(
                    True,
                    run=self._get("runs", "run_id", run_id),
                    agent=agent,
                    month=month,
                    headroom=headroom,
                    period=period,
                    apply_agent=apply_agent,
                    apply_month=apply_month,
                )
                d.client = client_row
                d.team = team
                d.reservation_id = rid
                return d
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def settle(
        self,
        run_id: str,
        reserved: int,
        actual: int,
        over_cap: bool = False,
        agent_id=None,
        period=None,
        apply_agent=False,
        apply_month=False,
        team_id=None,
        client_id=None,
        provider=None,
        model=None,
        input_tokens=0,
        output_tokens=0,
        reservation_id=None,
        kind="actual",
    ) -> bool:
        now = self.clock()
        inc = 1 if actual else 0
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if reservation_id is not None:
                    self.inflight.discard(reservation_id)
                    cur = self.db.execute(
                        "UPDATE reservations SET state = 'settled', settled_nano = ?, settle_kind = ?, settled_at = ?"
                        " WHERE reservation_id = ? AND state = 'reserved'",
                        (actual, kind, now, reservation_id),
                    )
                    if cur.rowcount == 0:  # the reaper (or another settle) got there first
                        self.db.execute("COMMIT")
                        self.counters["settle_skipped_already_settled"] += 1
                        log.info(
                            "settle_skipped_already_settled: reservation already settled",
                            extra={"fields": {"event": "settle_skipped_already_settled"}},
                        )
                        r = self._get("runs", "run_id", run_id)
                        return bool(r and r["over_cap"])
                self.db.execute(
                    "UPDATE runs SET reserved_nano = reserved_nano - ?, spent_nano = spent_nano + ?,"
                    " calls = calls + ?, over_cap = MAX(over_cap, ?, spent_nano + ? > cap_nano),"
                    " updated = ? WHERE run_id = ?",
                    (reserved, actual, inc, int(over_cap), actual, now, run_id),
                )
                if agent_id:
                    self.db.execute(
                        "INSERT OR IGNORE INTO agents (agent_id, cap_nano, updated) VALUES (?, NULL, ?)",
                        (agent_id, now),
                    )
                    if apply_agent:
                        self.db.execute(
                            "UPDATE agents SET reserved_nano = reserved_nano - ?, spent_nano = spent_nano + ?,"
                            " calls = calls + ?, over_cap = MAX(over_cap, ?, spent_nano + ? > cap_nano),"
                            " updated = ? WHERE agent_id = ?",
                            (reserved, actual, inc, int(over_cap), actual, now, agent_id),
                        )
                    else:
                        self.db.execute(
                            "UPDATE agents SET spent_nano = spent_nano + ?, calls = calls + ?, updated = ?"
                            " WHERE agent_id = ?",
                            (actual, inc, now, agent_id),
                        )
                if period:
                    self.db.execute(
                        "INSERT OR IGNORE INTO months (period, updated) VALUES (?, ?)", (period, now)
                    )
                    if apply_month:
                        cap = self.month_cap_nano
                        self.db.execute(
                            "UPDATE months SET reserved_nano = reserved_nano - ?, spent_nano = spent_nano + ?,"
                            " calls = calls + ?, over_cap = MAX(over_cap, ?, ? IS NOT NULL AND spent_nano + ? > ?),"
                            " updated = ? WHERE period = ?",
                            (reserved, actual, inc, int(over_cap), cap, actual, cap, now, period),
                        )
                    else:
                        self.db.execute(
                            "UPDATE months SET spent_nano = spent_nano + ?, calls = calls + ?, updated = ?"
                            " WHERE period = ?",
                            (actual, inc, now, period),
                        )
                if team_id:
                    self.db.execute(
                        "UPDATE teams SET reserved_nano = reserved_nano - ?, spent_nano = spent_nano + ?,"
                        " calls = calls + ?, over_cap = MAX(over_cap, ?, spent_nano + ? > cap_nano),"
                        " updated = ? WHERE team_id = ?",
                        (reserved, actual, inc, int(over_cap), actual, now, team_id),
                    )
                    if period:
                        self.db.execute(
                            "INSERT INTO team_months (team_id, period, spent_nano) VALUES (?, ?, ?)"
                            " ON CONFLICT(team_id, period) DO UPDATE SET spent_nano = spent_nano + excluded.spent_nano",
                            (team_id, period, actual),
                        )
                if client_id and period:
                    crow = self._get("clients", "client_id", client_id)
                    cap_c = crow["cap_nano"] if crow else 0
                    self.db.execute(
                        "INSERT OR IGNORE INTO client_months (client_id, period, updated) VALUES (?, ?, ?)",
                        (client_id, period, now),
                    )
                    self.db.execute(
                        "UPDATE client_months SET reserved_nano = reserved_nano - ?, spent_nano = spent_nano + ?,"
                        " calls = calls + ?, over_cap = MAX(over_cap, ?, spent_nano + ? > ?),"
                        " updated = ? WHERE client_id = ? AND period = ?",
                        (reserved, actual, inc, int(over_cap), actual, cap_c, now, client_id, period),
                    )
                    if provider and model and (inc or input_tokens or output_tokens):
                        udate = self.date_at(now)
                        self.db.execute(
                            "INSERT INTO client_usage"
                            " (client_id, usage_date, provider, model, calls, input_tokens, output_tokens, cost_nano)"
                            " VALUES (?, ?, ?, ?, 1, ?, ?, ?)"
                            " ON CONFLICT(client_id, usage_date, provider, model) DO UPDATE SET"
                            " calls = calls + 1, input_tokens = input_tokens + excluded.input_tokens,"
                            " output_tokens = output_tokens + excluded.output_tokens,"
                            " cost_nano = cost_nano + excluded.cost_nano",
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
                self.db.execute("COMMIT")
                self._snap()
                return bool(self._get("runs", "run_id", run_id)["over_cap"])
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def _expire(self, rid: str) -> None:
        """Settle one reservation at its estimate (S2: over-count rather than under-count)."""
        row = self._get("reservations", "reservation_id", rid)
        sc = json.loads(row["scopes"])
        self.lock.release()
        try:
            self.settle(
                sc["run_id"],
                row["amount_nano"],
                row["amount_nano"],
                agent_id=sc["agent_id"],
                period=sc["period"],
                apply_agent=sc["apply_agent"],
                apply_month=sc["apply_month"],
                team_id=sc["team_id"],
                client_id=sc.get("client_id"),
                reservation_id=rid,
                kind="expired",
            )
        finally:
            self.lock.acquire()
        self.counters["reservation_expired"] += 1
        log.info(
            "reservation_expired run=%s",
            sc["run_id"],
            extra={"fields": {"event": "reservation_expired", "run_id": sc["run_id"]}},
        )

    def heartbeat(self) -> int:
        """Extend this instance's in-flight reservations, then expire any past their TTL. -> number expired."""
        now = self.clock()
        with self.lock:
            live = list(self.inflight)
            if live:
                self.db.executemany(
                    "UPDATE reservations SET expires_at = ? WHERE reservation_id = ? AND state = 'reserved'",
                    [(now + self.reservation_ttl_s, rid) for rid in live],
                )
        return self.reap()

    def reap(self) -> int:
        """Expire reservations past their TTL (the proxy runs this every second). -> number expired."""
        now = self.clock()
        with self.lock:
            due = [
                r[0]
                for r in self.db.execute(
                    "SELECT reservation_id FROM reservations WHERE state = 'reserved' AND expires_at < ?",
                    (now,),
                ).fetchall()
            ]
            for rid in due:
                self._expire(rid)
        return len(due)

    def reservation(self, rid: str):
        with self.lock:
            return self._get("reservations", "reservation_id", rid)

    def _raw(self, run_id: str):
        with self.lock:
            return self._get("runs", "run_id", run_id)

    def get(self, run_id: str):
        with self.lock:
            r = self._get("runs", "run_id", run_id)
        return to_public(r) if r else None

    def all(self):
        with self.lock:
            cur = self.db.execute("SELECT * FROM runs ORDER BY updated DESC")
            names = [c[0] for c in cur.description]
            return [to_public(dict(zip(names, r))) for r in cur.fetchall()]

    def get_agent(self, agent_id: str):
        with self.lock:
            r = self._get("agents", "agent_id", agent_id)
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

    def get_month(self, period: str | None = None):
        period = period or self.period_at()
        with self.lock:
            r = self._get("months", "period", period)
        cap = usd(self.month_cap_nano) if self.month_cap_nano is not None else None
        if not r:
            return {
                "period": period,
                "timezone": self.timezone,
                "spent_usd": 0.0,
                "reserved_usd": 0.0,
                "cap_usd": cap,
                "over_cap": False,
                "updated": None,
            }
        return {
            "period": r["period"],
            "timezone": self.timezone,
            "spent_usd": usd(r["spent_nano"]),
            "reserved_usd": usd(r["reserved_nano"]),
            "cap_usd": cap,
            "over_cap": bool(r["over_cap"]),
            "updated": iso(r["updated"]),
        }

    def set_provider(self, run_id: str, provider: str) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE runs SET provider = COALESCE(provider, ?) WHERE run_id = ?",
                (provider, run_id),
            )

    def set_timezone(self, name: str) -> None:
        self.tz = load_tz(name)
        self.timezone = name

    def set_month_cap(self, cap_usd) -> None:
        self.month_cap_nano = cap_nano(cap_usd)

    # Shared /api/budgets values (month, global, default run, timezone) survive a process restart.
    SHARED = ("global_cap_nano", "month_cap_nano", "default_run_cap_usd", "timezone")

    def _shared_rows(self) -> dict:
        rows = self.db.execute("SELECT key, value FROM settings WHERE key LIKE 'budget.%'").fetchall()
        return {k[7:]: v for k, v in rows}

    def _apply_shared(self, rows: dict) -> dict:
        out = {}
        if "month_cap_nano" in rows:
            v = rows["month_cap_nano"]
            self.month_cap_nano = int(v) if v else None
        if rows.get("global_cap_nano"):
            out["global_cap_nano"] = int(rows["global_cap_nano"])
        if rows.get("default_run_cap_usd"):
            out["default_run_cap_usd"] = rows["default_run_cap_usd"]
        if rows.get("timezone") and rows["timezone"] != self.timezone:
            self.tz = load_tz(rows["timezone"])
            self.timezone = rows["timezone"]
        return out

    def shared_budgets(self) -> dict:
        with self.lock:
            return self._apply_shared(self._shared_rows())

    def put_shared_budgets(self, **values) -> None:
        with self.lock:
            for k, v in values.items():
                if k not in self.SHARED:
                    raise AssertionError(k)
                self.db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    ("budget." + k, "" if v is None else str(v)),
                )
            self._apply_shared(self._shared_rows())

    def global_spent_nano(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COALESCE(SUM(spent_nano), 0) FROM runs").fetchone()[0]

    def api_run(self, run_id: str):
        with self.lock:
            r = self._get("runs", "run_id", run_id)
        return self._api_run(r) if r else None

    def _api_run(self, r):
        if not r:
            return None
        return {
            "run_id": r["run_id"],
            "agent_id": r.get("agent_id"),
            "provider": r.get("provider") or "openai",
            "spent_usd": usd(r["spent_nano"]),
            "reserved_usd": usd(r["reserved_nano"]),
            "cap_usd": usd(r["cap_nano"]),
            "calls": r["calls"],
            "over_cap": bool(r["over_cap"]),
            "updated": iso(r["updated"]),
        }

    def list_runs(self, agent_id=None, limit=100, cursor=None):
        params = []
        where = ""
        if agent_id is not None:
            where = "WHERE agent_id = ?"
            params.append(agent_id)
        if cursor:
            where, params = self._after(where, params, cursor, "updated", "run_id", agent_id)
        sql = f"SELECT * FROM runs {where} ORDER BY updated DESC, run_id DESC LIMIT ?"
        with self.lock:
            cur = self.db.execute(sql, (*params, limit + 1))
            names = [c[0] for c in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
        nxt = None
        if len(rows) > limit:
            last = rows[limit - 1]
            nxt = self._cursor(last["updated"], last["run_id"], agent_id)
            rows = rows[:limit]
        return [self._api_run(r) for r in rows], nxt

    def list_agents(self, limit=100, cursor=None):
        where, params = "", []
        if cursor:
            where, params = self._after(where, params, cursor, "updated", "agent_id")
        sql = f"SELECT * FROM agents {where} ORDER BY updated DESC, agent_id DESC LIMIT ?"
        with self.lock:
            cur = self.db.execute(sql, (*params, limit + 1))
            names = [c[0] for c in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
        nxt = None
        if len(rows) > limit:
            last = rows[limit - 1]
            nxt = self._cursor(last["updated"], last["agent_id"])
            rows = rows[:limit]
        return [self.get_agent(r["agent_id"]) for r in rows], nxt

    def all_agents(self):
        rows, _ = self.list_agents(limit=10**9)
        return rows

    def _cursor(self, updated, ident, agent_id=None):
        import base64
        import json as _json

        blob = _json.dumps({"u": updated, "id": ident, "aid": agent_id}, separators=(",", ":"))
        return base64.urlsafe_b64encode(blob.encode()).decode().rstrip("=")

    def _decode_cursor(self, cursor):
        import base64
        import json as _json

        pad = "=" * (-len(cursor) % 4)
        try:
            return _json.loads(base64.urlsafe_b64decode(cursor + pad))
        except (ValueError, _json.JSONDecodeError):
            return None

    def _parse_cursor(self, cursor, agent_id=None) -> tuple[float, str]:
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("invalid_cursor")
        obj = self._decode_cursor(cursor)
        if not obj or not isinstance(obj, dict):
            raise ValueError("invalid_cursor")
        u = obj.get("u")
        ident = obj.get("id")
        if (
            isinstance(u, bool)
            or not isinstance(u, (int, float))
            or not isinstance(ident, str)
            or not ident
            or obj.get("aid") != agent_id
        ):
            raise ValueError("invalid_cursor")
        return float(u), ident

    def _after(self, where, params, cursor, ts_col, id_col, agent_id=None):
        u, ident = self._parse_cursor(cursor, agent_id)
        clause = f"({ts_col} < ? OR ({ts_col} = ? AND {id_col} < ?))"
        where = (where + " AND " + clause) if where else ("WHERE " + clause)
        params = [*params, u, u, ident]
        return where, params

    def record_alert(self, scope, scope_id, period, threshold, spent_nano, cap_nano):
        now = self.clock()
        with self.lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO alerts"
                " (scope, scope_id, period, threshold, spent_nano, cap_nano, fired_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (scope, scope_id, period, threshold, spent_nano, cap_nano, now),
            )
            if cur.rowcount == 0:
                return None
            row = self.db.execute(
                "SELECT * FROM alerts WHERE scope=? AND scope_id=? AND period=? AND threshold=?",
                (scope, scope_id, period, threshold),
            ).fetchone()
            names = [c[0] for c in self.db.execute("SELECT * FROM alerts LIMIT 0").description]
        r = dict(zip(names, row))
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
                "WHERE (fired_at < ? OR (fired_at = ? AND id < ?))",
                [obj["u"], obj["u"], obj["id"]],
            )
        sql = f"SELECT * FROM alerts {where} ORDER BY fired_at DESC, id DESC LIMIT ?"
        with self.lock:
            cur = self.db.execute(sql, (*params, limit + 1))
            names = [c[0] for c in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
        nxt = None
        if len(rows) > limit:
            last = rows[limit - 1]
            nxt = self._cursor(last["fired_at"], last["id"])
            rows = rows[:limit]
        out = []
        for r in rows:
            out.append(
                {
                    "scope": r["scope"],
                    "scope_id": r["scope_id"],
                    "period": r["period"],
                    "threshold": r["threshold"],
                    "spent_usd": usd(r["spent_nano"]),
                    "cap_usd": usd(r["cap_nano"]) if r["cap_nano"] is not None else None,
                    "fired_at": iso(r["fired_at"]),
                }
            )
        return out, nxt

    def alert_config(self):
        with self.lock:
            rows = dict(self.db.execute("SELECT key, value FROM settings WHERE key LIKE 'alerts.%'"))
        url = rows.get("alerts.webhook_url")
        desk = rows.get("alerts.desktop", "0")
        return {"webhook_url": url or None, "desktop": desk in ("1", "true", "True")}

    def alert_states(self, run_id, agent_id, period, global_cap_nano, client_id=None):
        with self.lock:
            out = []
            r = self._get("runs", "run_id", run_id)
            if r:
                out.append(("run", r["run_id"], r["run_id"], r["spent_nano"], r["cap_nano"]))
            if agent_id:
                a = self._get("agents", "agent_id", agent_id)
                if a and a["cap_nano"] is not None:
                    out.append(("agent", a["agent_id"], a["agent_id"], a["spent_nano"], a["cap_nano"]))
            if client_id and period:
                crow = self._get("clients", "client_id", client_id)
                if crow:
                    cur = self.db.execute(
                        "SELECT spent_nano FROM client_months WHERE client_id = ? AND period = ?",
                        (client_id, period),
                    )
                    cm = cur.fetchone()
                    out.append(("client", client_id, period, cm[0] if cm else 0, crow["cap_nano"]))
            if self.month_cap_nano is not None and period:
                m = self._get("months", "period", period)
                spent = m["spent_nano"] if m else 0
                out.append(("month", period, period, spent, self.month_cap_nano))
            total = self.db.execute("SELECT COALESCE(SUM(spent_nano), 0) FROM runs").fetchone()[0]
            out.append(("global", "global", "global", total, global_cap_nano))
            return out

    def put_alert_config(self, webhook_url, desktop):
        with self.lock:
            self.db.execute(
                "INSERT INTO settings(key, value) VALUES('alerts.webhook_url', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (webhook_url,),
            )
            self.db.execute(
                "INSERT INTO settings(key, value) VALUES('alerts.desktop', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if desktop else "0",),
            )

    def upsert_agent_cap(self, agent_id: str, cap_usd: float) -> None:
        now = self.clock()
        n = cap_nano(cap_usd)
        with self.lock:
            self.db.execute(
                "INSERT INTO agents (agent_id, cap_nano, updated) VALUES (?, ?, ?)"
                " ON CONFLICT(agent_id) DO UPDATE SET cap_nano=excluded.cap_nano, updated=excluded.updated",
                (agent_id, n, now),
            )

    # ---- teams (written only through the license-gated team_budgets API)
    def _team_public(self, r) -> dict:
        period = self.period_at()
        members = [
            x[0]
            for x in self.db.execute(
                "SELECT agent_id FROM team_members WHERE team_id = ? ORDER BY rowid", (r["team_id"],)
            )
        ]
        m = self.db.execute(
            "SELECT spent_nano FROM team_months WHERE team_id = ? AND period = ?", (r["team_id"], period)
        ).fetchone()
        return {
            "team_id": r["team_id"],
            "agent_ids": members,
            "cap_usd": usd(r["cap_nano"]),
            "spent_usd": usd(r["spent_nano"]),
            "period": period,
            "month_spent_usd": usd(m[0] if m else 0),
            "calls": r["calls"],
            "over_cap": bool(r["over_cap"]),
            "updated": iso(r["updated"]),
        }

    def get_team(self, team_id: str):
        with self.lock:
            r = self._get("teams", "team_id", team_id)
            return self._team_public(r) if r else None

    def list_teams(self, limit=100, cursor=None):
        where, params = "", []
        if cursor:
            where, params = self._after(where, params, cursor, "updated", "team_id")
        sql = f"SELECT * FROM teams {where} ORDER BY updated DESC, team_id DESC LIMIT ?"
        with self.lock:
            cur = self.db.execute(sql, (*params, limit + 1))
            names = [c[0] for c in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
            nxt = None
            if len(rows) > limit:
                last = rows[limit - 1]
                nxt = self._cursor(last["updated"], last["team_id"])
                rows = rows[:limit]
            return [self._team_public(r) for r in rows], nxt

    def team_of(self, agent_ids) -> dict:
        """agent_id -> team_id for the given agents that belong to a team."""
        with self.lock:
            out = {}
            for a in agent_ids:
                r = self.db.execute("SELECT team_id FROM team_members WHERE agent_id = ?", (a,)).fetchone()
                if r:
                    out[a] = r[0]
            return out

    def put_team(self, team_id: str, cap_nano_val=None, agent_ids=None) -> dict:
        """Partial upsert in one transaction. Caller has validated; returns the public Team."""
        now = self.clock()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                # strictly increasing so the last write sorts first even with a coarse or frozen clock
                last = self.db.execute("SELECT MAX(updated) FROM teams").fetchone()[0]
                if last is not None and now <= last:
                    now = last + 1e-6
                cur = self._get("teams", "team_id", team_id)
                if cur is None:
                    self.db.execute(
                        "INSERT INTO teams (team_id, cap_nano, updated) VALUES (?, ?, ?)",
                        (team_id, cap_nano_val, now),
                    )
                elif cap_nano_val is not None:
                    self.db.execute(
                        "UPDATE teams SET cap_nano = ?, over_cap = spent_nano > ?, updated = ? WHERE team_id = ?",
                        (cap_nano_val, cap_nano_val, now, team_id),
                    )
                if agent_ids is not None:
                    self.db.execute("DELETE FROM team_members WHERE team_id = ?", (team_id,))
                    self.db.executemany(
                        "INSERT INTO team_members (agent_id, team_id) VALUES (?, ?)",
                        [(a, team_id) for a in agent_ids],
                    )
                self.db.execute("UPDATE teams SET updated = ? WHERE team_id = ?", (now, team_id))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            return self._team_public(self._get("teams", "team_id", team_id))

    # ---- clients (written through license-gated client_budgets API/CLI; enforced on proxy)
    def _client_public(self, r, period: str) -> dict:
        cur = self.db.execute(
            "SELECT spent_nano, reserved_nano, calls, over_cap FROM client_months"
            " WHERE client_id = ? AND period = ?",
            (r["client_id"], period),
        )
        m = cur.fetchone()
        spent, reserved, calls, over = m if m else (0, 0, 0, 0)
        return {
            "client_id": r["client_id"],
            "name": r["name"],
            "cap_usd": usd(r["cap_nano"]),
            "spent_usd": usd(spent),
            "reserved_usd": usd(reserved),
            "calls": calls,
            "over_cap": bool(over),
            "require_token": bool(r["require_token"]),
            "has_token": bool(r["token_hash"]),
            "period": period,
        }

    def get_client(self, client_id: str, period: str | None = None):
        per = period or self.period_at()
        with self.lock:
            r = self._get("clients", "client_id", client_id)
            return self._client_public(r, per) if r else None

    def has_token_required_client(self) -> bool:
        with self.lock:
            row = self.db.execute("SELECT 1 FROM clients WHERE require_token != 0 LIMIT 1").fetchone()
            return row is not None

    def get_client_auth(self, client_id: str):
        with self.lock:
            r = self._get("clients", "client_id", client_id)
            if not r:
                return None
            return {
                "client_id": r["client_id"],
                "require_token": bool(r["require_token"]),
                "has_token": bool(r["token_hash"]),
            }

    def list_clients(self, period: str | None = None, limit=100, cursor=None):
        per = period or self.period_at()
        where, params = "", []
        if cursor:
            where, params = self._after(where, params, cursor, "updated", "client_id")
        sql = f"SELECT * FROM clients {where} ORDER BY updated DESC, client_id DESC LIMIT ?"
        with self.lock:
            cur = self.db.execute(sql, (*params, limit + 1))
            names = [c[0] for c in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
            nxt = None
            if len(rows) > limit:
                rows = rows[:limit]
                nxt = self._cursor(rows[-1]["updated"], rows[-1]["client_id"])
            return [self._client_public(r, per) for r in rows], nxt

    def put_client(
        self, client_id: str, cap_nano_val=None, name=None, require_token=None, period: str | None = None
    ) -> dict:
        now = self.clock()
        per = period or self.period_at(now)
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._get("clients", "client_id", client_id)
                if cur is None:
                    self.db.execute(
                        "INSERT INTO clients (client_id, name, cap_nano, require_token, updated)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (client_id, name or "", cap_nano_val, int(bool(require_token)), now),
                    )
                else:
                    new_cap = cur["cap_nano"] if cap_nano_val is None else cap_nano_val
                    new_name = cur["name"] if name is None else name
                    new_req = cur["require_token"] if require_token is None else int(bool(require_token))
                    self.db.execute(
                        "UPDATE clients SET name = ?, cap_nano = ?, require_token = ?, updated = ?"
                        " WHERE client_id = ?",
                        (new_name, new_cap, new_req, now, client_id),
                    )
                    self.db.execute(
                        "UPDATE client_months SET over_cap = (spent_nano > ?) WHERE client_id = ? AND period = ?",
                        (new_cap, client_id, per),
                    )
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            return self._client_public(self._get("clients", "client_id", client_id), per)

    def set_client_token(self, client_id: str, token_hash: str) -> float | None:
        now = self.clock()
        with self.lock:
            cur = self.db.execute(
                "UPDATE clients SET token_hash = ?, token_created_at = ?, updated = ? WHERE client_id = ?",
                (token_hash, now, now, client_id),
            )
            return now if cur.rowcount else None

    def revoke_client_token(self, client_id: str) -> bool:
        now = self.clock()
        with self.lock:
            cur = self.db.execute(
                "UPDATE clients SET token_hash = NULL, token_created_at = NULL, updated = ? WHERE client_id = ?",
                (now, client_id),
            )
            return bool(cur.rowcount)

    def resolve_client_token(self, raw_token: str) -> dict | None:
        if not raw_token:
            return None
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self.lock:
            rows = self.db.execute(
                "SELECT client_id, token_hash FROM clients WHERE token_hash IS NOT NULL"
            ).fetchall()
        matched = None
        for cid, stored in rows:
            if stored and hmac.compare_digest(stored, digest):
                matched = cid
        if matched is None:
            return None
        return self.get_client_auth(matched)

    def client_usage_summary(self, client_id: str, date_from: str, date_to: str) -> list[dict]:
        with self.lock:
            cur = self.db.execute(
                "SELECT provider, model, SUM(calls), SUM(input_tokens), SUM(output_tokens), SUM(cost_nano)"
                " FROM client_usage"
                " WHERE client_id = ? AND usage_date >= ? AND usage_date <= ?"
                " GROUP BY provider, model HAVING SUM(calls) > 0"
                " ORDER BY provider ASC, model ASC",
                (client_id, date_from, date_to),
            )
            return [
                {
                    "provider": r[0],
                    "model": r[1],
                    "calls": int(r[2]),
                    "input_tokens": int(r[3]),
                    "output_tokens": int(r[4]),
                    "cost_nano": int(r[5]),
                }
                for r in cur.fetchall()
            ]


def valid_period(period: str) -> bool:
    m = PERIOD_RE.match(period or "")
    return bool(m) and 1 <= int(m.group(2)) <= 12
