# Open Python Strategies

QuantDinger preserves its sandboxed **Strategy API V2** runtime for ordinary strategies while providing an administrator-enabled **Open Python** runtime mode (`runtime_mode = "open_python"`) for trusted strategies.

Open Python runs in a child process supervised by `trading-worker`. Only run reviewed code and dependencies. This process has no sandbox and can access files and networks available to its OS account. Only orders submitted through the platform SDK pass through QuantDinger’s trading controls.

---

## 1. Enable in Admin Settings (No Manual `.env` Editing Required)

Open Python strategies are **disabled by default** and require both:

1. **Enable in Admin Settings**:
   - **Web UI**: **Settings → Strategy Runtime → Open Python Strategies (Admin Only)** (`OPEN_PYTHON_STRATEGIES_ENABLED = True`), click **Save** (takes effect immediately via hot reload; optional path restrictions `OPEN_PYTHON_PROJECTS_ROOT`, `OPEN_PYTHON_DATA_ROOT`, `OPEN_PYTHON_ALLOWED_PYTHON_ROOTS` are under the Advanced tab).
   - **Admin API**:
     ```bash
     curl -X POST http://localhost:8888/api/settings/save \
       -H "Authorization: Bearer $ADMIN_JWT" \
       -H "Content-Type: application/json" \
       -d '{
         "strategy_runtime": {
           "OPEN_PYTHON_STRATEGIES_ENABLED": "True"
         }
       }'
     ```
2. **Active administrator authorization**: only an active `admin` user (via human Admin JWT or an Admin-owned Agent Token) can compile, save, deploy, or run an Open Python strategy. Authorization is re-checked in PostgreSQL on every save, start, and execution.

> `.env` variables remain supported as optional deployment defaults, but administrators can toggle and manage everything directly in Settings.

### Security & Isolation Boundaries

- Child processes receive a **sanitized environment** (`PATH`, `HOME`, `LANG`, `TZ`, proxy/TLS settings only) — never `DATABASE_URL`, `SECRET_KEY`, `CREDENTIAL_ENCRYPTION_KEY`, Redis passwords, or broker API keys.
- All platform interactions go over a per-run **loopback HTTP JSON-RPC bridge** (`127.0.0.1:<ephemeral_port>`) authenticated with a 256-bit random Bearer token and bound strictly to that strategy's `(user_id, strategy_id, strategy_run_id, runtime_fencing_token)`.
- External project directories are confined to `OPEN_PYTHON_PROJECTS_ROOT` (symlink & path-traversal protected).
- Stopping a strategy signals graceful exit (`ctx.is_stopping()`, `SIGTERM`, then `SIGKILL`) and **never implicitly closes positions** unless the operator explicitly invokes stop-and-close (`close_positions=true`).
- New deployments default to `executionMode="signal"` (signals only, no broker execution) and start `stopped`.

---

## 2. AI Agent & Coding Assistant Quick Integration Guide

Start with the [AI migration guide and offline example](../llm-guides/strategy-migration.md). The Agent Gateway examples require an active administrator’s Agent Token with the stated scopes. Use distinct idempotency keys per operation. Steps 3–5 change platform state. Run only explicitly authorized steps.

### Step 1: Check Feature Flag or Enable in Settings (Admin JWT)

```http
GET /api/settings/public-config
Authorization: Bearer <USER_OR_ADMIN_JWT>
```
Look for `"open_python_strategies_enabled": true`. If false, enable via `POST /api/settings/save` with `{"strategy_runtime": {"OPEN_PYTHON_STRATEGIES_ENABLED": "True"}}`.

### Step 2: Validate / Compile Open Python Source

- **Agent Gateway (`SCOPE_W`)**:
  ```bash
  curl -X POST http://localhost:8888/api/agent/v1/strategy-sources/compile \
    -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -H "Idempotency-Key: compile-open-py-1" \
    -d '{
      "runtimeMode": "open_python",
      "code": "# @param order_usd float 25.0 Order amount USD\nimport numpy as np\ndef run(ctx):\n    ctx.log(\"hello\")\n",
      "metadata": {"markets": ["USStock"], "symbols": ["USStock:AAPL"]}
    }'
  ```
- **Human Web API (Admin JWT)**: `POST /api/strategies/verify` with the same JSON body.

### Step 3: Save Strategy Source

- **Agent Gateway (`SCOPE_W`)**:
  ```bash
  curl -X POST http://localhost:8888/api/agent/v1/strategy-sources \
    -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -H "Idempotency-Key: create-open-py-src-1" \
    -d '{
      "name": "Schwab Momentum OpenPy",
      "asset_type": "open_python",
      "code": "<complete Python source>",
      "metadata": {
        "runtime_mode": "open_python",
        "markets": ["USStock"],
        "symbols": ["USStock:AAPL", "USStock:MSFT"]
      }
    }'
  ```
- **Human Web API (Admin JWT)**: `POST /api/strategies/script-sources/create`.

### Step 4: Create Stopped Deployment (Signal Mode)

```bash
curl -X POST http://localhost:8888/api/agent/v1/strategies \
  -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: deploy-open-py-1" \
  -d '{
    "name": "Schwab-Alpaca OpenPy",
    "sourceId": 42,
    "initialCapital": 10000,
    "executionMode": "signal",
    "runtimeMode": "open_python",
    "params": {"order_usd": 25.0, "interval_sec": 1.0},
    "openPython": {
      "tick_interval_seconds": 1.0,
      "max_restarts": 5,
      "stop_grace_seconds": 10
    }
  }'
```

For Alpaca Paper/Live execution, set `"executionMode": "live"` and `"credentialId": <alpaca_credential_id>`. Market data remains decoupled (configured in **Settings → Data Sources → US Stock Market Data Provider = schwab**).

### Step 5: Start, Inspect Logs, and Stop

```bash
# Start (SCOPE_T; live requires confirm_live_trading=true)
curl -X POST http://localhost:8888/api/agent/v1/strategies/101/start \
  -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: start-open-py-1" \
  -d '{"mode": "signal"}'

# Read live logs (SCOPE_R)
curl -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  "http://localhost:8888/api/agent/v1/strategies/101/logs?limit=50&after_id=0"

# Graceful stop without closing positions (SCOPE_T)
curl -X POST http://localhost:8888/api/agent/v1/strategies/101/stop \
  -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: stop-open-py-1" \
  -d '{"close_positions": false}'
```

---

## 3. Authoring Styles

Open Python imposes no fixed K-line schedule, Python version, dependency manager, or project layout.

### A. Single-File Autonomous Loop (`run(ctx)` or `async def run(ctx)`)

```python
"""Second-Level Momentum Strategy
Autonomous loop using Schwab quotes and Alpaca notional execution.
"""

# @param symbol str USStock:AAPL Target equity symbol
# @param order_usd float 25.0 Order amount in USD
# @param interval_sec float 1.0 Loop interval in seconds

import numpy as np  # Any third-party dependency installed in the chosen Python env


def run(ctx):
    symbol = ctx.params.get("symbol", "USStock:AAPL")
    order_usd = float(ctx.params.get("order_usd", 25.0))
    interval_sec = float(ctx.params.get("interval_sec", 1.0))

    ticks = int(ctx.state.get("ticks", 0))
    ctx.log(f"Started open strategy on {symbol}, previous ticks={ticks}")

    while not ctx.is_stopping():
        quote = ctx.get_quote(symbol)
        price = float(quote.get("last") or 0.0)
        ticks += 1
        ctx.state.set("ticks", ticks, flush=True)
        ctx.heartbeat({"last_price": price, "ticks": ticks})

        if price > 0 and ticks == 1:
            receipt = ctx.order_notional(symbol, order_usd, side="buy", reason="initial_entry")
            ctx.log(f"Order queued: {receipt}")

        if not ctx.sleep(interval_sec):
            break
```

### B. Callback Style (`on_start` / `on_tick` / `on_stop`)

Configure `openPython.tick_interval_seconds` (e.g. `0.5` or `1.0`):

```python
def on_start(ctx):
    ctx.log("Warming up model artifacts from " + str(ctx.data_dir))

def on_tick(ctx):
    quotes = ctx.get_quotes(["AAPL", "MSFT", "NVDA"], market="USStock")
    ctx.heartbeat({"symbols": len(quotes)})

def on_stop(ctx):
    ctx.state.save(force=True)
    ctx.log("Graceful shutdown complete")
```

### C. Full Python Project Directory

Set **Settings → Strategy Runtime → Open Python Projects Root** (`OPEN_PYTHON_PROJECTS_ROOT=/srv/qd_projects`) and configure on the source/deployment:

```json
{
  "runtimeMode": "open_python",
  "openPython": {
    "project_path": "my_ml_strategy",
    "entrypoint": "src/main.py:run",
    "python_executable": "/opt/venvs/ml-env/bin/python",
    "max_restarts": 5,
    "stop_grace_seconds": 10
  }
}
```

The pure-stdlib `quantdinger_sdk` module is automatically injected into `PYTHONPATH`, so external projects in any Python 3.8+ virtualenv can import `quantdinger_sdk` (or call `quantdinger_sdk.connect_from_env()`) with zero extra installation. See [docs/examples/open_python_reference_strategy.py](../examples/open_python_reference_strategy.py) for a complete runnable reference.

---

## 4. SDK Quick Reference (`StrategyContext`)

| Category | Methods & Return Contract |
| --- | --- |
| Identity & Params | `ctx.strategy_id`, `ctx.run_id`, `ctx.execution_mode` (`"signal"\|"live"`), `ctx.params` (`dict`), `ctx.data_dir` (`Path`) |
| Lifecycle | `ctx.is_stopping() -> bool`, `ctx.sleep(seconds) -> bool` (returns `False` on stop), `ctx.heartbeat(metrics)`, `ctx.log(msg, level="info")`, `ctx.notify(title, msg)` |
| Durable State | `ctx.state.get/set/update/delete/all/save()` (backed by PostgreSQL `strategy_runtime_state`) |
| Market Data | `ctx.get_quote(sym, market=...)`, `ctx.get_quotes(syms, market=...)`, `ctx.get_klines(sym, timeframe, limit, market=...)`, `ctx.get_order_book(sym, market=...)`, `ctx.subscribe_quotes(syms, market=..., include_book=False)` |
| Account & Positions | `ctx.get_account()`, `ctx.get_portfolio()`, `ctx.get_positions(scope="strategy"\|"account")`, `ctx.get_position(sym, position_side="")` |
| Unified Orders | `ctx.order(sym, qty, ...)`, `ctx.order_notional(sym, usd, side="buy", ...)` (alias `order_value`), `ctx.order_target(sym, qty, ...)`, `ctx.order_target_value(sym, val, ...)`, `ctx.order_target_percent(sym, pct, ...)`, `ctx.cancel_order(cid)`, `ctx.get_order_status(cid)`, `ctx.get_orders(status="all", limit=50)`, `ctx.get_fills(symbol="", limit=50)` |

---

## 5. Crash Recovery & Restart Semantics

- Abnormal child exits (`returncode != 0`) are logged to `qd_strategy_logs` and automatically restarted with bounded exponential backoff up to `max_restarts` (default `5`; counter resets after 60s of healthy uptime).
- After a supervised child restart within the same run, restore strategy state from `ctx.state` and `ctx.data_dir`. Strategy code must reconcile orders, fills and positions via `ctx.get_orders()`, `ctx.get_fills()` and `ctx.get_positions()` before submitting another order.
- Lease expiration or fencing-token invalidation immediately revokes the RPC bridge (`HTTP 410`) and terminates the child so duplicate runners cannot submit orders.
- Exhausting `max_restarts` stops the strategy cleanly without closing positions.

## Read-only paper account checks

`ctx.get_alpaca_paper_snapshot()` requires an execution binding to Alpaca Paper and is unavailable in signal mode. It returns `paper`, `blocked`, `cash`, `equity`, `buying_power`, clock fields (`open`, `timestamp`, `next_close` in seconds), account-wide `positions` and `open_order_ids`. Passing a US equity symbol returns only paper, tradable and fractionable flags. Block submissions on snapshot errors. Account inventory does not establish strategy ownership. Schwab batch quotes expose the bid/ask event time as `quote_timestamp` in milliseconds. Never substitute trade or receipt time for missing quote time.
