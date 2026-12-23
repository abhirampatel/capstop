# Using Capstop

Capstop stops an agent run once it has spent a set amount. This is the short task guide. The [README](README.md) has the install steps, the stack, every setting and the limits. Capstop is early stage, tested on Linux only, and has not been run against the live provider APIs.

## Try it without a key

```
./run.sh fake
```

This starts a fake model server and Capstop on `http://127.0.0.1:8787`. Leave it running. No real calls are made and nothing is charged. In a second terminal, run the example agent (it needs `openai`, installed here in a throwaway venv):

```
python3 -m venv /tmp/capstop-example
/tmp/capstop-example/bin/pip install openai
/tmp/capstop-example/bin/python3 examples/agent.py
```

It loops until Capstop stops it at the $0.005 cap with `run_budget_exceeded`. The README shows the output. Stop the demo with Ctrl-C in the first terminal.

## Use it with OpenAI

1. Stop the demo if it is running (both use port 8787), then start Capstop:

   ```
   ./run.sh
   ```

2. In your agent, set the client's base URL to `http://127.0.0.1:8787/v1`. Keep using your own API key. Capstop passes it on and does not store it.
3. Send `X-Run-Id` on every call. Use a new id for each agent run.
4. Optionally send `X-Run-Cap-USD` to set that run's cap. Without it the cap is $1.00. The most a header can ask for is $10.

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    default_headers={"X-Run-Id": "nightly-42", "X-Run-Cap-USD": "0.50"},
)
```

Capstop also accepts Anthropic Messages (`/v1/messages`) and Gemini `generateContent` calls with the same headers. See the README for the paths.

## Handle the cap in your agent

When a run hits its cap, the next call gets HTTP 402 with `error.type` set to `run_budget_exceeded`. With the `openai` Python client this raises an `APIStatusError` with `status_code == 402`. Catch it and stop the run.

The call that crosses the cap still returns its answer. The refusal comes on the next call. A run's cap is set by its first call and cannot be raised later. To continue, start a new run id.

## See what a run spent

```
curl -s http://127.0.0.1:8787/runs/nightly-42
```

From the repo folder, `.venv/bin/capstop runs --db data/capstop.db` lists every run. The dashboard is at `http://127.0.0.1:8787/ui`.

## Change the defaults

Pass flags after the mode:

```
./run.sh serve --port 8800 --default-cap-usd 0.25 --global-cap-usd 20
```

The global cap ($100 by default) limits the total across all runs. Every flag and environment variable is in the README's Configuration section.

## Update prices

Prices are in `capstop/prices.json`, in USD per 1M tokens. The OpenAI rows were checked on 2026-10-29. The Anthropic and Gemini rows are draft. Edit the file if prices change, or pass your own with `--prices`. A model missing from the file is refused.

## Keep the database private

With `./run.sh`, spend is kept in `data/capstop.db`. Capstop makes the file private to you (0600) each time it starts.
