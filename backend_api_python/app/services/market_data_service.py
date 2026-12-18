"""Provider routing and short-lived public market snapshots. No account access."""

import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import entry_points
from threading import Lock
from typing import Callable, Protocol


class MarketProvider(Protocol):
    def get_ticker(self, symbol: str) -> dict: ...

    def get_kline(self, symbol, timeframe, limit, before_time, after_time) -> list: ...


def timestamp_ms(value):
    try:
        stamp = float(value)
        if not math.isfinite(stamp) or stamp <= 0:
            return 0
        return int(stamp * 1000 if stamp < 1e11 else stamp)
    except (ValueError, TypeError, OverflowError):
        return 0


def scope_key(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def is_usdt_pair(symbol):
    base, _, quote = symbol.partition("/")
    return bool(base) and quote == "USDT" and base.isascii() and base.isalnum() and base == base.upper()


@dataclass(frozen=True)
class FeedRoute:
    market: str
    venue: str = ""
    product: str = ""

    @classmethod
    def of(cls, market, venue="", product=""):
        venue = str(venue or "").strip().lower()
        product = str(product or "").strip().lower()
        if market != "Crypto" and not venue and product == "spot":
            product = ""
        if market == "Crypto" and product in {"futures", "future", "perp", "perpetual"}:
            product = "swap"
        if market == "Crypto" and venue and not product:
            product = "swap"
        return cls(market, venue, product)


@dataclass(frozen=True)
class ProviderBinding:
    name: str
    factory: Callable[[], MarketProvider]


class _ProviderRoutes(dict):
    """Look up exact routes first, then the optional default US equity feed."""

    def get(self, route, default=None):
        binding = super().get(route)
        if binding is None and route.market == "USStock" and route.product in {"", "spot", "usstock"}:
            fallback = super().get(FeedRoute.of("USStock"))
            if fallback and fallback.name == "schwab":
                return fallback
        return binding if binding is not None else default


class MarketDataService:
    """Register deployment-wide feeds once at startup. Never use request-supplied factories."""

    def __init__(self):
        self._lock = Lock()
        self._providers = _ProviderRoutes()
        self.namespace = ""

    def register(self, route: FeedRoute, name: str, factory: Callable[[], MarketProvider]):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name) or name == "native":
            raise ValueError("Invalid provider name")
        if not callable(factory) or route != FeedRoute.of(route.market, route.venue, route.product):
            raise ValueError("Invalid market provider binding")
        with self._lock:
            if route in self._providers:
                raise ValueError("Duplicate market provider binding")
            self._providers[route] = ProviderBinding(name, factory)
            routes = sorted((r.market, r.venue, r.product, b.name) for r, b in self._providers.items())
            self.namespace = scope_key(routes)[:20]

    def reload_from_env(self, raw: str | None = None, *, us_stock_provider: str | None = None) -> None:
        """Rebuild route bindings in place after Admin Settings updates."""
        env_raw = os.getenv("QD_MARKET_DATA_ROUTES", "") if raw is None else raw
        rebuilt = self.configured(env_raw, us_stock_provider=us_stock_provider)
        with self._lock:
            old = self._providers
            self._providers = rebuilt._providers
            self.namespace = rebuilt.namespace
        for binding in old.values():
            if binding.name == "schwab" and hasattr(binding.factory, "close"):
                binding.factory.close()

    @classmethod
    def configured(cls, raw, *, us_stock_provider: str | None = None):
        """Load built-in or explicitly selected installed Python entry points. Configuration contains no secrets."""
        service = cls()
        selected_us = (os.getenv("US_STOCK_DATA_PROVIDER", "") if us_stock_provider is None
                       else us_stock_provider).strip().lower()
        if not raw.strip() and selected_us in {"", "native"}:
            return service
        from app.data_sources import DataSourceFactory

        plugins = list(entry_points(group="quantdinger.market_data"))
        if raw.strip():
            routes = json.loads(raw)
            if not isinstance(routes, list):
                raise ValueError("QD_MARKET_DATA_ROUTES must be an array")
            for spec in routes:
                if not isinstance(spec, dict) or set(spec) - {"market", "venue", "product", "provider"}:
                    raise ValueError("Invalid market data route")
                name = spec.get("provider")
                market = spec.get("market")
                matches = [plugin for plugin in plugins if plugin.name == name]
                builtin = _BUILTIN_PROVIDERS.get(str(name or ""))
                if builtin and (market != "USStock" or matches):
                    raise ValueError("The built-in Schwab feed requires an unambiguous USStock route")
                if market not in (*DataSourceFactory.CANONICAL_MARKETS, "Overview"):
                    raise ValueError("A route requires a market and exactly one installed provider")
                if len(matches) > 1 or (len(matches) == 0 and builtin is None):
                    raise ValueError("A route requires a market and exactly one installed provider")
                if any(not isinstance(spec.get(key, ""), str) for key in ("venue", "product")):
                    raise ValueError("Market route venue and product must be strings")
                if market == "Overview" and (spec.get("venue") or spec.get("product")):
                    raise ValueError("Overview routes have no venue or product")
                route = FeedRoute.of(market, spec.get("venue"), spec.get("product"))
                if market == "Crypto" and (not route.venue or not spec.get("product", "").strip()
                                           or route.product not in {"spot", "swap"}):
                    raise ValueError("Crypto routes require a venue and product")
                factory = (
                    _plugin_factory(matches[0], route)
                    if len(matches) == 1
                    else _callable_factory(builtin, route)
                )
                service.register(route, name, factory)

        if selected_us and selected_us != "native":
            us_route = FeedRoute.of("USStock")
            if us_route not in service._providers:
                builtin = _BUILTIN_PROVIDERS.get(selected_us)
                matches = [plugin for plugin in plugins if plugin.name == selected_us]
                if len(matches) > 1 or (builtin and matches):
                    raise ValueError("Ambiguous US stock provider")
                if len(matches) == 1:
                    service.register(us_route, selected_us, _plugin_factory(matches[0], us_route))
                elif builtin is not None:
                    service.register(us_route, selected_us, _callable_factory(builtin, us_route))
                else:
                    raise ValueError(f"Unknown US_STOCK_DATA_PROVIDER: {selected_us}")
        return service

    def resolve(self, market, venue, product, native):
        route = FeedRoute.of(market, venue, product)
        binding = self._providers.get(route)
        return binding.factory() if binding else native(route)

    def prefix(self, market, venue="", product=""):
        if not self._providers:
            return ""
        from app.data_sources import DataSourceFactory

        if market != "Overview":
            market = DataSourceFactory.normalize_market(market)
        binding = self._providers.get(FeedRoute.of(market, venue, product))
        return f"feed:{binding.name}:" if binding else ""

    @staticmethod
    def _stream_key(market, venue, product, symbol, instrument):
        if not instrument and market == "Crypto" and is_usdt_pair(symbol):
            if venue == "binance":
                instrument = symbol.replace("/", "")
            elif venue == "okx":
                instrument = symbol.replace("/", "-") + ("-SWAP" if product == "swap" else "")
        return "public-tick:v1:" + scope_key(market, venue, product, symbol, instrument or "")

    def publish_stream(self, market, venue, product, symbol, instrument, quote):
        from app.utils.cache import CacheManager

        if self.prefix(market, venue, product) or not self._fresh(quote):
            return
        key = self._stream_key(market, venue, product, symbol, instrument)
        CacheManager().set_newer_tick(key, quote, ttl=15)

    @staticmethod
    def _fresh(quote):
        if not isinstance(quote, dict) or quote.get("stale"):
            return False
        try:
            price = float(quote["price"])
            now = time.time() * 1000
            return math.isfinite(price) and price > 0 and all(
                0 <= now - int(quote[field]) <= 5000 for field in ("received_at_ms", "event_at_ms")
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    def stream_price(self, market, venue, product, symbol, instrument="", *, execution=False):
        from app.utils.cache import CacheManager

        if market != "Crypto" or not venue or not product or self.prefix(market, venue, product):
            return None
        cache = CacheManager()
        key = self._stream_key(market, venue, product, symbol, instrument)
        if execution and cache.is_redis:
            from app.config.redis_urls import cache_key
            try:
                value = json.loads(_fast_reader().get(cache_key(key)) or "null")
            except Exception:
                return None
        else:
            value = cache.get(key)
        if not self._fresh(value):
            return None
        if execution:
            if value.get("source") != "public_websocket":
                return None
            if time.time() * 1000 - min(int(value["event_at_ms"]), int(value["received_at_ms"])) > 1000:
                return None
        return value

    def execution_price(self, client, symbol, product, *, venue="", prefer_mark=False):
        """Use a verified native tick or the bound client. Never size from a display provider."""
        from app.services.live_trading.binance import BinanceFuturesClient
        from app.services.live_trading.binance_spot import BinanceSpotClient
        from app.services.live_trading.okx import OkxClient
        from app.services.live_trading.symbols import (
            to_binance_futures_symbol, to_okx_spot_inst_id, to_okx_swap_inst_id,
        )

        if not prefer_mark and is_usdt_pair(symbol):
            endpoint = str(getattr(client, "base_url", "")).rstrip("/")
            native_venue = {
                (BinanceFuturesClient, "https://fapi.binance.com", "swap"): "binance",
                (BinanceSpotClient, "https://api.binance.com", "spot"): "binance",
                (OkxClient, "https://www.okx.com", "swap"): "okx",
                (OkxClient, "https://www.okx.com", "spot"): "okx",
            }.get((type(client), endpoint, product))
            if native_venue and not getattr(client, "simulated_trading", False):
                tick = self.stream_price("Crypto", native_venue, product, symbol, execution=True)
                if tick:
                    return float(tick["price"])
        started = time.monotonic()
        if prefer_mark and hasattr(client, "get_mark_price"):
            ticker = {"markPrice": client.get_mark_price(symbol=symbol)}
        elif venue == "okx" or isinstance(client, OkxClient):
            inst = to_okx_spot_inst_id(symbol) if product == "spot" else to_okx_swap_inst_id(symbol)
            ticker = client.get_ticker(inst_id=inst)
            if ticker and ticker.get("instId") and ticker["instId"] != inst:
                return 0.0
        elif isinstance(client, BinanceFuturesClient):
            native = to_binance_futures_symbol(symbol)
            status, ticker, _ = client._request("GET", "/fapi/v1/ticker/price", params={"symbol": native})
            if status != 200 or not isinstance(ticker, dict) or ticker.get("symbol", native) != native:
                return 0.0
        elif hasattr(client, "get_ticker"):
            ticker = client.get_ticker(symbol=symbol)
        else:
            return 0.0

        if time.monotonic() - started > 5 or not isinstance(ticker, dict) or ticker.get("stale"):
            return 0.0
        now = int(time.time() * 1000)
        for field in ("event_at_ms", "received_at_ms", "timestamp", "ts", "time"):
            if ticker.get(field) is not None and not -1000 <= now - timestamp_ms(ticker[field]) <= 5000:
                return 0.0
        for key in ("last", "lastPr", "lastPx", "lastPrice", "close", "price", "markPrice"):
            try:
                price = float(ticker.get(key) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(price) and price > 0:
                return price
        return 0.0

    @staticmethod
    def order_book(session, *, loader, exchange_id, market_type, symbol, limit):
        from app.utils.request_guard import guarded_cached

        # Execution depth must always come from the selected venue.
        return guarded_cached(
            "public-book:v1:" + scope_key(exchange_id, market_type, symbol, limit),
            lambda: loader(session, exchange_id=exchange_id, market_type=market_type, symbol=symbol, limit=limit),
            namespace="public_order_book", ttl_sec=1, timeout_sec=8, allow_stale=False,
            max_concurrent=8, cache_if=lambda book: bool(book.get("bids") and book.get("asks")),
        )


@lru_cache(maxsize=1)
def _fast_reader():
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
    from app.config.redis_urls import cache_redis_url

    return redis.Redis.from_url(
        cache_redis_url(), socket_timeout=0.04, socket_connect_timeout=0.04,
        retry=Retry(NoBackoff(), 0),
    )


def _callable_factory(builder, route):
    lock = Lock()
    adapter = None

    def build():
        nonlocal adapter
        with lock:
            if adapter is None:
                candidate = builder(route)
                methods = ("get_market_overview",) if route.market == "Overview" else ("get_kline", "get_ticker")
                if not all(callable(getattr(candidate, method, None)) for method in methods):
                    raise TypeError("Market data provider must implement " + ", ".join(methods))
                adapter = candidate
        return adapter
    def close():
        with lock:
            if adapter is not None and callable(getattr(adapter, "close", None)):
                adapter.close()

    build.close = close
    return build


def _build_schwab_provider(route):
    from app.data_sources.schwab import build_schwab_market_provider

    return build_schwab_market_provider(route)


_BUILTIN_PROVIDERS = {
    "schwab": _build_schwab_provider,
}


def _plugin_factory(plugin, route):
    return _callable_factory(lambda r: plugin.load()(r), route)


market_data = MarketDataService.configured(os.getenv("QD_MARKET_DATA_ROUTES", ""))
