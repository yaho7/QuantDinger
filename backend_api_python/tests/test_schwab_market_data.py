"""Tests for Charles Schwab Market Data provider (OAuth2, REST, Streamer, Routing, Admin API)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import time
from unittest.mock import MagicMock, patch

import pytest

from app.data_sources.schwab import SchwabMarketDataSource, to_schwab_symbol
from app.services.market_data_service import FeedRoute, MarketDataService
from app.services.market_schedule import valid_us_portfolio_mark
from app.services.schwab_market_data.auth import (
    SchwabAuthError,
    SchwabTokenManager,
    SchwabTokenState,
    parse_authorization_code,
)
from app.services.schwab_market_data.streamer import SchwabMarketStreamer


def _mock_response(status_code: int, payload, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.headers = dict(headers or {})
    resp.raise_for_status.side_effect = (
        None if status_code < 400 else RuntimeError(f"HTTP {status_code}")
    )
    return resp


def test_parse_authorization_code_accepts_raw_or_redirect_url():
    assert parse_authorization_code("abc123") == "abc123"
    assert (
        parse_authorization_code("https://127.0.0.1/?code=C0.b2F1dGgy%40xyz&session=123")
        == "C0.b2F1dGgy@xyz"
    )
    with pytest.raises(ValueError):
        parse_authorization_code("https://127.0.0.1/?session=123")


def test_token_manager_exchange_refresh_file_and_schwab_py_compat(tmp_path):
    token_file = tmp_path / "schwab_tokens.json"
    session = MagicMock()
    session.post.side_effect = [
        _mock_response(200, {
            "access_token": "acc-initial",
            "refresh_token": "ref-initial",
            "expires_in": 1800,
            "token_type": "Bearer",
        }),
        _mock_response(200, {
            "access_token": "acc-refreshed",
            "expires_in": 1800,
            "token_type": "Bearer",
        }),
    ]
    mgr = SchwabTokenManager(
        app_key="app-key",
        app_secret="app-secret",
        callback_url="https://127.0.0.1",
        token_path=str(token_file),
        storage_mode="file",
        session=session,
    )
    url = mgr.build_authorize_url(state="st-1")
    assert "api.schwabapi.com/v1/oauth/authorize" in url
    assert "client_id=app-key" in url

    state = mgr.exchange_authorization_code("https://127.0.0.1/?code=auth-code-1")
    assert state.access_token == "acc-initial"
    assert state.refresh_token == "ref-initial"
    assert token_file.exists()

    # Valid cached access token returns without HTTP refresh
    assert mgr.get_valid_access_token() == "acc-initial"
    assert session.post.call_count == 1

    # Forced refresh rotates access token while preserving 7-day refresh token
    assert mgr.get_valid_access_token(force_refresh=True) == "acc-refreshed"
    assert session.post.call_count == 2
    diag = mgr.status()
    assert diag["configured"] is True
    assert diag["has_access_token"] is True
    assert diag["has_refresh_token"] is True
    assert diag["needs_reauth"] is False
    assert "acc-refreshed" not in json.dumps(diag)
    assert "ref-initial" not in json.dumps(diag)

    # Reading schwab-py token file format works cleanly
    schwab_py_file = tmp_path / "schwab_py.json"
    now = time.time()
    schwab_py_file.write_text(json.dumps({
        "creation_timestamp": int(now),
        "token": {
            "access_token": "from-schwab-py",
            "refresh_token": "ref-schwab-py",
            "expires_in": 1800,
            "expires_at": now + 1800,
            "token_type": "Bearer",
        },
    }), encoding="utf-8")
    mgr2 = SchwabTokenManager(
        app_key="app-key",
        app_secret="app-secret",
        token_path=str(schwab_py_file),
        storage_mode="file",
        session=MagicMock(),
    )
    assert mgr2.get_valid_access_token() == "from-schwab-py"


def test_token_manager_expired_7day_refresh_raises_auth_error():
    mgr = SchwabTokenManager(
        app_key="app-key",
        app_secret="app-secret",
        storage_mode="memory",
        session=MagicMock(),
    )
    mgr.set_token_state(
        SchwabTokenState(
            access_token="expired-acc",
            refresh_token="expired-ref",
            expires_at=time.time() - 60,
            refresh_expires_at=time.time() - 10,
            updated_at=time.time() - 100,
        ),
        persist=False,
    )
    with pytest.raises(SchwabAuthError) as exc_info:
        mgr.get_valid_access_token()
    assert exc_info.value.status_code == 401
    assert exc_info.value.needs_reauth is True


def test_schwab_quotes_batch_symbol_mapping_and_freshness():
    assert to_schwab_symbol("USStock:BRK.B") == "BRK/B"
    assert to_schwab_symbol("AAPL") == "AAPL"

    session = MagicMock()
    # Wednesday 2026-11-25 15:00 UTC (10:00 ET, inside NYSE regular session)
    rth_ts_ms = int(datetime(2026, 11, 25, 14, 59, 55, tzinfo=timezone.utc).timestamp() * 1000)
    session.get.return_value = _mock_response(200, {
        "AAPL": {
            "quote": {
                "lastPrice": 225.50,
                "bidPrice": 225.49,
                "askPrice": 225.51,
                "bidSize": 300,
                "askSize": 400,
                "openPrice": 224.0,
                "highPrice": 226.1,
                "lowPrice": 223.8,
                "closePrice": 223.5,
                "netChange": 2.0,
                "netPercentChange": 0.895,
                "totalVolume": 12500000,
                "tradeTime": rth_ts_ms,
                "quoteTime": rth_ts_ms,
            },
            "regular": {
                "regularMarketLastPrice": 225.50,
                "regularMarketTradeTime": rth_ts_ms,
            },
            "reference": {"exchangeName": "NASDAQ"},
        },
        "BRK/B": {
            "quote": {
                "lastPrice": 460.25,
                "bidPrice": 460.20,
                "askPrice": 460.30,
                "tradeTime": rth_ts_ms,
            },
            "regular": {
                "regularMarketLastPrice": 460.25,
                "regularMarketTradeTime": rth_ts_ms,
            },
        },
    })

    mgr = MagicMock()
    mgr.get_valid_access_token.return_value = "valid-token"
    source = SchwabMarketDataSource(token_manager=mgr, session=session, enable_streamer=False)

    with patch("app.data_sources.schwab.is_equity_market_open", return_value=True):
        quotes = source.get_tickers(["AAPL", "BRK.B"])

    assert set(quotes.keys()) == {"AAPL", "BRK.B"}
    assert quotes["AAPL"]["last"] == pytest.approx(225.50)
    assert quotes["AAPL"]["bid"] == pytest.approx(225.49)
    assert quotes["AAPL"]["ask"] == pytest.approx(225.51)
    assert quotes["AAPL"]["timestamp"] == rth_ts_ms
    assert quotes["AAPL"]["quote_timestamp"] == rth_ts_ms
    assert quotes["AAPL"]["stale"] is False
    assert quotes["AAPL"]["quote_source"] == "schwab:quote"
    assert quotes["BRK.B"]["last"] == pytest.approx(460.25)

    # Confirm returned timestamp passes QuantDinger's US portfolio mark check
    check_now = datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc)
    assert valid_us_portfolio_mark(quotes["AAPL"]["timestamp"] / 1000.0, now=check_now) is True


def test_schwab_quotes_outside_rth_preserves_regular_close_and_extended_fields():
    session = MagicMock()
    regular_close_ms = int(datetime(2026, 11, 25, 20, 59, 55, tzinfo=timezone.utc).timestamp() * 1000)
    after_hours_ms = int(datetime(2026, 11, 25, 22, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)
    session.get.return_value = _mock_response(200, {
        "AAPL": {
            "quote": {
                "lastPrice": 227.10,
                "bidPrice": 227.00,
                "askPrice": 227.20,
                "tradeTime": after_hours_ms,
            },
            "regular": {
                "regularMarketLastPrice": 225.50,
                "regularMarketTradeTime": regular_close_ms,
            },
        }
    })
    mgr = MagicMock()
    mgr.get_valid_access_token.return_value = "valid-token"
    source = SchwabMarketDataSource(token_manager=mgr, session=session, enable_streamer=False)

    with patch("app.data_sources.schwab.is_equity_market_open", return_value=False):
        q = source.get_ticker("AAPL")

    assert q["last"] == pytest.approx(225.50)
    assert q["timestamp"] == regular_close_ms
    assert q["extended_last"] == pytest.approx(227.10)
    assert q["extended_timestamp"] == after_hours_ms
    assert q["bid"] == pytest.approx(227.00)
    assert q["ask"] == pytest.approx(227.20)
    assert valid_us_portfolio_mark(q["timestamp"] / 1000.0, now=datetime(2026, 11, 25, 22, 31, 0, tzinfo=timezone.utc)) is True


def test_schwab_pricehistory_daily_utc_midnight_and_intraday_resample():
    session = MagicMock()
    # Schwab daily candle stamped at 05:00 UTC (US Eastern midnight) -> must normalize to UTC midnight.
    d1_ms = int(datetime(2026, 11, 24, 5, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    d2_ms = int(datetime(2026, 11, 25, 5, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    session.get.return_value = _mock_response(200, {
        "symbol": "AAPL",
        "empty": False,
        "candles": [
            {"datetime": d1_ms, "open": 220.0, "high": 222.0, "low": 219.5, "close": 221.5, "volume": 1000000},
            {"datetime": d2_ms, "open": 221.5, "high": 225.0, "low": 221.0, "close": 224.8, "volume": 1200000},
        ],
    })
    mgr = MagicMock()
    mgr.get_valid_access_token.return_value = "valid-token"
    source = SchwabMarketDataSource(token_manager=mgr, session=session, enable_streamer=False)

    bars = source.get_kline("AAPL", "1D", 10)
    assert len(bars) == 2
    assert bars[0]["time"] == int(datetime(2026, 11, 24, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    assert bars[1]["time"] == int(datetime(2026, 11, 25, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    assert bars[1]["close"] == pytest.approx(224.8)

    # Test 1H resampling from Schwab's 30m bars (NYSE regular open 14:30 UTC -> 14:30 & 15:00 -> one 1H bar)
    m1_ms = int(datetime(2026, 11, 25, 14, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)
    m2_ms = int(datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    session.get.return_value = _mock_response(200, {
        "symbol": "AAPL",
        "candles": [
            {"datetime": m1_ms, "open": 224.0, "high": 225.0, "low": 223.5, "close": 224.5, "volume": 500},
            {"datetime": m2_ms, "open": 224.5, "high": 226.0, "low": 224.2, "close": 225.8, "volume": 700},
        ],
    })
    hourly = source.get_kline("AAPL", "1H", 5)
    assert len(hourly) == 1
    assert hourly[0]["open"] == pytest.approx(224.0)
    assert hourly[0]["high"] == pytest.approx(226.0)
    assert hourly[0]["low"] == pytest.approx(223.5)
    assert hourly[0]["close"] == pytest.approx(225.8)
    assert hourly[0]["volume"] == pytest.approx(1200.0)


def test_schwab_401_retry_and_429_rate_limit_failure():
    session = MagicMock()
    session.get.side_effect = [
        _mock_response(401, {"error": "expired"}),
        _mock_response(200, {"AAPL": {"quote": {"lastPrice": 210.0, "tradeTime": int(time.time() * 1000)}}}),
    ]
    mgr = MagicMock()
    mgr.get_valid_access_token.side_effect = ["stale-tok", "fresh-tok"]
    source = SchwabMarketDataSource(token_manager=mgr, session=session, enable_streamer=False)

    with patch("app.data_sources.schwab.is_equity_market_open", return_value=True):
        q = source.get_ticker("AAPL")
    assert q["last"] == pytest.approx(210.0)
    assert mgr.get_valid_access_token.call_count == 2

    # 429 records structured rate_limited failure
    session.get.side_effect = [_mock_response(429, {"error": "rate limit"}, headers={"Retry-After": "10"})]
    mgr.get_valid_access_token.side_effect = ["fresh-tok"]
    with pytest.raises(RuntimeError) as exc_info:
        source.get_ticker("AAPL")
    assert getattr(exc_info.value, "status_code", None) == 429
    failure = source.get_last_failure()
    assert failure is not None and failure.code == "rate_limited"


def test_schwab_streamer_parses_levelone_and_nasdaq_l2_book():
    mgr = MagicMock()
    streamer = SchwabMarketStreamer(mgr)
    now_ms = int(time.time() * 1000)

    streamer.handle_message(json.dumps({
        "notify": [{"heartbeat": str(now_ms)}],
        "data": [
            {
                "service": "LEVELONE_EQUITIES",
                "timestamp": now_ms,
                "content": [{
                    "key": "AAPL",
                    "1": 225.48,
                    "2": 225.52,
                    "3": 225.50,
                    "4": 200,
                    "5": 350,
                    "8": 9000000,
                    "34": now_ms,
                    "35": now_ms,
                }],
            },
            {
                "service": "NASDAQ_BOOK",
                "timestamp": now_ms,
                "content": [{
                    "key": "AAPL",
                    "1": now_ms,
                    "2": [{"0": 225.48, "1": 200}, {"0": 225.47, "1": 500}],
                    "3": [{"0": 225.52, "1": 350}, {"0": 225.55, "1": 600}],
                }],
            },
        ],
    }))

    source = SchwabMarketDataSource(token_manager=mgr, streamer=streamer, enable_streamer=True)
    # Serves directly from streamer cache without HTTP call
    q = source.get_ticker("AAPL")
    assert q["last"] == pytest.approx(225.50)
    assert q["bid"] == pytest.approx(225.48)
    assert q["quote_source"] == "schwab:stream"

    book = source.get_order_book("AAPL", limit=5)
    assert book["depth_level"] == "l2"
    assert book["bids"] == [[225.48, 200.0], [225.47, 500.0]]
    assert book["asks"] == [[225.52, 350.0], [225.55, 600.0]]


def test_market_data_service_builtin_schwab_routing_decoupled_from_brokers():
    svc1 = MarketDataService.configured('[{"market":"USStock","provider":"schwab"}]', us_stock_provider="")
    assert svc1.prefix("USStock") == "feed:schwab:"
    assert svc1.prefix("Crypto", "binance", "spot") == ""
    adapter = svc1.resolve("USStock", "", "", lambda _r: None)
    assert isinstance(adapter, SchwabMarketDataSource)

    # Shorthand US_STOCK_DATA_PROVIDER=schwab also isolates cache prefix
    svc2 = MarketDataService.configured("", us_stock_provider="schwab")
    assert svc2.prefix("USStock") == "feed:schwab:"
    assert svc2.resolve("USStock", "", "", lambda _r: None).__class__ is SchwabMarketDataSource


def test_schwab_admin_routes_require_admin_and_redact_secrets(client, monkeypatch):
    monkeypatch.setenv("SCHWAB_TOKEN_STORAGE", "memory")
    from app.utils.auth import generate_token

    user_token = generate_token(user_id=2, username="normaluser", role="user")
    admin_token = generate_token(user_id=1, username="admin", role="admin")

    with patch("app.utils.auth.verify_token") as mock_verify:
        mock_verify.return_value = {"user_id": 2, "_verified_username": "normaluser", "_verified_user_role": "user"}
        resp_user = client.get("/api/market/schwab/status", headers={"Authorization": f"Bearer {user_token}"})
        assert resp_user.status_code == 403

        mock_verify.return_value = {"user_id": 1, "_verified_username": "admin", "_verified_user_role": "admin"}
        resp_admin = client.get("/api/market/schwab/status", headers={"Authorization": f"Bearer {admin_token}"})
        assert resp_admin.status_code == 200
        body = resp_admin.get_json()
        assert body["code"] == 1
        assert "oauth" in body["data"]
        assert "streamer" in body["data"]
        assert "access_token" not in json.dumps(body["data"]) or '"has_access_token"' in json.dumps(body["data"])


def test_encrypted_file_survives_restart_and_rotation_preserves_deadline(tmp_path):
    path = tmp_path / "token.enc"
    session = MagicMock()
    session.post.return_value = _mock_response(200, {"access_token": "new", "refresh_token": "rotated"})
    config = dict(app_key="key", app_secret="secret", token_path=str(path), session=session)
    deadline = time.time() + 3600
    initial = SchwabTokenState(access_token="old", refresh_token="sensitive", refresh_expires_at=deadline)
    SchwabTokenManager(**config).set_token_state(initial)
    assert "sensitive" not in path.read_text()
    assert path.stat().st_mode & 0o077 == 0
    assert SchwabTokenManager(**config).get_valid_access_token() == "new"
    assert SchwabTokenManager(**config).status()["refresh_expires_at"] == int(deadline)
    session.post.assert_called_once()


def test_db_refresh_uses_encrypted_json_and_reloads_in_another_manager():
    db = MagicMock()
    cur = db.cursor.return_value
    row = {}

    def execute(sql, params):
        if "INSERT INTO qd_market_provider_tokens" in sql:
            row["encrypted_blob"] = params[1]

    cur.execute.side_effect = execute
    cur.fetchone.side_effect = lambda: row
    session = MagicMock()
    session.post.return_value = _mock_response(200, {"access_token": "db-access", "refresh_token": "db-refresh"})
    config = dict(app_key="key", app_secret="secret", storage_mode="db", session=session)
    with patch("app.utils.db.get_db_connection") as connection:
        connection.return_value.__enter__.return_value = db
        SchwabTokenManager(**config).exchange_authorization_code("one-time-code")
        assert "db-access" not in row["encrypted_blob"]
        assert SchwabTokenManager(**config).get_valid_access_token() == "db-access"
        session.post.assert_called_once()
        cur.execute.side_effect = RuntimeError("database unavailable")
        with pytest.raises(SchwabAuthError, match="storage"):
            SchwabTokenManager(**config).force_refresh()
        session.post.assert_called_once()


def test_db_commit_failure_is_not_success_or_retried():
    session = MagicMock()
    session.post.return_value = _mock_response(200, {"access_token": "new", "refresh_token": "rotated"})
    mgr = SchwabTokenManager(app_key="key", app_secret="secret", storage_mode="db", session=session)
    mgr.set_token_state(SchwabTokenState(refresh_token="original"), persist=False)
    with patch("app.utils.db.get_db_connection") as connection:
        db = connection.return_value.__enter__.return_value
        db.cursor.return_value.fetchone.return_value = None
        db.commit.side_effect = RuntimeError("write failed")
        with pytest.raises(SchwabAuthError, match="storage"):
            mgr.force_refresh()
        assert not mgr.status()["has_access_token"]
        session.post.assert_called_once()


def test_stream_quote_time_does_not_refresh_stale_trade():
    stream = SchwabMarketStreamer(MagicMock())
    now = int(time.time() * 1000)

    def send(**fields):
        stream.handle_message(json.dumps({"data": [{"service": "LEVELONE_EQUITIES", "timestamp": now,
                                                   "content": [{"key": "QQQ", **fields}]}]}))

    send(**{"3": 100, "35": now - 60000})
    send(**{"1": 101, "34": now})
    assert stream.get_quote("QQQ") is None
    send(**{"3": 102, "35": now, "29": 99, "33": 102.2, "42": 0.6, "49": True})
    row = stream.get_quote("QQQ")
    assert row["quote_timestamp"] == now
    assert (row["last"], row["mark"], row["changePercent"], row["regular_last"]) == (102, 102.2, 0.6, 99)


def test_schwab_route_preserves_broker_and_closes_stream_on_reload():
    svc = MarketDataService.configured("", us_stock_provider="schwab")
    default = svc.resolve("USStock", "", "", pytest.fail)
    assert svc.resolve("USStock", "alpaca", "spot", pytest.fail) is default
    assert svc.prefix("USStock", "ibkr", "usstock") == "feed:schwab:"
    assert svc.prefix("USStock", "alpaca", "swap") == ""
    streamer = default._streamer = MagicMock()
    svc.reload_from_env("", us_stock_provider="native")
    streamer.stop.assert_called_once()
    assert svc.prefix("USStock", "alpaca", "spot") == ""
    with pytest.raises(ValueError):
        MarketDataService.configured('[{"market":"HKStock","provider":"schwab"}]')


def test_schwab_unauthorized_token_is_classified_and_redacted():
    manager = MagicMock()
    manager.get_valid_access_token.side_effect = SchwabAuthError("rejected", needs_reauth=True)
    session = MagicMock()
    source = SchwabMarketDataSource(token_manager=manager, session=session, enable_streamer=False)
    with pytest.raises(SchwabAuthError):
        source.get_ticker("AAPL")
    assert source.get_last_failure().code == "access_denied"
    session.get.assert_not_called()


def test_us_equity_fallback_preserves_exact_routes_and_survives_reload():
    service = MarketDataService()
    service.register(FeedRoute.of("USStock"), "schwab", lambda: "default")
    service.register(FeedRoute.of("USStock", "special"), "custom", lambda: "override")
    for venue, product, expected, prefix in (
        ("nyse", "spot", "default", "feed:schwab:"),
        ("nyse", "options", "native", ""),
        ("special", "", "override", "feed:custom:"),
    ):
        assert service.resolve("USStock", venue, product, lambda route: "native") == expected
        assert service.prefix("USStock", venue, product) == prefix
    service.reload_from_env("", us_stock_provider="schwab")
    assert service.prefix("USStock", "nyse", "spot") == "feed:schwab:"
    service.reload_from_env("", us_stock_provider="native")
    assert service.prefix("USStock", "nyse", "spot") == ""
