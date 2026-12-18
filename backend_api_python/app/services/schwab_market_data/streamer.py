"""Official Charles Schwab WebSocket Streamer client for Level 1 quotes and Level 2 books."""

from __future__ import annotations

import json
import math
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

import requests

from app.config.data_sources import SchwabMarketDataConfig
from app.utils.logger import get_logger

from .auth import SchwabAuthError, SchwabTokenManager

logger = get_logger(__name__)

# Official Schwab Streamer LEVELONE_EQUITIES field indices.
_L1_FIELDS = "0,1,2,3,4,5,8,10,11,12,17,18,29,31,33,34,35,36,42,43"
_BOOK_FIELDS = "0,1,2,3"


def _fnum(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _inum(value: Any) -> int:
    try:
        if value is None or value == "":
            return 0
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


class SchwabMarketStreamer:
    """Maintains a thread-safe Schwab Streamer WebSocket connection with automatic reconnect."""

    def __init__(
        self,
        token_manager: SchwabTokenManager,
        *,
        trader_base_url: Optional[str] = None,
        session: Optional[requests.Session] = None,
        timeout: Optional[float] = None,
    ) -> None:
        self._token_manager = token_manager
        self._trader_base_url = (trader_base_url or SchwabMarketDataConfig.TRADER_BASE_URL).rstrip("/")
        self._session = session or requests.Session()
        self._timeout = float(timeout if timeout is not None else SchwabMarketDataConfig.TIMEOUT)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._connected_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ws = None
        self._request_id = 0

        self._streamer_info: Dict[str, Any] = {}
        self._quote_symbols: Set[str] = set()
        self._book_symbols: Dict[str, Set[str]] = {
            "NASDAQ_BOOK": set(),
            "NYSE_BOOK": set(),
        }
        self._quotes: Dict[str, Dict[str, Any]] = {}
        self._books: Dict[str, Dict[str, Any]] = {}
        self._listeners: List[Callable[[str, str, Dict[str, Any]], None]] = []
        self._last_heartbeat_ms: int = 0
        self._last_error: str = ""
        self._connected: bool = False

    def fetch_streamer_info(self) -> Dict[str, Any]:
        """Fetch Schwab streamer socket URL and customer correlation IDs from /trader/v1/userPreference."""
        token = self._token_manager.get_valid_access_token()
        url = f"{self._trader_base_url}/userPreference"
        resp = self._session.get(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=self._timeout,
        )
        if resp.status_code == 401:
            token = self._token_manager.get_valid_access_token(force_refresh=True, rejected_token=token)
            resp = self._session.get(
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                timeout=self._timeout,
            )
        if resp.status_code in (401, 403):
            raise SchwabAuthError(f"Schwab userPreference denied (HTTP {resp.status_code})", status_code=resp.status_code)
        resp.raise_for_status()
        payload = resp.json() or {}
        streamer_list = payload.get("streamerInfo") or []
        info = streamer_list[0] if isinstance(streamer_list, list) and streamer_list else (
            streamer_list if isinstance(streamer_list, dict) else {}
        )
        if not isinstance(info, dict) or not info.get("streamerSocketUrl"):
            raise RuntimeError("Schwab userPreference missing streamerInfo.streamerSocketUrl")
        with self._lock:
            self._streamer_info = dict(info)
        return dict(info)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="SchwabMarketStreamer",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        ws = None
        with self._lock:
            ws = self._ws
            self._connected = False
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def add_listener(self, callback: Callable[[str, str, Dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def subscribe_quotes(self, symbols: Iterable[str]) -> None:
        clean = {str(s or "").strip().upper() for s in symbols if str(s or "").strip()}
        if not clean:
            return
        with self._lock:
            new_syms = clean - self._quote_symbols
            self._quote_symbols.update(clean)
            connected = self._connected
        if connected and new_syms:
            self._send_service_command("LEVELONE_EQUITIES", "ADD", sorted(new_syms), _L1_FIELDS)

    def subscribe_books(self, symbols: Iterable[str], *, service: str = "NASDAQ_BOOK") -> None:
        svc = service.upper()
        if svc not in self._book_symbols:
            raise ValueError(f"Unsupported Schwab book service: {service}")
        clean = {str(s or "").strip().upper() for s in symbols if str(s or "").strip()}
        if not clean:
            return
        with self._lock:
            new_syms = clean - self._book_symbols[svc]
            self._book_symbols[svc].update(clean)
            connected = self._connected
        if connected and new_syms:
            self._send_service_command(svc, "ADD", sorted(new_syms), _BOOK_FIELDS)

    def get_quote(self, symbol: str, *, max_age_sec: float = 15.0) -> Optional[Dict[str, Any]]:
        key = str(symbol or "").strip().upper()
        with self._lock:
            quote = self._quotes.get(key)
            if not quote:
                return None
            out = dict(quote)
        now_ms = int(time.time() * 1000)
        event_ms = int(out.get("timestamp") or 0)
        if not event_ms or (max_age_sec > 0 and not -5000 <= now_ms - event_ms <= max_age_sec * 1000):
            return None
        return out

    def get_book(self, symbol: str, *, max_age_sec: float = 15.0) -> Optional[Dict[str, Any]]:
        key = str(symbol or "").strip().upper()
        with self._lock:
            book = self._books.get(key)
            if not book:
                return None
            out = {
                **book,
                "bids": [list(level) for level in book.get("bids", [])],
                "asks": [list(level) for level in book.get("asks", [])],
            }
        now_ms = int(time.time() * 1000)
        received_ms = int(out.get("received_at_ms") or 0)
        if max_age_sec > 0 and received_ms > 0 and (now_ms - received_ms) > max_age_sec * 1000:
            return None
        return out

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "connected": self._connected,
                "quote_subscriptions": sorted(self._quote_symbols),
                "book_subscriptions": {k: sorted(v) for k, v in self._book_symbols.items()},
                "cached_quotes": len(self._quotes),
                "cached_books": len(self._books),
                "last_heartbeat_ms": self._last_heartbeat_ms,
                "last_error": self._last_error,
            }

    def _next_request_id(self) -> str:
        with self._lock:
            self._request_id += 1
            return str(self._request_id)

    def _send_requests(self, requests_list: List[Dict[str, Any]]) -> None:
        with self._lock:
            ws = self._ws
        if ws is None:
            return
        try:
            ws.send(json.dumps({"requests": requests_list}))
        except Exception as exc:
            logger.warning("Schwab streamer send failed: %s", type(exc).__name__)

    def _send_service_command(self, service: str, command: str, symbols: List[str], fields: str) -> None:
        if not symbols:
            return
        with self._lock:
            info = dict(self._streamer_info)
        req = {
            "service": service,
            "requestid": self._next_request_id(),
            "command": command,
            "SchwabClientCustomerId": info.get("schwabClientCustomerId", ""),
            "SchwabClientCorrelId": info.get("schwabClientCorrelId", ""),
            "parameters": {
                "keys": ",".join(symbols),
                "fields": fields,
            },
        }
        self._send_requests([req])

    def _run_loop(self) -> None:
        import websocket

        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                info = self.fetch_streamer_info()
                if self._stop_event.is_set():
                    break
                ws_url = str(info["streamerSocketUrl"])
                self._connected_event.clear()

                def on_open(ws_app):
                    with self._lock:
                        self._ws = ws_app
                    if self._stop_event.is_set():
                        ws_app.close()
                        return
                    try:
                        token = self._token_manager.get_valid_access_token()
                    except Exception as exc:
                        with self._lock:
                            self._last_error = type(exc).__name__
                        ws_app.close()
                        return
                    login_req = {
                        "service": "ADMIN",
                        "requestid": self._next_request_id(),
                        "command": "LOGIN",
                        "SchwabClientCustomerId": info.get("schwabClientCustomerId", ""),
                        "SchwabClientCorrelId": info.get("schwabClientCorrelId", ""),
                        "parameters": {
                            "Authorization": token,
                            "SchwabClientChannel": info.get("schwabClientChannel", "N9"),
                            "SchwabClientFunctionId": info.get("schwabClientFunctionId", "APIAPP"),
                        },
                    }
                    ws_app.send(json.dumps({"requests": [login_req]}))

                def on_message(_ws_app, raw_message: str):
                    self.handle_message(raw_message)

                def on_error(_ws_app, err):
                    with self._lock:
                        self._last_error = type(err).__name__
                        self._connected = False

                def on_close(_ws_app, _code, _msg):
                    with self._lock:
                        self._connected = False
                        self._ws = None
                    self._connected_event.clear()

                app = websocket.WebSocketApp(
                    ws_url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                app.run_forever(ping_interval=30, ping_timeout=10)
                backoff = 1.0
            except Exception as exc:
                with self._lock:
                    self._last_error = type(exc).__name__
                    self._connected = False
                logger.warning("Schwab streamer loop error (%s); reconnecting in %.1fs", type(exc).__name__, backoff)
            if self._stop_event.wait(backoff):
                break
            backoff = min(30.0, backoff * 2.0)

    def handle_message(self, raw_message: str) -> None:
        """Parse a Schwab Streamer JSON frame (also directly callable in unit tests)."""
        try:
            payload = json.loads(raw_message)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return

        now_ms = int(time.time() * 1000)

        for item in payload.get("notify") or []:
            if isinstance(item, dict) and item.get("heartbeat"):
                with self._lock:
                    self._last_heartbeat_ms = _inum(item.get("heartbeat")) or now_ms

        for resp in payload.get("response") or []:
            if not isinstance(resp, dict):
                continue
            if resp.get("service") == "ADMIN" and resp.get("command") == "LOGIN":
                code = _inum((resp.get("content") or {}).get("code"))
                if code == 0:
                    with self._lock:
                        self._connected = True
                        self._last_error = ""
                        quote_syms = sorted(self._quote_symbols)
                        book_map = {svc: sorted(syms) for svc, syms in self._book_symbols.items() if syms}
                    self._connected_event.set()
                    if quote_syms:
                        self._send_service_command("LEVELONE_EQUITIES", "SUBS", quote_syms, _L1_FIELDS)
                    for svc, syms in book_map.items():
                        self._send_service_command(svc, "SUBS", syms, _BOOK_FIELDS)
                else:
                    msg = f"LOGIN failed code={code}"
                    with self._lock:
                        self._last_error = msg[:300]
                        self._connected = False

        for frame in payload.get("data") or []:
            if not isinstance(frame, dict):
                continue
            service = str(frame.get("service") or "").upper()
            frame_ts = _inum(frame.get("timestamp")) or now_ms
            contents = frame.get("content") or []
            if service == "LEVELONE_EQUITIES":
                self._ingest_levelone_equities(contents, frame_ts=frame_ts, received_ms=now_ms)
            elif service in ("NASDAQ_BOOK", "NYSE_BOOK"):
                self._ingest_order_book(service, contents, frame_ts=frame_ts, received_ms=now_ms)

    def _ingest_levelone_equities(self, contents: List[Dict[str, Any]], *, frame_ts: int, received_ms: int) -> None:
        events: List[tuple[str, Dict[str, Any]]] = []
        with self._lock:
            for item in contents:
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("key") or item.get("0") or "").strip().upper()
                if not symbol:
                    continue
                quote = dict(self._quotes.get(symbol) or {"symbol": symbol, "quote_source": "schwab:stream"})
                bid = _fnum(item.get("1"))
                ask = _fnum(item.get("2"))
                last = _fnum(item.get("3"))
                bid_size = _fnum(item.get("4"))
                ask_size = _fnum(item.get("5"))
                volume = _fnum(item.get("8"))
                high = _fnum(item.get("10"))
                low = _fnum(item.get("11"))
                prev_close = _fnum(item.get("12"))
                open_px = _fnum(item.get("17"))
                net_change = _fnum(item.get("18"))
                net_pct = _fnum(item.get("42"))
                quote_time = _inum(item.get("34"))
                trade_time = _inum(item.get("35"))
                mark = _fnum(item.get("33"))
                regular_last = _fnum(item.get("29"))
                if regular_last is not None and regular_last > 0:
                    quote["regular_last"] = regular_last
                    quote["regular_trade_time"] = _inum(item.get("36"))
                for field, key in (("31", "regular_change"), ("43", "regular_pct")):
                    value = _fnum(item.get(field))
                    if value is not None:
                        quote[key] = value

                if bid is not None or ask is not None:
                    # A later trade tick must not advance the BBO event time.
                    quote["quote_timestamp"] = quote_time or 0
                if bid is not None and bid > 0:
                    quote["bid"] = bid
                if ask is not None and ask > 0:
                    quote["ask"] = ask
                if last is not None and last > 0:
                    quote["last"] = last
                    quote["timestamp"] = trade_time or quote_time
                elif mark is not None and mark > 0 and not quote.get("last"):
                    quote["last"] = mark
                    quote["timestamp"] = quote_time
                if bid_size is not None:
                    quote["bid_size"] = bid_size
                if ask_size is not None:
                    quote["ask_size"] = ask_size
                if volume is not None:
                    quote["volume"] = volume
                if high is not None and high > 0:
                    quote["high"] = high
                if low is not None and low > 0:
                    quote["low"] = low
                if prev_close is not None and prev_close > 0:
                    quote["previousClose"] = prev_close
                if open_px is not None and open_px > 0:
                    quote["open"] = open_px
                if net_change is not None:
                    quote["change"] = net_change
                if net_pct is not None:
                    quote["changePercent"] = net_pct
                if mark is not None and mark > 0:
                    quote["mark"] = mark

                # A bid/ask delta must never make an old trade appear current.
                if trade_time and quote.get("last"):
                    quote["timestamp"] = trade_time
                quote["received_at_ms"] = received_ms
                quote["stale"] = not quote.get("timestamp")
                self._quotes[symbol] = quote
                events.append((symbol, dict(quote)))
            listeners = list(self._listeners)

        for sym, snap in events:
            for cb in listeners:
                try:
                    cb("LEVELONE_EQUITIES", sym, snap)
                except Exception:
                    logger.debug("Schwab streamer listener raised", exc_info=True)

    def _ingest_order_book(self, service: str, contents: List[Dict[str, Any]], *, frame_ts: int, received_ms: int) -> None:
        events: List[tuple[str, Dict[str, Any]]] = []
        with self._lock:
            for item in contents:
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("key") or item.get("0") or "").strip().upper()
                if not symbol:
                    continue
                book_ts = _inum(item.get("1")) or frame_ts
                raw_bids = item.get("2") or []
                raw_asks = item.get("3") or []
                bids: List[List[float]] = []
                for level in raw_bids:
                    if not isinstance(level, dict):
                        continue
                    px = _fnum(level.get("0") if "0" in level else level.get("price"))
                    qty = _fnum(level.get("1") if "1" in level else level.get("volume"))
                    if px is not None and px > 0 and qty is not None and qty > 0:
                        bids.append([px, qty])
                asks: List[List[float]] = []
                for level in raw_asks:
                    if not isinstance(level, dict):
                        continue
                    px = _fnum(level.get("0") if "0" in level else level.get("price"))
                    qty = _fnum(level.get("1") if "1" in level else level.get("volume"))
                    if px is not None and px > 0 and qty is not None and qty > 0:
                        asks.append([px, qty])
                bids.sort(key=lambda row: row[0], reverse=True)
                asks.sort(key=lambda row: row[0])
                snapshot = {
                    "symbol": symbol,
                    "service": service,
                    "depth_level": "l2",
                    "bids": bids,
                    "asks": asks,
                    "timestamp": book_ts,
                    "received_at_ms": received_ms,
                    "quote_source": "schwab:stream",
                }
                self._books[symbol] = snapshot
                events.append((symbol, dict(snapshot)))
            listeners = list(self._listeners)

        for sym, snap in events:
            for cb in listeners:
                try:
                    cb(service, sym, snap)
                except Exception:
                    logger.debug("Schwab book listener raised", exc_info=True)
