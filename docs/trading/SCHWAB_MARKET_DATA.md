# Charles Schwab Market Data Provider

QuantDinger includes a built-in **Charles Schwab Market Data v1** provider (`provider = "schwab"`) integrated into `MarketDataService` and `DataSourceFactory`. Market data routing is completely independent of execution broker selection, so you can combine **Charles Schwab market data** with **Alpaca** (or IBKR, Tiger, Webull, Forthright) order execution without coupling them.

## Connect and renew from the broker panel

On the workspace Web build, an administrator opens **Connections → Add account → Charles Schwab**. Enable the required products and register the exact HTTPS callback in the developer app. Copy the suggested URL ending in `/schwab-callback.html` for same-origin HTTPS. Leave the panel open while approving on Schwab. Use the fallback link if popups are blocked. On local HTTP keep a registered loopback URL such as `https://127.0.0.1` and promptly paste the entire redirect into the originating panel. The state must match the current request. Retry after denial or timeout. Exclude callback query strings from reverse proxy logs.

Market Data quotes and the number of readable Trader accounts are checked separately. Market data can work independently. This shared authorization does not create trading credentials, change the active feed or start strategies. Select the US stock feed below. Use **Renew authorization** to approve on Schwab again, or refresh to recheck permissions.

Each active administrator can disable reminders or enter up to twelve lead times of 1–167 whole hours (defaults 24 and 2). These use profile notification channels. Apply migrations and run Celery Beat and a maintenance consumer. Checks run every five minutes and deduplicate by deadline, administrator, threshold and channel. Set an HTTPS `FRONTEND_URL` to include a sign-in protected panel link. Use shared encrypted storage and verify configuration across workers.

---

## 1. Supported Official API Capabilities

| Capability | Schwab Official Endpoint / Service | QuantDinger Mapping |
| --- | --- | --- |
| Single & batch quotes | `GET /marketdata/v1/quotes` (`fields=quote,reference,regular`) | `get_ticker`, `get_tickers` (up to 200 symbols/request, `BRK.B` ↔ `BRK/B` normalized) |
| Historical candles | `GET /marketdata/v1/pricehistory` | `get_kline` (`1m`, `5m`, `15m`, `30m`, `1D`, `1W` native; `3m`, `1H`, `4H` resampled on NYSE calendar) |
| Order book / depth | WebSocket `NASDAQ_BOOK` / `NYSE_BOOK` (L2) or `/quotes` top-of-book (L1 fallback) | `get_order_book` (explicit `depth_level: "l2" \| "l1"`) |
| Real-time streaming | `GET /trader/v1/userPreference` + WebSocket Streamer (`LEVELONE_EQUITIES`, `NASDAQ_BOOK`, `NYSE_BOOK`) | Opt-in via Settings `SCHWAB_STREAMER_ENABLED=True` or `ctx.subscribe_quotes(...)` |
| Market hours / options / movers | `/marketdata/v1/markets`, `/chains`, `/movers/{symbol}` | Helper methods on `SchwabMarketDataSource` |

> **Scope**: This adapter covers Charles Schwab **Market Data** only and does not submit orders to Schwab brokerage accounts.

---

## 2. Enable in Admin Settings (No Manual `.env` Editing Required)

### Option A: Admin Settings Web UI

Open **Settings → Data Sources** and configure:

- **US Stock Market Data Provider** (`US_STOCK_DATA_PROVIDER`): select **Charles Schwab Market Data API** (`schwab`)
- **Charles Schwab App Key** (`SCHWAB_APP_KEY`): your Schwab Developer Client ID
- **Charles Schwab App Secret** (`SCHWAB_APP_SECRET`): your Schwab Developer App Secret
- **Charles Schwab Callback URL** (`SCHWAB_CALLBACK_URL`): defaults to `https://127.0.0.1`
- **Enable Schwab WebSocket Streamer** (`SCHWAB_STREAMER_ENABLED`): optional real-time L1/L2 streaming
- *(Advanced tab)* `SCHWAB_RATE_LIMIT_PER_MIN` (`120`), `SCHWAB_TOKEN_STORAGE` (`auto`/`db`/`file`/`memory`), `SCHWAB_TOKEN_PATH`, `SCHWAB_PREFER_EXTENDED_LAST`

Click **Save** to reload the serving process. Restart other API and worker processes with the same configuration to apply changes across the deployment.

### Option B: Admin Settings API (AI Agent / Automation Friendly)

```bash
curl -X POST http://localhost:8888/api/settings/save \
  -H "Authorization: Bearer $ADMIN_JWT" \
  -H "Content-Type: application/json" \
  -d '{
    "data_source": {
      "US_STOCK_DATA_PROVIDER": "schwab",
      "SCHWAB_APP_KEY": "<your_app_key>",
      "SCHWAB_APP_SECRET": "<your_app_secret>",
      "SCHWAB_CALLBACK_URL": "https://127.0.0.1",
      "SCHWAB_STREAMER_ENABLED": "False"
    }
  }'
```

> Multi-market custom routing via `QD_MARKET_DATA_ROUTES='[{"market":"USStock","provider":"schwab"}]'` remains supported as an optional deployment-level override.

### Combining Schwab Market Data + Alpaca Execution

1. Set **US Stock Market Data Provider = `schwab`** in Settings and complete OAuth authorization below.
2. Add your Alpaca **Paper** (`PK*`) or Live (`AK*`) broker credential under **Account → Broker Accounts**.
3. Deploy any Strategy V2 or Open Python strategy targeting `USStock` and select the Alpaca credential. Quotes and K-lines route through Schwab; orders, risk checks, positions, and fills execute through Alpaca and QuantDinger's unified trading layer.

---

## 3. OAuth 2.0 Authorization & 7-Day Refresh Token Lifecycle

Schwab uses OAuth 2.0 Authorization Code flow with:

- **Access token**: valid for ~30 minutes (automatically refreshed across workers using PostgreSQL advisory lock / `FileLock` 120 seconds before expiry).
- **Refresh token**: expires after **7 days** (hard Schwab API policy; unattended background scripts cannot extend it past 7 days without browser re-consent).

Administrator endpoints under `/api/market/schwab/*` (require Admin JWT):

1. `GET /api/market/schwab/authorize-url` — returns `{"authorize_url": "...", "state": "...", "callback_url": "..."}`.
2. Open `authorize_url` in a browser, log in, approve access, and copy the redirected callback URL (`https://127.0.0.1/?code=...&session=...`).
3. `POST /api/market/schwab/exchange-code` with `{"callback_url": "<copied URL>"}` — exchanges the code and stores encrypted tokens in `qd_market_provider_tokens` (or `SCHWAB_TOKEN_PATH`).
4. `GET /api/market/schwab/status` — monitors token validity, `refresh_expires_in_seconds`, `needs_reauth`, active route status, and streamer health without exposing secrets.
5. `POST /api/market/schwab/refresh` — manually refreshes the access token.
6. `GET /api/market/schwab/quote/<symbol>` & `GET /api/market/schwab/orderbook/<symbol>` — admin diagnostics.

Use PostgreSQL (default) for multiple workers. Apply the `20261218_schwab_market_provider_tokens.sql` migration before authorization. A storage failure stops the refresh. For file storage, use a shared private path ending in `.enc` for encryption. Other filenames store plaintext JSON with owner-only permissions. Memory storage lasts for one process only.

> Existing `schwab-py` JSON token files are also readable directly by setting `SCHWAB_TOKEN_PATH=/path/to/token.json` in **Settings → Data Sources (Advanced)**.

---

## 4. Rate Limiting, Freshness & Failure Handling

- Sliding-window rate limiter enforces **120 requests/minute** by default (`SCHWAB_RATE_LIMIT_PER_MIN`).
- HTTP `401` triggers one forced access-token refresh retry; expired 7-day refresh tokens surface as `SchwabAuthError` (`status_code=401`, `needs_reauth=true`), triggering QuantDinger's `access_denied` metric and cooldown rather than tight retry loops.
- HTTP `429` records a structured `rate_limited` failure and cooperates with `MarketScheduler` backoff.
- Quote `timestamp` always carries Schwab's actual event timestamp (`tradeTime` / `quoteTime` / `regularMarketTradeTime`) so QuantDinger's regular-session freshness checks (`filter_execution_prices` and `valid_us_portfolio_mark`) remain accurate.
- Daily (`1D`) and weekly (`1W`) candles are normalized to UTC midnight of the NYSE trading date to match QuantDinger's equity candle calendar.
