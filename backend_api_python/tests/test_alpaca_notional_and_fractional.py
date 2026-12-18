"""Tests for Alpaca notional orders, fractional share precision, cancel/status, and fill state integrity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.services.alpaca_trading.client import AlpacaClient, AlpacaConfig, OrderResult
from app.services.execution_streams.adapters import AlpacaExecutionAdapter
from app.services.execution_streams.normalizers import parse_alpaca
from app.services.pending_order_worker import PendingOrderWorker


def _alpaca_modules():
    return {
        "MarketOrderRequest": MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw)),
        "LimitOrderRequest": MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw)),
        "TakeProfitRequest": MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw)),
        "StopLossRequest": MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw)),
        "GetOrderByIdRequest": MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw)),
        "OrderSide": SimpleNamespace(BUY="buy", SELL="sell"),
        "TimeInForce": SimpleNamespace(GTC="gtc", DAY="day"),
        "OrderClass": SimpleNamespace(BRACKET="bracket", OTO="oto"),
    }


def _connected_client(*, tradable=True, fractionable=True):
    trading = MagicMock()
    trading.get_asset.return_value = SimpleNamespace(tradable=tradable, fractionable=fractionable)
    trading.submit_order.return_value = SimpleNamespace(
        id="ord-1",
        client_order_id="cid-1",
        filled_qty="0.125",
        filled_avg_price="200.0",
        status=SimpleNamespace(value="filled"),
        submitted_at="2026-11-25T15:00:00Z",
    )
    client = AlpacaClient(AlpacaConfig(api_key="PKtest", secret_key="secret", paper=True))
    client._trading_client = trading
    client._account_id = "acct-1"
    return client, trading


@patch("app.services.alpaca_trading.client._ensure_alpaca")
def test_alpaca_notional_order_rounds_to_cents_and_enforces_min_dollar(mock_ensure):
    modules = _alpaca_modules()
    mock_ensure.return_value = modules
    client, _trading = _connected_client(tradable=True, fractionable=True)

    # Notional rounds down to 2 decimal places
    res = client.place_market_order("AAPL", "buy", notional=25.999, market_type="USStock", client_order_id="cid-1")
    assert res.success is True
    call_kwargs = modules["MarketOrderRequest"].call_args.kwargs
    assert call_kwargs["notional"] == pytest.approx(25.99)
    assert "qty" not in call_kwargs
    assert call_kwargs["time_in_force"] == "day"

    # Below $1.00 notional rejected locally before API call
    res_small = client.place_market_order("AAPL", "buy", notional=0.50, market_type="USStock")
    assert res_small.success is False
    assert "alpacaMinNotional" in res_small.message

    # Notional + bracket protection rejected locally
    res_bracket = client.place_market_order(
        "AAPL", "buy", notional=50.0, market_type="USStock", stop_loss_price=190.0
    )
    assert res_bracket.success is False
    assert "alpacaFractionalProtectionUnsupported" in res_bracket.message


@patch("app.services.alpaca_trading.client._ensure_alpaca")
def test_alpaca_fractional_qty_truncates_9dp_and_enforces_fractionable_and_rth(mock_ensure):
    modules = _alpaca_modules()
    mock_ensure.return_value = modules
    client, _trading = _connected_client(tradable=True, fractionable=True)

    res = client.place_market_order("AAPL", "buy", quantity=0.44371478013932645, market_type="USStock")
    assert res.success is True
    assert modules["MarketOrderRequest"].call_args.kwargs["qty"] == pytest.approx(0.443714780)

    # Fractional limit order with extended_hours=True must be rejected locally
    res_ext = client.place_limit_order("AAPL", "buy", quantity=0.25, price=200.0, market_type="USStock", extended_hours=True)
    assert res_ext.success is False
    assert "alpacaFractionalExtendedHoursUnsupported" in res_ext.message

    # Non-fractionable asset rejects fractional qty on both market and limit orders
    client_nf, _ = _connected_client(tradable=True, fractionable=False)
    res_nf_mkt = client_nf.place_market_order("RARE", "buy", quantity=0.5, market_type="USStock")
    assert res_nf_mkt.success is False
    assert "alpacaFractionalNotSupported" in res_nf_mkt.message

    res_nf_lmt = client_nf.place_limit_order("RARE", "buy", quantity=0.5, price=10.0, market_type="USStock")
    assert res_nf_lmt.success is False
    assert "alpacaFractionalNotSupported" in res_nf_lmt.message


def test_alpaca_cancel_held_and_get_order_status_includes_notional():
    client, trading = _connected_client()
    trading.get_order_by_id.return_value = SimpleNamespace(
        id="ord-held",
        client_order_id="cid-held",
        status=SimpleNamespace(value="held"),
        filled_qty="0",
        filled_avg_price=None,
        qty=None,
        notional="50.00",
        order_type=SimpleNamespace(value="market"),
        limit_price=None,
        symbol="AAPL",
        side=SimpleNamespace(value="buy"),
        submitted_at="2026-11-25T15:00:00Z",
        filled_at=None,
        canceled_at=None,
    )
    assert client.cancel_order("ord-held") is True
    trading.cancel_order_by_id.assert_called_once_with("ord-held")

    status = client.get_order_status("ord-held")
    assert status.raw["notional"] == pytest.approx(50.0)
    assert status.raw["client_order_id"] == "cid-held"


def test_alpaca_execution_adapter_url_respects_environment_and_normalizer_handles_cancel():
    live_adapter = AlpacaExecutionAdapter(
        credential_id=1, user_id=1, exchange_id="alpaca",
        market_type="usstock", symbols=["AAPL"],
        config={"api_key": "AKlive", "secret_key": "sec", "environment": "live"},
        on_event=lambda _e: None,
        on_state=lambda *_a: None,
    )
    assert live_adapter.url() == "wss://api.alpaca.markets/stream"

    paper_adapter = AlpacaExecutionAdapter(
        credential_id=2, user_id=1, exchange_id="alpaca",
        market_type="usstock", symbols=["AAPL"],
        config={"api_key": "PKpaper", "secret_key": "sec", "environment": "paper"},
        on_event=lambda _e: None,
        on_state=lambda *_a: None,
    )
    assert paper_adapter.url() == "wss://paper-api.alpaca.markets/stream"

    events = parse_alpaca({
        "stream": "trade_updates",
        "data": {
            "event": "canceled",
            "timestamp": "2026-11-25T15:05:00Z",
            "order": {
                "id": "ord-c1",
                "client_order_id": "cid-c1",
                "symbol": "AAPL",
                "side": "buy",
                "asset_class": "us_equity",
                "filled_qty": "0",
            },
        },
    })
    assert len(events) == 1
    assert events[0].order_status == "cancelled"


def test_pending_order_worker_routes_native_alpaca_notional_and_caps_exits(equity_market_clock):
    worker = PendingOrderWorker()
    worker._mark_sent = MagicMock()
    worker._mark_failed = MagicMock()
    client = MagicMock()
    client.place_market_order.return_value = OrderResult(
        success=True,
        order_id="alp-notional-1",
        filled=0.25,
        avg_price=200.0,
        status="filled",
        raw={"id": "alp-notional-1", "client_order_id": "cid-n1"},
    )

    with patch("app.services.pending_order_worker.persist_strategy_fill", return_value=(None, False)), \
         patch("app.services.pending_order_worker.append_strategy_log"):
        worker._execute_alpaca_order_locked(
            order_id=101,
            order_row={"id": 101, "amount": 0.25, "signal_type": "open_long", "symbol": "AAPL", "created_at": None},
            payload={
                "symbol": "AAPL",
                "signal_type": "open_long",
                "amount": 0.25,
                "ref_price": 200.0,
                "order_type": "market",
                "sizing": {"sizing_mode": "notional", "notional": 50.0},
            },
            client=client,
            strategy_id=9,
            exchange_config={"exchange_id": "alpaca"},
            market_category="USStock",
            exchange_id="alpaca",
            client_order_id="cid-n1",
            _notify_live_best_effort=MagicMock(),
            _console_print=MagicMock(),
        )

    call_kwargs = client.place_market_order.call_args.kwargs
    assert call_kwargs["notional"] == pytest.approx(50.0)
    assert call_kwargs["quantity"] == 0.0

    # When ownership guard caps an exit quantity below requested, fall back to exact capped quantity
    client.place_market_order.reset_mock()
    with patch("app.services.pending_order_worker.persist_strategy_fill", return_value=(None, False)), \
         patch("app.services.pending_order_worker.append_strategy_log"):
        worker._execute_alpaca_order_locked(
            order_id=102,
            order_row={"id": 102, "amount": 0.50, "signal_type": "reduce_long", "symbol": "AAPL", "created_at": None},
            payload={
                "symbol": "AAPL",
                "signal_type": "reduce_long",
                "amount": 0.30,  # capped by ownership guard
                "ref_price": 200.0,
                "order_type": "market",
                "sizing": {"sizing_mode": "notional", "notional": 100.0},
            },
            client=client,
            strategy_id=9,
            exchange_config={"exchange_id": "alpaca"},
            market_category="USStock",
            exchange_id="alpaca",
            client_order_id="cid-n2",
            _notify_live_best_effort=MagicMock(),
            _console_print=MagicMock(),
        )
    exit_kwargs = client.place_market_order.call_args.kwargs
    assert "notional" not in exit_kwargs
    assert exit_kwargs["quantity"] == pytest.approx(0.30)


def test_record_runtime_fill_sql_never_downgrades_filled_status():
    from app.services.pending_orders.fill_records import _record_runtime_fill

    executed_sql = []

    class _FakeCur:
        def execute(self, sql, params=None):
            executed_sql.append((sql, params))

        def close(self):
            pass

    class _FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _FakeCur()

        def commit(self):
            pass

    with patch("app.services.pending_orders.fill_records.get_db_connection", return_value=_FakeDB()):
        _record_runtime_fill(
            strategy_id=1,
            strategy_run_id=2,
            order_intent_id=33,
            exchange_id="alpaca",
            exchange_order_id="ord-1",
            signal_type="open_long",
            price=200.0,
            quantity=0.25,
            fee=0.0,
            fee_ccy="USD",
            raw_fill={},
        )

    intent_updates = [sql for sql, _ in executed_sql if "UPDATE strategy_order_intents" in sql]
    assert len(intent_updates) == 1
    assert "WHEN status IN ('filled'" in intent_updates[0]


@pytest.mark.parametrize("kind", ["market", "limit"])
@pytest.mark.parametrize("available", ["0", "0.25"])
def test_sell_validates_available_quantity_before_fractional_rules(kind, available):
    client, trading = _connected_client(fractionable=False)
    trading.get_all_positions.return_value = [SimpleNamespace(symbol="AAPL", qty="2", qty_available=available)]
    with patch("app.services.alpaca_trading.client._ensure_alpaca", return_value=_alpaca_modules()):
        result = (client.place_market_order("AAPL", "sell", 1) if kind == "market"
                  else client.place_limit_order("AAPL", "sell", 1, 200))
    assert not result.success
    trading.submit_order.assert_not_called()


@pytest.mark.parametrize("signal", ["close_long", "reduce_long", "close_short", "reduce_short", "open_long"])
def test_notional_exit_uses_exact_shares_and_entry_waits_for_final_status(signal, equity_market_clock):
    worker = PendingOrderWorker()
    worker._mark_sent = MagicMock()
    worker._mark_failed = MagicMock()
    client = MagicMock()
    client.place_market_order.return_value = OrderResult(
        success=True, order_id="n", filled=0.25, avg_price=195, status="partially_filled", raw={}
    )
    with patch("app.services.pending_order_worker.persist_strategy_fill", return_value=(None, False)), \
         patch("app.services.pending_order_worker.append_strategy_log"):
        worker._execute_alpaca_order_locked(
            order_id=101, order_row={"amount": 0.25},
            payload={"symbol": "AAPL", "signal_type": signal, "amount": 0.25, "ref_price": 200,
                     "sizing": {"sizing_mode": "notional", "notional": 50.0}},
            client=client, strategy_id=9, exchange_config={"exchange_id": "alpaca"},
            market_category="USStock", _notify_live_best_effort=MagicMock(), _console_print=MagicMock(),
        )
    submitted = client.place_market_order.call_args.kwargs
    if signal == "open_long":
        assert submitted["notional"] == 50.0
        assert not worker._mark_sent.call_args.kwargs["final_filled"]
    else:
        assert "notional" not in submitted
        assert submitted["quantity"] == 0.25
