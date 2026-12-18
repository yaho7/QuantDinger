"""Zero-dependency Python SDK for QuantDinger Open Python strategies.

This module uses only the Python standard library so it works inside any Python
version or third-party virtual environment configured for an Open Python strategy.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import threading
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib import error as urllib_error
from urllib import request as urllib_request


class QuantDingerSDKError(RuntimeError):
    """Raised when the QuantDinger runtime bridge rejects or fails an RPC call."""

    def __init__(self, message: str, *, code: str = "", status_code: int = 0, details: Any = None):
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code or 0)
        self.details = details


class StrategyStateClient:
    """Persistent JSON state backed by QuantDinger's strategy_runtime_state table."""

    def __init__(self, context: "StrategyContext") -> None:
        self._ctx = context
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {}
        self._loaded = False
        self._dirty = False

    def reload(self) -> Dict[str, Any]:
        loaded = self._ctx._rpc("state.load")
        with self._lock:
            self._data = dict(loaded) if isinstance(loaded, dict) else {}
            self._loaded = True
            self._dirty = False
            return dict(self._data)

    def _ensure_loaded(self) -> None:
        with self._lock:
            if not self._loaded:
                self.reload()

    def get(self, key: str, default: Any = None) -> Any:
        self._ensure_loaded()
        with self._lock:
            return self._data.get(str(key), default)

    def set(self, key: str, value: Any, *, flush: bool = False) -> Any:
        self._ensure_loaded()
        with self._lock:
            self._data[str(key)] = value
            self._dirty = True
        if flush:
            self.save()
        return value

    def update(self, values: Mapping[str, Any], *, flush: bool = False) -> None:
        self._ensure_loaded()
        with self._lock:
            for k, v in dict(values or {}).items():
                self._data[str(k)] = v
            self._dirty = True
        if flush:
            self.save()

    def delete(self, key: str, *, flush: bool = False) -> None:
        self._ensure_loaded()
        with self._lock:
            self._data.pop(str(key), None)
            self._dirty = True
        if flush:
            self.save()

    def all(self) -> Dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            return dict(self._data)

    def save(self, *, force: bool = True) -> bool:
        with self._lock:
            if not self._loaded:
                return False
            if not force and not self._dirty:
                return False
            snapshot = dict(self._data)
        res = self._ctx._rpc("state.save", {"state": snapshot, "force": bool(force)})
        with self._lock:
            self._dirty = False
        return bool((res or {}).get("saved", True))

    def __getitem__(self, key: str) -> Any:
        self._ensure_loaded()
        with self._lock:
            return self._data[str(key)]

    def __setitem__(self, key: str, value: Any) -> None:
        self.set(key, value)

    def __contains__(self, key: str) -> bool:
        self._ensure_loaded()
        with self._lock:
            return str(key) in self._data


class StrategyContext:
    """Unified interface connecting an Open Python strategy to QuantDinger services."""

    def __init__(
        self,
        *,
        rpc_url: str,
        rpc_token: str,
        strategy_id: int,
        run_id: int,
        execution_mode: str = "signal",
        params: Optional[Mapping[str, Any]] = None,
        data_dir: str = "",
        default_market: str = "USStock",
        timeout: float = 30.0,
    ) -> None:
        self._rpc_url = str(rpc_url or "").rstrip("/")
        self._rpc_token = str(rpc_token or "")
        self.strategy_id = int(strategy_id)
        self.run_id = int(run_id)
        self.execution_mode = str(execution_mode or "signal").strip().lower()
        self.params: Dict[str, Any] = dict(params or {})
        self.data_dir = Path(data_dir) if data_dir else Path.cwd()
        self.default_market = str(default_market or "USStock")
        self._timeout = max(2.0, float(timeout))
        self._stop_event = threading.Event()
        self.state = StrategyStateClient(self)

    def _mark_stopping(self) -> None:
        self._stop_event.set()

    def _rpc(self, method: str, params: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None) -> Any:
        body = json.dumps({"method": method, "params": dict(params or {})}, default=str).encode("utf-8")
        req = urllib_request.Request(
            f"{self._rpc_url}/rpc",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._rpc_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib_request.urlopen(req, timeout=float(timeout or self._timeout)) as resp:
                raw = resp.read().decode("utf-8")
                payload = json.loads(raw)
        except urllib_error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw_err)
            except ValueError:
                err_obj = {"error": raw_err or f"HTTP {exc.code}"}
            if exc.code == 410:
                self._stop_event.set()
            raise QuantDingerSDKError(
                str(err_obj.get("error") or f"RPC error HTTP {exc.code}"),
                code=str(err_obj.get("code") or ""),
                status_code=exc.code,
                details=err_obj.get("details"),
            ) from exc
        except urllib_error.URLError as exc:
            self._stop_event.set()
            raise QuantDingerSDKError(f"QuantDinger runtime bridge unreachable: {exc.reason}") from exc

        if not isinstance(payload, dict) or not payload.get("ok"):
            raise QuantDingerSDKError(
                str((payload or {}).get("error") or "Unknown RPC error"),
                code=str((payload or {}).get("code") or ""),
                details=(payload or {}).get("details"),
            )
        if payload.get("stopping"):
            self._stop_event.set()
        return payload.get("result")

    # ==================== Lifecycle & Observability ====================

    def is_stopping(self) -> bool:
        if self._stop_event.is_set():
            return True
        try:
            res = self._rpc("runtime.status", timeout=5.0)
            if isinstance(res, dict) and res.get("stopping"):
                self._stop_event.set()
                return True
        except QuantDingerSDKError:
            self._stop_event.set()
            return True
        return False

    def sleep(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; returns False immediately if a stop was requested."""
        remaining = max(0.0, float(seconds or 0.0))
        if remaining <= 0:
            return not self.is_stopping()
        deadline = time.monotonic() + remaining
        while True:
            if self._stop_event.is_set():
                return False
            left = deadline - time.monotonic()
            if left <= 0:
                return not self.is_stopping()
            step = min(left, 0.5)
            if self._stop_event.wait(step):
                return False
            if left > 0.5 and self.is_stopping():
                return False

    def log(self, message: str, level: str = "info") -> None:
        self._rpc("runtime.log", {"level": str(level or "info"), "message": str(message or "")})

    def heartbeat(self, metrics: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        res = self._rpc("runtime.heartbeat", {"metrics": dict(metrics or {})})
        return dict(res) if isinstance(res, dict) else {}

    def notify(self, title: str, message: str, *, level: str = "info") -> Dict[str, Any]:
        res = self._rpc("runtime.notify", {"title": str(title), "message": str(message), "level": str(level)})
        return dict(res) if isinstance(res, dict) else {}

    # ==================== Market Data (Reuses QuantDinger & Schwab) ====================

    def get_quote(
        self,
        symbol: str,
        *,
        market: Optional[str] = None,
        exchange_id: str = "",
        market_type: str = "",
    ) -> Dict[str, Any]:
        res = self._rpc("market.quote", {
            "symbol": symbol,
            "market": market or self.default_market,
            "exchange_id": exchange_id,
            "market_type": market_type,
        })
        return dict(res) if isinstance(res, dict) else {}

    def get_quotes(
        self,
        symbols: Iterable[str],
        *,
        market: Optional[str] = None,
        exchange_id: str = "",
        market_type: str = "",
    ) -> Dict[str, Dict[str, Any]]:
        res = self._rpc("market.quotes", {
            "symbols": list(symbols),
            "market": market or self.default_market,
            "exchange_id": exchange_id,
            "market_type": market_type,
        })
        return dict(res) if isinstance(res, dict) else {}

    def get_klines(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        *,
        market: Optional[str] = None,
        exchange_id: str = "",
        market_type: str = "",
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
        closed_only: bool = True,
    ) -> List[Dict[str, Any]]:
        res = self._rpc("market.klines", {
            "symbol": symbol,
            "timeframe": timeframe,
            "limit": int(limit),
            "market": market or self.default_market,
            "exchange_id": exchange_id,
            "market_type": market_type,
            "before_time": before_time,
            "after_time": after_time,
            "closed_only": bool(closed_only),
        })
        return list(res) if isinstance(res, list) else []

    def get_order_book(
        self,
        symbol: str,
        *,
        market: Optional[str] = None,
        exchange_id: str = "",
        market_type: str = "",
        limit: int = 10,
    ) -> Dict[str, Any]:
        res = self._rpc("market.order_book", {
            "symbol": symbol,
            "market": market or self.default_market,
            "exchange_id": exchange_id,
            "market_type": market_type,
            "limit": int(limit),
        })
        return dict(res) if isinstance(res, dict) else {}

    def subscribe_quotes(
        self,
        symbols: Iterable[str],
        *,
        market: Optional[str] = None,
        include_book: bool = False,
        book_service: str = "NASDAQ_BOOK",
    ) -> Dict[str, Any]:
        res = self._rpc("market.subscribe", {
            "symbols": list(symbols),
            "market": market or self.default_market,
            "include_book": bool(include_book),
            "book_service": book_service,
        })
        return dict(res) if isinstance(res, dict) else {}

    # ==================== Account, Cash & Positions ====================

    def get_account(self) -> Dict[str, Any]:
        res = self._rpc("account.summary")
        return dict(res) if isinstance(res, dict) else {}

    def get_alpaca_paper_snapshot(self, symbol: str = "") -> Dict[str, Any]:
        """Read Paper balances, clock, positions and open IDs, or check one equity."""
        res = self._rpc("account.alpaca_paper", {"symbol": symbol})
        if not isinstance(res, dict) or res.get("paper") is not True:
            raise ValueError("Alpaca Paper verification failed")
        return res

    def get_portfolio(self) -> Dict[str, Any]:
        res = self._rpc("account.portfolio")
        return dict(res) if isinstance(res, dict) else {}

    def get_positions(self, *, scope: str = "strategy") -> List[Dict[str, Any]]:
        res = self._rpc("account.positions", {"scope": str(scope or "strategy")})
        return list(res) if isinstance(res, list) else []

    def get_position(self, symbol: str, *, position_side: str = "") -> Dict[str, Any]:
        res = self._rpc("account.position", {"symbol": symbol, "position_side": position_side})
        return dict(res) if isinstance(res, dict) else {}

    # ==================== Unified Trading Execution ====================

    def order(
        self,
        symbol: str,
        quantity: float,
        *,
        side: Optional[str] = None,
        order_type: str = "market",
        limit_price: float = 0.0,
        client_order_id: str = "",
        reason: str = "open_python_order",
        market: Optional[str] = None,
        position_side: str = "",
        reference_price: float = 0.0,
        protection: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return dict(self._rpc("trade.order", {
            "symbol": symbol,
            "quantity": float(quantity),
            "side": side,
            "order_type": order_type,
            "limit_price": float(limit_price or 0.0),
            "client_order_id": client_order_id,
            "reason": reason,
            "market": market or self.default_market,
            "position_side": position_side,
            "reference_price": float(reference_price or 0.0),
            "protection": dict(protection or {}),
        }) or {})

    def order_notional(
        self,
        symbol: str,
        notional: float,
        *,
        side: str = "buy",
        order_type: str = "market",
        limit_price: float = 0.0,
        client_order_id: str = "",
        reason: str = "open_python_notional",
        market: Optional[str] = None,
        position_side: str = "",
        reference_price: float = 0.0,
        protection: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return dict(self._rpc("trade.order_notional", {
            "symbol": symbol,
            "notional": float(notional),
            "side": side,
            "order_type": order_type,
            "limit_price": float(limit_price or 0.0),
            "client_order_id": client_order_id,
            "reason": reason,
            "market": market or self.default_market,
            "position_side": position_side,
            "reference_price": float(reference_price or 0.0),
            "protection": dict(protection or {}),
        }) or {})

    order_value = order_notional

    def order_target(
        self,
        symbol: str,
        target_quantity: float,
        *,
        order_type: str = "market",
        limit_price: float = 0.0,
        client_order_id: str = "",
        reason: str = "open_python_target_qty",
        market: Optional[str] = None,
        position_side: str = "",
        reference_price: float = 0.0,
        protection: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return dict(self._rpc("trade.order_target", {
            "symbol": symbol,
            "target_quantity": float(target_quantity),
            "order_type": order_type,
            "limit_price": float(limit_price or 0.0),
            "client_order_id": client_order_id,
            "reason": reason,
            "market": market or self.default_market,
            "position_side": position_side,
            "reference_price": float(reference_price or 0.0),
            "protection": dict(protection or {}),
        }) or {})

    order_target_quantity = order_target

    def order_target_value(
        self,
        symbol: str,
        target_value: float,
        *,
        order_type: str = "market",
        limit_price: float = 0.0,
        client_order_id: str = "",
        reason: str = "open_python_target_value",
        market: Optional[str] = None,
        position_side: str = "",
        reference_price: float = 0.0,
        protection: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return dict(self._rpc("trade.order_target_value", {
            "symbol": symbol,
            "target_value": float(target_value),
            "order_type": order_type,
            "limit_price": float(limit_price or 0.0),
            "client_order_id": client_order_id,
            "reason": reason,
            "market": market or self.default_market,
            "position_side": position_side,
            "reference_price": float(reference_price or 0.0),
            "protection": dict(protection or {}),
        }) or {})

    def order_target_percent(
        self,
        symbol: str,
        target_percent: float,
        *,
        order_type: str = "market",
        limit_price: float = 0.0,
        client_order_id: str = "",
        reason: str = "open_python_target_pct",
        market: Optional[str] = None,
        position_side: str = "",
        reference_price: float = 0.0,
        protection: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return dict(self._rpc("trade.order_target_percent", {
            "symbol": symbol,
            "target_percent": float(target_percent),
            "order_type": order_type,
            "limit_price": float(limit_price or 0.0),
            "client_order_id": client_order_id,
            "reason": reason,
            "market": market or self.default_market,
            "position_side": position_side,
            "reference_price": float(reference_price or 0.0),
            "protection": dict(protection or {}),
        }) or {})

    def cancel_order(self, client_order_id: str) -> Dict[str, Any]:
        res = self._rpc("trade.cancel_order", {"client_order_id": str(client_order_id or "")})
        return dict(res) if isinstance(res, dict) else {}

    def get_order_status(self, client_order_id: str) -> Dict[str, Any]:
        res = self._rpc("trade.order_status", {"client_order_id": str(client_order_id or "")})
        return dict(res) if isinstance(res, dict) else {}

    get_order = get_order_status

    def get_orders(self, *, status: str = "all", limit: int = 50) -> List[Dict[str, Any]]:
        res = self._rpc("trade.orders", {"status": str(status or "all"), "limit": int(limit)})
        return list(res) if isinstance(res, list) else []

    def get_fills(self, *, symbol: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        res = self._rpc("trade.fills", {"symbol": str(symbol or ""), "limit": int(limit)})
        return list(res) if isinstance(res, list) else []


def connect_from_env() -> StrategyContext:
    """Create a StrategyContext from the environment injected by OpenPythonSupervisor."""
    rpc_url = os.environ.get("QD_OPEN_RPC_URL", "")
    rpc_token = os.environ.get("QD_OPEN_RPC_TOKEN", "")
    if not rpc_url or not rpc_token:
        raise QuantDingerSDKError("QD_OPEN_RPC_URL and QD_OPEN_RPC_TOKEN must be set by the QuantDinger runtime")
    raw_params = os.environ.get("QD_OPEN_PARAMS_JSON", "{}")
    try:
        params = json.loads(raw_params) if raw_params else {}
    except ValueError:
        params = {}
    ctx = StrategyContext(
        rpc_url=rpc_url,
        rpc_token=rpc_token,
        strategy_id=int(os.environ.get("QD_OPEN_STRATEGY_ID", "0") or 0),
        run_id=int(os.environ.get("QD_OPEN_STRATEGY_RUN_ID", "0") or 0),
        execution_mode=os.environ.get("QD_OPEN_EXECUTION_MODE", "signal"),
        params=params if isinstance(params, dict) else {},
        data_dir=os.environ.get("QD_OPEN_DATA_DIR", ""),
        default_market=os.environ.get("QD_OPEN_DEFAULT_MARKET", "USStock"),
    )

    def _handle_signal(_signum, _frame):
        ctx._mark_stopping()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_signal)
        except Exception:
            pass
    return ctx
