"""Charles Schwab Market Data API v1 adapter (REST quotes, batch quotes, price history, L1/L2 book, Streamer)."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import math
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote as url_quote

import requests
from requests.adapters import HTTPAdapter

from app.config.data_sources import SchwabMarketDataConfig
from app.data_sources.base import BaseDataSource
from app.data_sources.errors import MarketDataFailure
from app.services.market_schedule import is_equity_market_open, resample_equity_klines
from app.services.schwab_market_data.auth import (
    SchwabAuthError,
    SchwabTokenManager,
    get_schwab_token_manager,
)
from app.services.schwab_market_data.streamer import SchwabMarketStreamer
from app.utils.logger import get_logger

logger = get_logger(__name__)

_BATCH_QUOTE_CHUNK = 200
_SHARE_CLASS_DOT_RE = re.compile(r"^([A-Z]{1,5})\.([A-Z]{1,2})$")
_SCHWAB_TIMEFRAMES: Dict[str, Tuple[str, int, Optional[Tuple[int, int]]]] = {
    # canonical_tf -> (schwab_frequency_type, schwab_frequency, resample_(source_sec, target_sec) or None)
    "1m": ("minute", 1, None),
    "3m": ("minute", 1, (60, 180)),
    "5m": ("minute", 5, None),
    "15m": ("minute", 15, None),
    "30m": ("minute", 30, None),
    "1H": ("minute", 30, (1800, 3600)),
    "4H": ("minute", 30, (1800, 14400)),
    "1D": ("daily", 1, None),
    "1W": ("weekly", 1, None),
}

_VALID_PERIODS = {
    "day": (1, 2, 3, 4, 5, 10),
    "month": (1, 2, 3, 6),
    "year": (1, 2, 3, 5, 10, 15, 20),
}


def to_schwab_symbol(symbol: str) -> str:
    """Convert QuantDinger US equity symbols (e.g. BRK.B) to Schwab format (BRK/B)."""
    raw = str(symbol or "").strip().upper()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    match = _SHARE_CLASS_DOT_RE.match(raw)
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    return raw


def _canonical_timeframe(timeframe: str) -> str:
    tf = str(timeframe or "1D").strip()
    low = tf.lower()
    aliases = {
        "1m": "1m", "1min": "1m",
        "3m": "3m", "3min": "3m",
        "5m": "5m", "5min": "5m",
        "15m": "15m", "15min": "15m",
        "30m": "30m", "30min": "30m",
        "1h": "1H", "60m": "1H", "1hour": "1H",
        "4h": "4H", "240m": "4H",
        "1d": "1D", "d": "1D", "day": "1D", "daily": "1D",
        "1w": "1W", "w": "1W", "wk": "1W", "week": "1W", "weekly": "1W",
    }
    return aliases.get(low, tf)


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _epoch_ms(value: Any) -> int:
    num = _finite_float(value, 0.0)
    if num <= 0:
        return 0
    return int(num * 1000) if num < 1e11 else int(num)


def _utc_midnight_for_ny_trading_date(epoch_ms_val: int) -> int:
    """Normalize Schwab daily/weekly bar timestamp (ms) to UTC midnight of the US trading date."""
    from zoneinfo import ZoneInfo

    dt_utc = datetime.fromtimestamp(epoch_ms_val / 1000.0, tz=timezone.utc)
    # Schwab daily candles are commonly stamped at 05:00/06:00 UTC (US Central/Eastern midnight)
    # or 00:00 UTC. If already UTC midnight, preserve date; otherwise convert to New York date.
    if dt_utc.hour == 0 and dt_utc.minute == 0 and dt_utc.second == 0:
        trading_date = dt_utc.date()
    else:
        trading_date = dt_utc.astimezone(ZoneInfo("America/New_York")).date()
    return int(datetime(trading_date.year, trading_date.month, trading_date.day, tzinfo=timezone.utc).timestamp())


def _select_period(period_type: str, needed: int) -> int:
    allowed = _VALID_PERIODS[period_type]
    for candidate in allowed:
        if candidate >= needed:
            return candidate
    return allowed[-1]


class _SlidingWindowLimiter:
    """Thread-safe sliding-window rate limiter (e.g. 120 requests per 60 seconds)."""

    def __init__(self, max_calls: int = 120, period: float = 60.0) -> None:
        self._max_calls = max(1, int(max_calls))
        self._period = max(0.1, float(period))
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    def wait_if_needed(self) -> None:
        while True:
            sleep_for = 0.0
            with self._lock:
                now = time.monotonic()
                cutoff = now - self._period
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self._max_calls:
                    self._timestamps.append(now)
                    return
                sleep_for = max(0.01, (self._timestamps[0] + self._period) - now)
            time.sleep(sleep_for)


class SchwabMarketDataSource(BaseDataSource):
    """Thread-safe Charles Schwab Market Data v1 adapter compatible with QuantDinger MarketProvider."""

    name = "Schwab"

    def __init__(
        self,
        *,
        token_manager: Optional[SchwabTokenManager] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        rate_limit_per_min: Optional[int] = None,
        session: Optional[requests.Session] = None,
        streamer: Optional[SchwabMarketStreamer] = None,
        enable_streamer: Optional[bool] = None,
    ) -> None:
        self._token_manager = token_manager or get_schwab_token_manager()
        self._base_url = (base_url or SchwabMarketDataConfig.MARKET_DATA_BASE_URL).rstrip("/")
        self._timeout = float(timeout if timeout is not None else SchwabMarketDataConfig.TIMEOUT)
        limit = int(rate_limit_per_min if rate_limit_per_min is not None else SchwabMarketDataConfig.RATE_LIMIT_PER_MIN)
        self._rate_limiter = _SlidingWindowLimiter(max_calls=max(1, limit), period=60.0)
        self._session = session or self._build_isolated_session()
        self._streamer = streamer
        self._enable_streamer = (
            bool(enable_streamer)
            if enable_streamer is not None
            else SchwabMarketDataConfig.STREAMER_ENABLED
        )
        self._streamer_lock = threading.Lock()
        self._failure_lock = threading.Lock()
        self._last_failure: Optional[MarketDataFailure] = None

    @staticmethod
    def _build_isolated_session() -> requests.Session:
        # Never share the unauthenticated public_session() pool when sending Bearer tokens.
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        return sess

    @staticmethod
    def batch_wait_seconds(count: int) -> float:
        return min(30.0, max(15.0, 5.0 + max(0, int(count or 0)) * 0.05))

    def get_last_failure(self) -> Optional[MarketDataFailure]:
        with self._failure_lock:
            return self._last_failure

    def _record_failure(self, code: str, detail: str, *, retryable: bool = True) -> None:
        with self._failure_lock:
            self._last_failure = MarketDataFailure(
                code=code,
                message=f"Schwab market data unavailable ({code})",
                technical_detail=str(detail or "")[:400],
                exchange_id="schwab",
                retryable=retryable,
            )

    def _clear_failure(self) -> None:
        with self._failure_lock:
            self._last_failure = None

    def close(self) -> None:
        with self._streamer_lock:
            self._enable_streamer = False
            streamer, self._streamer = self._streamer, None
        if streamer is not None:
            streamer.stop()
        self._session.close()

    def _ensure_streamer(self) -> Optional[SchwabMarketStreamer]:
        if self._streamer is not None:
            return self._streamer
        if not self._enable_streamer:
            return None
        with self._streamer_lock:
            if self._streamer is None:
                self._streamer = SchwabMarketStreamer(self._token_manager, session=self._session)
                self._streamer.start()
            return self._streamer

    def subscribe_realtime(self, symbols: Iterable[str], *, include_book: bool = False, book_service: str = "NASDAQ_BOOK") -> Dict[str, Any]:
        """Start (if needed) and subscribe symbols on the official Schwab WebSocket Streamer."""
        mapped = [to_schwab_symbol(s) for s in symbols if str(s or "").strip()]
        with self._streamer_lock:
            if self._streamer is None:
                self._streamer = SchwabMarketStreamer(self._token_manager, session=self._session)
            streamer = self._streamer
        streamer.start()
        if mapped:
            streamer.subscribe_quotes(mapped)
            if include_book:
                streamer.subscribe_books(mapped, service=book_service)
        return streamer.status()

    def streamer_status(self) -> Dict[str, Any]:
        if self._streamer is None:
            return {"enabled": self._enable_streamer, "connected": False, "quote_subscriptions": [], "cached_quotes": 0}
        return {"enabled": True, **self._streamer.status()}

    def _get_json(self, path: str, *, params: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self._base_url}/{path.lstrip('/')}"
        token = ""

        for attempt in range(2):
            self._rate_limiter.wait_if_needed()
            try:
                token = (self._token_manager.get_valid_access_token(force_refresh=True, rejected_token=token)
                         if attempt else self._token_manager.get_valid_access_token())
            except SchwabAuthError as exc:
                denied = exc.status_code in (401, 403)
                code = "rate_limited" if exc.status_code == 429 else ("access_denied" if denied else "upstream_error")
                self._record_failure(code, f"Schwab OAuth HTTP {exc.status_code}", retryable=not denied)
                raise
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            try:
                resp = self._session.get(url, headers=headers, params=params, timeout=self._timeout)
            except requests.Timeout as exc:
                self._record_failure("timeout", f"Schwab request timed out: {path}", retryable=True)
                raise TimeoutError(f"Schwab market data request timed out ({path})") from exc
            except requests.RequestException as exc:
                self._record_failure("network_error", f"Schwab network error: {type(exc).__name__}", retryable=True)
                raise RuntimeError(f"Schwab market data network error: {type(exc).__name__}") from exc

            if resp.status_code == 401 and attempt == 0:
                continue

            if resp.status_code in (401, 403):
                self._record_failure("access_denied", f"Schwab HTTP {resp.status_code}", retryable=False)
                raise SchwabAuthError(
                    f"Schwab market data access denied (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    needs_reauth=(resp.status_code == 401),
                )

            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "")
                self._record_failure("rate_limited", f"Schwab HTTP 429 Retry-After={retry_after}", retryable=True)
                err = RuntimeError(f"Schwab market data rate limited (HTTP 429, Retry-After={retry_after or 'unknown'})")
                err.status_code = 429  # type: ignore[attr-defined]
                raise err

            if resp.status_code >= 400:
                self._record_failure("upstream_error", f"Schwab HTTP {resp.status_code} on {path}", retryable=resp.status_code >= 500)
                err = RuntimeError(f"Schwab market data HTTP {resp.status_code} on {path}")
                err.status_code = resp.status_code  # type: ignore[attr-defined]
                raise err

            try:
                data = resp.json()
            except ValueError as exc:
                self._record_failure("invalid_payload", f"Invalid JSON from Schwab on {path}", retryable=True)
                raise RuntimeError(f"Schwab market data returned invalid JSON on {path}") from exc

            self._clear_failure()
            return data

        raise SchwabAuthError("Schwab authentication retry exhausted", status_code=401, needs_reauth=True)

    @staticmethod
    def _normalize_quote_entry(
        requested_symbol: str,
        entry: Dict[str, Any],
        *,
        in_regular_session: Optional[bool] = None,
        prefer_extended_last: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(entry, dict):
            return None
        quote = entry.get("quote") if isinstance(entry.get("quote"), dict) else entry
        regular = entry.get("regular") if isinstance(entry.get("regular"), dict) else {}
        reference = entry.get("reference") if isinstance(entry.get("reference"), dict) else {}

        last_price = _finite_float(quote.get("lastPrice"), 0.0)
        mark_price = _finite_float(quote.get("mark"), 0.0)
        bid = _finite_float(quote.get("bidPrice"), 0.0)
        ask = _finite_float(quote.get("askPrice"), 0.0)
        bid_size = _finite_float(quote.get("bidSize"), 0.0)
        ask_size = _finite_float(quote.get("askSize"), 0.0)
        prev_close = _finite_float(quote.get("closePrice"), 0.0)
        open_px = _finite_float(quote.get("openPrice"), 0.0)
        high_px = _finite_float(quote.get("highPrice"), 0.0)
        low_px = _finite_float(quote.get("lowPrice"), 0.0)
        volume = _finite_float(quote.get("totalVolume"), 0.0)
        net_change = _finite_float(quote.get("netChange"), 0.0)
        net_pct = _finite_float(quote.get("netPercentChange"), 0.0)

        trade_time = _epoch_ms(quote.get("tradeTime"))
        quote_time = _epoch_ms(quote.get("quoteTime"))
        regular_last = _finite_float(regular.get("regularMarketLastPrice"), 0.0)
        regular_change = _finite_float(regular.get("regularMarketNetChange"), 0.0)
        regular_pct = _finite_float(regular.get("regularMarketPercentChange"), 0.0)
        regular_trade_time = _epoch_ms(regular.get("regularMarketTradeTime"))

        if in_regular_session is None:
            try:
                in_regular_session = is_equity_market_open("USStock")
            except Exception:
                in_regular_session = True
        if prefer_extended_last is None:
            prefer_extended_last = SchwabMarketDataConfig.PREFER_EXTENDED_LAST

        raw_event_ts = trade_time or quote_time or regular_trade_time
        extended_last = last_price or mark_price
        if not in_regular_session and not prefer_extended_last and regular_last > 0 and regular_trade_time > 0:
            primary_last = regular_last
            primary_ts = regular_trade_time
            primary_change = regular_change if regular_change else net_change
            primary_pct = regular_pct if regular_pct else net_pct
            session_label = "extended"
        else:
            primary_last = last_price or regular_last or mark_price
            primary_ts = raw_event_ts if last_price else (regular_trade_time if regular_last else quote_time)
            primary_change = net_change if net_change else regular_change
            primary_pct = net_pct if net_pct else regular_pct
            session_label = "regular" if in_regular_session else "extended"

        if primary_last <= 0:
            return None

        now_ms = int(time.time() * 1000)
        return {
            "symbol": requested_symbol,
            "last": primary_last,
            "close": primary_last,
            "open": open_px,
            "high": high_px,
            "low": low_px,
            "previousClose": prev_close,
            "change": primary_change,
            "changePercent": primary_pct,
            "volume": volume,
            "quote_timestamp": quote_time,
            "bid": bid,
            "ask": ask,
            "bid_size": bid_size,
            "ask_size": ask_size,
            "mark": mark_price or primary_last,
            "regular_last": regular_last or primary_last,
            "regular_trade_time": regular_trade_time,
            "extended_last": extended_last or primary_last,
            "extended_timestamp": raw_event_ts,
            "market_session": session_label,
            "exchange": str(reference.get("exchangeName") or reference.get("exchange") or ""),
            "timestamp": primary_ts,
            "received_at_ms": now_ms,
            "stale": primary_ts <= 0,
            "quote_source": "schwab:quote",
        }

    def get_tickers(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Batch fetch US equity quotes via Schwab Streamer cache + REST /marketdata/v1/quotes."""
        requested = [str(s or "").strip() for s in (symbols or []) if str(s or "").strip()]
        if not requested:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        missing: List[Tuple[str, str]] = []
        streamer = self._ensure_streamer()
        stream_max_age = SchwabMarketDataConfig.STREAM_MAX_AGE_SECONDS

        try:
            in_rth = is_equity_market_open("USStock")
        except Exception:
            in_rth = True

        if streamer is not None:
            streamer.subscribe_quotes(to_schwab_symbol(symbol) for symbol in requested)
        for orig in requested:
            schwab_sym = to_schwab_symbol(orig)
            if streamer is not None:
                cached = streamer.get_quote(schwab_sym, max_age_sec=stream_max_age)
                if cached and _finite_float(cached.get("last"), 0.0) > 0:
                    if (not in_rth and not SchwabMarketDataConfig.PREFER_EXTENDED_LAST
                            and cached.get("regular_last") and cached.get("regular_trade_time")):
                        cached.update(
                            extended_last=cached["last"], extended_timestamp=cached["timestamp"],
                            last=cached["regular_last"], timestamp=cached["regular_trade_time"],
                            change=cached.get("regular_change", 0), changePercent=cached.get("regular_pct", 0),
                        )
                    results[orig] = {**cached, "symbol": orig}
                    continue
            missing.append((orig, schwab_sym))

        if not missing:
            return results

        # Deduplicate Schwab symbols while preserving all original caller keys.
        schwab_to_orig: Dict[str, List[str]] = {}
        for orig, schwab_sym in missing:
            schwab_to_orig.setdefault(schwab_sym, []).append(orig)
        unique_schwab = list(schwab_to_orig.keys())

        for offset in range(0, len(unique_schwab), _BATCH_QUOTE_CHUNK):
            chunk = unique_schwab[offset:offset + _BATCH_QUOTE_CHUNK]
            payload = self._get_json(
                "quotes",
                params={
                    "symbols": ",".join(chunk),
                    "fields": "quote,reference,regular",
                    "indicative": "false",
                },
            )
            if not isinstance(payload, dict):
                continue
            for schwab_sym in chunk:
                entry = payload.get(schwab_sym)
                if not isinstance(entry, dict):
                    continue
                for orig in schwab_to_orig.get(schwab_sym, []):
                    normalized = self._normalize_quote_entry(orig, entry, in_regular_session=in_rth)
                    if normalized:
                        results[orig] = normalized

        return results

    def get_ticker(self, symbol: str) -> Dict[str, Any]:
        clean = str(symbol or "").strip()
        if not clean:
            return {}
        batch = self.get_tickers([clean])
        return batch.get(clean, {})

    def get_order_book(self, symbol: str, *, venue: str = "auto", limit: int = 10) -> Dict[str, Any]:
        """Return Level 2 book from Schwab Streamer when active, else Level 1 top-of-book from /quotes."""
        clean = str(symbol or "").strip()
        if not clean:
            return {}
        schwab_sym = to_schwab_symbol(clean)
        cap = max(1, min(int(limit or 10), 50))
        streamer = self._ensure_streamer()
        if streamer is not None:
            book = streamer.get_book(schwab_sym, max_age_sec=SchwabMarketDataConfig.STREAM_MAX_AGE_SECONDS)
            if book:
                return {
                    **book,
                    "symbol": clean,
                    "bids": book.get("bids", [])[:cap],
                    "asks": book.get("asks", [])[:cap],
                }
        quote = self.get_ticker(clean)
        if not quote:
            return {}
        bid = _finite_float(quote.get("bid"), 0.0)
        ask = _finite_float(quote.get("ask"), 0.0)
        bid_size = _finite_float(quote.get("bid_size"), 0.0)
        ask_size = _finite_float(quote.get("ask_size"), 0.0)
        return {
            "symbol": clean,
            "service": "LEVELONE_EQUITIES" if venue == "auto" else venue,
            "depth_level": "l1",
            "bids": [[bid, bid_size]] if bid > 0 else [],
            "asks": [[ask, ask_size]] if ask > 0 else [],
            "timestamp": int(quote.get("timestamp") or 0),
            "received_at_ms": int(quote.get("received_at_ms") or int(time.time() * 1000)),
            "quote_source": str(quote.get("quote_source") or "schwab:quote"),
        }

    def get_kline(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
        *,
        need_extended_hours: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch historical OHLCV bars via Schwab /marketdata/v1/pricehistory."""
        clean = str(symbol or "").strip()
        if not clean:
            return []
        tf = _canonical_timeframe(timeframe)
        spec = _SCHWAB_TIMEFRAMES.get(tf)
        if spec is None:
            raise ValueError(f"Unsupported Schwab timeframe: {timeframe}")

        freq_type, freq_val, resample_spec = spec
        schwab_sym = to_schwab_symbol(clean)
        req_limit = max(1, int(limit or 100))

        params: Dict[str, Any] = {
            "symbol": schwab_sym,
            "frequencyType": freq_type,
            "frequency": freq_val,
            "needExtendedHoursData": "true" if need_extended_hours else "false",
            "needPreviousClose": "false",
        }

        now_sec = int(time.time())
        end_sec = int(before_time) if before_time is not None else now_sec
        if after_time is not None:
            start_sec = int(after_time)
            if end_sec <= start_sec:
                return []
            params["periodType"] = "day" if freq_type == "minute" else "year"
            params["startDate"] = start_sec * 1000
            params["endDate"] = end_sec * 1000
        elif before_time is not None:
            # Estimate lookback span ending at before_time.
            effective_bars = req_limit * (int(resample_spec[1] / resample_spec[0]) if resample_spec else 1)
            if freq_type == "minute":
                # ~390 trading minutes/day; buffer weekends & holidays by 2.2x
                bars_per_day = max(1, 390 // freq_val)
                trading_days = max(2, math.ceil(effective_bars / bars_per_day) + 2)
                span_sec = int(trading_days * 2.2 * 86400)
                params["periodType"] = "day"
            elif freq_type == "daily":
                span_sec = int(max(10, effective_bars * 1.6 + 10) * 86400)
                params["periodType"] = "year"
            else:
                span_sec = int(max(30, effective_bars * 8 + 14) * 86400)
                params["periodType"] = "year"
            params["startDate"] = max(0, end_sec - span_sec) * 1000
            params["endDate"] = end_sec * 1000
        else:
            effective_bars = req_limit * (int(resample_spec[1] / resample_spec[0]) if resample_spec else 1)
            if freq_type == "minute":
                bars_per_day = max(1, 390 // freq_val)
                needed_days = max(1, math.ceil(effective_bars / bars_per_day) + 1)
                params["periodType"] = "day"
                params["period"] = _select_period("day", needed_days)
            elif freq_type == "daily":
                needed_years = max(1, math.ceil(effective_bars / 252.0))
                params["periodType"] = "year"
                params["period"] = _select_period("year", needed_years)
            else:
                needed_years = max(1, math.ceil(effective_bars / 52.0))
                params["periodType"] = "year"
                params["period"] = _select_period("year", needed_years)

        payload = self._get_json("pricehistory", params=params)
        if not isinstance(payload, dict):
            return []
        candles = payload.get("candles") or []
        if not isinstance(candles, list) or not candles:
            return []

        dedup: Dict[int, Dict[str, Any]] = {}
        is_daily_or_weekly = freq_type in ("daily", "weekly")
        for row in candles:
            if not isinstance(row, dict):
                continue
            dt_ms = _epoch_ms(row.get("datetime"))
            if dt_ms <= 0:
                continue
            o = _finite_float(row.get("open"), 0.0)
            h = _finite_float(row.get("high"), 0.0)
            l = _finite_float(row.get("low"), 0.0)
            c = _finite_float(row.get("close"), 0.0)
            v = max(0.0, _finite_float(row.get("volume"), 0.0))
            if o <= 0 or h <= 0 or l <= 0 or c <= 0:
                continue
            bar_time = _utc_midnight_for_ny_trading_date(dt_ms) if is_daily_or_weekly else int(dt_ms // 1000)
            dedup[bar_time] = {
                "time": bar_time,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v,
            }

        ordered = [dedup[ts] for ts in sorted(dedup.keys())]
        if resample_spec is not None and ordered:
            ordered = resample_equity_klines(ordered, "USStock", resample_spec[0], resample_spec[1])

        return self.filter_and_limit(
            ordered,
            limit=req_limit,
            before_time=before_time,
            after_time=after_time,
            truncate=(after_time is None),
        )

    def get_market_hours(self, *, markets: str = "equity", date: Optional[str] = None) -> Dict[str, Any]:
        """Query official Schwab /marketdata/v1/markets hours endpoint."""
        params: Dict[str, Any] = {"markets": str(markets or "equity")}
        if date:
            params["date"] = str(date)
        data = self._get_json("markets", params=params)
        return data if isinstance(data, dict) else {}

    def get_option_chain(self, symbol: str, **params: Any) -> Dict[str, Any]:
        """Pass-through to official Schwab /marketdata/v1/chains endpoint."""
        query = {"symbol": to_schwab_symbol(symbol), **{k: v for k, v in params.items() if v is not None}}
        data = self._get_json("chains", params=query)
        return data if isinstance(data, dict) else {}

    def get_movers(self, index_symbol: str = "$SPX", *, sort: str = "PERCENT_CHANGE_UP", frequency: int = 0) -> Any:
        """Pass-through to official Schwab /marketdata/v1/movers/{symbol_id} endpoint."""
        encoded = url_quote(str(index_symbol or "$SPX").strip(), safe="")
        return self._get_json(f"movers/{encoded}", params={"sort": sort, "frequency": int(frequency)})


def build_schwab_market_provider(route=None) -> SchwabMarketDataSource:
    """Factory compatible with QuantDinger MarketDataService entry points."""
    del route
    return SchwabMarketDataSource()
