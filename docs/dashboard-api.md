# Capstop dashboard JSON API

**Version: v3, 17 Nov 2026.** Contract for Design, Frontend and Backend. v2.1 below is unchanged; v3 adds the license and teams routes, copied exactly from the frozen API contract in the last section of this file.

## Changelog

**v3 (17 Nov 2026):** adds `GET /api/teams`, `GET`/`PUT /api/teams/{id}` and `GET`/`POST /api/license` exactly as frozen (section copied verbatim at the end). No earlier field changed. Billing is not under `/api/*`. A shared `CAPSTOP_DASHBOARD_TOKEN` is never embedded in `/ui`; more than 10 bad-token requests/s from one peer get 429 `rate_limited` (C5).

**v2.1 (10 Nov 2026):** QA gap clarifications, no new product scope.
- **H7 ceilings:** header caps (`X-Run-Cap-USD`, `X-Agent-Cap-USD`) and `default_run_cap_usd` are ≤ `max_cap_usd` (10). Dashboard PUT of `global_cap_usd`, `month_cap_usd`, and agent `cap_usd` is ≤ `max_global_cap_usd` (1000). Both paths return 400 `cap_above_ceiling` (replaces the earlier `cap_above_max` on the header path, same status).
- **`reserved_usd`:** read-only on `Run`, `Agent`, and `Month`. `GET /runs/{id}` does not gain this field.
- **`--allow-remote` `/ui`:** the shell is served without a token and never embeds it; the user pastes the token (memory or `sessionStorage`). This matches SPEC H1; it is not a deviation.
- **Ceiling sources:** CLI `--max-cap-usd` / `--max-global-cap-usd`, the same `--config` keys, or env `CAPSTOP_MAX_CAP_USD` / `CAPSTOP_MAX_GLOBAL_CAP_USD`.
- **Webhooks:** a config-file `alerts.webhook_url` is H3-validated at start (invalid → non-zero exit before listen).
- **Access log** is stderr; no separate file is required.
- **Gemini SSE:** both LF and CRLF event framing must work. Logging may use `key=REDACTED`; the secret must not appear. Forwarded JSON bodies are compared as parsed JSON, not raw bytes.

**v2 (10 Nov 2026):** added loopback-only Host/Origin by default (bind host only with `--allow-remote`); H1 three-part embed as a `<meta>` tag; H8 token-file path and checks; PUT `cap_above_ceiling`; `Status` fields for ceilings and global spend; list `cursor` / `next_cursor`; H9 headers and JSON `Content-Type` (415); full H3 webhook rules; per-provider allowlists, `?key=` conversion, `invalid_model`. Out of scope: run call logs, delete-agent, alert dismiss.

Same process as the proxy, default `http://127.0.0.1:8787`. All amounts are USD floats to 9 decimal places, same as `GET /runs/{id}`. Write bodies are JSON. No CORS. The UI is same-origin. No user accounts, no cookies.

`GET /runs/{id}` is unchanged (shape: `run_id`, `spent_usd`, `cap_usd`, `calls`, `over_cap`), takes no token, and must not gain fields. `/api/runs/{id}` is the richer `Run` object.

## Host, Origin and modes

Two modes, fixed at start:

- **Loopback (default).** Bind is loopback. Accepted `Host` values are `127.0.0.1`, `localhost`, `[::1]` (with the listen port). Allowed CSRF Origins are exactly `http://127.0.0.1:<port>`, `http://localhost:<port>`, `http://[::1]:<port>`.
- **Remote (`--allow-remote`).** Required for any non-loopback bind. The configured bind host is added to the accepted `Host` set and the Origin set as `http://<bind-host>:<port>`, except `0.0.0.0`, `::` or `*`, which are never added (with a wildcard bind only loopback Hosts and Origins work; bind a specific address to use the dashboard remotely). The token is never embedded, it is required on every `/api/*` request, and at start stderr prints exactly:
  `WARNING: bound off-loopback; the dashboard token will not be embedded; /runs and /ui are reachable on this address`

Both sets are built at start from config. They are never derived from the request. They are never wildcards, subnets or `null`. Scheme must match the server (an `https://` Origin against an http server fails). Hostnames are compared exactly (lowercase); `127.0.0.1.evil.example` fails.

- A `Host` outside the set returns **421** `misdirected_request`. This applies to `/ui`, `/api/*`, `/runs/*` and `/v1/*`.
- A mutating request (PUT/POST/PATCH/DELETE) whose `Origin` is outside the set returns **403** `forbidden`. If `Origin` is absent, the origin of `Referer` is checked instead. If both are absent, or `Origin: null`, it returns 403. GET/HEAD do not need Origin.

## Token

The token is 32 random bytes from `secrets`, as text. It is the **Capstop dashboard token, never a provider key**. Provider keys go only on `/v1/*` and are never compared with it.

- **Accepted on `/api/*`:** only from the request headers `Authorization: Bearer <token>` or `X-Capstop-Token: <token>` (both are kept per the SPEC, for scripts). It is never accepted from a query string, path, body or cookie. The comparison is constant-time.
- **What the UI sends:** the `/ui` client sends only `Authorization: Bearer <token>`, in both modes.
- **Every `/api/*` request needs it, including GET.** A missing or wrong token returns **403** `{"error":{"type":"forbidden"}}`. The body is byte-identical to a CSRF failure, with no extra fields, and the request changes nothing.
- **Embed rule (H1).** `GET /ui` embeds the token only when all three are true:
  1. `--allow-remote` is not set.
  2. The peer IP is in `127.0.0.0/8` or is `::1`.
  3. `Host` is exactly `127.0.0.1`, `localhost` or `[::1]`, with the port.
  It is embedded as `<meta name="capstop-token" content="…">` and read by the same-origin script, since CSP blocks inline script. Under `--allow-remote` (or if any of the three fails), `/ui` serves the same static shell with **no** token in the HTML or JS (grep of the served body finds 0 matches for the token). The UI shows the paste-token state and the remote warning banner when remote. The user pastes the token; the pasted value is kept in memory or `sessionStorage`, never in `localStorage`.
- **`/ui` content.** Apart from the optional loopback embed above, `/ui` gets no server-injected values. Mode, ceilings and global figures come from `GET /api/status`. `GET /ui` itself needs no token in either mode; the page carries no data and every `/api/*` call needs the token. The token never appears in a URL, `Location`, cookie, log line (other than the single start line), webhook body or any `/api/*` JSON. Responses never set `Set-Cookie`.
- **Token file (H8).** The path is `--token-file`. If that is not set, it is `<dirname(--db)>/capstop.token` when `--db` is given, otherwise `$XDG_STATE_HOME/capstop/capstop.token` (default `~/.local/state/capstop/`). It is never inside the package or source tree, and `capstop.token` is in `.gitignore`.
  - **No file:** it is created atomically (`O_CREAT|O_EXCL`, mode 0600, umask 077), and the token is printed once on stderr.
  - **Safe file:** an existing file that is a regular file, owned by the process uid, with mode `& 0o077 == 0`, is reused, so the token stays the same across restarts. `--rotate-token` replaces it atomically (temp file in the same directory, then `os.replace`, 0600).
  - **Unsafe file:** the file is checked with `lstat`. A symlink, a file that isn't regular, a wrong owner, a group- or world-accessible mode, or a world-writable parent directory without the sticky bit makes the process exit non-zero before listening, with one stderr line `capstop: error: unsafe token file <path>: <symlink|not a regular file|wrong owner|mode 0NNN, need 0600|unsafe directory>`. The file and any symlink target are left unchanged and are not chmodded.

## Response headers (H9)

Sent on `/ui` and on every `/api/*` response, including errors:

```
Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'
X-Frame-Options: DENY
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
Cache-Control: no-store
```

No `Access-Control-*` header is sent on any response. `OPTIONS /api/*` returns 405.

## Request pipeline for `/api/*`

1. Host → 421.
2. Token → 403.
3. Origin/Referer (writes only) → 403.
4. `Content-Type` on writes must be `application/json` (parameters are ignored) → otherwise **415** `unsupported_media_type`.
5. Body/query → 400.

A write that fails at any step changes nothing.

## Routes

| Method | Path | Response / body |
|---|---|---|
| GET | `/api/status` | `Status` |
| GET | `/api/runs?agent_id=&limit=&cursor=` | `{"runs":[Run,…],"next_cursor":string\|null}` |
| GET | `/api/runs/{id}` | `Run` or 404 `run_not_found` |
| GET | `/api/agents?limit=&cursor=` | `{"agents":[Agent,…],"next_cursor":string\|null}` |
| GET | `/api/agents/{id}` | `Agent` or 404 `agent_not_found` |
| GET | `/api/month?period=YYYY-MM` | `Month` (default: current period in the configured timezone) |
| GET | `/api/budgets` | `Budgets` |
| PUT | `/api/budgets` | body `BudgetsWrite` → `Budgets` |
| GET | `/api/alerts?limit=&cursor=` | `{"alerts":[Alert,…],"next_cursor":string\|null}` |
| GET | `/api/alerts/config` | `AlertConfig` |
| PUT | `/api/alerts/config` | body `AlertConfig` → `AlertConfig` |

`GET /api/alerts/config` exists so the UI can read the current settings.

**Out of scope:** run call logs, delete-agent, and alert dismiss/acknowledge. There are no routes or fields for them.

## Shapes

```
Status: {"host","port","timezone","providers":["openai","anthropic","gemini"],
         "allow_remote": bool, "max_cap_usd", "max_global_cap_usd",
         "global_spent_usd", "global_cap_usd"}
Run:    {"run_id","agent_id":null,"provider":"openai"|"anthropic"|"gemini",
         "spent_usd","reserved_usd","cap_usd","calls","over_cap","updated"}
Agent:  {"agent_id","spent_usd","reserved_usd","cap_usd","calls","over_cap","updated"}
Month:  {"period","timezone","spent_usd","reserved_usd","cap_usd":null,"over_cap","updated"}
Budgets:{"timezone","default_run_cap_usd","global_cap_usd",
         "month": Month, "agents":[Agent,…]}
BudgetsWrite: {"timezone"?,"default_run_cap_usd"?,"global_cap_usd"?,
               "month_cap_usd"? : null|number,
               "agents":[{"agent_id","cap_usd"}]?}
Alert:  {"scope","scope_id","period","threshold","spent_usd","cap_usd","fired_at"}
AlertConfig: {"webhook_url": null|string, "desktop": false}
```

- **`Status`:** all fields are real process state.
  - `max_cap_usd` and `max_global_cap_usd` are the operator ceilings in force (H7).
  - `global_spent_usd` is the process-wide ledger total, which does not reset by month. `global_cap_usd` is the current global cap.
  - `Status` never contains the token.
- **`Month`:** `month.cap_usd` is `null` when no monthly cap is set. `Month.updated` is `null` until the first reservation in that period.
- **`reserved_usd`:** read-only in-flight reservation in USD (9 decimals), on `Run`, `Agent`, and `Month` (including list items). It is `0` when nothing is in flight. At any committed snapshot, `spent_usd + reserved_usd` must not exceed `cap_usd` (or the configured month cap when `cap_usd` is not null). `GET /runs/{id}` does not include this field.
- **Timestamps:** `updated` and `fired_at` are ISO-8601 UTC with a `Z` suffix.

## Lists and pagination

`GET /api/runs`, `/api/agents` and `/api/alerts` use one scheme: `limit` plus an opaque cursor.

- **`limit`:** a positive int, default 100, max 1000. Anything else is 400 `invalid_request`.
- **Order:** the order is stable.
  - Runs: `updated` descending, then `run_id` descending.
  - Agents: `updated` descending, then `agent_id` descending.
  - Alerts: `fired_at` descending, then the internal row id descending.
- **Cursor:** `next_cursor` is an opaque string, or `null` on the last page. Pass it back as `cursor=` to get the rows strictly after the last row returned.
  - The cursor carries the `agent_id` filter. A `cursor` that is malformed, or that is used with a different `agent_id`, is 400 `invalid_request`.
  - `limit` may change between pages.
  - Rows updated between pages may repeat or move, so refresh from the first page.
- **Filters:** `GET /api/runs` has an optional `agent_id` filter. Runs without an agent have `agent_id: null`, and OpenAI runs have `provider: "openai"`.
- **`Budgets.agents`** is not a list endpoint. It returns every agent, unpaginated, in the same order as `/api/agents`.
- **`GET /api/month?period=YYYY-MM`:** if `period` is omitted, it means the current month in the configured timezone (`timezone` config key or `--timezone`, default `Asia/Calcutta`, and `UTC` is allowed). A period starts at 00:00:00 on the 1st in that timezone. An unknown or future period returns a `Month` with `spent_usd` 0, `over_cap` false, `updated` null, and the configured cap if there is one. A malformed period is 400 `invalid_request`.

## Writes

**`PUT /api/budgets`** is a partial update. Omitted fields are left unchanged, and the whole body is applied atomically: any error means nothing changes.

- **Agents:** an unknown `agent_id` is created with `spent_usd` 0, `calls` 0, `over_cap` false, and `updated` set to now. Agent cap changes apply from the next reservation.
- **Monthly cap:** `month_cap_usd: null` clears only the monthly cap, and the month scope then stops applying. It never touches global.
- **Timezone:** it must be a valid IANA name, otherwise 400 `invalid_timezone`. Changes apply from the next reservation and do not rewrite history.
- **Cap values:** every cap must be a finite number `>= 0`, otherwise 400 `invalid_cap`. `0` means no further spend, never unlimited.
- **Ceilings (H7):** these are operator-only, set through `--max-cap-usd` / `--max-global-cap-usd`, the same keys in `--config`, or env `CAPSTOP_MAX_CAP_USD` / `CAPSTOP_MAX_GLOBAL_CAP_USD` (flags override env, env overrides config), and take effect on restart.

| Field | Ceiling (default) |
|---|---|
| `X-Run-Cap-USD`, `X-Agent-Cap-USD`, `default_run_cap_usd` | `max_cap_usd` (10) |
| PUT `global_cap_usd`, `month_cap_usd`, agent `cap_usd` | `max_global_cap_usd` (1000) |

A value above its ceiling returns 400 `{"error":{"type":"cap_above_ceiling","scope":"run"|"global"|"month"|"agent","ceiling":"max_cap_usd"|"max_global_cap_usd","ceiling_usd":<number>,"agent_id"?}}`, and nothing changes. This type is used for both dashboard PUTs and the proxy headers (it replaces the earlier `cap_above_max` for that case, same 400 status). A value exactly at the ceiling is accepted. `max_cap_usd` and `max_global_cap_usd` are not `BudgetsWrite` fields. If they appear in a body they are ignored, and PUT can never change them.

**`PUT /api/alerts/config` (webhook SSRF, H3):** `desktop` is a boolean, default `false`. `webhook_url` is `null` or omitted, meaning off (the default), or a URL that passes all of these checks:

- **Scheme:** `https`, or `http` only when the host is the literal `127.0.0.1` or `[::1]`.
- **Rejected forms:** `file:` and every other scheme, userinfo (`a@host`), `http://localhost`, and non-decimal or shortened IPv4 such as `127.1`, `0x7f000001` or `2130706433`.
- **Address check:** the host is resolved once, and every address must pass. Blocked: loopback (other than the exact literal above), `0.0.0.0`/`::`, private `10/8`, `172.16/12` and `192.168/16`, link-local `169.254/16` and `fe80::/10` (including metadata `169.254.169.254`), CGNAT `100.64/10`, ULA `fc00::/7`, multicast, broadcast, and IPv4-mapped `::ffff:0:0/96` unless the embedded IPv4 would pass.

A failure is 400 `invalid_webhook_url`, and the config is unchanged. A webhook URL supplied in the config file (`alerts.webhook_url`) is checked with the same rules at start; an invalid URL is a non-zero exit before the process listens.

At fire time, Capstop resolves the host again, once, checks the addresses again, and connects to the pinned IP. TLS SNI and `Host` stay the name. The request uses `allow_redirects=False` (a 3xx is not followed), `trust_env=False` (`HTTP_PROXY` is ignored) and a 2 s timeout, and reads at most 2 KiB of the response, which is never logged or returned.

A fire-time failure skips the POST. The alert is still recorded as fired and is not retried.

The payload contains only the `Alert` fields. It never includes keys, prompts, the token or headers.

## Errors

Envelope: `{"error":{"type": "<name>", ...}}`.

| Status | `type` | When |
|---|---|---|
| 421 | `misdirected_request` | `Host` not in the accepted set |
| 403 | `forbidden` | Missing or wrong token, or a write failing the Origin/Referer check (same bytes either way) |
| 415 | `unsupported_media_type` | Write without `Content-Type: application/json` |
| 404 | `run_not_found` / `agent_not_found` | Unknown id on the matching GET |
| 400 | `invalid_request` | Malformed JSON, or a bad query (`period`, `limit`, `cursor`) |
| 400 | `invalid_timezone` | Unknown IANA timezone |
| 400 | `invalid_cap` | Cap not a finite number `>= 0` |
| 400 | `cap_above_ceiling` | Cap above `max_cap_usd` or `max_global_cap_usd`, including proxy headers (see Writes). Replaces the earlier `cap_above_max` for this case |
| 400 | `invalid_webhook_url` | Webhook URL fails the H3 rules |

Unknown `/api/*` paths are 404. Unsupported methods on a known path, including OPTIONS, are 405.

## Alerts (read model)

`scope` is `run`, `agent`, `month` or `global`. `threshold` is 50, 80 or 100. There is at most one row per `(scope, scope_id, period, threshold)`.

- `scope=month`: `scope_id` and `period` are both `YYYY-MM`.
- `scope=run`, `agent` or `global`: `scope_id` is the run id, the agent id, or `global`. `period` is the same value, because these scopes do not roll over by month.

## Provider proxy (not part of the UI contract)

Recorded here so the proxy matches the clients (`research/clients-base-url.md`) and H4–H6.

- **Upstreams (H6):** these come only from CLI or config: `--upstream`, `--anthropic-upstream`, `--gemini-upstream`. They must be https unless the host is loopback, otherwise the process does not start. The request `Host`, an absolute-URI request line, or any query or body value never changes the upstream. Outbound requests use `allow_redirects=False` and `trust_env=False`.
- **Header allowlists (H5):** there is one allowlist per path, and headers are never forwarded across providers. All `x-run-*`, `x-agent-*` and `x-capstop-*` headers are stripped.
  - OpenAI `/v1/chat/completions`: the OpenAI allowlist, which includes `authorization`. It never forwards `x-api-key` or `x-goog-api-key`.
  - Anthropic `/v1/messages` (`anthropic` 2.7.0 sends `Authorization: Bearer`): `authorization`, `x-api-key`, `anthropic-version`, `anthropic-beta`, `anthropic-workspace-id`, `content-type`, `accept`, `user-agent`.
  - Gemini `/v1/models/{model}:generateContent` and `:streamGenerateContent`, plus `/v1beta/` (`google-genai` 3.0.0 defaults to `/v1/`): `x-goog-api-key`, `content-type`, `accept`, `user-agent`. It never forwards `authorization` or `x-api-key`.
- **Gemini `?key=` (H4):** an inbound `?key=` becomes an `x-goog-api-key` header and is removed from the outbound URL. The only query forwarded to Gemini is `alt=sse`, and the response is SSE when it is present (both LF `\n\n` and CRLF `\r\n\r\n` event framing must work). The access log is stderr (no separate file); it never includes the raw query string or `Authorization`. The query params `key`, `api_key`, `token` and `secret` are redacted from every URL before it reaches a log or exception text. A placeholder such as `key=REDACTED` is allowed; the secret value must not appear. Forwarded JSON bodies are compared as parsed JSON, not raw bytes.
- **Gemini model (H6):** `{model}` must match `^[A-Za-z0-9._-]+$`. Anything else, such as `/`, `..`, `@`, `:`, `?`, `#`, `\` or a space, is 400 `invalid_model`, and nothing is sent upstream.
- **Logging:** no key, auth header, `anthropic-workspace-id` or `?key=` value is ever logged or stored.
- **Unknown models:** unknown model ids, including unpriced `-latest` aliases such as `gemini-flash-latest`, are 400 `unpriced_model`, with no alias guessing.
- **Header caps:** `X-Run-Cap-USD` and `X-Agent-Cap-USD` above `max_cap_usd` (10) return 400 `cap_above_ceiling` naming the scope and ceiling. Dashboard PUT of an agent cap remains bounded by `max_global_cap_usd` (1000).

## License and teams API contract (frozen)
**Frozen 10 Nov 2026.** This section extends v2, and v2's rules apply unchanged to every route below:
- the Host 421 / token 403 / Origin-Referer 403 / Content-Type 415 / body 400 pipeline;
- loopback-only Host and Origin by default, with `CAPSTOP_PUBLIC_ORIGIN` the only addition in container/public mode (S1);
- the shared dashboard token sent as `Authorization: Bearer` (C5), compared in constant time;
- the H9 headers including `Cache-Control: no-store`;
- the error envelope `{"error":{"type",…}}`;
- USD floats to 9 decimals and ISO-8601 UTC timestamps with `Z`;
- all-or-nothing writes.

**Paid gate:** every paid dashboard route answers a missing claim with **403** `{"error":{"type":"license_required","feature":"team_budgets"}}`, the same gate used elsewhere in this spec. 402 stays reserved for proxy budget refusals. Pipeline order: 421, then the token 403 (`forbidden`), then the license 403 (`license_required`), then Origin 403 on writes, then 415, then 413, then 400. Bodies of `forbidden` and `license_required` differ only by `type`/`feature`.

| Method | Path | Gate | Response / body |
|---|---|---|---|
| GET | `/api/teams?limit=&cursor=` | `team_budgets` | `{"teams":[Team,…],"next_cursor":string\|null}` |
| GET | `/api/teams/{id}` | `team_budgets` | `Team` or 404 `team_not_found` |
| PUT | `/api/teams/{id}` | `team_budgets` | body `TeamWrite` → 200 `Team` |
| GET | `/api/license` | none (free) | `License` |
| POST | `/api/license` | none (free) | body `LicenseWrite` → 200 `License` |

```
Team:  {"team_id", "agent_ids":[string,…], "cap_usd", "spent_usd",
        "period":"YYYY-MM", "month_spent_usd", "calls", "over_cap", "updated"}
TeamWrite: {"cap_usd"?: number, "agent_ids"?: [string,…]}
License: {"status":"none"|"valid"|"expiring"|"expired"|"invalid",
          "reason": null|"not_installed"|"expired"|"bad_signature"|"unknown_kid"|
                    "wrong_aud"|"bad_version"|"future_issued_at"|"clock"|
                    "malformed"|"verifier_error",
          "plan":"free"|"pro"|"team"|"agency", "features":[string,…], "kid":string|null,
          "expires_at":string|null, "days_left":int|null,
          "max_instances":int, "instances_in_use":int,
          "source":"env"|"file"|null}
LicenseWrite: {"license": "capstop1.…"}
```

**Teams.**
- `team_id` comes from the path: `^[A-Za-z0-9._-]{1,64}$`, otherwise 400 `invalid_request`. There is no separate display name; the mocks label teams by `team_id`.
- `spent_usd` is the enforced team-scope spend. Like the agent scope it never rolls over, and it is what `cap_usd` and `over_cap` compare against. `month_spent_usd` is the team's spend in the current `period` in the configured timezone, for display only.
- Order is `updated` desc, then `team_id` desc. `limit`/`cursor` follow the v2 rules.
- `PUT /api/teams/{id}` is a partial upsert, the same style as `BudgetsWrite` (there is no per-id agent PUT; agents are upserted through `PUT /api/budgets`, and this follows that create-on-unknown rule).
  - An unknown id is created. It needs `cap_usd`, otherwise 400 `invalid_request`. It starts at `spent_usd` 0, `calls` 0, `over_cap` false.
  - Omitted fields stay unchanged. `agent_ids` replaces the whole membership list.
  - Cap changes apply from the next reservation.
  - 200 returns the full `Team`. There is no DELETE.
- Validation errors are 400 with nothing changed:
  - `invalid_cap`: not a finite number ≥ 0. `0` means block all spend.
  - **`cap_above_ceiling`**: `{"error":{"type":"cap_above_ceiling","scope":"team","ceiling":"max_global_cap_usd","ceiling_usd":<number>,"team_id"}}`. The cap must be ≤ `max_global_cap_usd` (H7, operator-only, default 1000), and exactly at the ceiling is accepted. `max_*` fields in the body are ignored.
  - `invalid_request`: more than 1,000 `agent_ids`, an agent id over 200 characters, or a duplicate id in the list.
  - `agent_in_other_team`: `{"error":{"type":"agent_in_other_team","agent_id","team_id"}}`, because an agent belongs to at most one team (A11).
  - Unknown agent ids are accepted. They are created as agents on first proxy use, the same as `X-Agent-Id`.

**License (GET).**
- `features`, `kid` and `expires_at` describe the stored key whenever it parses, even if it is `expired`, so the UI can say what expired. For `none`, or for `invalid` with `malformed`/`bad_signature`, they are `[]`/`null`.
- The effective `plan` is `free` unless the status is `valid`/`expiring`. `days_left` is shown only for `valid`/`expiring`/`expired` (negative when expired).
- `max_instances` is the licensed cap, or `1` on free. `instances_in_use` counts live instances (S3), and is `1` on SQLite.
- `reason` is `null` for `valid`/`expiring` and `not_installed` for `none`.
- The response never includes the key, the signature, `sub`, `lic_id` or the public key.

**License (POST), for pasting a key in `/ui`.**
- Writes use the v2 rules: Host 421, token 403, loopback-only Origin/Referer CSRF 403 (or `CAPSTOP_PUBLIC_ORIGIN` in container mode), `Content-Type: application/json` or 415 `unsupported_media_type`, and a body ≤ **16 KiB** or 413 `payload_too_large`.
- The key is verified offline (S5) **before** anything is saved.
  - If the key is not `valid` or `expiring`, the response is 400 `{"error":{"type":"license_invalid","reason":<License.reason>}}`, where `reason` is `expired` or one of the invalid reasons. The stored license and the running plan are unchanged.
  - If the key is good, it is written atomically to `CAPSTOP_LICENSE_FILE`, or `<dirname(--db)>/capstop.license` when that is unset. The write uses a temp file in the same directory, `os.replace`, mode **0600** and umask 077, with the v2 token-file unsafe-file rules (no symlink, owner uid). It takes effect immediately, and the response is 200 `License` with `source:"file"`.
- When `CAPSTOP_LICENSE` (env) is set, it wins, so POST returns 409 `{"error":{"type":"license_managed_by_env"}}` and changes nothing.
- The key is never logged (only `event=license_installed status=… kid=…`), and it is never echoed in a response or error body, put in metrics, or returned by any route. There is no DELETE; the mocks have no remove control.
- Failed `POST /api/license` attempts (valid token, invalid or malformed body) are limited to 10/min per peer, then 429 `{"error":{"type":"rate_limited"}}` with the stored license unchanged. This counter is separate from the C5 token-failure limit and never affects `/v1/*`.

**Not in `/ui` or the dashboard API:** billing and checkout. `/billing/checkout`, `/billing/webhook` and `/billing/license` are vendor-only, off by default, and not under `/api/*`. `/ui` never calls or links them, and shows no price, Stripe or upgrade link. Dashboard routes for `signed_webhooks` or `multi_instance` are also absent; they appear only as rows in the `License` panel.

## Agency tier: Clients & Rebill CSV (`client_budgets`, `rebill_export`)

All `/api/clients*` routes sit under the same dashboard pipeline (Host 421, token 403, Origin/Referer CSRF 403 on writes, `Content-Type: application/json` 415 on writes, standard security headers). Unlicensed calls return `403 {"error":{"type":"license_required","feature":"client_budgets"|"rebill_export"}}`.

| Method | Path | Feature | Behavior |
|---|---|---|---|
| GET | `/api/clients?period=YYYY-MM&limit=&cursor=` | `client_budgets` | `{"clients":[Client,…],"period":"YYYY-MM","next_cursor":string\|null}` |
| GET | `/api/clients/{id}?period=YYYY-MM` | `client_budgets` | `Client` or `404 client_not_found` |
| PUT | `/api/clients/{id}` | `client_budgets` | Create/update `{"name"?:string,"cap_usd"?:number,"require_token"?:bool}` (cap ≤ `max_global_cap_usd`) |
| POST | `/api/clients/{id}/token` | `client_budgets` | Generate/rotate proxy token `{"client_id","token":"capstop_cli_…","created_at"}` (`Cache-Control: no-store`) |
| DELETE | `/api/clients/{id}/token` | `client_budgets` | Revoke proxy token (`204 No Content`) |
| GET | `/api/clients/{id}/export.csv?period=YYYY-MM` or `?from=YYYY-MM-DD&to=YYYY-MM-DD` | `rebill_export` | Formula-safe RFC 4180 UTF-8 CSV (`\r\n`, `Cache-Control: no-store`) |

Proxy routing headers on `/v1/*` (always stripped before forwarding upstream, never logged):
- `X-Client-Id`: `^[A-Za-z0-9._-]{1,64}$` (`400 invalid_client_id`, `400 unknown_client`, or `401 client_token_required` when `require_token: true`).
- `X-Client-Token`: `capstop_cli_…` (`401 invalid_client_token`, or `403 client_token_mismatch` when sent with a different `X-Client-Id`).
- Budget exceeded returns `402 {"error":{"type":"client_budget_exceeded","scope":"client","client_id","spent_usd","cap_usd"}}`.
