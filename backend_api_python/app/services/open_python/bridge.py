"""Authenticated loopback RPC server bridging Open Python strategies to QuantDinger services."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional
import uuid

from app.data_sources.factory import DataSourceFactory
from app.services.market_data_service import market_data
from app.services.strategy_runtime.cancellations import persist_cancellations
from app.services.strategy_runtime.state import RuntimeStateStore
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.redaction import redact_secrets
from app.utils.strategy_runtime_logs import append_strategy_log

logger = get_logger(__name__)

_MAX_RPC_BODY_BYTES = 8 * 1024 * 1024


def _split_symbol(raw_symbol: str, default_market: str = "USStock") -> tuple[str, str]:
    text = str(raw_symbol or "").strip()
    if ":" in text:
        mkt, sym = text.split(":", 1)
        return DataSourceFactory.normalize_market(mkt), sym.strip()
    return DataSourceFactory.normalize_market(default_market or "USStock"), text


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "" or isinstance(value, bool):
            return default
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _target(params, key):
    value = _finite_float(params.get(key), math.nan)
    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite")
    return value


class _CancelContextShim:
    """Minimal adapter expected by strategy_runtime.cancellations.persist_cancellations."""

    def __init__(self, references: set[str], status_lookup: Callable[[str], Dict[str, Any]]) -> None:
        self._cancelled_order_ids = set(references)
        self._lookup = status_lookup

    def get_order_status(self, ref: str) -> Dict[str, Any]:
        return self._lookup(ref)


class OpenPythonBridgeServer:
    """Per-run loopback JSON-RPC server scoped strictly to one supervised Open Python strategy."""

    def __init__(
        self,
        *,
        executor: Any,
        strategy: Dict[str, Any],
        strategy_id: int,
        strategy_run_id: int,
        user_id: int,
        execution_mode: str,
        trading_config: Dict[str, Any],
        exchange_config: Dict[str, Any],
        notification_config: Dict[str, Any],
        initial_capital: float,
        stop_event: threading.Event,
        default_market: str = "USStock",
        state_store: Optional[RuntimeStateStore] = None,
        on_heartbeat: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._executor = executor
        self._strategy = dict(strategy)
        self._read_fence = getattr(executor, "runtime_fencing_token", None)
        self._fence = self._read_fence(strategy_id) if callable(self._read_fence) else 0
        self.strategy_id = int(strategy_id)
        self.strategy_run_id = int(strategy_run_id)
        self.user_id = int(user_id)
        self.execution_mode = str(execution_mode or "signal").strip().lower()
        self._trading_config = dict(trading_config or {})
        self._exchange_config = dict(exchange_config or {})
        self._notification_config = dict(notification_config or {})
        self._initial_capital = float(initial_capital or 0.0)
        self._stop_event = stop_event
        self._default_market = DataSourceFactory.normalize_market(default_market or "USStock")
        self._state_store = state_store or RuntimeStateStore(
            strategy_id=self.strategy_id,
            strategy_run_id=self.strategy_run_id,
            state_key="open_python_state",
        )
        self._on_heartbeat = on_heartbeat
        self.token = secrets.token_urlsafe(32)
        self._closed = False
        self._lock = threading.RLock()
        self._last_prices: Dict[str, float] = {}
        self._last_heartbeat_at = time.monotonic()

        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        if self._server is None:
            return ""
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def last_heartbeat_at(self) -> float:
        return self._last_heartbeat_at

    def start(self) -> str:
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/rpc":
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return
                auth = str(self.headers.get("Authorization") or "")
                prefix, _, supplied = auth.partition(" ")
                if prefix.lower() != "bearer" or not hmac.compare_digest(supplied, bridge.token):
                    self._send_json(401, {"ok": False, "error": "Unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                    return
                if length <= 0 or length > _MAX_RPC_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "Invalid RPC body size"})
                    return
                try:
                    raw = self.rfile.read(length)
                    req = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                    return
                if not isinstance(req, dict):
                    self._send_json(400, {"ok": False, "error": "RPC body must be an object"})
                    return
                method = str(req.get("method") or "").strip()
                params = (req or {}).get("params") or {}
                if not isinstance(params, dict):
                    self._send_json(400, {"ok": False, "error": "params must be an object"})
                    return
                status_code, response = bridge.dispatch(method, params)
                self._send_json(status_code, response)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name=f"OpenPythonBridge-{self.strategy_id}",
            daemon=True,
        )
        self._thread.start()
        return self.url

    def close(self) -> None:
        with self._lock:
            self._closed = True
            server = self._server
            self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def rotate_token(self) -> None:
        self.token = secrets.token_urlsafe(32)

    def _owns_run(self) -> bool:
        if self._closed or (callable(self._read_fence) and self._read_fence(self.strategy_id) != self._fence):
            return False
        guard = getattr(self._executor, "runtime_guard", None)
        if callable(guard) and not guard(self.strategy_id):
            return False
        return True

    def _is_active(self) -> bool:
        return not self._stop_event.is_set() and self._owns_run()

    def dispatch(self, method: str, params: Dict[str, Any]) -> tuple[int, Dict[str, Any]]:
        owns_run = self._owns_run()
        stopping = not owns_run or self._stop_event.is_set()
        handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            "runtime.status": self._handle_status,
            "runtime.log": self._handle_log,
            "runtime.heartbeat": self._handle_heartbeat,
            "runtime.notify": self._handle_notify,
            "state.load": self._handle_state_load,
            "state.save": self._handle_state_save,
            "market.quote": self._handle_market_quote,
            "market.quotes": self._handle_market_quotes,
            "market.klines": self._handle_market_klines,
            "market.order_book": self._handle_market_order_book,
            "market.subscribe": self._handle_market_subscribe,
            "account.alpaca_paper": self._handle_alpaca_paper,
            "account.summary": self._handle_account_summary,
            "account.portfolio": self._handle_account_portfolio,
            "account.positions": self._handle_account_positions,
            "account.position": self._handle_account_position,
            "trade.order": self._handle_trade_order,
            "trade.order_notional": self._handle_trade_order_notional,
            "trade.order_target": self._handle_trade_order_target,
            "trade.order_target_value": self._handle_trade_order_target_value,
            "trade.order_target_percent": self._handle_trade_order_target_percent,
            "trade.cancel_order": self._handle_trade_cancel,
            "trade.order_status": self._handle_trade_order_status,
            "trade.orders": self._handle_trade_orders,
            "trade.fills": self._handle_trade_fills,
        }
        fn = handlers.get(method)
        if fn is None:
            return 404, {"ok": False, "error": f"Unknown RPC method: {method}", "stopping": stopping}
        if not owns_run or (stopping and method not in {"runtime.status", "runtime.log", "state.save"}):
            return 410, {"ok": False, "code": "runtime_stopping", "error": "Strategy runtime is stopping or lease lost", "stopping": True}
        try:
            result = fn(params)
            return 200, {"ok": True, "result": result, "stopping": stopping}
        except ValueError as exc:
            return 400, {"ok": False, "code": "invalid_request", "error": redact_secrets(str(exc)), "stopping": stopping}
        except Exception as exc:
            logger.warning("OpenPython RPC %s failed (strategy=%s): %s", method, self.strategy_id, redact_secrets(str(exc)))
            return 500, {"ok": False, "code": "rpc_error", "error": redact_secrets(str(exc)), "stopping": stopping}

    # ==================== Runtime & State ====================

    def _handle_status(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "run_id": self.strategy_run_id,
            "execution_mode": self.execution_mode,
            "stopping": not self._is_active(),
        }

    def _handle_log(self, params: Dict[str, Any]) -> Dict[str, Any]:
        level = str(params.get("level") or "info").strip().lower()
        if level not in {"info", "warning", "error", "signal", "trade", "debug"}:
            level = "info"
        message = redact_secrets(str(params.get("message") or ""))[:4000]
        if message:
            append_strategy_log(self.strategy_id, level, message)
        return {"logged": True}

    def _handle_heartbeat(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._last_heartbeat_at = time.monotonic()
        metrics = params.get("metrics") if isinstance(params.get("metrics"), dict) else {}
        if callable(self._on_heartbeat):
            self._on_heartbeat(metrics)
        return {"ok": True, "timestamp": int(time.time())}

    def _handle_notify(self, params: Dict[str, Any]) -> Dict[str, Any]:
        title = redact_secrets(str(params.get("title") or "Strategy Notification"))[:200]
        message = redact_secrets(str(params.get("message") or ""))[:2000]
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    INSERT INTO qd_strategy_notifications
                        (user_id, strategy_id, symbol, signal_type, channels, title, message, payload_json, is_read, created_at)
                    VALUES
                        (%s, %s, %s, 'open_python', %s, %s, %s, %s, 0, NOW())
                    """,
                    (
                        self.user_id,
                        self.strategy_id,
                        str(self._strategy.get("symbol") or ""),
                        json.dumps(self._notification_config.get("channels") or ["browser"]),
                        title,
                        message,
                        json.dumps({"level": str(params.get("level") or "info")}),
                    ),
                )
                db.commit()
                cur.close()
        except Exception as exc:
            logger.debug("OpenPython notification insert skipped: %s", exc)
        return {"notified": True}

    def _handle_state_load(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        return self._state_store.load()

    def _handle_state_save(self, params: Dict[str, Any]) -> Dict[str, Any]:
        state = params.get("state")
        if not isinstance(state, dict):
            raise ValueError("state must be a JSON object")
        saved = self._state_store.save(state, force=bool(params.get("force", True)))
        return {"saved": bool(saved)}

    # ==================== Market Data ====================

    def _handle_market_quote(self, params: Dict[str, Any]) -> Dict[str, Any]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        if not symbol:
            raise ValueError("symbol is required")
        quote = DataSourceFactory.get_ticker(
            market,
            symbol,
            exchange_id=str(params.get("exchange_id") or "") or None,
            market_type=str(params.get("market_type") or "") or None,
        ) or {}
        last = _finite_float(quote.get("last") or quote.get("close"), 0.0)
        if last > 0:
            self._last_prices[symbol.upper()] = last
        return dict(quote)

    def _handle_market_quotes(self, params: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        raw_symbols = params.get("symbols") or []
        if not isinstance(raw_symbols, list):
            raise ValueError("symbols must be a list")
        default_market = DataSourceFactory.normalize_market(str(params.get("market") or self._default_market))
        grouped: Dict[str, List[tuple[str, str]]] = {}
        for item in raw_symbols:
            mkt, sym = _split_symbol(str(item or ""), default_market)
            if sym:
                grouped.setdefault(mkt, []).append((str(item), sym))
        output: Dict[str, Dict[str, Any]] = {}
        for mkt, pairs in grouped.items():
            fetched = DataSourceFactory.get_tickers(
                mkt,
                [sym for _, sym in pairs],
                exchange_id=str(params.get("exchange_id") or "") or None,
                market_type=str(params.get("market_type") or "") or None,
            ) or {}
            for orig, sym in pairs:
                quote = fetched.get(sym) or fetched.get(sym.upper()) or {}
                if quote:
                    last = _finite_float(quote.get("last") or quote.get("close"), 0.0)
                    if last > 0:
                        self._last_prices[sym.upper()] = last
                    output[orig] = dict(quote)
        return output

    def _handle_market_klines(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        if not symbol:
            raise ValueError("symbol is required")
        timeframe = str(params.get("timeframe") or "1m").strip()
        limit = max(1, min(int(params.get("limit") or 100), 5000))
        before_time = int(params["before_time"]) if params.get("before_time") is not None else None
        after_time = int(params["after_time"]) if params.get("after_time") is not None else None
        closed_only = bool(params.get("closed_only", True))
        rows, _diag = DataSourceFactory.get_kline_with_diagnostics(
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            limit=limit,
            before_time=before_time,
            after_time=after_time,
            exchange_id=str(params.get("exchange_id") or "") or None,
            market_type=str(params.get("market_type") or "") or None,
            closed_only=closed_only,
        )
        return list(rows or [])

    def _handle_market_order_book(self, params: Dict[str, Any]) -> Dict[str, Any]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        if not symbol:
            raise ValueError("symbol is required")
        exchange_id = str(params.get("exchange_id") or "").strip().lower()
        market_type = str(params.get("market_type") or "").strip().lower()
        limit = max(1, min(int(params.get("limit") or 10), 50))
        source = DataSourceFactory._resolve_source(market, exchange_id=exchange_id or None, market_type=market_type or None)
        if hasattr(source, "get_order_book") and callable(source.get_order_book):
            return dict(source.get_order_book(symbol, limit=limit) or {})
        quote = self._handle_market_quote(params)
        bid = _finite_float(quote.get("bid"), 0.0)
        ask = _finite_float(quote.get("ask"), 0.0)
        return {
            "symbol": symbol,
            "depth_level": "l1",
            "bids": [[bid, _finite_float(quote.get("bid_size"), 0.0)]] if bid > 0 else [],
            "asks": [[ask, _finite_float(quote.get("ask_size"), 0.0)]] if ask > 0 else [],
            "timestamp": int(quote.get("timestamp") or 0),
            "quote_source": str(quote.get("quote_source") or ""),
        }

    def _handle_market_subscribe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        raw_symbols = params.get("symbols") or []
        if not isinstance(raw_symbols, list):
            raise ValueError("symbols must be a list")
        market = DataSourceFactory.normalize_market(str(params.get("market") or self._default_market))
        source = market_data.resolve(market, "", "", lambda _route: DataSourceFactory.get_source(market))
        if hasattr(source, "subscribe_realtime") and callable(source.subscribe_realtime):
            cleaned = [_split_symbol(str(s), market)[1] for s in raw_symbols if str(s or "").strip()]
            return dict(
                source.subscribe_realtime(
                    cleaned,
                    include_book=bool(params.get("include_book", False)),
                    book_service=str(params.get("book_service") or "NASDAQ_BOOK"),
                )
                or {}
            )
        return {"supported": False, "provider": type(source).__name__}

    # ==================== Account, Cash & Positions ====================

    def _strategy_positions(self) -> List[Dict[str, Any]]:
        rows = self._executor._get_current_positions(self.strategy_id, None) or []
        out: List[Dict[str, Any]] = []
        for row in rows:
            size = _finite_float(row.get("size"), 0.0)
            if size <= 0:
                continue
            sym = str(row.get("symbol") or "")
            entry = _finite_float(row.get("entry_price"), 0.0)
            mark = _finite_float(row.get("current_price") or self._last_prices.get(sym.upper()) or entry, 0.0)
            side = "short" if str(row.get("side") or "").lower() == "short" else "long"
            mv = size * mark
            unrealized = (mark - entry) * size if side == "long" else (entry - mark) * size
            out.append({
                "symbol": sym,
                "side": side,
                "quantity": size,
                "amount": size if side == "long" else -size,
                "avg_cost": entry,
                "last_price": mark,
                "market_value": mv,
                "unrealized_pnl": unrealized,
            })
        return out

    @staticmethod
    def _ledger_positions(positions):
        return [
            {"symbol": p["symbol"], "side": p["side"], "size": p["quantity"],
             "current_price": p["last_price"], "entry_price": p["avg_cost"]}
            for p in positions
        ]

    def _strategy_equity_and_cash(self, positions: List[Dict[str, Any]]) -> tuple[float, float]:
        # Pass the same position shape as the ordinary V2 ledger. An unavailable
        # ledger must stop sizing instead of resetting losses to initial capital.
        equity_val = float(self._executor._calculate_current_equity(
            self.strategy_id,
            self._initial_capital,
            current_positions=self._ledger_positions(positions),
            strategy_run_id=self.strategy_run_id,
        ))
        if not math.isfinite(equity_val):
            raise ValueError("Strategy equity unavailable")
        leverage = max(1.0, _finite_float(self._strategy.get("leverage") or self._trading_config.get("leverage"), 1.0))
        market_type = str(self._strategy.get("market_type") or self._trading_config.get("market_type") or "spot").lower()
        divisor = leverage if market_type == "swap" else 1.0
        occupied = sum(abs(_finite_float(p.get("market_value"), 0.0)) / divisor for p in positions)
        available_cash = max(0.0, equity_val - occupied)
        return equity_val, available_cash

    def _handle_account_portfolio(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        positions = self._strategy_positions()
        equity, available_cash = self._strategy_equity_and_cash(positions)
        return {
            "strategy_id": self.strategy_id,
            "execution_mode": self.execution_mode,
            "starting_cash": self._initial_capital,
            "total_value": equity,
            "available_cash": available_cash,
            "positions": positions,
        }

    def _handle_alpaca_paper(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import re
        from app.services.live_trading.factory import create_client

        config = self._exchange_config
        key = str(config.get("api_key") or config.get("apiKey") or "").strip()
        paper = config.get("paper")
        if paper is None:
            paper = config.get("is_paper")
        if (self.execution_mode != "live" or str(config.get("exchange_id")).lower() != "alpaca"
                or not key.upper().startswith("PK")
                or (paper is not None and str(paper).strip().lower() not in {"true", "1", "yes", "on", "paper"})):
            raise ValueError("A bound Alpaca Paper credential is required")
        symbol = str(params.get("symbol") or "").strip().upper()
        if symbol and not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", symbol):
            raise ValueError("Invalid US equity symbol")
        client = create_client(config, market_type="spot", user_id=self.user_id)
        return client.paper_snapshot(symbol)

    def _handle_account_summary(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        positions = self._strategy_positions()
        equity, available_cash = self._strategy_equity_and_cash(positions)
        summary: Dict[str, Any] = {
            "execution_mode": self.execution_mode,
            "strategy_starting_cash": self._initial_capital,
            "strategy_equity": equity,
            "strategy_available_cash": available_cash,
            "cash": available_cash,
            "buying_power": available_cash,
            "equity": equity,
            "paper": self.execution_mode != "live",
            "broker": str(self._exchange_config.get("exchange_id") or ""),
        }
        if self.execution_mode == "live" and self._exchange_config:
            try:
                from app.services.live_trading.factory import create_client

                client = create_client(self._exchange_config, market_type=self._strategy.get("market_type") or "spot", user_id=self.user_id)
                if hasattr(client, "get_account_summary"):
                    acct = client.get_account_summary() or {}
                    if acct.get("success", True):
                        summary.update({
                            "broker_account_status": str(acct.get("status") or ""),
                            "broker_currency": str(acct.get("currency") or "USD"),
                            "cash": _finite_float(acct.get("cash"), available_cash),
                            "buying_power": _finite_float(acct.get("buying_power"), available_cash),
                            "regt_buying_power": _finite_float(acct.get("regt_buying_power"), 0.0),
                            "daytrading_buying_power": _finite_float(acct.get("daytrading_buying_power"), 0.0),
                            "equity": _finite_float(acct.get("equity") or acct.get("portfolio_value"), equity),
                            "paper": bool(acct.get("paper", False)),
                            "trading_blocked": bool(acct.get("trading_blocked", False)),
                            "account_blocked": bool(acct.get("account_blocked", False)),
                            "pattern_day_trader": bool(acct.get("pattern_day_trader", False)),
                        })
            except Exception as exc:
                summary["broker_snapshot_error"] = redact_secrets(str(exc))
        return summary

    def _handle_account_positions(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        scope = str(params.get("scope") or "strategy").strip().lower()
        if scope == "account" and self.execution_mode == "live" and self._exchange_config:
            from app.services.live_trading.factory import create_client

            client = create_client(self._exchange_config, market_type=self._strategy.get("market_type") or "spot", user_id=self.user_id)
            if hasattr(client, "get_positions"):
                return list(client.get_positions() or [])
        return self._strategy_positions()

    def _handle_account_position(self, params: Dict[str, Any]) -> Dict[str, Any]:
        _mkt, symbol = _split_symbol(params.get("symbol", ""), self._default_market)
        wanted_side = str(params.get("position_side") or "").strip().lower()
        for pos in self._strategy_positions():
            if str(pos.get("symbol") or "").upper() != symbol.upper():
                continue
            if wanted_side and str(pos.get("side") or "").lower() != wanted_side:
                continue
            return pos
        return {
            "symbol": symbol,
            "side": wanted_side or "long",
            "quantity": 0.0,
            "amount": 0.0,
            "avg_cost": 0.0,
            "last_price": self._last_prices.get(symbol.upper(), 0.0),
            "market_value": 0.0,
            "unrealized_pnl": 0.0,
        }

    # ==================== Unified Trading Execution ====================

    def _resolve_reference_price(self, market: str, symbol: str, *, explicit: float = 0.0, limit_price: float = 0.0) -> float:
        if self.execution_mode == "live":
            from app.services.strategy_runtime.price_freshness import filter_execution_prices

            key = f"{market}:{symbol}"
            quote = self._handle_market_quote({
                "symbol": symbol, "market": market,
                "exchange_id": self._exchange_config.get("exchange_id") if market == "Crypto" else "",
                "market_type": self._strategy.get("market_type") if market == "Crypto" else "",
            })
            price = _finite_float(quote.get("last"))
            valid = filter_execution_prices(
                {key: price}, {key: quote}, now=datetime.now(timezone.utc), execution_mode="live",
            )
            if price <= 0 or quote.get("stale") or key not in valid:
                raise ValueError("No fresh execution price")
            return price
        if explicit > 0 and math.isfinite(explicit):
            self._last_prices[symbol.upper()] = explicit
            return explicit
        if limit_price > 0 and math.isfinite(limit_price):
            return limit_price
        quote = self._handle_market_quote({"symbol": symbol, "market": market})
        price = _finite_float(quote.get("last") or quote.get("close") or quote.get("mark"), 0.0)
        if price > 0:
            return price
        cached = _finite_float(self._last_prices.get(symbol.upper()), 0.0)
        if cached > 0:
            return cached
        raise ValueError(f"Unable to determine a positive reference price for {market}:{symbol}")

    def _submit_unified_order(
        self,
        *,
        market: str,
        symbol: str,
        signal_type: str,
        quantity: float,
        reference_price: float,
        order_type: str = "market",
        limit_price: float = 0.0,
        client_order_id: str = "",
        reason: str = "",
        protection: Optional[Dict[str, Any]] = None,
        sizing: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        order_type = str(order_type or "market").strip().lower()
        if order_type not in {"market", "limit"}:
            raise ValueError(f"Unsupported order_type: {order_type}")
        if order_type == "limit" and limit_price <= 0:
            raise ValueError("limit_price must be positive for limit orders")
        manifest = self._trading_config.get("strategy_manifest") or {}
        if manifest.get("markets") and market not in manifest["markets"]:
            raise ValueError("Market outside strategy manifest")
        universe = manifest.get("universe") or {}
        if universe.get("kind") == "static" and not any(
            item.get("market") == market and str(item.get("symbol", "")).upper() == symbol.upper()
            for item in universe.get("instruments") or []
        ):
            raise ValueError("Symbol outside strategy manifest")
        if quantity <= 0 or not math.isfinite(quantity):
            raise ValueError("Order quantity must be positive and finite")

        cid = str(client_order_id or "").strip()[:100] or f"op-{self.strategy_id}-{self.strategy_run_id}-{uuid.uuid4().hex[:12]}"
        positions = self._strategy_positions()
        equity, _cash = self._strategy_equity_and_cash(positions)
        market_type = str(self._strategy.get("market_type") or self._trading_config.get("market_type") or "spot").strip().lower()
        leverage = max(1.0, _finite_float(self._strategy.get("leverage") or self._trading_config.get("leverage"), 1.0))

        if not self._is_active():
            raise ValueError("strategyRuntime.leaseLost")
        submitted = bool(self._executor._execute_signal(
            strategy_id=self.strategy_id,
            strategy_run_id=self.strategy_run_id,
            symbol=symbol,
            signal_type=signal_type,
            signal_ts=int(time.time()),
            market_type=market_type,
            market_category=market,
            execution_mode=self.execution_mode,
            exchange_config=self._exchange_config,
            trading_config=self._trading_config,
            notification_config=self._notification_config,
            initial_capital=self._initial_capital,
            strategy_equity=equity,
            leverage=leverage,
            current_price=reference_price,
            script_base_qty=quantity,
            current_positions=self._ledger_positions(positions),
            expected_fencing_token=self._fence,
            order_type=order_type,
            execution_algo=order_type,
            limit_price=limit_price,
            protection=dict(protection or {}),
            client_order_id=cid,
            signal_reason=str(reason or "open_python_order")[:500],
            sizing=dict(sizing or {}),
        ))
        return {
            "accepted": submitted,
            "client_order_id": cid,
            "symbol": symbol,
            "market": market,
            "signal_type": signal_type,
            "quantity": quantity,
            "reference_price": reference_price,
            "order_type": order_type,
            "limit_price": limit_price,
            "notional": _finite_float((sizing or {}).get("notional"), quantity * reference_price),
            "status": "queued" if submitted else "rejected",
        }

    def _derive_action(self, symbol: str, delta: float, *, position_side: str = "") -> tuple[str, float]:
        pos = self._handle_account_position({"symbol": symbol, "position_side": position_side})
        current = _finite_float(pos.get("amount"), 0.0)
        if delta > 0:
            if current < -1e-12:
                close_qty = min(delta, abs(current))
                return ("close_short" if close_qty >= abs(current) - 1e-12 else "reduce_short"), close_qty
            return ("add_long" if current > 1e-12 else "open_long"), delta
        if delta < 0:
            sell_qty = abs(delta)
            if current > 1e-12:
                close_qty = min(sell_qty, current)
                return ("close_long" if close_qty >= current - 1e-12 else "reduce_long"), close_qty
            return ("add_short" if current < -1e-12 else "open_short"), sell_qty
        return "", 0.0

    def _handle_trade_order(self, params: Dict[str, Any]) -> Dict[str, Any]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        if not symbol:
            raise ValueError("symbol is required")
        qty = _finite_float(params.get("quantity"), 0.0)
        side = str(params.get("side") or "").strip().lower()
        if side not in {"", "buy", "sell"}:
            raise ValueError("Invalid order side")
        if side == "sell" and qty > 0:
            qty = -qty
        elif side == "buy" and qty < 0:
            qty = abs(qty)
        if qty == 0:
            raise ValueError("quantity must be non-zero")
        action, abs_qty = self._derive_action(symbol, qty, position_side=str(params.get("position_side") or ""))
        limit_price = _finite_float(params.get("limit_price"), 0.0)
        ref_price = self._resolve_reference_price(
            market,
            symbol,
            explicit=_finite_float(params.get("reference_price"), 0.0),
            limit_price=limit_price,
        )
        return self._submit_unified_order(
            market=market,
            symbol=symbol,
            signal_type=action,
            quantity=abs_qty,
            reference_price=ref_price,
            order_type=str(params.get("order_type") or "market"),
            limit_price=limit_price,
            client_order_id=str(params.get("client_order_id") or ""),
            reason=str(params.get("reason") or "open_python_order"),
            protection=params.get("protection") if isinstance(params.get("protection"), dict) else None,
            sizing={"source": "open_python", "sizing_mode": "quantity"},
        )

    def _handle_trade_order_notional(self, params: Dict[str, Any]) -> Dict[str, Any]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        if not symbol:
            raise ValueError("symbol is required")
        notional = _finite_float(params.get("notional"), 0.0)
        side = str(params.get("side") or "buy").strip().lower()
        if side not in {"buy", "sell"}:
            raise ValueError("Invalid order side")
        if side == "sell" and notional > 0:
            signed_notional = -notional
        elif side == "buy" and notional < 0:
            signed_notional = abs(notional)
        else:
            signed_notional = notional
        if signed_notional == 0:
            raise ValueError("notional must be non-zero")

        limit_price = _finite_float(params.get("limit_price"), 0.0)
        ref_price = self._resolve_reference_price(
            market,
            symbol,
            explicit=_finite_float(params.get("reference_price"), 0.0),
            limit_price=limit_price,
        )
        delta_qty = signed_notional / ref_price
        action, abs_qty = self._derive_action(symbol, delta_qty, position_side=str(params.get("position_side") or ""))
        abs_notional = abs(signed_notional)
        order_type = str(params.get("order_type") or "market").strip().lower()
        return self._submit_unified_order(
            market=market,
            symbol=symbol,
            signal_type=action,
            quantity=abs_qty,
            reference_price=ref_price,
            order_type=order_type,
            limit_price=limit_price,
            client_order_id=str(params.get("client_order_id") or ""),
            reason=str(params.get("reason") or "open_python_notional"),
            protection=params.get("protection") if isinstance(params.get("protection"), dict) else None,
            sizing={
                "source": "open_python",
                "sizing_mode": "notional" if order_type == "market" else "quantity",
                "notional": abs_notional,
                "reference_price": ref_price,
            },
        )

    def _handle_trade_order_target(self, params: Dict[str, Any]) -> Dict[str, Any]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        target_qty = _target(params, "target_quantity")
        pos = self._handle_account_position({"symbol": symbol, "position_side": str(params.get("position_side") or "")})
        delta = target_qty - _finite_float(pos.get("amount"), 0.0)
        if abs(delta) <= 1e-12:
            return {"accepted": False, "status": "noop", "symbol": symbol, "reason": "already_at_target"}
        return self._handle_trade_order({**params, "symbol": f"{market}:{symbol}", "quantity": delta, "side": None})

    def _handle_trade_order_target_value(self, params: Dict[str, Any]) -> Dict[str, Any]:
        market, symbol = _split_symbol(params.get("symbol", ""), params.get("market") or self._default_market)
        target_value = _target(params, "target_value")
        limit_price = _finite_float(params.get("limit_price"), 0.0)
        ref_price = self._resolve_reference_price(
            market,
            symbol,
            explicit=_finite_float(params.get("reference_price"), 0.0),
            limit_price=limit_price,
        )
        pos = self._handle_account_position({"symbol": symbol, "position_side": str(params.get("position_side") or "")})
        current_value = _finite_float(pos.get("amount"), 0.0) * ref_price
        delta_value = target_value - current_value
        if abs(delta_value) < 1e-6:
            return {"accepted": False, "status": "noop", "symbol": symbol, "reason": "already_at_target"}
        return self._handle_trade_order_notional({
            **params,
            "symbol": f"{market}:{symbol}",
            "notional": abs(delta_value),
            "side": "buy" if delta_value > 0 else "sell",
            "reference_price": ref_price,
        })

    def _handle_trade_order_target_percent(self, params: Dict[str, Any]) -> Dict[str, Any]:
        target_pct = _target(params, "target_percent")
        positions = self._strategy_positions()
        equity, _cash = self._strategy_equity_and_cash(positions)
        if equity <= 0:
            raise ValueError("Strategy equity is non-positive")
        return self._handle_trade_order_target_value({
            **params,
            "target_value": equity * target_pct,
        })

    def _handle_trade_cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(params.get("client_order_id") or "").strip()[:100]
        if not cid:
            raise ValueError("client_order_id is required")

        class _Svc:
            strategy_id = self.strategy_id
            strategy_run_id = self.strategy_run_id

        shim = _CancelContextShim({cid}, lambda ref: self._handle_trade_order_status({"client_order_id": ref}))
        persist_cancellations(shim, _Svc())
        return {
            "client_order_id": cid,
            "cancel_requested": True,
            "order": self._handle_trade_order_status({"client_order_id": cid}),
        }

    def _handle_trade_order_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(params.get("client_order_id") or "").strip()[:100]
        if not cid:
            raise ValueError("client_order_id is required")
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT
                    soi.id AS intent_id,
                    soi.client_order_id,
                    soi.symbol,
                    soi.side,
                    soi.order_type,
                    soi.quantity AS requested_quantity,
                    soi.notional AS requested_notional,
                    soi.limit_price,
                    soi.status AS intent_status,
                    po.id AS pending_order_id,
                    po.status AS pending_status,
                    po.exchange_order_id,
                    po.filled AS pending_filled,
                    po.avg_price AS pending_avg_price,
                    po.last_error,
                    po.created_at,
                    po.updated_at,
                    COALESCE(SUM(sof.quantity), 0) AS filled_quantity,
                    COALESCE(SUM(sof.notional), 0) AS filled_notional,
                    COALESCE(SUM(sof.fee), 0) AS fee
                FROM strategy_order_intents soi
                LEFT JOIN pending_orders po
                  ON po.order_intent_id = soi.id AND po.strategy_id = soi.strategy_id
                LEFT JOIN strategy_order_fills sof
                  ON sof.order_intent_id = soi.id
                WHERE soi.strategy_id = %s
                  AND soi.client_order_id = %s
                GROUP BY soi.id, po.id
                ORDER BY soi.id DESC
                LIMIT 1
                """,
                (self.strategy_id, cid),
            )
            row = cur.fetchone() or {}
            cur.close()
        if not row:
            return {"client_order_id": cid, "status": "unknown", "filled_quantity": 0.0, "avg_fill_price": 0.0}
        accounted_qty = _finite_float(row.get("filled_quantity"))
        filled_qty = max(accounted_qty, _finite_float(row.get("pending_filled")))
        filled_notional = _finite_float(row.get("filled_notional"), 0.0)
        if accounted_qty < filled_qty:
            filled_notional = filled_qty * _finite_float(row.get("pending_avg_price"))
        avg_price = (filled_notional / filled_qty) if (filled_qty > 0 and filled_notional > 0) else _finite_float(row.get("pending_avg_price"), 0.0)
        pending_status = str(row.get("pending_status") or "").strip().lower()
        intent_status = str(row.get("intent_status") or "").strip().lower()
        status = pending_status if pending_status in {"filled", "cancelled", "failed", "rejected", "expired"} else (intent_status or pending_status or "unknown")
        return {
            "client_order_id": cid,
            "pending_order_id": int(row.get("pending_order_id") or 0),
            "exchange_order_id": str(row.get("exchange_order_id") or ""),
            "symbol": str(row.get("symbol") or ""),
            "side": str(row.get("side") or ""),
            "order_type": str(row.get("order_type") or ""),
            "requested_quantity": _finite_float(row.get("requested_quantity"), 0.0),
            "requested_notional": _finite_float(row.get("requested_notional"), 0.0),
            "limit_price": _finite_float(row.get("limit_price"), 0.0),
            "status": status,
            "filled_quantity": filled_qty,
            "filled_notional": filled_notional or (filled_qty * avg_price),
            "avg_fill_price": avg_price,
            "fee": _finite_float(row.get("fee"), 0.0),
            "last_error": str(row.get("last_error") or ""),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }

    def _handle_trade_orders(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        status_filter = str(params.get("status") or "all").strip().lower()
        limit = max(1, min(int(params.get("limit") or 50), 200))
        where = "po.strategy_id = %s AND po.user_id = %s"
        args: List[Any] = [self.strategy_id, self.user_id]
        if status_filter == "open":
            where += " AND po.status IN ('pending', 'processing', 'sent', 'syncing', 'reconciling')"
        elif status_filter != "all":
            where += " AND po.status = %s"
            args.append(status_filter)
        args.append(limit)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                SELECT po.id, po.symbol, po.signal_type, po.order_type, po.amount, po.price,
                       po.status, po.filled, po.avg_price, po.exchange_order_id, po.client_order_id,
                       po.last_error, po.created_at, po.updated_at
                FROM pending_orders po
                WHERE {where}
                ORDER BY po.id DESC
                LIMIT %s
                """,
                tuple(args),
            )
            rows = [dict(r) for r in (cur.fetchall() or [])]
            cur.close()
        return rows

    def _handle_trade_fills(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        symbol_filter = str(params.get("symbol") or "").strip().upper()
        if ":" in symbol_filter:
            symbol_filter = symbol_filter.split(":", 1)[1]
        limit = max(1, min(int(params.get("limit") or 50), 200))
        table = "qd_strategy_virtual_trades" if self.execution_mode == "signal" else "qd_strategy_trades"
        where = "strategy_id = %s"
        args: List[Any] = [self.strategy_id]
        if symbol_filter:
            where += " AND UPPER(symbol) = %s"
            args.append(symbol_filter)
        args.append(limit)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                SELECT id, symbol, type, amount, price, value, commission, profit, created_at
                FROM {table}
                WHERE {where}
                ORDER BY id DESC
                LIMIT %s
                """,
                tuple(args),
            )
            rows = [dict(r) for r in (cur.fetchall() or [])]
            cur.close()
        return rows
