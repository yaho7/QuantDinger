# Migrating a strategy with an AI coding assistant

[简体中文](strategy-migration_CN.md) · [Project workspace](../deployment/STRATEGY_WORKSPACE.md) · [Strategy V2](../trading/STRATEGY_DEV_GUIDE.md) · [Open Python](../trading/OPEN_PYTHON_STRATEGIES.md) · [Live safety](../trading/LIVE_TRADING_SAFETY.md)

For `yaho7/QuantDinger`, give the assistant this guide, the target commit, entry point and sanitized inputs. Keep private code in an authorized workspace. Exclude `.env`, broker keys, OAuth tokens and account details. Paths are relative to the repository root.

## Prompt for an assistant

> Read AGENTS.md and docs/llm-guides/strategy-migration.md. Adapt <entry point> to this commit. First identify runtime, markets, instruments, sessions, timezone, signal timestamps, warm-up, sizing units, risk controls, dependencies and external effects. Preserve formulas and parameter defaults. Map data access, orders, state and waits to the appropriate QuantDinger interfaces. Compare signals and target positions on identical fixtures. Report differences, gaps and a rollback version. Do not enable Open Python, bind accounts, start strategies, submit orders or close positions.

## 1. Choose a runtime

| Requirement | Target | Implementation |
| --- | --- | --- |
| Historical backtests, closed bars or platform scheduling | Strategy API V2 | Follow the [V2 example](../../library/strategies/001_quantdinger_bollinger_breakout.py). Declare universe, subscriptions and warm-up in `initialize(context)`. Compute in `handle_data(context, data)`. Use platform `get_history` and order intents. |
| Autonomous loops, external services or third-party libraries | Single-file Open Python | Manage a loop in `run(ctx)` or `async def run(ctx)`, or implement `on_start/on_tick/on_stop`. The loader prioritizes `run` or `main`. V2 callbacks alone will not drive this runtime. |
| Multiple modules, models or a dedicated interpreter | External Open Python project | Provision a reviewed release under a trusted root visible to the backend and trading-worker. Record Git SHA, Python version and `uv.lock`. The project `codeHash` covers only the submitted code string, path and entry point. Changes inside that directory can go undetected. |

Default to V2. For autonomous strategies requiring historical comparisons, extract a pure signal function and verify the V2 adapter and Open Python replay separately. A syntax check provides no backtest evidence. Open Python runs without a sandbox. It defaults off and requires `OPEN_PYTHON_STRATEGIES_ENABLED=true` and an active administrator. Never elevate hidden code, marketplace adaptations or an existing V2 source.

## 2. Adapt the code

Use the following [Open Python SDK](../../backend_api_python/app/services/open_python/sdk/quantdinger_sdk.py) methods only in Open Python.

| Existing code | Replacement | Check |
| --- | --- | --- |
| Globals and CLI options | `# @param` and `ctx.params.get("length", 20)` | Preserve units, types and defaults. Keep secrets out of parameters. |
| Loops and timers | `ctx.is_stopping()`, `ctx.sleep(seconds)`, `ctx.heartbeat({...})` | Exit when sleep returns false. The child runs the callback loop for you. |
| Quote client | `ctx.get_quote("USStock:AAPL")`, `ctx.get_quotes(["AAPL", "MSFT"], market="USStock")` | Results use original request strings as keys. Missing symbols may have no entry. |
| History | `ctx.get_klines("USStock:AAPL", "5m", 21, closed_only=True)` | Expect a list of dictionaries. Check ordering, duplicates, gaps, warm-up and finite values. |
| Account and holdings | `ctx.get_portfolio()`, `ctx.get_positions(scope="strategy")`, `ctx.get_position(symbol)` | Account holdings can include shares owned by other strategies. |
| Local cache | `ctx.state.get(key)`, `ctx.state.update(values, flush=True)` | Persist JSON-compatible decision markers and order IDs. Put large files in `ctx.data_dir`. |
| Broker calls | `ctx.order`, `ctx.order_notional`, `ctx.order_target`, `ctx.order_target_value`, `ctx.order_target_percent` | Distinguish increments from final targets. Submit through the platform bridge to retain ownership and risk controls. |

### Example without orders

Compare the latest close with the mean of the prior 20 closes. Log the result once per bar. Exclude the newest bar from the baseline. For production also check gaps and freshness against the trading calendar.

```python
import math


def on_tick(ctx):
    symbol = "USStock:AAPL"
    bars = ctx.get_klines(symbol, "5m", 21, closed_only=True)
    if len(bars) < 21:
        return
    try:
        times = [int(b["time"]) for b in bars[-21:]]
        prices = [float(b["close"]) for b in bars[-21:]]
    except (KeyError, TypeError, ValueError, OverflowError):
        return
    if times[0] <= 0 or any(a >= b for a, b in zip(times, times[1:])):
        return
    if not all(math.isfinite(x) and x > 0 for x in prices):
        return
    key = f"above_mean:v1:{symbol}:5m"
    if times[-1] <= ctx.state.get(key, 0):
        return
    above = prices[-1] > sum(prices[:-1]) / 20
    ctx.log(f"{symbol} bar={times[-1]} above_mean={above}")
    ctx.state.set(key, times[-1], flush=True)
```

With increasing timestamps and 20 closes at 100, a final 101 should produce `True`, and 100 should produce `False` with fresh state. Short history, duplicate timestamps, NaN or replaying the same bar should produce no new log. This marker only deduplicates calculations. It cannot guarantee exactly-once execution. The [full reference strategy](../examples/open_python_reference_strategy.py) includes order calls.

## 3. Local market data and order semantics

- **Schwab data**. An administrator sets `US_STOCK_DATA_PROVIDER=schwab`. Choose execution credentials independently. Check `quote_source`, `market_session`, `stale` and event time. Schwab quote `timestamp` uses milliseconds and historical bar `time` uses seconds. Outside regular hours the primary price may be the regular close. A new receipt or book update does not refresh an old trade. If the strategy needs L2, check `depth_level` and skip `l1` fallbacks. See [setup and OAuth](../trading/SCHWAB_MARKET_DATA.md) and the [adapter](../../backend_api_python/app/data_sources/schwab.py).
- **Alpaca US equities**. Add 0.25 shares via `ctx.order(symbol, 0.25, side="buy")` or USD 25 via `ctx.order_notional(symbol, 25, side="buy")`. A 10% target uses `ctx.order_target_percent(symbol, 0.10)`. The [client](../../backend_api_python/app/services/alpaca_trading/client.py) rounds down to cents with a USD 1 minimum and truncates shares to nine decimal places. Check tradability, fractional eligibility, session and order type. Separate market notional entries from share-capped exits. Zero `qty_available` means no shares available to sell. See [ownership](../../backend_api_python/app/services/live_trading/alpaca_ownership.py).
- **Receipts and recovery**. Derive a stable `client_order_id` from instrument, frequency, event time and action, distinguishing separate decisions. An accepted or queued receipt records submission only. A satisfied target can return `noop`. After timeouts, restarts or partial fills reconcile `get_order_status`, `get_orders`, `get_fills` and strategy positions. Pause additions when status is unknown. Exit on HTTP 410 without trying a new token. See the [bridge](../../backend_api_python/app/services/open_python/bridge.py).

## 4. From workspace to stopped deployment

For a reviewed single-file US stock strategy, preview the file and choose **Open Python → Check and save new source**. The server requires an active administrator and `OPEN_PYTHON_STRATEGIES_ENABLED=true`. Review the saved source ID and initial capital in USD, then choose **Create stopped signal strategy** only if authorized. This creates a separate signal deployment with no credentials and no automatic restarts. Verify the ID and stopped status in Strategy Management. Syntax and entry-point checks do not verify dependencies. Open Python runs without a sandbox.

1. Open **Project workspace** in the strategy editor. The designated administrator can read private repos via GitHub App device authorization. Review code and dependencies before `uv sync --locked`. Test with a fake context. Preview HEAD and confirm import to replace the draft with one file. Import does not transfer the virtual environment, other modules or runtime selection. Workspace and Agent tokens serve different APIs.
2. When authorized to use the [Agent Gateway](../agent/agent-openapi.json), use an admin-owned Agent Token with W scope. Send an `Idempotency-Key` for writes. Reuse it for retries of the same request only. For this minimal single-file Open Python example send `runtimeMode`, `metadata` and `code` to `POST /api/agent/v1/strategy-sources/compile`. Check the returned manifest's runtime mode, handlers and universe plus `param_schema`. Compilation does not run imports or verify packages.

```json
{
  "name": "AAPL observer",
  "runtimeMode": "open_python",
  "metadata": {"runtime_mode": "open_python", "markets": ["USStock"], "symbols": ["USStock:AAPL"]},
  "code": "def on_tick(ctx):\n    ctx.heartbeat({'observed': True})\n"
}
```

3. When authorized to save, replace `code` with the complete reviewed source, compile again, then include `name` and call `POST /api/agent/v1/strategy-sources`. Check source ID, version and `asset_type=open_python`. Deployment selects the latest saved source version. Recheck it before submitting. Replace the example `sourceId` below for `POST /api/agent/v1/strategies`.

```json
{
  "name": "AAPL observer",
  "sourceId": 42,
  "runtimeMode": "open_python",
  "executionMode": "signal",
  "initialCapital": 10000,
  "openPython": {"tick_interval_seconds": 5, "max_restarts": 2, "stop_grace_seconds": 10}
}
```

4. Verify `stopped` and record `strategy_id`. End automation here. Platform `signal` emits signals only. Even Alpaca Paper uses the `live` execution path, with account selection determined by credentials. Do not change credentials, start strategies, cancel orders or close positions for verification. Open Python rejects nonzero `equityTakeProfitPct` and `equityStopLossPct`. Report this as a blocker for strategies relying on those protections.

External projects require `OPEN_PYTHON_PROJECTS_ROOT`. Put `project_path` and `entrypoint` (such as `src/main.py:run`) in source `metadata`. Deployment `openPython` may specify `python_executable`. If `OPEN_PYTHON_ALLOWED_PYTHON_ROOTS` is set, check the interpreter symlink's final target. See [inspection](../../backend_api_python/app/services/open_python/policy.py), [entry point loading](../../backend_api_python/app/services/open_python/child_bootstrap.py) and [deployment fields](../../backend_api_python/app/services/strategy_v2/deployment.py).

## 5. Validate and hand off

Run relevant regressions on Linux with development dependencies installed. The V2 example checker only covers V2. Add offline tests for the private strategy.

```sh
python scripts/contribute.py strategy --check --file library/strategies/001_quantdinger_bollinger_breakout.py
cd backend_api_python
python -m pytest tests/test_open_python_strategy.py tests/test_schwab_market_data.py tests/test_alpaca_notional_and_fractional.py tests/test_alpaca_ownership.py tests/test_pending_order_worker_alpaca_sync.py -q
```

Report a side-by-side comparison on identical inputs, covering empty data, repeated bars, halted or stale quotes, partial fills, restart and stop. Identify tests run, unverified account behavior, source versions and rollback steps. Reconcile open orders and positions first. Restoring source cannot undo fills.
