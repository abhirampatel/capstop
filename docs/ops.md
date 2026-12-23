# Capstop operations contract

For DevOps, Security and QA. This is the operator-facing view of Capstop's behaviour. Placeholders only: `capstop.example.com`, `localhost`, `127.0.0.1`.

## Configuration

Precedence, highest first: **CLI flag → `CAPSTOP_*` env → `--config` JSON file → default**.
An env var set to the empty string counts as unset (compose can pass `VAR: ""`).

A bad value exits non-zero **before listening** with one stderr line that names the variable and no
traceback, for example `capstop: CAPSTOP_PORT has an invalid value (env)`. The value itself is not
echoed (it might be a secret).

`capstop config [--config FILE]` prints the effective configuration as `CAPSTOP_X=value` lines.
`CAPSTOP_DATABASE_URL`, `CAPSTOP_DASHBOARD_TOKEN` and `CAPSTOP_LICENSE` print as `<redacted>`.
With billing off no `CAPSTOP_STRIPE_*` value is read or printed.

| Env var | CLI flag / config key | Default | Notes |
|---|---|---|---|
| `CAPSTOP_UPSTREAM` | `--upstream` / `upstream` | none (required) | OpenAI-compatible base. A CLI value must be https or loopback; an `http://` non-loopback value is accepted only from env or the config file (operator config, e.g. the compose fake). |
| `CAPSTOP_ANTHROPIC_UPSTREAM` | `--anthropic-upstream` | `https://api.anthropic.com` | same rule |
| `CAPSTOP_GEMINI_UPSTREAM` | `--gemini-upstream` | `https://generativelanguage.googleapis.com` | same rule |
| `CAPSTOP_HOST` | `--host` | `127.0.0.1` | non-loopback needs allow-remote |
| `CAPSTOP_PORT` | `--port` | `8787` | 1–65535 |
| `CAPSTOP_ALLOW_REMOTE` | `--allow-remote` | off | `1/true/on` |
| `CAPSTOP_DB` | `--db` | `capstop.db` | SQLite ledger file; its directory also holds `capstop.token`, `capstop.license`, `license_clock` |
| `CAPSTOP_PRICES` | `--prices` | packaged `prices.json` | |
| `CAPSTOP_DEFAULT_RUN_CAP_USD` | `--default-run-cap-usd` / `default_cap_usd` | `1.0` | ≤ `max_cap_usd` |
| `CAPSTOP_DEFAULT_MAX_TOKENS` | `--default-max-tokens` | `4096` | |
| `CAPSTOP_MAX_CAP_USD` | `--max-cap-usd` | `10` | header-cap ceiling (H7) |
| `CAPSTOP_MAX_GLOBAL_CAP_USD` | `--max-global-cap-usd` | `1000` | dashboard-write ceiling (H7) |
| `CAPSTOP_GLOBAL_CAP_USD` | `--global-cap-usd` | `100` | |
| `CAPSTOP_MONTH_CAP_USD` | `--month-cap-usd` | unset | |
| `CAPSTOP_TIMEZONE` | `--timezone` | `Asia/Calcutta` | month boundaries |
| `CAPSTOP_TOKEN_FILE` | `--token-file` | `<dir of db>/capstop.token` | mode 0600, owned by the Capstop user, not a symlink |
| `CAPSTOP_DASHBOARD_TOKEN` | — | unset | Shared token for several instances. **≥ 16 bytes** or refuse to start. When set no token file is written and the token is **never embedded** in `/ui`. |
| `CAPSTOP_LEDGER` | — | `sqlite` | `sqlite` \| `postgres` |
| `CAPSTOP_DATABASE_URL` | — | unset | Postgres DSN (`postgres://…`); never logged; see `docs/ledger-postgres.md` |
| `CAPSTOP_LOG_FORMAT` | — | `text` | `text` \| `json` |
| `CAPSTOP_METRICS` | — | `off` | `on` serves `GET /metrics` (token required) |
| `CAPSTOP_LICENSE` | — | unset | license key; wins over the file; never logged |
| `CAPSTOP_LICENSE_FILE` | — | `<dir of db>/capstop.license` | written by `POST /api/license` |
| `CAPSTOP_RESERVATION_TTL_S` | — | `900` | start rule below (S2) |
| `CAPSTOP_UPSTREAM_READ_TIMEOUT_S` | — | `600` | non-stream `sock_read` |
| `CAPSTOP_UPSTREAM_STREAM_TIMEOUT_S` | — | = read timeout | stream `sock_read` |
| `CAPSTOP_UPSTREAM_CONNECT_TIMEOUT_S` | — | `10` | |
| `CAPSTOP_INSTANCE_TTL_S` | — | `45` | instance liveness (S3), heartbeat 15 s |
| `CAPSTOP_INSTANCE_ID` | — | `<hostname>-<pid>-<6 random hex>` | appears in JSON logs and `instances` |
| `CAPSTOP_PUBLIC_ORIGIN` | — | unset | S1, below |
| `CAPSTOP_TRUSTED_PROXY` | — | unset | S1/G6, below |
| `CAPSTOP_BILLING` | — | `off` | vendor-only; see `docs/license.md` |
| `CAPSTOP_STRIPE_WEBHOOK_SECRET` | — | unset | billing only (`whsec_…`); `<redacted>` in the dump |
| `CAPSTOP_STRIPE_SECRET_KEY` | — | unset | billing only; test keys only — `sk_live_`/`rk_live_` refuse to start; `<redacted>` |
| `CAPSTOP_STRIPE_PUBLISHABLE_KEY` | — | unset | billing only; `pk_live_` refuses to start |
| `CAPSTOP_STRIPE_PRICE_PRO` / `CAPSTOP_STRIPE_PRICE_TEAM` | — | unset | billing only; the plan allowlist (Checkout picks the price server-side; webhooks map only these ids) |
| `CAPSTOP_STRIPE_API_BASE` | — | `https://api.stripe.com` | billing only; https, or http on 127.0.0.1/::1 (a local mock) |
| `CAPSTOP_LICENSE_SIGNING_KEY_FILE` | — | unset | billing only; Ed25519 PEM, mode 0600, owned by the Capstop user, must match an embedded kid; path `<redacted>` |
| `CAPSTOP_SIGNED_WEBHOOK_URL` | — | unset | paid `signed_webhooks`: alert events POSTed with `Capstop-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<body>")>`, 5 attempts, backoff 1/2/4/8 s; webhook URL/SSRF rules; its query string and fragment are shown as `<redacted>` in `capstop config` and never logged; without the license one `license_required` log line and nothing is sent |
| `CAPSTOP_SIGNED_WEBHOOK_SECRET` | — | unset | ≥ 16 bytes; never logged; `<redacted>` in `capstop config`. If it comes from a `--config` file, that file must be mode 0600, owned by the Capstop user and not a symlink (the token-file rule), otherwise Capstop refuses to start with one line |

There is no option, env var or file that replaces the embedded license verification keys.

### Start-up rules
- **TTL (S2):** `CAPSTOP_RESERVATION_TTL_S` must be strictly greater than
  `CAPSTOP_UPSTREAM_CONNECT_TIMEOUT_S + max(CAPSTOP_UPSTREAM_READ_TIMEOUT_S, CAPSTOP_UPSTREAM_STREAM_TIMEOUT_S)`.
  The stream timeout defaults to the *current* read timeout, so read 8 / TTL 20 starts. Otherwise one line naming the variables.
- **`CAPSTOP_PUBLIC_ORIGIN` (S1):** `scheme://host[:port]` only. `0.0.0.0`, `::`, `*`, an empty host, a path,
  query or userinfo is refused. `https://localhost` is accepted. Its host:port joins the Host (421) allowlist.
- **`CAPSTOP_TRUSTED_PROXY` (G6):** one address, `/32` (IPv4) or `/128` (IPv6). Anything wider refuses to start.
- **Dashboard token:** `CAPSTOP_DASHBOARD_TOKEN` shorter than 16 bytes refuses to start.

## Peers, Origin and `/runs` (S1, G6, G7, S9)
- The Origin rule is chosen by the **TCP peer**. `X-Forwarded-*` is ignored (Capstop never reads it).
- A peer equal to `CAPSTOP_TRUSTED_PROXY` accepts only the Origin `CAPSTOP_PUBLIC_ORIGIN`.
- Loopback Origins (`http://127.0.0.1:<port>`, `http://localhost:<port>`, `http://[::1]:<port>`) are accepted
  only from a direct loopback peer (`127.0.0.0/8`, `::1`).
- With `CAPSTOP_TRUSTED_PROXY` set, `CAPSTOP_PUBLIC_ORIGIN` is accepted only from that peer or a direct loopback
  peer; any other peer gets 403 `forbidden` on writes. With it unset, a non-loopback peer accepts only
  `CAPSTOP_PUBLIC_ORIGIN`. Docker-bridge / RFC1918 peers are never loopback.
- **S9:** when the peer is the trusted proxy, or `CAPSTOP_PUBLIC_ORIGIN` starts with `https:`, Capstop returns
  404 `not_found` for `GET /runs*` (case, duplicate slashes, `..`, `%2e`/`%2f` normalised).
- Off-loopback start prints one `WARNING:` line (public origin, no token embed, `/metrics` not public).

## Dashboard token limits (C5)
More than **10 bad-token requests per second from one peer** to `/api/*` (or `/metrics`) get
429 `{"error":{"type":"rate_limited"}}` instead of 403. Failed `POST /api/license` bodies have their own
10/min/peer limit. Neither ever affects `/v1/*`.

## Probes
- `GET /healthz` → 200 `{"status":"ok"}` (process liveness, nothing else).
- `GET /readyz` → 200 `{"status":"ready","ledger":"sqlite"|"postgres","version":"<x.y.z>"}` when the ledger
  answers, prices are loaded, the schema is current and the license instance limit is met. Otherwise 503
  `{"status":"not_ready","reason":R}` with `R` exactly one of `ledger_unavailable`, `schema_outdated`,
  `license_instance_limit` (S7) — no exception text, DSN, path or key. `version` is a documented, accepted leak.
- Neither needs `X-Run-Id` or a token; neither shows config.

## Fail closed
If the ledger cannot record a reservation the proxy returns
503 `{"error":{"type":"ledger_unavailable"}}` and forwards nothing. An instance over the license instance
limit returns 503 `{"error":{"type":"license_instance_limit"}}` on every `/v1/*` call without forwarding (S3).

## Reservations (S2)
Every reserve writes one `reservations` row (`reservation_id`, `instance_id`, `state`, `amount`, `expires_at`).
`reserved → settled` happens once (`settle_kind` `actual` or `expired`) (`UPDATE … WHERE state='reserved'`). The owning instance
extends `expires_at` every min(15 s, TTL/3) while the call is in flight; any instance settles an expired row
**at its estimate** and logs `reservation_expired`. A late real settle then stops and logs
`settle_skipped_already_settled`. On SQLite (single process) rows left `reserved` by a previous process are
settled at estimate on start.

## Logs
- Default `text`: `<asctime> INFO <message>`, the `ALERT …` and `LICENSE …` lines unchanged.
- `CAPSTOP_LOG_FORMAT=json`: **every** stderr line is one JSON object with at least
  `ts` (UTC ISO-8601), `level`, `event`, `instance_id`, `msg`. The settle line (`event:"settle"`) adds
  `request_id, run_id, agent_id, provider, model, status, cost_usd, overhead_ms` (12 fields + `msg`).
  `status` is the upstream HTTP status; `overhead_ms` is Capstop time before the upstream request starts.
- Other events: `reservation_expired`, `settle_skipped_already_settled`, `ledger_unavailable`, `notice`
  (LICENSE lines), `warning`, `billing_no_license`, `license_installed`, access-log lines (`log`).
- Never logged: request/response headers or bodies, provider keys (redacted to `REDACTED`), the dashboard
  token, license keys, DSN passwords, Stripe secrets, the signing-key path.

## Metrics (`CAPSTOP_METRICS=on`)
`GET /metrics` needs `Authorization: Bearer <dashboard token>` (bad token → the same 403 body as `/api`).
Prometheus text format:

| Metric | Type | Labels |
|---|---|---|
| `capstop_requests_total` | counter | `provider`, `status` |
| `capstop_budget_refusals_total` | counter | `scope` |
| `capstop_proxy_overhead_seconds` | histogram | — (excludes the upstream wait) |
| `capstop_upstream_seconds` | histogram | `provider` |
| `capstop_ledger_up` | gauge | `ledger` |
| `capstop_reservations_expired_total` | counter | — |
| `capstop_spend_usd_total` | counter | `provider` |
| `capstop_license_info` | gauge | `plan` |

Only these labels exist anywhere: `provider, model, status, scope, ledger, plan`. `model` is a priced id or
the fixed value `unpriced` (S7). No run, agent or team ids. Caddy never proxies `/metrics`.

## Postgres notes
- DSN in `CAPSTOP_DATABASE_URL`; use `sslmode=require` (or `verify-full`) for any non-local server.
- Role split: a migration role that owns the schema runs `capstop db migrate`; the runtime role has only
  `SELECT, INSERT, UPDATE, DELETE` on the Capstop tables. Instances refuse to be ready (`schema_outdated`) until migrated.
- Details: `docs/ledger-postgres.md`.

## Billing (vendor-only)
`CAPSTOP_BILLING=on` adds `POST /billing/checkout` (`{"plan":"pro"|"team"}` → `{"url"}`), `POST /billing/webhook` (Stripe `checkout.session.completed` / `invoice.paid`) and `GET /billing/license?session_id=` (`Cache-Control: no-store`). With billing off these return 404 and no `CAPSTOP_STRIPE_*` value is read or printed. The routes need the commercial build (`capstop/ee/billing.py`). Licenses and events go into the `licenses` and `billing_events` tables of the ledger database (G4 names). Never enable billing in a customer deployment.
