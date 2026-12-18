from unittest.mock import Mock, patch

import pytest
from app.services.schwab_market_data import connections as c
from app.services.schwab_market_data.auth import SchwabAuthError, SchwabTokenManager, SchwabTokenState


def response(body, status=200):
    return Mock(status_code=status, json=Mock(return_value=body))


def test_read_only_independent():
    with patch.object(
        c.requests,
        "get",
        side_effect=[
            response({"AAPL": {"quote": {"bidPrice": 5}}}),
            response([{"hashValue": "private"}]),
            response({}, 403),
            response([]),
        ],
    ) as read:
        assert c.verify_access("test") == dict(market="ok", trader="ok", accounts=1)
        assert read.call_args.args[0].endswith("/accounts/accountNumbers")
        assert c.verify_access("test") == dict(market="denied", trader="empty", accounts=0)


def test_incomplete_renewal_keeps_old_state():
    m = SchwabTokenManager(storage_mode="memory", app_key="fixture", app_secret="fixture")
    m.set_token_state(SchwabTokenState(refresh_token="old"))
    m._session = Mock(post=Mock(return_value=response({"access_token": "temporary"})))
    with pytest.raises(SchwabAuthError):
        m.exchange_authorization_code("test")
    assert m._state.refresh_token == "old"


def test_reminders(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://host.test/?code=private")
    seen = set()

    def claim(key):
        if key in seen:
            return False
        seen.add(key)
        return True

    row = dict(id=7, enabled=False, notification_settings={"default_channels": ["browser", "telegram"]})
    with (
        patch.object(c, "_claim", side_effect=claim),
        patch.object(
            c,
            "resolve_notification_delivery",
            return_value=dict(channels=["browser", "telegram"], targets=dict(telegram="fixture")),
        ),
        patch.object(c.SignalNotifier, "_notify_browser", return_value=(True, "")) as browser,
        patch.object(c.SignalNotifier, "_notify_telegram", return_value=(True, "")) as telegram,
    ):
        c.deliver(row, 100, 120)
        assert not seen
        row.update(enabled=True)
        for remaining in (90000, 86000, 82000, 3000, 1, 0):
            c.deliver(row, 100, remaining)
        assert browser.call_count == telegram.call_count == 2
        assert browser.call_args.kwargs["user_id"] == 7
        assert "private" not in str(telegram.call_args)
        row.update(hours="[3]")
        c.deliver(row, 200, 10900)
        assert browser.call_count == 2
        c.deliver(row, 200, 10800)
        c.deliver(row, 300, 10800)
        assert browser.call_count == 4


def test_access_and_preferences(client):
    with patch(
        "app.utils.auth.verify_token",
        return_value={"user_id": 2, "_verified_username": "test", "_verified_user_role": "user"},
    ) as auth:
        for path in ("verify", "reminders"):
            assert (
                client.post("/api/market/schwab/" + path, headers={"Authorization": "Bearer test"}).status_code == 403
            )
        auth.return_value["_verified_user_role"] = "admin"
        with patch.object(c, "get_db_connection"):
            assert (
                client.post(
                    "/api/market/schwab/reminders",
                    json={"enabled": True, "hours": [0]},
                    headers={"Authorization": "Bearer test"},
                ).status_code
                == 400
            )


def test_worker_skips_superseded_alert_without_access_to_secrets():
    manager = Mock(storage_mode="db", configured=False)
    with (
        patch.object(c, "get_db_connection") as db,
        patch.object(c, "get_schwab_token_manager", return_value=manager),
        patch.object(c, "deliver") as send,
    ):
        cursor = db.return_value.__enter__.return_value.cursor.return_value
        cursor.fetchall.return_value = [{"id": 3}]
        old = int(c.time.time()) + 200
        cursor.fetchone.side_effect = [{"deadline": old}, {"deadline": old + 40000}]
        c.check_reminders()
        manager.status.assert_not_called()
        send.assert_not_called()
        cursor.fetchone.return_value = {"deadline": old}
        cursor.fetchone.side_effect = None
        c.check_reminders()
        send.assert_called_once()
