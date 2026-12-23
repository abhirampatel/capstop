# Capstop ledger design: SQLite and Postgres

One ledger interface, two back ends: `capstop/ledger.py` (SQLite, the single-instance default) and
`capstop/pg_ledger.py` (Postgres, `CAPSTOP_LEDGER=postgres` + `CAPSTOP_DATABASE_URL`). The proxy calls only
`reserve`, `settle`, `heartbeat`, `ready_reason` and the dashboard read/write methods; `Ledger.errors` is the
tuple of driver errors that become 503 `ledger_unavailable` (fail closed).

## Schema (G4 names)
| Table | Purpose |
|---|---|
| `scopes(kind, scope_id, period, cap_nano, spent_nano, reserved_nano, calls, over_cap, agent_id, provider, updated)` | one row per budget scope: `global` (singleton, created by migration), `month`, `team`, `agent`, `run` |
| `reservations(reservation_id, instance_id, state, amount_nano, settled_nano, settle_kind, scopes, created_at, expires_at, settled_at)` | S2 state machine; `state ∈ {reserved, settled}`, `settle_kind ∈ {actual, expired}` |
| `instances(instance_id, last_seen, started_at)` | S3 liveness (`started_at` orders who holds the licensed slots) |
| `team_members(agent_id PK, team_id, pos)`, `team_months(team_id, period, spent_nano)` | team membership (one team per agent) and per-month team spend |
| `license_state(key, value)` | `license_clock` and similar small values |
| `alerts`, `settings` | alert dedupe and alert config |
| `schema_version(version)` | migrations |

`scopes` also carries `over_cap`, `agent_id` (runs) and `provider` (runs) beyond the G4 columns.

SQLite keeps its existing tables (`runs`, `agents`, `months`, `teams`, …) plus `reservations`; its schema
version is `PRAGMA user_version`. Amounts are integer nano-USD on both.

## Reserve (one `READ COMMITTED` transaction)
1. `INSERT … ON CONFLICT DO NOTHING` every missing scope row.
2. `SELECT … FOR UPDATE` the applicable scope rows through **one lock helper** in the fixed order
   **global → month → team → agent → run** (deadlock-free).
3. Check headroom on every scope (`cap − spent − reserved ≥ amount`, and not `over_cap`).
4. Either add `amount` to `reserved` on all of them and insert the `reservations` row
   (`state='reserved'`, `expires_at = now + CAPSTOP_RESERVATION_TTL_S`), or change nothing.
5. `COMMIT`. The refusal names the tightest scope (headroom, then run < agent < team < month < global).

Row locks rather than advisory locks: they sit on exactly the rows that change and are released at commit,
rollback or connection loss, so a crashed instance cannot leak one. `REPEATABLE READ` is not used.
The global row is a hot row that serialises reservations; the load test measures it.

## Settle (exactly once, S2)
`UPDATE reservations SET state=…, settled_nano=…, settle_kind=… WHERE reservation_id=$1 AND state='reserved'
RETURNING scopes` in a transaction that locks the same scope rows in the same order and moves
`reserved → spent`. No row returned → the reservation was already settled or expired: stop, add nothing,
log `settle_skipped_already_settled`. A retried settle after a lost connection therefore adds once.

## Leases and expiry
- The owning instance extends `expires_at` (now + TTL) for its in-flight reservations every
  min(15 s, TTL/3).
- Any live instance settles rows with `state='reserved' AND expires_at < now()` **at their estimate**
  (`settle_kind='expired'`), logs `reservation_expired` and bumps `capstop_reservations_expired_total`.
  Over-count rather than under-count.
- Start-up rule: TTL > connect + max(read, stream) timeouts, so a live call's lease cannot lapse.
- SQLite is single-process: on start, rows left `reserved` by a previous process are settled at estimate.

## Instance liveness (S3)
- Every 15 s an instance upserts `instances(instance_id, last_seen=now())`. Live = `last_seen` within
  `CAPSTOP_INSTANCE_TTL_S` (45). Crashed rows age out.
- A starting instance upserts its own row and counts *other* live rows. Without `multi_instance`
  (`max_instances` 1 on free) a second live instance is not ready: `/readyz` 503 `license_instance_limit`
  and every `/v1/*` 503 `license_instance_limit`, never forwarding. The `ee` module supplies the licensed cap.
- `/api/license` `instances_in_use` = fresh rows (1 on SQLite).

## Migrations
`capstop db migrate` applies numbered, idempotent migrations in one transaction (under a transaction-level
advisory lock, so concurrent starters serialise) and records the version. `capstop serve` also tries the same
migration at start, so the compose profiles come up ready; with a split runtime role (no DDL) that attempt fails
with one line and `/readyz` returns 503 `schema_outdated` until the owner role runs `capstop db migrate`.
Role split: the migration role owns the schema; the runtime role has `SELECT, INSERT, UPDATE, DELETE` only. Use `sslmode=require` or `verify-full` off-host.
The DSN password never appears in logs, errors, `/readyz` or `capstop config`.
