"""Administrator endpoints for Charles Schwab Market Data OAuth2 and diagnostics."""

from __future__ import annotations

import secrets
from flask import jsonify, request
from flask_smorest import Blueprint

from app.data_sources.schwab import SchwabMarketDataSource
from app.services.market_data_service import market_data
from app.services.schwab_market_data.auth import SchwabAuthError, get_schwab_token_manager
from app.utils.auth import admin_required, login_required
from app.utils.logger import get_logger

logger = get_logger(__name__)

schwab_market_blp = Blueprint(
    "schwab_market_data",
    __name__,
    description="Administrator OAuth2 and diagnostic endpoints for Charles Schwab Market Data.",
)


def _active_schwab_source() -> SchwabMarketDataSource:
    provider = market_data.resolve("USStock", "", "", lambda _route: None)
    if isinstance(provider, SchwabMarketDataSource):
        return provider
    return SchwabMarketDataSource()


@schwab_market_blp.route("/status", methods=["GET"])
@login_required
@admin_required
def get_schwab_status():
    """Return non-secret Schwab OAuth token health, route state, and streamer status."""
    manager = get_schwab_token_manager()
    source = _active_schwab_source()
    us_prefix = market_data.prefix("USStock")
    try:
        oauth = manager.status()
    except SchwabAuthError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), exc.status_code
    return jsonify({
        "code": 1,
        "msg": "success",
        "data": {
            "oauth": oauth,
            "route_active_for_us_stock": us_prefix == "feed:schwab:",
            "us_stock_feed_prefix": us_prefix or "native",
            "streamer": source.streamer_status(),
        },
    })


@schwab_market_blp.route("/authorize-url", methods=["GET"])
@login_required
@admin_required
def get_schwab_authorize_url():
    """Generate the official Charles Schwab OAuth2 authorization URL for operator login."""
    try:
        state = str(request.args.get("state") or "").strip() or secrets.token_urlsafe(16)
        manager = get_schwab_token_manager()
        url = manager.build_authorize_url(state=state)
        return jsonify({
            "code": 1,
            "msg": "success",
            "data": {
                "authorize_url": url,
                "state": state,
                "callback_url": manager.callback_url,
            },
        })
    except SchwabAuthError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), 400


@schwab_market_blp.route("/exchange-code", methods=["POST"])
@login_required
@admin_required
def exchange_schwab_code():
    """Exchange an OAuth2 authorization code or callback URL for encrypted Schwab tokens."""
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"code": 0, "msg": "JSON object required", "data": None}), 400
    code_or_url = str(body.get("code") or body.get("callback_url") or body.get("redirect_url") or "").strip()
    redirect_override = str(body.get("redirect_uri") or "").strip() or None
    if not code_or_url:
        return jsonify({"code": 0, "msg": "code or callback_url is required", "data": None}), 400
    try:
        manager = get_schwab_token_manager()
        manager.exchange_authorization_code(code_or_url, callback_url=redirect_override)
        return jsonify({
            "code": 1,
            "msg": "success",
            "data": manager.status(),
        })
    except SchwabAuthError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), exc.status_code
    except ValueError:
        return jsonify({"code": 0, "msg": "Invalid authorization code or callback URL", "data": None}), 400
    except Exception as exc:
        logger.warning("Schwab OAuth exchange failed: %s", type(exc).__name__)
        return jsonify({"code": 0, "msg": "Schwab OAuth token exchange failed", "data": None}), 502


@schwab_market_blp.route("/refresh", methods=["POST"])
@login_required
@admin_required
def refresh_schwab_token():
    """Force-refresh the Schwab access token using the persisted refresh token."""
    try:
        manager = get_schwab_token_manager()
        manager.force_refresh()
        return jsonify({"code": 1, "msg": "success", "data": manager.status()})
    except SchwabAuthError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), exc.status_code
    except Exception as exc:
        logger.warning("Schwab token refresh failed: %s", type(exc).__name__)
        return jsonify({"code": 0, "msg": "Schwab token refresh failed", "data": None}), 502


@schwab_market_blp.route("/quote/<path:symbol>", methods=["GET"])
@login_required
@admin_required
def get_schwab_quote(symbol: str):
    """Diagnostic quote check directly against the Schwab Market Data adapter."""
    try:
        source = _active_schwab_source()
        quote = source.get_ticker(symbol)
        if not quote:
            return jsonify({"code": 0, "msg": "Quote not available", "data": None}), 404
        return jsonify({"code": 1, "msg": "success", "data": quote})
    except SchwabAuthError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), exc.status_code
    except Exception:
        return jsonify({"code": 0, "msg": "Schwab market data unavailable", "data": None}), 502


@schwab_market_blp.route("/orderbook/<path:symbol>", methods=["GET"])
@login_required
@admin_required
def get_schwab_orderbook(symbol: str):
    """Diagnostic Level 1 / Level 2 order book snapshot from Schwab Market Data."""
    try:
        limit = int(request.args.get("limit") or 10)
        source = _active_schwab_source()
        book = source.get_order_book(symbol, limit=limit)
        if not book:
            return jsonify({"code": 0, "msg": "Order book not available", "data": None}), 404
        return jsonify({"code": 1, "msg": "success", "data": book})
    except SchwabAuthError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), exc.status_code
    except Exception:
        return jsonify({"code": 0, "msg": "Schwab market data unavailable", "data": None}), 502


@schwab_market_blp.route("/verify", methods=["POST"])
@login_required
@admin_required
def verify_schwab():
    """Verify Market Data and Trader read access without returning account identifiers."""
    from app.services.schwab_market_data.connections import verify_access

    try:
        token = get_schwab_token_manager().get_valid_access_token()
        return jsonify(code=1, msg="success", data=verify_access(token))
    except SchwabAuthError as exc:
        return jsonify(code=0, msg="Schwab authorization unavailable", data=None), exc.status_code


@schwab_market_blp.route("/reminders", methods=["GET", "POST"])
@login_required
@admin_required
def schwab_reminders():
    """Read or update the current administrator's Schwab renewal reminders."""
    from flask import g
    from app.services.schwab_market_data.connections import preferences

    try:
        values = (request.get_json(silent=True) or {}) if request.method == "POST" else None
        return jsonify(code=1, msg="success", data=preferences(g.user_id, values))
    except ValueError:
        return jsonify(code=0, msg="Invalid reminder settings", data=None), 400
