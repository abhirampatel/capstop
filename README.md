# Capstop

A dollar cap for each AI agent run.

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)

Capstop is a small local proxy. It sits between your agent and the model API. You give each agent run an id and a dollar cap. When the run reaches its cap, the next call gets HTTP 402 and is never sent to the provider.

Project site: https://capstop.pages.dev

This README is the whole user guide: what it is, how to install and run it, examples, and every setting.

## Pricing & Founding Pilot

| Plan | Price | What is included |
|---|---|---|
| Core | Free (Apache 2.0) | Local proxy for OpenAI, Anthropic, and Gemini; hard HTTP 402 caps before spend; run, agent, and monthly budgets; alerts; local dashboard; Docker and Postgres deploy. |
| Agency (Founding Pilot) | $49/month | Offline Ed25519 license key (`plan="agency"`) unlocking per-client monthly budgets, client tokens (`X-Client-Id` / `X-Client-Token` with optional `CAPSTOP_REQUIRE_CLIENT=1` strict mode), the `/ui` Clients tab, and formula-safe rebill CSV export, plus multi-instance Postgres, team budgets, and signed webhooks. |
| Done-for-You Kill-Switch Setup | $299 flat | 48-hour hands-on install in front of your n8n or LangGraph stack, provider API keys stay on your own server (passed through by Capstop, never stored or logged), hard 402 caps and alerts configured, and a 6-month license key. |

For the Founding Pilot or Done-for-You Setup, email [insighthaven1@gmail.com](mailto:insighthaven1@gmail.com).

## Status

- Early stage. Tested on Linux only. macOS and Windows are untested, and `run.sh` is bash.
- Capstop has not been run against the live OpenAI or Anthropic APIs. Gemini was verified live on 8 Dec 2026 with generateContent and streaming; thinking-token billing was not exercised. The tests and examples use a fake server.
- The OpenAI prices in `capstop/prices.json` were checked against OpenAI's pricing page on 2026-10-29. The Gemini rows were checked against Google's pricing page (Standard paid tier) on 2026-12-08, except gemini-2.5-pro and gemini-2.5-flash, which are unconfirmed. The Anthropic rows are still draft and have not been verified.
- Stripe billing exists only as test-mode code for the vendor. It is off by default and refuses live Stripe keys. Do not enable it.
- Paid features need a license key. The built-in verification key is `release-1`: licenses can now be issued offline by Abhiram (the vendor) with the release-1 key. Stripe live mode and selling are still not enabled. See [Paid features](#paid-features).

## Why

An agent loop or a retry storm can burn through an API budget before anyone notices. A monthly limit at the provider does not stop one runaway run early.

Capstop checks every call against its run's cap before forwarding it. A run that reaches its cap stops on the next call.

## Install

You need Linux, bash, and Python 3.11 or newer with `venv` (on Debian or Ubuntu: `apt install python3-venv`). The stack in [Running the stack](#running-the-stack) also needs Docker Engine with Compose v2. `make` targets need `make`; the scripts work without it.

```
git clone https://github.com/abhirampatel/capstop
cd capstop
```

`./run.sh` builds a `.venv` from `requirements.lock` (hash-checked), installs the project into it, and runs Capstop. Nothing is installed outside the repo folder. To only build the venv, run `./run.sh setup`.

## Quick start

### Try it without a key

```
./run.sh fake
```

This starts a fake model server on `127.0.0.1:9999` and Capstop on `127.0.0.1:8787` pointed at it. Leave it running. The first run takes a few seconds to build `.venv`. No real calls are made.

In a second terminal, in the same folder, run the example agent. It loops on `gpt-4o-mini` with a $0.005 cap on its run (`--cap` changes it). It needs the `openai` package. Most Linux systems block a plain `pip install`, so use a throwaway venv:

```
python3 -m venv /tmp/capstop-example
/tmp/capstop-example/bin/pip install openai
/tmp/capstop-example/bin/python3 examples/agent.py
```

Output. The numbers are computed from the fake server, which reports 1,000 prompt and 500 completion tokens per call ($0.00045 at the bundled prices):

```
run runaway-20261207-184554, cap $0.005
call   1  ok   spent $0.000450
call   2  ok   spent $0.000900
call   3  ok   spent $0.001350
call   4  ok   spent $0.001800
call   5  ok   spent $0.002250
call   6  ok   spent $0.002700
call   7  ok   spent $0.003150
call   8  ok   spent $0.003600
call   9  ok   spent $0.004050
call  10  ok   spent $0.004500
call  11  ok   spent $0.004950
call  12  STOPPED: run_budget_exceeded (spent $0.004950 of $0.005)
```

Call 12 would have gone over the cap, so Capstop refused it with HTTP 402 and the loop ended. Stop the demo with Ctrl-C in the first terminal.

### Use it with real OpenAI

Stop the demo first; both modes use port 8787. Then:

```
./run.sh
```

This forwards to `https://api.openai.com`. Keep your API key in your client, not in Capstop. Point the client at Capstop and name the run:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    default_headers={"X-Run-Id": "agent-run-1", "X-Run-Cap-USD": "0.50"},
)
```

## Running it

### One process, SQLite

`./run.sh` and `make run` do the same thing.

| Command | What it does |
|---|---|
| `./run.sh` or `./run.sh serve` | `capstop serve` on `127.0.0.1:8787`, forwarding to `$CAPSTOP_UPSTREAM` (default `https://api.openai.com`) |
| `./run.sh fake` or `make fake` | Fake upstream on port 9999 plus Capstop on 8787, no key needed |
| `./run.sh setup` | Only create or refresh `.venv` |

The ledger is `./data/capstop.db`, and the dashboard token is `./data/capstop.token`. Both are created with mode 0600 and are git-ignored. `CAPSTOP_DATA_DIR` changes the folder. Any arguments after the mode go to `capstop serve`, so use `./run.sh serve --port 8800`; `./run.sh --port 8800` is rejected as an unknown mode. Stop with Ctrl-C.

Check it is up:

```
$ curl -s http://127.0.0.1:8787/healthz
{"status":"ok"}
$ curl -s http://127.0.0.1:8787/readyz
{"status":"ready","ledger":"sqlite","version":"0.1.0"}
```

To remove everything it created: `rm -rf .venv data`.

If you run `capstop serve` yourself instead of `run.sh`, the database defaults to `capstop.db` in the current folder, and `--upstream` (or `CAPSTOP_UPSTREAM`) is required.

### Running the stack

Caddy, Capstop and Postgres in Docker Compose, all published on `127.0.0.1` only. `deploy/stack.sh up` and `make up` do the same thing.

```
deploy/stack.sh up      # build the images, start the stack, wait until healthy
deploy/stack.sh down    # stop and remove the containers, keep the data volumes
deploy/stack.sh clean   # down, and delete the volumes (Postgres data, certificates, Capstop data)
deploy/stack.sh ps | logs | config
```

`make down`, `make clean-stack` and `make ps` map to the same subcommands. The first `up` builds the images and can take a few minutes.

`up` needs a `POSTGRES_PASSWORD`. The script takes it from the environment or from `deploy/.env`. If neither has one, it generates a random one into `deploy/.env` (git-ignored, mode 600) and does not print it. When it creates that file it also writes `CAPSTOP_DOMAIN=localhost`, `CAPSTOP_TLS=internal` and `CAPSTOP_PUBLIC_ORIGIN=https://localhost`. If you supply `POSTGRES_PASSWORD` yourself and have no `deploy/.env`, set those three too, or the domain falls back to `capstop.example.com` and TLS to automatic certificates, which does not match a local run. `deploy/.env.example` lists every option.

If Docker needs root on your machine, set the docker command: `DOCKER="sudo -E docker" deploy/stack.sh up`.

Check it. `-k` skips the check on Caddy's local certificate, and `--resolve` avoids editing `/etc/hosts`:

```
$ curl -sk --resolve localhost:443:127.0.0.1 https://localhost/healthz
{"status":"ok"}
$ curl -sk --resolve localhost:443:127.0.0.1 https://localhost/readyz
{"status":"ready"}
```

On the stack, `/readyz` leaves out the ledger and version.

What the stack does:

- Caddy listens on `127.0.0.1:443` (HTTPS) and `127.0.0.1:80` (redirects to HTTPS). Capstop and Postgres have no host port.
- Caddy proxies only the host named in `CAPSTOP_DOMAIN`. Any other Host gets 421. `/metrics`, `/billing` and `/runs` return 404 through Caddy.
- The ledger is Postgres (`CAPSTOP_LEDGER=postgres`), so the HTTPS stack does not use SQLite.
- Capstop forwards to `CAPSTOP_UPSTREAM`, default `https://api.openai.com`. Set it in `deploy/.env` to change it.
- Containers run read-only as a non-root user with all capabilities dropped, and each has a memory limit (Postgres 1 GB, Capstop 512 MB, Caddy 128 MB).
- The dashboard token is generated into the Capstop data volume and is not printed. Read it with `docker compose -f deploy/docker-compose.yml --profile https exec capstop-https cat /data/capstop.token`.
- Point your client at `https://localhost/v1` (and trust or skip the local certificate).

`CAPSTOP_TLS` is the only TLS switch: `internal` for Caddy's own CA (local use), `auto`, `public` or `acme` for automatic public certificates. Public certificates need a real domain you control. This has not been tried, and `deploy/stack.sh` is meant for local use.

`deploy/docker-compose.yml` has other profiles (`default`, `postgres`, `multi`, `test`) for development and testing; `docker compose --profile <name> up` with no profile starts nothing. See the comments at the top of that file.

## Using it

Every call needs an `X-Run-Id` header. Other headers set caps:

| Header | Required | Meaning |
|---|---|---|
| `X-Run-Id` | Yes | Names the run. Without it: 400 `missing_run_id`, nothing forwarded. Cut to 200 characters. |
| `X-Run-Cap-USD` | No | The run's cap in US dollars. Default 1.00. Above `max_cap_usd` (default 10): 400 `cap_above_ceiling`. Not a number, negative or infinite: 400 `invalid_cap`. |
| `X-Agent-Id` | No | Groups runs under one agent. Cut to 200 characters. |
| `X-Agent-Cap-USD` | No | A cap for the agent across its runs. Same limits as the run cap. |

The cap is fixed on a run's first call; later values for the same run are ignored. Use a new run id for each agent run. Your provider key goes in the header your provider normally uses, and Capstop passes it on.

| Provider | Path | Streaming |
|---|---|---|
| OpenAI Chat Completions | `POST /v1/chat/completions` | yes |
| Anthropic Messages | `POST /v1/messages` | yes |
| Gemini | `POST /v1beta/models/<model>:generateContent` (also under `/v1/models/`) | `:streamGenerateContent` |

Other paths are not proxied. Streaming works for all three.

### Example

This runs against `./run.sh fake` with a placeholder key. All numbers come from the fake server, which always reports 1,000 prompt and 500 completion tokens, $0.00045 per call for gpt-4o-mini at the bundled prices.

```
curl -s http://127.0.0.1:8787/v1/chat/completions \
  -H 'Authorization: Bearer sk-PLACEHOLDER' -H 'Content-Type: application/json' \
  -H 'X-Run-Id: agent-run-1' -H 'X-Run-Cap-USD: 0.001' \
  -d '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}],"max_tokens":100}'
```

Calls 1 to 3 return 200:

```
{"id": "chatcmpl-fake", "created": 1796649324, "model": "gpt-4o-mini", "object": "chat.completion", "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}, "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello from the fake."}, "finish_reason": "stop"}]}
```

Each call's estimate fit under the cap, but actual usage was higher. The third call took the run past its cap, and its answer was still returned. Call 4 is refused and not forwarded:

```
HTTP 402
{"error": {"type": "run_budget_exceeded", "scope": "run", "run_id": "agent-run-1", "spent_usd": 0.00135, "cap_usd": 0.001}}
```

See what a run spent:

```
$ curl -s http://127.0.0.1:8787/runs/agent-run-1
{"run_id": "agent-run-1", "spent_usd": 0.00135, "cap_usd": 0.001, "calls": 3, "over_cap": true}
```

`.venv/bin/capstop runs --db data/capstop.db` lists every run, and `capstop runs <id> --db data/capstop.db` shows one. `GET /runs/<id>` needs no token, so do not expose the port.

An Anthropic call looks the same with the Anthropic headers (the fake answers any key):

```
curl -s http://127.0.0.1:8787/v1/messages \
  -H 'x-api-key: sk-ant-PLACEHOLDER' -H 'anthropic-version: 2023-06-01' -H 'Content-Type: application/json' \
  -H 'X-Run-Id: ant-1' -H 'X-Run-Cap-USD: 0.005' \
  -d '{"model":"claude-haiku-4-5","max_tokens":500,"messages":[{"role":"user","content":"hi"}]}'
```

With the fake, the first call is 200 and the second returns 402 `run_budget_exceeded` (spent $0.0035 of $0.005).

### Responses

Capstop's own errors are JSON: `{"error": {"type": ...}}`.

| Status | `error.type` | When |
|---|---|---|
| 402 | `run_budget_exceeded` | The run is over its cap, or this call's worst case would take it over (`scope` is `run`) |
| 402 | `agent_budget_exceeded` | Same for the agent cap (`scope` is `agent`) |
| 402 | `month_budget_exceeded` | The month cap would be passed (only when `month_cap_usd` is set) |
| 402 | `global_budget_exceeded` | Total spend across all runs would pass the global cap |
| 400 | `missing_run_id` | No `X-Run-Id` |
| 400 | `invalid_cap` | Bad `X-Run-Cap-USD` or `X-Agent-Cap-USD` |
| 400 | `cap_above_ceiling` | A header cap above `max_cap_usd` |
| 400 | `unpriced_model` | The model is not in the price file |
| 400 | `invalid_model` | The model name is not valid |
| 400 | `unsupported_part` | A message contains a part Capstop cannot price, such as a `file` part |
| 400 | `invalid_request` | The body is not a valid JSON request |
| 413 | `request_too_large` | The body is over 32 MiB |
| 415 | `unsupported_content_encoding` | The body uses an encoding other than identity, gzip or deflate |
| 421 | `misdirected_request` | The Host header is not one Capstop accepts |
| 502 | `upstream_unavailable` | The provider could not be reached |
| 503 | `ledger_unavailable` | The ledger could not record the call. Nothing was forwarded. |
| 503 | `license_instance_limit` | More instances than the license allows are running on one ledger |

Errors from the provider are passed through unchanged and are not charged.

### Dashboard

`http://127.0.0.1:8787/ui` shows runs, agents, month spend, budgets and alerts. It reads the JSON API under `/api/*`, which needs the dashboard token (`Authorization: Bearer <token>` or `X-Capstop-Token`). On a loopback bind the page gets the token from Capstop itself. With `--allow-remote`, behind a public origin, or with `CAPSTOP_DASHBOARD_TOKEN` set, you paste the token into the page instead. The token file is `capstop.token` next to the database; `--rotate-token` makes a new one. The route list is in [docs/dashboard-api.md](docs/dashboard-api.md).

Alerts fire at 50, 80 and 100 percent of a cap. An alert webhook URL can be set in the dashboard or under `alerts` in the config file.

## How it works

- Before forwarding, Capstop estimates the worst-case cost: prompt size plus `max_completion_tokens`, `max_tokens` or 4096 output tokens, priced from the price file. If spent plus the estimate would pass a cap, it returns 402.
- It forwards that output limit to the provider, so the reply cannot be longer than the estimate allows.
- After the reply, it records the actual cost from the provider's usage numbers. If that puts the run over its cap, the reply is still returned and later calls get 402.
- On a stream, it cuts the stream if the running output estimate would pass the cap.
- A reset or timeout after the request was sent is charged at the worst case. A failure before sending costs $0.
- A model missing from the price file is refused.
- Spend is kept in the ledger (SQLite or Postgres), so it survives restarts. If the ledger cannot record a call, Capstop forwards nothing.
- A reservation that is never settled (for example after a crash) expires after `CAPSTOP_RESERVATION_TTL_S` and is charged at its estimate.

## Configuration

Order of precedence: command-line flag, then `CAPSTOP_*` environment variable, then the `--config FILE` JSON file, then the default. In the file, use the lower-case name from the "Config key" column. An empty environment variable counts as unset. A bad value exits before listening with one line naming the variable.

`capstop config` prints the effective settings with secrets redacted. The defaults below come from `capstop/config.py`.

### Server and limits

| Env var | Flag | Config key | Default | Notes |
|---|---|---|---|---|
| `CAPSTOP_UPSTREAM` | `--upstream` | `upstream` | none | Required for `capstop serve`. `run.sh` and the Docker image default it to `https://api.openai.com`. Must be https, or http on loopback; a non-loopback http value is accepted only from the environment or the file. |
| `CAPSTOP_ANTHROPIC_UPSTREAM` | `--anthropic-upstream` | `anthropic_upstream` | `https://api.anthropic.com` | Same rule |
| `CAPSTOP_GEMINI_UPSTREAM` | `--gemini-upstream` | `gemini_upstream` | `https://generativelanguage.googleapis.com` | Same rule |
| `CAPSTOP_HOST` | `--host` | `host` | `127.0.0.1` | A non-loopback host also needs `--allow-remote` |
| `CAPSTOP_PORT` | `--port` | `port` | `8787` | |
| `CAPSTOP_ALLOW_REMOTE` | `--allow-remote` | `allow_remote` | off | Needed to bind a non-loopback host |
| `CAPSTOP_DB` | `--db` | `db` | `capstop.db` | SQLite file. `run.sh` uses `./data/capstop.db`. The token and license files default to the same folder. |
| `CAPSTOP_PRICES` | `--prices` | `prices` | bundled `capstop/prices.json` | |
| `CAPSTOP_DEFAULT_RUN_CAP_USD` | `--default-cap-usd` | `default_cap_usd` | `1.0` | Cap for a run that sends no `X-Run-Cap-USD` |
| `CAPSTOP_DEFAULT_MAX_TOKENS` | `--default-max-tokens` | `default_max_tokens` | `4096` | Output tokens assumed when the request sets none |
| `CAPSTOP_MAX_CAP_USD` | `--max-cap-usd` | `max_cap_usd` | `10.0` | Highest cap a header can ask for |
| `CAPSTOP_GLOBAL_CAP_USD` | `--global-cap-usd` | `global_cap_usd` | `100.0` | Total across all runs |
| `CAPSTOP_MAX_GLOBAL_CAP_USD` | `--max-global-cap-usd` | `max_global_cap_usd` | `1000.0` | Highest value the dashboard can set for the global, month or agent caps |
| `CAPSTOP_MONTH_CAP_USD` | `--month-cap-usd` | `month_cap_usd` | unset | Monthly cap; off when unset |
| `CAPSTOP_TIMEZONE` | `--timezone` | `timezone` | `Asia/Calcutta` | Decides where a month starts and ends. Set your own. |
| `CAPSTOP_TOKEN_FILE` | `--token-file` | `token_file` | `capstop.token` next to the database | Dashboard token file |
| `CAPSTOP_DASHBOARD_TOKEN` | | `dashboard_token` | unset | Use this token instead of a file. At least 16 bytes. Never embedded in the page. |

`--rotate-token` (flag only) replaces the token file at start. `--config FILE` is also accepted by `capstop runs`, `config`, `license`, `db` and `fake`.

### Timeouts and reservations

| Env var | Config key | Default | Notes |
|---|---|---|---|
| `CAPSTOP_UPSTREAM_CONNECT_TIMEOUT_S` | `upstream_connect_timeout_s` | `10` | |
| `CAPSTOP_UPSTREAM_READ_TIMEOUT_S` | `upstream_read_timeout_s` | `600` | Non-streamed calls |
| `CAPSTOP_UPSTREAM_STREAM_TIMEOUT_S` | `upstream_stream_timeout_s` | same as the read timeout | Streamed calls, between chunks |
| `CAPSTOP_RESERVATION_TTL_S` | `reservation_ttl_s` | `900` | Must be greater than the connect timeout plus the longer read timeout, or Capstop will not start |

There is no total timeout. A timeout after connecting charges the worst-case estimate.

### Ledger, logs and probes

| Env var | Config key | Default | Notes |
|---|---|---|---|
| `CAPSTOP_LEDGER` | `ledger` | `sqlite` | `sqlite` or `postgres` |
| `CAPSTOP_DATABASE_URL` | `database_url` | unset | Postgres DSN, required when the ledger is `postgres`. Use `sslmode=require` for a remote server. See [docs/ledger-postgres.md](docs/ledger-postgres.md). |
| `CAPSTOP_LOG_FORMAT` | `log_format` | `text` | `text` or `json` |
| `CAPSTOP_METRICS` | `metrics` | `off` | `on` serves `GET /metrics` in Prometheus format; it needs the dashboard token |
| `CAPSTOP_PUBLIC_ORIGIN` | `public_origin` | unset | `scheme://host[:port]` that browsers use to reach Capstop behind a proxy |
| `CAPSTOP_TRUSTED_PROXY` | `trusted_proxy` | unset | One proxy address (`/32` or `/128`). `X-Forwarded-*` is never trusted. |
| `CAPSTOP_INSTANCE_ID` | `instance_id` | hostname, pid and random suffix | Shows in JSON logs |
| `CAPSTOP_INSTANCE_TTL_S` | `instance_ttl_s` | `45` | Instance liveness window; at least 30 |

`GET /healthz` reports that the process is alive. `GET /readyz` also checks the ledger, the price file, the schema and the license instance limit, and returns 503 with a `reason` when one fails. Neither needs a token. Logs go to stderr. Request and response bodies, provider keys and the dashboard token are not logged.

### Paid-feature and vendor settings

| Env var | Config key | Default | Notes |
|---|---|---|---|
| `CAPSTOP_LICENSE` | `license` | unset | License key. Wins over the file. |
| `CAPSTOP_LICENSE_FILE` | `license_file` | `capstop.license` next to the database | |
| `CAPSTOP_SIGNED_WEBHOOK_URL` | `signed_webhook_url` | unset | Signed alert webhooks. Needs a license. |
| `CAPSTOP_SIGNED_WEBHOOK_SECRET` | `signed_webhook_secret` | unset | At least 16 bytes |
| `CAPSTOP_REQUIRE_CLIENT` | | unset | Set to `1` or `true` to require `X-Client-Id` or `X-Client-Token` on `/v1/*` requests (Agency tier) |
| `CAPSTOP_BILLING` | `billing` | `off` | Vendor test-mode billing. Leave it off. It also needs `capstop/ee/` and the `CAPSTOP_STRIPE_*` settings in [docs/ops.md](docs/ops.md). |

### Scripts

| Variable | Read by | Default | Use |
|---|---|---|---|
| `CAPSTOP_DATA_DIR` | `run.sh` | `./data` | Folder for the database and token |
| `CAPSTOP_VENV` | `run.sh` | `.venv` in the repo folder | Virtual environment path |
| `CAPSTOP_FAKE_PORT` | `run.sh fake` | `9999` | Fake server port |
| `PYTHON` | `run.sh` | `python3` | Python used to create the venv |
| `DOCKER` | `deploy/stack.sh` | `docker` | Docker command, for example `sudo -E docker` |
| `POSTGRES_PASSWORD` | `deploy/stack.sh`, compose | generated into `deploy/.env` | Required, no default in compose |
| `POSTGRES_USER`, `POSTGRES_DB` | compose | `capstop` | |
| `CAPSTOP_DOMAIN` | compose, Caddy | `capstop.example.com` (`localhost` in a generated `deploy/.env`) | The only Host Caddy proxies |
| `CAPSTOP_TLS` | compose, Caddy | unset, meaning automatic certificates (`internal` in a generated `deploy/.env`) | `internal`, `auto`, `public` or `acme` |

`run.sh` does not read `.env.example`; export the variables yourself. Your provider key is not read by Capstop: your client sends it with each call.

### Prices

`capstop/prices.json` has USD per 1M tokens, per model. OpenAI: gpt-4o, gpt-4o-mini, gpt-4.1, gpt-4.1-mini, gpt-4.1-nano, gpt-5, gpt-5-mini and gpt-5-nano. The file's `_status` field says these were verified on 2026-10-29 against https://platform.openai.com/docs/pricing (Standard tier, text tokens). The file also holds Anthropic and Gemini rows. The Gemini rows were checked on 2026-12-08 against https://ai.google.dev/gemini-api/docs/pricing (Standard paid tier) and carry `price_verified: true`, except gemini-2.5-pro and gemini-2.5-flash, which are unconfirmed (`price_verified: false`). The Anthropic rows are draft, last checked 2026-11-10, and have not been verified. All input is charged at the full input rate, so cached input is overestimated. Reasoning tokens are not priced separately. Prices change: edit the file or pass `--prices`.

## Paid features

The core is Apache-2.0. A few features are gated by a license key: more than one Capstop instance on a shared Postgres ledger, team budgets, signed webhooks, and Agency tier per-client budgets + rebill CSV export (`plan="agency"`, features `client_budgets` and `rebill_export`). Their code is in `capstop/ee/` under its own license, in `capstop/ee/LICENSE`. Everything else, including every budget check, works without a key.

The key check is implemented (`capstop license status` shows the result), and the built-in release key id is `release-1`. Licenses can now be issued offline by Abhiram (the vendor) with the release-1 key; Stripe live mode and selling are still not enabled. Without a key, a second instance on the same ledger stays not ready. Details are in [docs/license.md](docs/license.md).

### Agency tier (per-client budgets & rebill CSV)

With an offline Ed25519 Agency license (`plan="agency"`, features `client_budgets` and `rebill_export`), manage clients from the `/ui` Clients tab, `/api/clients*`, or the CLI:

```bash
capstop clients set acme --cap-usd 50 --name "Acme Corp" --require-token
capstop clients token acme --rotate
capstop clients list --period 2026-12
capstop clients export acme --period 2026-12 --out acme-2026-12.csv
```

Send `X-Client-Id` or `X-Client-Token` on `/v1/*` requests; both headers are stripped before forwarding upstream. Set `CAPSTOP_REQUIRE_CLIENT=1` to reject `/v1/*` calls that omit a client header. Exports write formula-safe RFC 4180 CSVs.

## Limitations

- Early stage. Linux only; the stack and scripts have been run on Linux only.
- Not run against the live OpenAI or Anthropic APIs, and not checked against a real invoice. Gemini was verified live on 8 Dec 2026 with generateContent and streaming; thinking-token billing was not exercised. The gemini-2.5-pro and gemini-2.5-flash prices are unconfirmed.
- The prompt estimate counts one token per UTF-8 byte, with no tokenizer. It can be off on unusual prompts. A run can end above its cap by what calls in flight under-estimated.
- A stream cut at the cap is charged the local estimate and can end one chunk over the cap.
- A mid-stream reset looks like a normal end to the client: no error event and no `[DONE]`.
- A hung call holds the client for up to the read timeout (600 s by default) unless you lower it.
- One Capstop process per database unless a license allows more.
- Each new run id gets a fresh cap. Only the agent, month and global caps limit a caller that rotates run ids.
- Image and audio parts count as 4,000 tokens each. `file` parts are refused.
- `/v1/*` and `GET /runs/<id>` have no caller authentication.
- Dependencies are hash-pinned in `requirements.lock` only.

## Development

Tests are in `tests/` (`pip install -e '.[test]'` in a venv, then `pytest`). `deploy/ci-local.sh` runs lint, a lockfile check, the tests and a local image build; it needs Docker. To regenerate the lock file:

```
uv pip compile requirements.in --universal --python-version 3.11 --generate-hashes -o requirements.lock
```

## Security

Your API key goes only to OpenAI. It's never stored or logged. (If you set `CAPSTOP_UPSTREAM`, it goes to that address instead. The same holds for the Anthropic and Gemini upstream settings.)

Capstop does not authenticate callers of `/v1/*`. Anyone who can reach the port can spend against your key, so keep it on `127.0.0.1`. Capstop rejects requests whose Host header is not loopback or the bind host, and refuses a non-loopback bind without `--allow-remote`. See [SECURITY.md](SECURITY.md) for the threat model and how to report a vulnerability.

## Repository layout

| Path | What it is |
|---|---|
| `run.sh`, `Makefile` | Setup and run scripts |
| `capstop/` | The proxy (`cli.py`, `proxy.py`, `ledger.py`, `fake.py`, `prices.json`); `capstop/ee/` is the paid code |
| `deploy/` | Compose file, Caddyfile, Dockerfiles and `stack.sh` |
| `examples/agent.py` | Runaway-agent demo for `./run.sh fake` |
| `docs/` | Dashboard API, Postgres ledger, license and operations reference |
| `tests/` | Test suite |
| `USER-GUIDE.md`, `SECURITY.md` | Short task guide, security policy |

## License

Apache-2.0 for everything outside `capstop/ee/`. See [LICENSE](LICENSE). `capstop/ee/` is under the license in `capstop/ee/LICENSE`.
