"""Read-only capability probes and per-administrator renewal alerts."""

import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from app.config.data_sources import SchwabMarketDataConfig
from app.services.portfolio_monitor_notifications import resolve_notification_delivery
from app.services.signal_notifier import SignalNotifier
from app.utils.db import get_db_connection
from app.utils.json_helpers import safe_json_loads
from .auth import _PROVIDER_KEY, get_schwab_token_manager


def verify_access(token):
    result = {}
    for kind, url, params in (
        ("market", SchwabMarketDataConfig.MARKET_DATA_BASE_URL + "/quotes", {"symbols": "AAPL", "fields": "quote"}),
        ("trader", SchwabMarketDataConfig.TRADER_BASE_URL + "/accounts/accountNumbers", {}),
    ):
        try:
            response = requests.get(
                url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=6, allow_redirects=False
            )
            if response.status_code != 200:
                result[kind] = {401: "unauthorized", 403: "denied", 429: "limited"}.get(response.status_code, "failed")
                continue
            data = response.json()
            if kind == "market":
                valid = isinstance(data, dict) and isinstance(data.get("AAPL"), dict) and data["AAPL"].get("quote")
                result[kind] = "ok" if valid else "failed"
            elif isinstance(data, list) and all(isinstance(x, dict) and x.get("hashValue") for x in data):
                result["accounts"] = len(data)
                result[kind] = "ok" if data else "empty"
            else:
                result[kind] = "failed"
        except (requests.RequestException, ValueError):
            result[kind] = "failed"
    return result


def preferences(uid, values=None):
    with get_db_connection() as db:
        cur = db.cursor()
        if values is not None:
            hours = values.get("hours") if isinstance(values, dict) else None
            if (
                not isinstance(hours, list)
                or not 1 <= len(hours) <= 12
                or any(type(h) is not int or not 1 <= h <= 167 for h in hours)
                or type(values.get("enabled")) is not bool
            ):
                raise ValueError("invalid_reminder")
            cur.execute(
                """INSERT INTO qd_schwab_reminders (user_id, enabled, hours) VALUES (?, ?, ?)
                        ON CONFLICT (user_id) DO UPDATE SET enabled=EXCLUDED.enabled, hours=EXCLUDED.hours""",
                (uid, values["enabled"], json.dumps(sorted(set(hours), reverse=True))),
            )
            db.commit()
        cur.execute("SELECT enabled, hours FROM qd_schwab_reminders WHERE user_id=?", (uid,))
        row = cur.fetchone() or {}
        return {"enabled": row.get("enabled", True), "hours": safe_json_loads(row.get("hours"), [24, 2])}


def renewal_link():
    from app.services.settings.env_file import read_env_file

    base = (read_env_file().get("FRONTEND_URL") or os.getenv("FRONTEND_URL", "")).split(",")[0].strip()
    url = urlsplit(base)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        return ""
    return "https://" + url.netloc + "/#/broker-accounts?provider=schwab"


def _claim(key, release=False):
    with get_db_connection() as db:
        cur = db.cursor()
        if release:
            cur.execute(
                "DELETE FROM qd_schwab_deliveries WHERE user_id=? AND deadline=? AND hours=? AND channel=?", key
            )
        else:
            cur.execute(
                """INSERT INTO qd_schwab_deliveries (user_id,deadline,hours,channel)
                        SELECT id,?,?,? FROM qd_users WHERE id=? AND role='admin' AND status='active'
                        ON CONFLICT DO NOTHING RETURNING user_id""",
                (*key[1:], key[0]),
            )
            claimed = bool(cur.fetchone())
        db.commit()
        return False if release else claimed


def deliver(row, deadline, remaining):
    if not row.get("enabled", True) or remaining <= 0:
        return
    # After a delayed beat send only the closest reminder, never a backlog.
    hours = min((h for h in safe_json_loads(row.get("hours"), [24, 2]) if h * 3600 >= remaining), default=None)
    settings = safe_json_loads(row.get("notification_settings"), {})
    channels = settings.get("default_channels", ["browser"])
    if not hours or not channels:
        return
    uid = row["id"]
    cfg = resolve_notification_delivery(uid, {"channels": channels})
    lang = "zh" if str(cfg.get("language")).startswith("zh") else "en"

    messages = json.loads(Path(__file__).with_name("reminders.json").read_text(encoding="utf8"))[lang]
    link = renewal_link()
    body = messages["body"].format(hours=hours) + ("\n" + link if link else "")
    for ch in cfg["channels"]:
        if ch not in channels or ch not in ("browser", "webhook", "email", "telegram", "discord", "phone"):
            continue
        key = (uid, deadline, hours, ch)
        if not _claim(key):
            continue
        result = SignalNotifier()._deliver_channels(
            strategy_id=None,
            user_id=uid,
            symbol="SCHWAB",
            signal_type="oauth_expiry",
            cfg=cfg,
            channels=[ch],
            payload={"event": "qd.schwab.renew", "hours": hours, "url": link, "message": body},
            rendered={"title": messages["title"], "plain": body},
        )
        if not result.get(ch, {}).get("ok"):
            _claim(key, release=True)


def _deadline(manager):
    if manager.storage_mode == "db":
        # Web settings can change after the Celery worker started. Read only
        # expiry metadata and do not require credentials or decrypt tokens.
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """SELECT floor(extract(epoch FROM refresh_expires_at))::bigint AS deadline
                        FROM qd_market_provider_tokens WHERE provider=?""",
                (_PROVIDER_KEY,),
            )
            return (cur.fetchone() or {}).get("deadline")
    status = manager.status()
    return None if status["needs_reauth"] else status.get("refresh_expires_at")


def check_reminders():
    manager = get_schwab_token_manager()
    deadline = _deadline(manager)
    if not deadline or deadline <= time.time():
        return
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT u.id,u.notification_settings,COALESCE(r.enabled,TRUE) AS enabled,r.hours
                    FROM qd_users u LEFT JOIN qd_schwab_reminders r ON r.user_id=u.id
                    WHERE u.role='admin' AND u.status='active'""")
        rows = cur.fetchall()
    for row in rows:
        if _deadline(manager) != deadline:
            break
        deliver(row, deadline, deadline - time.time())
