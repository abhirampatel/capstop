## Example: stop a runaway agent

`examples/agent.py` is an agent stuck in a loop. It keeps calling `gpt-4o-mini` through Capstop with a $0.005 cap on its run. Capstop refuses the call that would go over the cap with `402 run_budget_exceeded`, and the loop ends. It runs against the built-in fake upstream, so you don't need a real key and it costs nothing.

```bash
./run.sh setup
./run.sh fake &                    # fake upstream on :9999 + Capstop on :8787
pip install openai                 # the example's only dependency
python examples/agent.py           # options: --cap 0.01, --base-url http://127.0.0.1:8787/v1
```

Output (the fake reports 1000 input + 500 output tokens per call, so each call costs $0.00045):

```
run runaway-20261029-181902, cap $0.005
call   1  ok   spent $0.000450
call   2  ok   spent $0.000900
...
call  10  ok   spent $0.004500
call  11  ok   spent $0.004950
call  12  STOPPED: run_budget_exceeded (spent $0.004950 of $0.005)
```

Each run uses a new `X-Run-Id`, and the spend comes from `GET /runs/<id>`. You can also set `CAPSTOP_BASE_URL` and `CAPSTOP_CAP_USD`.
