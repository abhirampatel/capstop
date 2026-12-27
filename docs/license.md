# Capstop license and paid-API contract

The dashboard routes are copied exactly into `dashboard-api.md` v3. Nothing here is published or charged without Abhiram's yes.

## Open-core boundary (Decision 1)
- Core is Apache-2.0. Paid code lives **only** under `capstop/ee/`, which has its own `capstop/ee/LICENSE`
  (the Capstop Commercial License). Every `.py` under it starts
  with the commercial SPDX header (the identifier is in `capstop/ee/LICENSE` and `pyproject.toml`); no file outside `ee/` carries it.
- Core never imports `capstop.ee` directly. The only entry is `capstop/edition.py`: given the running
  license it returns the `ee` module for a licensed feature, else `None`. Free paths never call it.
- With `capstop/ee/` deleted the free build installs, starts and passes every free check; paid routes answer
  403 `license_required`, and a second instance stays not ready.
- `pyproject.toml` declares both licenses: Apache-2.0 for the core and the commercial license for `capstop/ee/`.

## Features and plans
| Claim value | Unlocks |
|---|---|
| `multi_instance` | more than 1 live instance on one Postgres ledger, up to `max_instances` |
| `team_budgets` | the `team` scope (`/api/teams`, 402 `team_budget_exceeded` scope `team`) |
| `signed_webhooks` | HMAC-signed event webhooks with retry (the unsigned alert webhook stays free) |
| `client_budgets` | per-client monthly caps (`/api/clients*`, `X-Client-Id` / `X-Client-Token`, 402 `client_budget_exceeded`) |
| `rebill_export` | formula-safe month-end rebill CSV export (`GET /api/clients/{id}/export.csv`, `capstop clients export`) |

Plans: `pro`, `team`, `agency`. Other feature names and unknown payload keys unlock nothing (the key stays valid).

## Key format (S5)
`capstop1.<b64url(payload bytes)>.<b64url(64-byte Ed25519 signature over exactly those bytes)>`, unpadded.
No JOSE header, no `alg`. Payload (JSON object):
`{"v":1,"kid","aud":"capstop","lic_id","plan":"pro"|"team"|"agency","features":[…],"max_instances":1..1024,"issued_at","expires_at","sub"}`.
`sub` is an opaque customer id, never an email. Times are RFC 3339 UTC.

Verification, in order, any failure → `invalid` with a reason:
1. shape (`capstop1.` + 2 segments, base64url, 64-byte signature, ≤ 16 KiB) → `malformed`
2. `kid` in the embedded map → `unknown_kid`
3. Ed25519 over the exact payload bytes (never re-serialised JSON) → `bad_signature`
4. `v == 1` → `bad_version`; `aud == "capstop"` → `wrong_aud`; required claims/types → `malformed`
5. `now < license_clock − 300 s` → `clock`; `issued_at > now + 300 s` → `future_issued_at`
6. `now >= expires_at` → `expired`; ≤ 14 days left → `expiring` (paid features stay on)
7. a verifier exception → `invalid` / `verifier_error` (one log line), never a crash.

The verification keys are a `kid → Ed25519 public key` map that is a **constant in core source**
(`capstop/license.py`). There is no env var, file or CLI flag that changes it. The release map holds
`release-1`, Abhiram's (vendor) release public key. Licenses can now be issued offline by Abhiram with the release-1 key; Stripe live mode and selling are still not enabled. The TEST kid `test-1` (a TEST public key with no private half in the repo; unit tests generate an ephemeral
Ed25519 keypair at runtime and inject its public key) is added only in the test image
(`--build-arg CAPSTOP_TEST_IMAGE=1` writes `capstop/_test_image.py`) or by unit-test injection.
`capstop license kids` lists the kid ids.

`license_clock` is the maximum UTC ever observed, persisted 0600 next to the ledger (`<dir>/license_clock`).
There is no phone-home and no grace period. Tests fake time with libfaketime (test image only).

## Outcomes
`status`: `none` | `valid` | `expiring` | `expired` | `invalid`.
`reason`: `null` (valid/expiring), `not_installed` (none), `expired`, or the invalid reasons above.
Anything other than `valid`/`expiring` runs the `free` plan and prints one stderr line:
`LICENSE status=<s> reason=<r>: paid features off; free features unaffected`.
**Licensing never touches spend enforcement**: proxy, reserve/settle and every 402 path ignore it.

`capstop license status` (exit 0) prints the `License` shape fields; neither it nor any route shows the
key, the signature, `sub`, `lic_id` or a public key.

## Dashboard API (summary; exact text in `dashboard-api.md` v3)
- `GET /api/license` → `License`; `POST /api/license` `{"license":"capstop1…"}` installs a key
  (16 KiB, 415, 409 `license_managed_by_env`, 400 `license_invalid` with `reason`, 10/min failed-POST limit
  → 429 `rate_limited`, `Cache-Control: no-store`). Installed keys are written atomically, 0600, to
  `CAPSTOP_LICENSE_FILE` or `<dir of db>/capstop.license`; only `event=license_installed status=… kid=…` is logged.
- `GET /api/teams`, `GET`/`PUT /api/teams/{id}` (`team_budgets`), 403 `license_required` when unlicensed.
- `PUT /api/teams/{id}` limits (C9.3): `cap_usd` finite ≥ 0 and ≤ `max_global_cap_usd` (else 400
  `cap_above_ceiling` scope `team`), ≤ 1,000 `agent_ids`, each ≤ 200 chars, no duplicates (else
  `invalid_request`), an agent in another team → 400 `agent_in_other_team`.
- `team_budget_exceeded` 402 on `/v1/*` when the team cap would be exceeded.

## Billing (vendor-only, `CAPSTOP_BILLING=on`; off by default; not under `/api/*`)
Code in `capstop/ee/billing.py`. With billing off the routes are 404 and no `CAPSTOP_STRIPE_*` value is read.
- Stripe API version pinned to `2026-10-28.endive`; the Checkout client sends `Stripe-Version`.
- `CAPSTOP_STRIPE_API_BASE` (default `https://api.stripe.com`; https or loopback only — test hook for a mock).
- Start refuses `sk_live_`, `rk_live_` or `pk_live_` keys (one line, value not echoed).
- `POST /billing/checkout` accepts only `{"plan":"pro"|"team"}`; the price id comes server-side from
  `CAPSTOP_STRIPE_PRICE_PRO` / `CAPSTOP_STRIPE_PRICE_TEAM` and is written to session
  `metadata.capstop_price_id`. Client `price_id`, `price`, `metadata` are ignored. Returns `{"url"}`.
- `POST /billing/webhook`: raw body ≤ 1 MiB (413). `Stripe-Signature: t=…,v1=…` checked manually on the raw
  bytes before parsing: HMAC-SHA256 of `"{t}.{body}"` with `CAPSTOP_STRIPE_WEBHOOK_SECRET`, constant-time,
  any matching `v1` accepted (rotation), `|now − t| ≤ 300 s`. Every failure: the same 400
  `{"error":{"type":"invalid_signature"}}`.
  - `checkout.session.completed`: plan only from allowlisted `metadata.capstop_price_id`.
    `invoice.paid`: plan from `lines.data[].pricing.price_details.price` through the same allowlist.
  - Missing / unallowlisted id → 200 `{"received":true,"license_id":null}` and one line
    `billing_no_license reason=missing_price_id|unallowlisted_price_id event_type=…`.
  - Other event types → 200 and ignored. `amount_*`, `metadata.plan`, customer data and URLs are ignored.
  - Dedupe: `billing_events` has `UNIQUE(event_id)` and `UNIQUE(object_id, event_type)`, inserted in the same
    transaction as the `licenses` row; a replay returns 200 with the same `license_id`.
  - Unknown plan → 400 `invalid_plan` (checkout).
- `GET /billing/license?session_id=` → the issued key, `Cache-Control: no-store`; `session_id` and the key are
  never logged or put in a URL / `Location`.
- The signing private key is read at runtime only from `CAPSTOP_LICENSE_SIGNING_KEY_FILE`; it is never in the
  repo or image.
