# Charles Schwab 行情供应商适配指南

QuantDinger 已内置 **Charles Schwab Market Data v1** 行情供应商（`provider = "schwab"`），直接接入现有 `MarketDataService` 与 `DataSourceFactory`。行情路由与交易券商完全解耦，可自由组合 **Schwab 行情 + Alpaca（或 IBKR/Tiger/Webull/Forthright）交易执行**。

## 从券商面板绑定与续授权

使用工作区版 Web。管理员在 **连接 → 添加账户 → Charles Schwab** 中配置应用。在 Schwab 开发者平台启用所需产品并登记完全相同的 HTTPS 回调地址。同源 HTTPS 站点可复制面板建议的 `/schwab-callback.html` 完整地址。保持面板打开，在 Schwab 确认后浏览器自动返回。弹窗受阻时点击授权链接。本机 HTTP 可保留已登记的 `https://127.0.0.1`，授权后立即将地址栏完整网址粘贴到原面板。只接受本次授权的 state，超时或拒绝后重新发起。外层代理应关闭回调查询串日志。

面板分别验证 Market Data 报价和 Trader API 可读取的账户数。只启用行情的应用可以独立使用行情。绑定属于全站，面板不会创建交易凭据、切换美股行情源或启动策略。选择行情源见下文。授权接近到期时点击「一键续授权」，在官方页面确认后重新验证。缺少权限或网络异常可点击刷新。

在面板内设置个人到期提醒，默认提前 24 和 2 小时，可关闭或填写 1 至 167 的整数（最多 12 项）。使用个人通知设置的默认渠道。需要数据库迁移、Celery Beat 和 maintenance 消费者，每五分钟检查。只通知当前有效管理员，按到期时间、管理员、阈值和渠道去重。配置 HTTPS 的 `FRONTEND_URL` 可在通知中附带登录后打开面板的链接。多进程部署使用共享加密存储，确认各进程已加载配置。

---

## 1. 已适配的 Schwab 官方能力

| 能力 | Schwab 官方接口 / 服务 | QuantDinger 对应接口 |
| --- | --- | --- |
| 实时单标的与批量报价 | `GET /marketdata/v1/quotes`（`fields=quote,reference,regular`） | `get_ticker`、`get_tickers`（单批最多 200 标的，自动转换 `BRK.B` ↔ `BRK/B`） |
| 历史 K 线 | `GET /marketdata/v1/pricehistory` | `get_kline`（原生 `1m`/`5m`/`15m`/`30m`/`1D`/`1W`；按美股交易日历重采样 `3m`/`1H`/`4H`） |
| 盘口数据 | WebSocket `NASDAQ_BOOK` / `NYSE_BOOK`（L2），未订阅时降级为 `/quotes` 买一/卖一（L1） | `get_order_book`（明确标记 `depth_level: "l2" \| "l1"`） |
| 实时行情订阅 | `GET /trader/v1/userPreference` + WebSocket Streamer（`LEVELONE_EQUITIES`、`NASDAQ_BOOK`、`NYSE_BOOK`） | 在设置中开启 `SCHWAB_STREAMER_ENABLED` 或由策略调用 `ctx.subscribe_quotes(...)` |
| 交易时段 / 期权链 / 异动 | `/marketdata/v1/markets`、`/chains`、`/movers/{symbol}` | `SchwabMarketDataSource` 辅助方法 |

> 本适配以行情服务为目标，不涉及 Schwab 券商下单交易。

---

## 2. 在管理员设置中启用（无需手动修改 `.env`）

### 方式一：Web 管理员设置页面

进入 **系统设置 → 数据源（Data Sources）**，配置以下项目并保存（自动热加载生效）：

- **US Stock Market Data Provider**（`US_STOCK_DATA_PROVIDER`）：选择 **Charles Schwab Market Data API**（`schwab`）
- **Charles Schwab App Key**（`SCHWAB_APP_KEY`）：Schwab 开发者应用 Client ID
- **Charles Schwab App Secret**（`SCHWAB_APP_SECRET`）：Schwab 开发者应用 Secret
- **Charles Schwab Callback URL**（`SCHWAB_CALLBACK_URL`）：默认 `https://127.0.0.1`
- **Enable Schwab WebSocket Streamer**（`SCHWAB_STREAMER_ENABLED`）：按需开启实时 L1/L2 推送
- *（高级设置）* `SCHWAB_RATE_LIMIT_PER_MIN`（默认 `120`）、`SCHWAB_TOKEN_STORAGE`（`auto`/`db`/`file`/`memory`）、`SCHWAB_TOKEN_PATH`、`SCHWAB_PREFER_EXTENDED_LAST`

### 方式二：管理员设置 API（便于 AI / 自动化脚本接入）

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

> 仍兼容部署级自定义路由 `QD_MARKET_DATA_ROUTES='[{"market":"USStock","provider":"schwab"}]'`。

### 组合 Schwab 行情 + Alpaca 交易

1. 在 **系统设置 → 数据源** 中选择 `US_STOCK_DATA_PROVIDER = schwab` 并完成下方 OAuth 授权。
2. 在 **账户 → 券商账户** 中添加 Alpaca 模拟盘（`PK*`）或实盘（`AK*`）凭据。
3. 创建并部署 Strategy V2 或开放式 Python 策略，绑定该 Alpaca 凭据：行情自动走 Schwab，下单、风控、持仓与成交对账全部走 Alpaca 与 QuantDinger 统一交易链路。

---

## 3. OAuth 2.0 授权与 7 天 Refresh Token 管理

- **Access Token**：有效期约 30 分钟，到期前 120 秒由多进程锁（PostgreSQL 事务锁 / `FileLock`）安全自动刷新。
- **Refresh Token**：Schwab 官方硬性限制有效期为 **7 天**，到期后需由管理员通过浏览器重新授权。

管理员专用接口（`/api/market/schwab/*`，需管理员 JWT）：

1. `GET /api/market/schwab/authorize-url`：返回 Schwab 官方授权登录链接。
2. 浏览器完成登录后复制跳转回调地址（`https://127.0.0.1/?code=...`）。
3. `POST /api/market/schwab/exchange-code` 传入 `{"callback_url": "<回调地址>"}`，加密保存 Token。
4. `GET /api/market/schwab/status`：查看授权状态、`refresh_expires_in_seconds`、`needs_reauth`、路由生效状态及 Streamer 状态（不暴露任何密钥）。
5. `POST /api/market/schwab/refresh`：手动触发 Access Token 刷新。
6. `GET /api/market/schwab/quote/<symbol>` 与 `/orderbook/<symbol>`：管理员行情与盘口诊断。

多进程部署建议使用默认的 PostgreSQL，授权前应用 `20261218_schwab_market_provider_tokens.sql` 迁移。存储失败时停止刷新。文件模式请使用以 `.enc` 结尾的私有共享路径启用加密，其他文件名会以明文 JSON 保存，仅文件所有者可读写。内存模式仅在当前进程内有效。

> 如已有 `schwab-py` 生成的 Token 文件，可在 **系统设置 → 数据源（高级设置）** 中直接填写 `SCHWAB_TOKEN_PATH` 复用。

---

## 4. 限流、新鲜度与异常处理

- 内置滑动窗口限流器默认遵循 **120 次/分钟**（`SCHWAB_RATE_LIMIT_PER_MIN`）。
- HTTP `401` 自动强制刷新一次 Access Token 并重试；Refresh Token 过期或失效时返回 `SchwabAuthError`（`status_code=401`、`needs_reauth=true`），接入 QuantDinger 监控指标与冷却机制，避免无效死循环重试。
- 行情 `timestamp` 始终使用 Schwab 原始成交/报价时间戳，确保 QuantDinger 常规交易时段新鲜度校验（`filter_execution_prices`、`valid_us_portfolio_mark`）准确有效。
- 日线（`1D`）与周线（`1W`）时间戳统一归整至美股交易日 UTC 零点，与 QuantDinger K 线日历保持一致。
