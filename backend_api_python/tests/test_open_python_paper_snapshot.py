from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest

from app.services.open_python.bridge import OpenPythonBridgeServer
from app.services.alpaca_trading.client import AlpacaClient


def test_paper_only_read_guard():
    config = {"exchange_id": "alpaca", "api_key": "PK-fixture"}
    bridge = SimpleNamespace(execution_mode="live", _exchange_config=config, user_id=9)
    read = OpenPythonBridgeServer._handle_alpaca_paper
    with patch("app.services.live_trading.factory.create_client") as create:
        for change in (dict(exchange_id="other"), dict(api_key="AK-fixture"), dict(paper=False)):
            bridge._exchange_config = {**config, **change}
            with pytest.raises(ValueError):
                read(bridge, {})
        create.assert_not_called()
        bridge._exchange_config = config
        read(bridge, {"symbol": "aapl"})
        create.return_value.paper_snapshot.assert_called_once_with("AAPL")
        assert create.call_args.kwargs["user_id"] == 9


def test_strict_snapshot():
    client = Mock()
    client.config.paper = False
    with pytest.raises(ValueError):
        AlpacaClient.paper_snapshot(client)
    client.config.paper = True
    client._trading_client.get_all_positions.return_value = []
    client.get_orders.return_value = [{"id": "order"}]
    result = AlpacaClient.paper_snapshot(client)
    assert result["open_order_ids"] == ["order"]
    assert result["blocked"] is True
    assert "account_id" not in result
    client.get_orders.side_effect = RuntimeError()
    with pytest.raises(RuntimeError):
        AlpacaClient.paper_snapshot(client)
