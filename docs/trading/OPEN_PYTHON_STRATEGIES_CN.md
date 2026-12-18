# 开放式 Python 策略指南（Open Python）

QuantDinger 在完整保留原有受限沙箱 **Strategy API V2** 模式的基础上，提供管理员可在系统设置中直接启用的开放式 Python 策略模式（`runtime_mode = "open_python"`）。

开放式 Python 在 `trading-worker` 监管的子进程中运行。只运行已审核的代码和依赖。该进程没有沙箱，可以访问其系统账户可用的文件和网络。仅通过平台 SDK 提交的订单才受 QuantDinger 交易控制约束。

---

## 1. 在管理员设置中启用（无需手动修改 `.env`）

开放式 Python 模式默认关闭，管理员无需登录服务器改 `.env`，直接通过设置界面或设置 API 开启即可：

1. **Web 管理界面**：进入 **系统设置 → 策略运行时（Strategy Runtime）**，开启 **Open Python Strategies (Admin Only)**（对应字段 `OPEN_PYTHON_STRATEGIES_ENABLED`），点击保存即生效（热加载）。如需指定外部项目根目录或虚拟环境白名单，可在高级设置中填写 `OPEN_PYTHON_PROJECTS_ROOT`、`OPEN_PYTHON_DATA_ROOT`、`OPEN_PYTHON_ALLOWED_PYTHON_ROOTS`。
2. **管理员设置 API**：
   ```bash
   curl -X POST http://localhost:8888/api/settings/save \
     -H "Authorization: Bearer $ADMIN_JWT" \
     -H "Content-Type: application/json" \
     -d '{
       "strategy_runtime": {
         "OPEN_PYTHON_STRATEGIES_ENABLED": "True"
       }
     }'
   ```
3. **管理员身份校验**：仅限活跃的 `admin` 账号（人类管理员 JWT 或管理员名下的 Agent Token）可校验、保存、部署和运行开放式 Python 策略；每次保存、启动和执行都会从数据库重新验证管理员身份。

> `.env` 仍作为可选部署默认值兼容保留，但日常开关与路径配置全部可在系统设置中完成。

### 安全隔离边界

- 子进程使用**白名单脱敏环境变量**，绝不透传 `DATABASE_URL`、`SECRET_KEY`、`CREDENTIAL_ENCRYPTION_KEY`、Redis 密码或券商交易密钥。
- 所有平台交互均通过每轮运行专属的 **本机回环 HTTP JSON-RPC 桥**（`127.0.0.1:<随机端口>` + 256 位随机 Bearer Token）完成，严格绑定当前 `(user_id, strategy_id, strategy_run_id, runtime_fencing_token)`。
- 外部项目路径严格限制在 `OPEN_PYTHON_PROJECTS_ROOT` 内，防止路径穿越。
- 停止策略默认仅优雅退出进程（`ctx.is_stopping()` → `SIGTERM` → `SIGKILL`），**不会隐式清仓**；仅在显式调用停止并平仓（`close_positions=true`）时才经统一风控链路平仓。
- 新建部署默认 `executionMode="signal"`（仅发送信号，不连接券商执行）且初始状态为 `stopped`。

---

## 2. AI Agent 与编程助手快速接入指南

先看 [AI 迁移指南和离线示例](../llm-guides/strategy-migration_CN.md)。以下 Agent Gateway 请求需要有效管理员名下且具备相应权限的 Agent Token。每项操作使用独立的幂等键。第 3 至 5 步会改变平台状态，仅执行明确获准的步骤。

### 第 1 步：检查或开启设置开关

- 查询功能开关：`GET /api/settings/public-config`，检查 `"open_python_strategies_enabled": true`。
- 若未开启，由管理员调用 `POST /api/settings/save` 传入 `{"strategy_runtime": {"OPEN_PYTHON_STRATEGIES_ENABLED": "True"}}`。

### 第 2 步：语法与契约校验

- **Agent Gateway（`SCOPE_W`）**：
  ```bash
  curl -X POST http://localhost:8888/api/agent/v1/strategy-sources/compile \
    -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -H "Idempotency-Key: compile-open-py-1" \
    -d '{
      "runtimeMode": "open_python",
      "code": "# @param order_usd float 25.0 单笔金额\nimport numpy as np\ndef run(ctx):\n    ctx.log(\"hello\")\n",
      "metadata": {"markets": ["USStock"], "symbols": ["USStock:AAPL"]}
    }'
  ```
- **人类 Web API（管理员 JWT）**：`POST /api/strategies/verify`，请求体相同。

### 第 3 步：保存策略源码

- **Agent Gateway（`SCOPE_W`）**：
  ```bash
  curl -X POST http://localhost:8888/api/agent/v1/strategy-sources \
    -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -H "Idempotency-Key: create-open-py-src-1" \
    -d '{
      "name": "Schwab Momentum OpenPy",
      "asset_type": "open_python",
      "code": "<完整 Python 源码>",
      "metadata": {
        "runtime_mode": "open_python",
        "markets": ["USStock"],
        "symbols": ["USStock:AAPL", "USStock:MSFT"]
      }
    }'
  ```
- **人类 Web API**：`POST /api/strategies/script-sources/create`。

### 第 4 步：创建策略部署（默认信号模式、停止状态）

```bash
curl -X POST http://localhost:8888/api/agent/v1/strategies \
  -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: deploy-open-py-1" \
  -d '{
    "name": "Schwab-Alpaca OpenPy",
    "sourceId": 42,
    "initialCapital": 10000,
    "executionMode": "signal",
    "runtimeMode": "open_python",
    "params": {"order_usd": 25.0, "interval_sec": 1.0},
    "openPython": {
      "tick_interval_seconds": 1.0,
      "max_restarts": 5,
      "stop_grace_seconds": 10
    }
  }'
```

如需绑定 Alpaca 模拟盘（`PK*`）或实盘（`AK*`）执行，设置 `"executionMode": "live"` 与 `"credentialId": <alpaca_credential_id>`；行情源在 **系统设置 → 数据源（Data Sources）** 中独立配置为 `schwab`，二者完全解耦。

### 第 5 步：启动、查看日志与优雅停止

```bash
# 启动（SCOPE_T；实盘需额外传 "confirm_live_trading": true）
curl -X POST http://localhost:8888/api/agent/v1/strategies/101/start \
  -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: start-open-py-1" \
  -d '{"mode": "signal"}'

# 查看运行日志（SCOPE_R）
curl -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  "http://localhost:8888/api/agent/v1/strategies/101/logs?limit=50&after_id=0"

# 优雅停止（默认不平仓，SCOPE_T）
curl -X POST http://localhost:8888/api/agent/v1/strategies/101/stop \
  -H "Authorization: Bearer $ADMIN_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: stop-open-py-1" \
  -d '{"close_positions": false}'
```

---

## 3. 策略开发方式

支持单文件脚本或完整 Python 项目目录，不限定 Python 版本、依赖管理工具、第三方库或运行频率（支持秒级/亚秒级轮询、定时、事件驱动或 `asyncio`）。完整可运行示例见 [docs/examples/open_python_reference_strategy.py](../examples/open_python_reference_strategy.py)。

### 方式 A：单文件自主循环（`run(ctx)` / `async def run(ctx)`）

```python
"""秒级美股动量策略示例"""

# @param symbol str USStock:AAPL 交易标的
# @param order_usd float 25.0 单笔金额（美元）
# @param interval_sec float 1.0 运行频率（秒）

import numpy as np


def run(ctx):
    symbol = ctx.params.get("symbol", "USStock:AAPL")
    order_usd = float(ctx.params.get("order_usd", 25.0))
    interval_sec = float(ctx.params.get("interval_sec", 1.0))

    ticks = int(ctx.state.get("ticks", 0))
    ctx.log(f"策略启动: {symbol}, 恢复计数={ticks}")

    while not ctx.is_stopping():
        quote = ctx.get_quote(symbol)
        price = float(quote.get("last") or 0.0)
        ticks += 1
        ctx.state.set("ticks", ticks, flush=True)
        ctx.heartbeat({"last_price": price, "ticks": ticks})

        if price > 0 and ticks == 1:
            receipt = ctx.order_notional(symbol, order_usd, side="buy", reason="initial_entry")
            ctx.log(f"已提交统一下单: {receipt}")

        if not ctx.sleep(interval_sec):
            break
```

### 方式 B：回调模式（`on_start` / `on_tick` / `on_stop`）

通过 `openPython.tick_interval_seconds` 配置触发间隔（如 `0.5` 或 `1.0` 秒）。

### 方式 C：完整 Python 项目目录

在 **系统设置 → 策略运行时** 中设置 `OPEN_PYTHON_PROJECTS_ROOT=/srv/qd_projects`，部署时传入：

```json
{
  "runtimeMode": "open_python",
  "openPython": {
    "project_path": "my_ml_strategy",
    "entrypoint": "src/main.py:run",
    "python_executable": "/opt/venvs/ml-env/bin/python",
    "max_restarts": 5,
    "stop_grace_seconds": 10
  }
}
```

平台自动向子进程 `PYTHONPATH` 注入零依赖纯标准库 SDK（`quantdinger_sdk`），任何 Python 3.8+ 虚拟环境均可直接 `import quantdinger_sdk`（或调用 `quantdinger_sdk.connect_from_env()`）。

---

## 4. SDK 接口速查（`StrategyContext`）

| 分类 | 接口 |
| --- | --- |
| 基础与参数 | `ctx.strategy_id`、`ctx.run_id`、`ctx.execution_mode`、`ctx.params`、`ctx.data_dir` |
| 控制与观测 | `ctx.is_stopping()`、`ctx.sleep(seconds)`、`ctx.heartbeat(metrics)`、`ctx.log(msg, level)`、`ctx.notify(title, msg)` |
| 持久化状态 | `ctx.state.get/set/update/delete/all/save()`（持久化至 PostgreSQL `strategy_runtime_state`） |
| 平台行情（含 Schwab） | `ctx.get_quote(...)`、`ctx.get_quotes(...)`、`ctx.get_klines(...)`、`ctx.get_order_book(...)`、`ctx.subscribe_quotes(...)` |
| 账户与持仓 | `ctx.get_account()`、`ctx.get_portfolio()`、`ctx.get_positions(scope="strategy"\|"account")`、`ctx.get_position(symbol)` |
| 统一交易执行 | `ctx.order(...)`、`ctx.order_notional(...)`（别名 `order_value`）、`ctx.order_target(...)`、`ctx.order_target_value(...)`、`ctx.order_target_percent(...)`、`ctx.cancel_order(cid)`、`ctx.get_order_status(cid)`、`ctx.get_orders(status="all", limit=50)`、`ctx.get_fills(symbol="", limit=50)` |

---

## 5. 异常恢复与防重入

- 子进程异常退出（`exit_code != 0`）时，监管器记录错误日志并按指数退避自动重启（默认 `max_restarts=5`，稳定运行 60 秒后清零计数）。
- 同一轮运行内子进程重启后，策略代码应读取 `ctx.state` 和 `ctx.data_dir` 恢复状态。再次提交订单前，通过 `ctx.get_orders()`、`ctx.get_fills()` 和 `ctx.get_positions()` 对账订单、成交和持仓。
- 租约失效或被新轮次抢占（fencing token 失效）时，RPC 桥立即拒绝下单（`HTTP 410`）并终止旧子进程；超过重启上限时自动停止策略，**绝不隐式平仓**。

## 只读模拟账户检查

`ctx.get_alpaca_paper_snapshot()` 仅允许绑定了 Alpaca Paper 凭据的执行通道，普通 signal 模式不可用。返回 `paper`、`blocked`、`cash`、`equity`、`buying_power`、交易时钟（`open`、`timestamp`、`next_close`，秒）、账户级 `positions` 和 `open_order_ids`。传入美股代码时仅返回模拟环境、可交易和碎股标志。快照失败时阻止发单，不可将读取错误当作空仓。账户级持仓不代表策略可售数量。Schwab 批量报价的 `quote_timestamp` 为买卖盘事件毫秒时间，缺失时不得用成交或接收时间替代。
