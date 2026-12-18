"""Standalone Open Python Reference Strategy (Verification Example).

Demonstrates an independent Open Python strategy running under QuantDinger:
- Sub-second / second-level autonomous loop
- Third-party dependencies (numpy)
- Platform Schwab market data (quotes, batch quotes, klines, order book)
- External data service access (user-configured URL)
- Dynamic universe selection & linear-regression trend scoring
- Strategy-owned local data persistence (ctx.data_dir) + durable ctx.state
- Unified QuantDinger account/portfolio/position queries & notional/fractional orders
- Graceful crash recovery and clean shutdown without implicit liquidation
"""

# @param candidates str AAPL,MSFT,NVDA Comma-separated candidate US tickers
# @param order_usd float 25.0 Notional USD per order
# @param interval_sec float 1.0 Loop cadence in seconds
# @param external_feed_url str "" Optional external JSON signal endpoint

import json
from pathlib import Path
from urllib import request as urllib_request

import numpy as np


def _fetch_external_bias(url: str) -> dict:
    if not url:
        return {}
    try:
        with urllib_request.urlopen(url, timeout=3.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {}


def _linear_trend_score(closes: list[float]) -> float:
    if len(closes) < 3:
        return 0.0
    y = np.asarray(closes, dtype=float)
    x = np.arange(len(y), dtype=float)
    slope = float(np.polyfit(x, y, 1)[0])
    return slope / max(float(y[-1]), 1e-9)


def run(ctx):
    raw_candidates = str(ctx.params.get("candidates", "AAPL,MSFT,NVDA"))
    symbols = [s.strip().upper() for s in raw_candidates.split(",") if s.strip()]
    order_usd = float(ctx.params.get("order_usd", 25.0))
    interval_sec = max(0.1, float(ctx.params.get("interval_sec", 1.0)))
    external_url = str(ctx.params.get("external_feed_url", "") or "").strip()

    history_file = Path(ctx.data_dir) / "scores_history.jsonl"
    cycles = int(ctx.state.get("cycles", 0))
    ctx.log(f"Open Python strategy starting: symbols={symbols}, restored_cycles={cycles}")

    while not ctx.is_stopping():
        quotes = ctx.get_quotes(symbols, market="USStock")
        ext_bias = _fetch_external_bias(external_url)

        scores = {}
        for sym in symbols:
            bars = ctx.get_klines(sym, timeframe="5m", limit=20, market="USStock")
            closes = [float(b["close"]) for b in bars if b.get("close")]
            q_last = float((quotes.get(sym) or {}).get("last") or 0.0)
            if q_last > 0:
                closes.append(q_last)
            scores[sym] = _linear_trend_score(closes) + float(ext_bias.get(sym, 0.0))

        best_symbol = max(scores, key=scores.get) if scores else ""
        account = ctx.get_account()
        portfolio = ctx.get_portfolio()
        positions = ctx.get_positions(scope="strategy")

        cycles += 1
        record = {
            "cycle": cycles,
            "best_symbol": best_symbol,
            "scores": scores,
            "buying_power": account.get("buying_power"),
            "portfolio_value": portfolio.get("total_value"),
            "position_count": len(positions),
        }
        with history_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

        ctx.state.update({"cycles": cycles, "last_best_symbol": best_symbol}, flush=True)
        ctx.heartbeat({"cycles": cycles, "best_symbol": best_symbol})

        if best_symbol and scores.get(best_symbol, 0.0) > 0 and not ctx.state.get("ordered"):
            receipt = ctx.order_notional(
                f"USStock:{best_symbol}",
                order_usd,
                side="buy",
                reason="open_python_momentum_entry",
            )
            ctx.state.set("ordered", True, flush=True)
            ctx.state.set("last_order_id", receipt.get("client_order_id", ""), flush=True)
            ctx.log(f"Submitted notional order: {receipt}")

        if not ctx.sleep(interval_sec):
            break
