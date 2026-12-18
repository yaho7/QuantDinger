"""End-to-end and security boundary tests for QuantDinger Open Python strategies."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch
from urllib import error as urllib_error
from urllib import request as urllib_request

import pytest

from app.services.open_python.bridge import OpenPythonBridgeServer
from app.services.open_python.policy import (
    OpenPythonPolicyError,
    inspect_open_python_source,
    is_open_python_enabled,
    require_open_python_authorized,
    resolve_project_path,
)
from app.services.open_python.supervisor import OpenPythonSupervisor, build_sanitized_child_env


class _MemoryStateStore:
    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}

    def load(self) -> Dict[str, Any]:
        return dict(self.data)

    def save(self, values: Dict[str, Any], *, min_interval_seconds: float = 0.0, force: bool = False) -> bool:
        del min_interval_seconds, force
        self.data = dict(values or {})
        return True

    def flush(self) -> bool:
        return True


class _FakeExecutor:
    """In-memory executor double that records unified orders and simulates Alpaca paper fills."""

    def __init__(self) -> None:
        self.submitted_signals: List[Dict[str, Any]] = []
        self.positions: List[Dict[str, Any]] = []
        self.orders_by_cid: Dict[str, Dict[str, Any]] = {}
        self.fills: List[Dict[str, Any]] = []
        self.runtime_guard = lambda _sid: True

    def _get_current_positions(self, _strategy_id: int, _symbol=None):
        return list(self.positions)

    def _calculate_current_equity(self, _strategy_id: int, initial_capital: float, **_kw):
        unrealized = sum((p["current_price"] - p["entry_price"]) * p["size"] for p in self.positions)
        return float(initial_capital) + unrealized

    def _execute_signal(self, **values: Any) -> bool:
        self.submitted_signals.append(dict(values))
        cid = str(values["client_order_id"])
        sym = str(values["symbol"])
        qty = float(values["script_base_qty"])
        px = float(values["current_price"])
        sizing = dict(values.get("sizing") or {})
        self.orders_by_cid[cid] = {
            "client_order_id": cid,
            "symbol": sym,
            "side": "buy" if "open_long" in values["signal_type"] or "add_long" in values["signal_type"] else "sell",
            "order_type": values.get("order_type", "market"),
            "requested_quantity": qty,
            "requested_notional": float(sizing.get("notional") or qty * px),
            "status": "filled",
            "filled_quantity": qty,
            "filled_notional": qty * px,
            "avg_fill_price": px,
            "fee": 0.0,
            "sizing_mode": sizing.get("sizing_mode", "quantity"),
        }
        self.positions.append({
            "symbol": sym,
            "side": "long",
            "size": qty,
            "entry_price": px,
            "current_price": px,
        })
        self.fills.append({
            "symbol": sym,
            "type": values["signal_type"],
            "amount": qty,
            "price": px,
            "value": qty * px,
            "commission": 0.0,
        })
        return True


def _start_external_signal_server():
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):  # noqa: N802
            body = json.dumps({"AAPL": 0.05, "MSFT": 0.25, "NVDA": 0.10}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/bias"


def test_open_python_security_gates_and_path_traversal(monkeypatch, tmp_path):
    monkeypatch.delenv("OPEN_PYTHON_STRATEGIES_ENABLED", raising=False)
    assert is_open_python_enabled() is False
    with pytest.raises(OpenPythonPolicyError, match="openPython.disabled"):
        require_open_python_authorized(1)

    monkeypatch.setenv("OPEN_PYTHON_STRATEGIES_ENABLED", "true")
    with patch("app.services.open_python.policy.is_active_admin_user", return_value=False):
        with pytest.raises(OpenPythonPolicyError, match="openPython.adminRequired"):
            require_open_python_authorized(2)

    with patch("app.services.open_python.policy.is_active_admin_user", return_value=True):
        require_open_python_authorized(1)

    # Path traversal outside OPEN_PYTHON_PROJECTS_ROOT must fail closed
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    outside = tmp_path / "secret_dir"
    outside.mkdir()
    monkeypatch.setenv("OPEN_PYTHON_PROJECTS_ROOT", str(projects_root))
    with pytest.raises(OpenPythonPolicyError, match="openPython.projectPathOutsideRoot"):
        resolve_project_path("../secret_dir")

    valid_proj = projects_root / "my_strat"
    valid_proj.mkdir()
    assert resolve_project_path("my_strat") == valid_proj.resolve()


def test_sanitized_child_env_strips_all_platform_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret:pw@db/qd")
    monkeypatch.setenv("SECRET_KEY", "super-secret-jwt-key")
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "fernet-master-key")
    monkeypatch.setenv("SCHWAB_APP_SECRET", "schwab-secret")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "alpaca-secret")

    env = build_sanitized_child_env(
        rpc_url="http://127.0.0.1:55555",
        rpc_token="ephemeral-tok",
        strategy_id=7,
        strategy_run_id=99,
        execution_mode="signal",
        params={"order_usd": 25.0},
        data_dir=tmp_path,
        default_market="USStock",
    )
    for forbidden in ("DATABASE_URL", "SECRET_KEY", "CREDENTIAL_ENCRYPTION_KEY", "SCHWAB_APP_SECRET", "ALPACA_SECRET_KEY"):
        assert forbidden not in env
    assert env["QD_OPEN_RPC_URL"] == "http://127.0.0.1:55555"
    assert env["QD_OPEN_STRATEGY_ID"] == "7"


def test_open_python_source_inspection_allows_third_party_imports_and_parses_params():
    code = '''"""ML Strategy"""
# @param order_usd float 25.0 Order notional USD
# @param interval_sec float 0.5 Tick interval
import numpy as np
import urllib.request

def run(ctx):
    pass
'''
    inspected = inspect_open_python_source(code, metadata={"markets": ["USStock"], "symbols": ["USStock:AAPL"]})
    assert inspected["valid"] is True
    assert inspected["runtime_mode"] == "open_python"
    assert inspected["manifest"]["markets"] == ["USStock"]
    assert "run" in inspected["manifest"]["handlers"]
    names = {p["name"] for p in inspected["param_schema"].get("params", [])}
    assert {"order_usd", "interval_sec"} <= names


def test_bridge_enforces_bearer_auth_and_lease_loss_410():
    executor = _FakeExecutor()
    stop_event = threading.Event()
    bridge = OpenPythonBridgeServer(
        executor=executor,
        strategy={"id": 42, "user_id": 1, "symbol": "AAPL", "market_type": "spot", "leverage": 1},
        strategy_id=42,
        strategy_run_id=100,
        user_id=1,
        execution_mode="signal",
        trading_config={"params": {}},
        exchange_config={},
        notification_config={},
        initial_capital=1000.0,
        stop_event=stop_event,
        state_store=_MemoryStateStore(),
    )
    url = bridge.start()
    try:
        # Missing/wrong token returns 401
        req = urllib_request.Request(
            f"{url}/rpc",
            data=b'{"method":"runtime.status","params":{}}',
            method="POST",
            headers={"Authorization": "Bearer wrong-token", "Content-Type": "application/json"},
        )
        with pytest.raises(urllib_error.HTTPError) as exc_info:
            urllib_request.urlopen(req, timeout=3.0)
        assert exc_info.value.code == 401

        # Lease loss revokes trade RPCs immediately with HTTP 410
        executor.runtime_guard = lambda _sid: False
        status, resp = bridge.dispatch("trade.order_notional", {"symbol": "AAPL", "notional": 25.0})
        assert status == 410
        assert resp["code"] == "runtime_stopping"
    finally:
        bridge.close()


def test_open_python_end_to_end_acceptance_and_crash_recovery(monkeypatch, tmp_path):
    """Exercises all key acceptance criteria in a real child Python process:
    sub-second cadence, numpy dependency, Schwab quotes/klines/book via platform bridge,
    external HTTP data service, dynamic ranking/ML, local file + durable ctx.state,
    account/portfolio/positions, notional & fractional unified orders, logs/heartbeat,
    crash exit + automatic supervisor restart + state recovery + clean stop without close.
    """
    monkeypatch.setenv("OPEN_PYTHON_DATA_ROOT", str(tmp_path / "data_root"))
    ext_server, ext_url = _start_external_signal_server()
    executor = _FakeExecutor()
    state_store = _MemoryStateStore()
    stop_event = threading.Event()
    logs: List[tuple[int, str, str]] = []
    heartbeats: List[int] = []

    strategy_code = '''
# @param order_usd float 25.50 Notional USD
# @param external_url str "" External bias endpoint
import json
import os
from pathlib import Path
from urllib import request as urllib_request
import numpy as np

def run(ctx):
    # Verify secret isolation inside child process
    assert "DATABASE_URL" not in os.environ
    assert "SECRET_KEY" not in os.environ

    attempt = int(ctx.state.get("attempt", 0)) + 1
    ctx.state.set("attempt", attempt, flush=True)
    marker = Path(ctx.data_dir) / "local_history.json"

    if attempt == 1:
        marker.write_text(json.dumps({"saved_on_attempt": 1}), encoding="utf-8")
        ctx.log("Simulating transient crash on attempt 1", level="warning")
        raise RuntimeError("simulated_worker_crash")

    # Attempt 2: verify persisted file & durable state survived crash recovery
    restored_local = json.loads(marker.read_text(encoding="utf-8"))
    assert restored_local["saved_on_attempt"] == 1

    # 1. Read Schwab quotes, klines, and order book through QuantDinger bridge
    quotes = ctx.get_quotes(["AAPL", "MSFT"], market="USStock")
    bars_aapl = ctx.get_klines("AAPL", timeframe="5m", limit=5, market="USStock")
    bars_msft = ctx.get_klines("MSFT", timeframe="5m", limit=5, market="USStock")
    book = ctx.get_order_book("MSFT", market="USStock")
    assert book["depth_level"] == "l2"

    # 2. Fetch external HTTP signal directly from inside strategy
    with urllib_request.urlopen(ctx.params["external_url"], timeout=3.0) as resp:
        bias = json.loads(resp.read().decode("utf-8"))

    # 3. Dynamic stock selection & numpy trend model
    scores = {}
    for sym, bars in (("AAPL", bars_aapl), ("MSFT", bars_msft)):
        y = np.asarray([b["close"] for b in bars], dtype=float)
        x = np.arange(len(y), dtype=float)
        slope = float(np.polyfit(x, y, 1)[0])
        scores[sym] = slope + float(bias.get(sym, 0.0))
    pick = max(scores, key=scores.get)
    assert pick == "MSFT"

    # 4. Query account & portfolio
    acct = ctx.get_account()
    port = ctx.get_portfolio()
    assert acct["strategy_equity"] == 1000.0
    assert port["starting_cash"] == 1000.0

    # 5. Submit unified notional order (fractional shares via Alpaca)
    order_receipt = ctx.order_notional(
        f"USStock:{pick}",
        float(ctx.params["order_usd"]),
        side="buy",
        reason="e2e_notional_entry",
    )
    assert order_receipt["accepted"] is True
    cid = order_receipt["client_order_id"]

    # 6. Query order status, positions, and fills
    status = ctx.get_order_status(cid)
    assert status["status"] == "filled"
    positions = ctx.get_positions(scope="strategy")
    assert len(positions) == 1 and positions[0]["symbol"] == "MSFT"
    fills = ctx.get_fills(symbol="MSFT")
    assert len(fills) == 1

    # 7. Sub-second sleep + heartbeat + stdout log capture
    ctx.heartbeat({"pick": pick, "last_price": quotes[pick]["last"]})
    print("STDOUT_CAPTURED_E2E_OK", flush=True)
    ctx.sleep(0.1)
    ctx.state.update({"completed": True, "pick": pick, "cid": cid}, flush=True)
'''

    bridge = OpenPythonBridgeServer(
        executor=executor,
        strategy={"id": 88, "user_id": 1, "symbol": "MSFT", "market_type": "spot", "leverage": 1},
        strategy_id=88,
        strategy_run_id=501,
        user_id=1,
        execution_mode="signal",
        trading_config={
            "params": {"order_usd": 25.50, "external_url": ext_url},
            "open_python": {"max_restarts": 3, "restart_backoff_seconds": 0.05},
        },
        exchange_config={"exchange_id": "alpaca"},
        notification_config={},
        initial_capital=1000.0,
        stop_event=stop_event,
        state_store=state_store,
        on_heartbeat=lambda _m: heartbeats.append(1),
    )
    # Wire local order status / fills reads to our fake executor so no live PostgreSQL is needed
    bridge._handle_trade_order_status = lambda p: executor.orders_by_cid[p["client_order_id"]]
    bridge._handle_trade_fills = lambda p: list(executor.fills)

    fake_schwab_quotes = {
        "AAPL": {"last": 220.0, "bid": 219.95, "ask": 220.05, "timestamp": int(time.time() * 1000), "quote_source": "schwab:quote"},
        "MSFT": {"last": 425.0, "bid": 424.90, "ask": 425.10, "timestamp": int(time.time() * 1000), "quote_source": "schwab:quote"},
    }
    fake_schwab_source = MagicMock()
    fake_schwab_source.get_order_book.return_value = {
        "symbol": "MSFT", "depth_level": "l2", "bids": [[424.90, 100.0]], "asks": [[425.10, 150.0]],
    }

    def _fake_kline_diag(**kw):
        sym = kw["symbol"]
        closes = [219.0, 219.2, 219.5, 219.8, 220.0] if sym == "AAPL" else [420.0, 421.5, 423.0, 424.0, 425.0]
        return ([{"time": 1700000000 + i * 300, "open": c, "high": c, "low": c, "close": c, "volume": 1000} for i, c in enumerate(closes)], {})

    supervisor = OpenPythonSupervisor(
        bridge=bridge,
        code=strategy_code,
        trading_config={
            "params": {"order_usd": 25.50, "external_url": ext_url},
            "open_python": {"max_restarts": 3, "restart_backoff_seconds": 0.05},
        },
        stop_event=stop_event,
        runtime_guard=lambda _sid: True,
        on_heartbeat=lambda: heartbeats.append(1),
    )

    try:
        with patch("app.services.open_python.bridge.DataSourceFactory.get_tickers", return_value=fake_schwab_quotes), \
             patch("app.services.open_python.bridge.DataSourceFactory.get_ticker", side_effect=lambda _m, s, **_k: fake_schwab_quotes[s]), \
             patch("app.services.open_python.bridge.DataSourceFactory.get_kline_with_diagnostics", side_effect=_fake_kline_diag), \
             patch("app.services.open_python.bridge.DataSourceFactory._resolve_source", return_value=fake_schwab_source), \
             patch("app.services.open_python.bridge.append_strategy_log", side_effect=lambda sid, lvl, msg: logs.append((sid, lvl, msg))), \
             patch("app.services.open_python.supervisor.append_strategy_log", side_effect=lambda sid, lvl, msg: logs.append((sid, lvl, msg))):
            gen = supervisor.run_generator()
            while True:
                try:
                    delay = next(gen)
                    time.sleep(min(float(delay or 0.05), 0.05))
                except StopIteration as done:
                    exit_reason = done.value
                    break
    finally:
        ext_server.shutdown()
        ext_server.server_close()

    assert exit_reason == "strategy completed"
    # Recovered from attempt 1 crash and succeeded on attempt 2
    assert state_store.data["attempt"] == 2
    assert state_store.data["completed"] is True
    assert state_store.data["pick"] == "MSFT"
    # Unified order was submitted with notional sizing ($25.50 -> 0.06 fractional shares at $425)
    assert len(executor.submitted_signals) == 1
    sig = executor.submitted_signals[0]
    assert sig["symbol"] == "MSFT"
    assert sig["sizing"]["sizing_mode"] == "notional"
    assert sig["sizing"]["notional"] == pytest.approx(25.50)
    assert sig["script_base_qty"] == pytest.approx(25.50 / 425.0)
    # No implicit close on exit!
    assert len(executor.positions) == 1
    # Logs captured both RPC logs and stdout lines, and heartbeats fired
    assert any("STDOUT_CAPTURED_E2E_OK" in msg for _, _, msg in logs)
    assert any("exited abnormally" in msg for _, _, msg in logs)
    assert len(heartbeats) >= 1


def test_open_python_external_project_and_on_tick_callback(monkeypatch, tmp_path):
    projects_root = tmp_path / "projects"
    proj = projects_root / "tick_bot"
    proj.mkdir(parents=True)
    (proj / "bot.py").write_text(
        '''
def on_start(ctx):
    ctx.state.set("ticks", 0, flush=True)

def on_tick(ctx):
    n = int(ctx.state.get("ticks", 0)) + 1
    ctx.state.set("ticks", n, flush=True)
    ctx.log(f"tick={n}")
    if n >= 3:
        ctx._mark_stopping()

def on_stop(ctx):
    ctx.state.set("stopped_cleanly", True, flush=True)
''',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPEN_PYTHON_PROJECTS_ROOT", str(projects_root))
    monkeypatch.setenv("OPEN_PYTHON_DATA_ROOT", str(tmp_path / "data_root"))

    executor = _FakeExecutor()
    state_store = _MemoryStateStore()
    stop_event = threading.Event()
    bridge = OpenPythonBridgeServer(
        executor=executor,
        strategy={"id": 91, "user_id": 1, "symbol": "AAPL", "market_type": "spot", "leverage": 1},
        strategy_id=91,
        strategy_run_id=601,
        user_id=1,
        execution_mode="signal",
        trading_config={"params": {}},
        exchange_config={},
        notification_config={},
        initial_capital=1000.0,
        stop_event=stop_event,
        state_store=state_store,
    )
    supervisor = OpenPythonSupervisor(
        bridge=bridge,
        code="",
        trading_config={
            "params": {},
            "open_python": {
                "project_path": "tick_bot",
                "entrypoint": "bot.py",
                "tick_interval_seconds": 0.05,
            },
        },
        stop_event=stop_event,
        runtime_guard=lambda _sid: True,
    )
    with patch("app.services.open_python.bridge.append_strategy_log"), \
         patch("app.services.open_python.supervisor.append_strategy_log"):
        gen = supervisor.run_generator()
        while True:
            try:
                delay = next(gen)
                time.sleep(min(float(delay or 0.02), 0.02))
            except StopIteration as done:
                exit_reason = done.value
                break

    assert exit_reason == "strategy completed"
    assert state_store.data["ticks"] == 3
    assert state_store.data["stopped_cleanly"] is True


def test_reference_open_python_strategy_file_is_valid_and_runs_cleanly(monkeypatch, tmp_path):
    ref_path = Path(__file__).resolve().parents[2] / "docs" / "examples" / "open_python_reference_strategy.py"
    code = ref_path.read_text(encoding="utf-8")
    inspected = inspect_open_python_source(code, metadata={"markets": ["USStock"]})
    assert inspected["valid"] is True
    assert "run" in inspected["manifest"]["handlers"]
    names = {p["name"] for p in inspected["param_schema"].get("params", [])}
    assert {"candidates", "order_usd", "interval_sec", "external_feed_url"} <= names

    monkeypatch.setenv("OPEN_PYTHON_DATA_ROOT", str(tmp_path / "data_root"))
    ext_server, ext_url = _start_external_signal_server()
    executor = _FakeExecutor()
    state_store = _MemoryStateStore()
    stop_event = threading.Event()
    bridge = OpenPythonBridgeServer(
        executor=executor,
        strategy={"id": 99, "user_id": 1, "symbol": "MSFT", "market_type": "spot", "leverage": 1},
        strategy_id=99,
        strategy_run_id=701,
        user_id=1,
        execution_mode="signal",
        trading_config={"params": {"candidates": "AAPL,MSFT", "order_usd": 30.0, "interval_sec": 0.1, "external_feed_url": ext_url}},
        exchange_config={"exchange_id": "alpaca"},
        notification_config={},
        initial_capital=1000.0,
        stop_event=stop_event,
        state_store=state_store,
    )
    fake_quotes = {
        "AAPL": {"last": 220.0, "timestamp": int(time.time() * 1000)},
        "MSFT": {"last": 425.0, "timestamp": int(time.time() * 1000)},
    }
    def _kline(**kw):
        closes = [220.0, 220.0, 220.0] if kw["symbol"] == "AAPL" else [410.0, 418.0, 425.0]
        return ([{"time": 1700000000 + i * 300, "open": c, "high": c, "low": c, "close": c, "volume": 100} for i, c in enumerate(closes)], {})

    supervisor = OpenPythonSupervisor(
        bridge=bridge,
        code=code,
        trading_config={"params": {"candidates": "AAPL,MSFT", "order_usd": 30.0, "interval_sec": 0.1, "external_feed_url": ext_url}},
        stop_event=stop_event,
        runtime_guard=lambda _sid: True,
    )
    try:
        with patch("app.services.open_python.bridge.DataSourceFactory.get_tickers", return_value=fake_quotes), \
             patch("app.services.open_python.bridge.DataSourceFactory.get_ticker", side_effect=lambda _m, s, **_k: fake_quotes[s]), \
             patch("app.services.open_python.bridge.DataSourceFactory.get_kline_with_diagnostics", side_effect=_kline), \
             patch("app.services.open_python.bridge.append_strategy_log"), \
             patch("app.services.open_python.supervisor.append_strategy_log"):
            gen = supervisor.run_generator()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if state_store.data.get("ordered"):
                    stop_event.set()
                try:
                    delay = next(gen)
                    time.sleep(min(float(delay or 0.02), 0.05))
                except StopIteration:
                    break
    finally:
        ext_server.shutdown()
        ext_server.server_close()

    assert state_store.data.get("ordered") is True
    assert state_store.data.get("last_best_symbol") == "MSFT"
    assert len(executor.submitted_signals) == 1
    assert (tmp_path / "data_root" / "strategy_99" / "scores_history.jsonl").exists()


def test_admin_can_enable_open_python_and_schwab_in_settings_with_hot_reload(monkeypatch, tmp_path):
    from flask import Flask
    from app.routes import settings as settings_route
    from app.services.market_data_service import market_data
    from app.utils import auth

    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    monkeypatch.setattr("app.services.settings.env_file.ENV_FILE_PATH", str(env_path))
    monkeypatch.setattr("app.services.settings.runtime.ENV_FILE_PATH", str(env_path))
    monkeypatch.setattr(settings_route, "read_env_file", lambda: __import__("app.services.settings.env_file", fromlist=["read_env_file"]).read_env_file(str(env_path)))
    monkeypatch.setattr(settings_route, "write_env_file", lambda vals: __import__("app.services.settings.env_file", fromlist=["write_env_file"]).write_env_file(vals, str(env_path)))
    monkeypatch.delenv("OPEN_PYTHON_STRATEGIES_ENABLED", raising=False)
    monkeypatch.delenv("US_STOCK_DATA_PROVIDER", raising=False)
    monkeypatch.delenv("SCHWAB_APP_KEY", raising=False)
    monkeypatch.delenv("SCHWAB_APP_SECRET", raising=False)

    app_inst = Flask(__name__)
    app_inst.register_blueprint(settings_route.settings_blp, url_prefix="/api/settings")
    monkeypatch.setattr(auth, "verify_token", lambda _: {
        "user_id": 1, "role": "admin",
        "_verified_user_role": "admin", "_verified_username": "test-admin",
    })
    test_client = app_inst.test_client()
    headers = {"Authorization": "Bearer admin-tok"}

    try:
        # 1. Admin saves Open Python + Schwab provider directly in Settings API
        resp = test_client.post(
            "/api/settings/save",
            headers=headers,
            json={
                "strategy_runtime": {"OPEN_PYTHON_STRATEGIES_ENABLED": "True"},
                "data_source": {
                    "US_STOCK_DATA_PROVIDER": "schwab",
                    "SCHWAB_APP_KEY": "my-schwab-key",
                    "SCHWAB_APP_SECRET": "my-schwab-secret",
                },
            },
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["code"] == 1
        assert body["data"]["requires_restart"] is False
        assert set(body["data"]["updated_keys"]) == {
            "OPEN_PYTHON_STRATEGIES_ENABLED",
            "US_STOCK_DATA_PROVIDER",
            "SCHWAB_APP_KEY",
            "SCHWAB_APP_SECRET",
        }

        # 2. Hot reload takes effect immediately for both Open Python and Schwab routing
        assert is_open_python_enabled() is True
        assert market_data.prefix("USStock") == "feed:schwab:"

        # 3. Settings values endpoint masks Schwab secrets while reporting configured=True
        vals_resp = test_client.get("/api/settings/values", headers=headers)
        assert vals_resp.status_code == 200
        vals = vals_resp.get_json()["data"]
        assert vals["strategy_runtime"]["OPEN_PYTHON_STRATEGIES_ENABLED"] == "True"
        assert vals["data_source"]["US_STOCK_DATA_PROVIDER"] == "schwab"
        assert vals["data_source"]["SCHWAB_APP_KEY"] == ""
        assert vals["data_source"]["SCHWAB_APP_KEY_configured"] is True
        assert vals["data_source"]["SCHWAB_APP_SECRET"] == ""
        assert vals["data_source"]["SCHWAB_APP_SECRET_configured"] is True
        assert "my-schwab-secret" not in vals_resp.get_data(as_text=True)
    finally:
        monkeypatch.delenv("OPEN_PYTHON_STRATEGIES_ENABLED", raising=False)
        monkeypatch.delenv("US_STOCK_DATA_PROVIDER", raising=False)
        monkeypatch.delenv("SCHWAB_APP_KEY", raising=False)
        monkeypatch.delenv("SCHWAB_APP_SECRET", raising=False)
        market_data.reload_from_env("", us_stock_provider="")


def test_agent_v1_compile_open_python_requires_enabled_and_admin(monkeypatch):
    from app.routes.agent_v1.strategy_sources import _compile_payload

    monkeypatch.delenv("OPEN_PYTHON_STRATEGIES_ENABLED", raising=False)
    with pytest.raises(OpenPythonPolicyError, match="openPython.disabled"):
        _compile_payload("def run(ctx):\n    pass\n", body={"runtimeMode": "open_python"}, user_id=1)

    monkeypatch.setenv("OPEN_PYTHON_STRATEGIES_ENABLED", "true")
    with patch("app.services.open_python.policy.is_active_admin_user", return_value=False):
        with pytest.raises(OpenPythonPolicyError, match="openPython.adminRequired"):
            _compile_payload("def run(ctx):\n    pass\n", body={"runtimeMode": "open_python"}, user_id=2)

    with patch("app.services.open_python.policy.is_active_admin_user", return_value=True):
        meta, manifest, asset_type = _compile_payload(
            "# @param order_usd float 25.0\nimport numpy as np\ndef run(ctx):\n    pass\n",
            metadata={"markets": ["USStock"]},
            body={"runtimeMode": "open_python"},
            user_id=1,
        )
        assert asset_type == "open_python"
        assert meta["runtime_mode"] == "open_python"
        assert manifest["runtimeMode"] == "open_python"
        assert manifest["markets"] == ["USStock"]


def test_real_executor_heartbeat_and_natural_exit(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from app.services import trading_executor as mod

    monkeypatch.setenv("OPEN_PYTHON_STRATEGIES_ENABLED", "true")
    monkeypatch.setenv("OPEN_PYTHON_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("app.services.open_python.policy.is_active_admin_user", lambda uid: uid == 7)
    row = {"id": 4, "user_id": 7, "initial_capital": 100, "execution_mode": "signal",
           "trading_config": {"runtime_mode": "open_python", "open_python": {"max_restarts": 0}}}
    executor = mod.TradingExecutor()
    monkeypatch.setattr(executor, "_load_strategy", lambda sid: row)
    monkeypatch.setattr(executor, "_load_source", lambda row: (3, "def run(ctx):\n    ctx.heartbeat()"))
    monkeypatch.setattr(mod, "ensure_strategy_run", lambda **kw: SimpleNamespace(strategy_run_id=93, runtime_epoch=1))
    monkeypatch.setattr(mod, "record_runtime_heartbeat", MagicMock())
    monkeypatch.setattr(mod, "finish_strategy_run", MagicMock())
    monkeypatch.setattr(executor, "_mark_stopped", MagicMock())
    monkeypatch.setattr("app.services.open_python.supervisor.append_strategy_log", MagicMock())
    for delay in executor._run_strategy_loop(4):
        time.sleep(delay)
    assert mod.record_runtime_heartbeat.call_count >= 2
    mod.finish_strategy_run.assert_called_once_with(93, reason="strategy completed")
    executor._mark_stopped.assert_called_once_with(4, expected_epoch=1)


def test_fencing_change_denies_old_bridge_even_when_new_lease_is_valid():
    executor = _FakeExecutor()
    token = 1
    executor.runtime_fencing_token = lambda sid: token
    bridge = OpenPythonBridgeServer(
        executor=executor, strategy={}, strategy_id=4, strategy_run_id=90, user_id=7, execution_mode="signal",
        trading_config={}, exchange_config={}, notification_config={}, initial_capital=1000,
        stop_event=threading.Event(), state_store=_MemoryStateStore(),
    )
    for method in ["trade.order_target", "trade.order_target_value", "trade.order_target_percent"]:
        assert bridge.dispatch(method, {"symbol": "AAPL"})[0] == 400
    token = 2
    assert bridge.dispatch("state.save", {"state": {"invalid": True}})[0] == 410
    assert bridge.dispatch("trade.order", {"symbol": "AAPL", "quantity": 1})[0] == 410
    assert not executor.submitted_signals


def test_project_entrypoint_must_stay_inside_project(monkeypatch, tmp_path):
    monkeypatch.setenv("OPEN_PYTHON_PROJECTS_ROOT", str(tmp_path))
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "bad.py").symlink_to(tmp_path / "outside.py")
    for target in ("../outside.py:run", "bad.py"):
        with pytest.raises(OpenPythonPolicyError, match="entrypointOutsideProject"):
            inspect_open_python_source("", metadata={"project_path": "project", "entrypoint": target})
