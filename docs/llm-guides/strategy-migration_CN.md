# 用 AI 将已有策略迁移到本仓库

[English](strategy-migration.md) · [项目工作区](../deployment/STRATEGY_WORKSPACE_CN.md) · [策略 V2](../trading/STRATEGY_DEV_GUIDE_CN.md) · [Open Python](../trading/OPEN_PYTHON_STRATEGIES_CN.md) · [实盘安全](../trading/LIVE_TRADING_SAFETY_CN.md)

适用仓库为 `yaho7/QuantDinger`。给编程助手提供本文、目标提交、策略入口和脱敏数据。私有代码留在授权工作区，排除 `.env`、券商密钥、OAuth 令牌和账户明细。以下路径均相对于仓库根目录。

## 可直接交给 AI 的任务

> 阅读 AGENTS.md 和 docs/llm-guides/strategy-migration_CN.md。把 <策略入口> 适配到这个提交。先列出运行模式、市场与标的、交易时段和时区、信号所用数据的时间点、预热、仓位单位、风控、依赖、外部副作用。保留原信号公式和参数默认值。将数据、订单、状态和等待替换为对应的 QuantDinger 接口。对同一组固定输入比较改造前后的信号和目标仓位，列出行为差异、未验证项以及回退版本。禁止自行启用 Open Python、绑定账户、启动策略、发单或平仓。

## 1. 先选运行模式

| 原策略需要 | 迁移目标 | 入口与限制 |
| --- | --- | --- |
| 历史回测、已收盘 K 线、平台调度 | Strategy API V2 | 参考 [V2 示范](../../library/strategies/001_quantdinger_bollinger_breakout.py)。在 `initialize(context)` 声明标的池、订阅和预热，在 `handle_data(context, data)` 计算。使用平台的 `get_history` 和订单意图。 |
| 自主循环、外部服务或第三方包 | Open Python 单文件 | 在 `run(ctx)` 或 `async def run(ctx)` 内管理循环，或使用 `on_start/on_tick/on_stop`。定义了 `run` 或 `main` 时优先执行它。仅保留 V2 回调不会驱动 Open Python。 |
| 多模块、模型或专用解释器 | Open Python 外部项目 | 在后端和 trading-worker 可见的受信目录部署审核过的版本。记录 Git SHA、Python 版本和 `uv.lock`。项目的 `codeHash` 只覆盖源码字符串、路径与入口，无法检测目录内的任意文件变化。 |

V2 是默认选择。需要自主运行又要求对照回测时，提取无副作用的信号函数，分别验证 V2 适配和 Open Python 回放。不要把 Open Python 的语法检查当作回测结果。Open Python 进程没有沙箱，默认关闭，要求 `OPEN_PYTHON_STRATEGIES_ENABLED=true` 和当前有效的管理员。不要将隐藏源码、市场策略或现有 V2 源码直接提权。

## 2. 逐项替换策略代码

以下接口属于 [Open Python SDK](../../backend_api_python/app/services/open_python/sdk/quantdinger_sdk.py)。不要在 V2 中照搬 `ctx` 方法。

| 原代码 | Open Python 替换方式 | 核对点 |
| --- | --- | --- |
| 全局配置、命令行参数 | `# @param` 和 `ctx.params.get("length", 20)` | 保留单位、类型和默认值。密钥不要作为参数。 |
| 循环、定时任务 | `ctx.is_stopping()`、`ctx.sleep(seconds)`、`ctx.heartbeat({...})` | `sleep` 返回假时退出。回调模式由子进程调度，避免再套循环。 |
| 行情客户端 | `ctx.get_quote("USStock:AAPL")`、`ctx.get_quotes(["AAPL", "MSFT"], market="USStock")` | 批量结果以原始请求字符串为键，缺失标的可能没有键。 |
| 历史数据 | `ctx.get_klines("USStock:AAPL", "5m", 21, closed_only=True)` | 返回字典列表。检查时间顺序、重复、缺口、预热量和非有限值。 |
| 账户和持仓 | `ctx.get_portfolio()`、`ctx.get_positions(scope="strategy")`、`ctx.get_position(symbol)` | 账户总仓不能当成当前策略可卖仓位。 |
| 本地缓存 | `ctx.state.get(key)`、`ctx.state.update(values, flush=True)` | 保存可 JSON 序列化的决策标记和订单 ID。大文件放 `ctx.data_dir`。 |
| 直接调用券商 | `ctx.order`、`ctx.order_notional`、`ctx.order_target`、`ctx.order_target_value`、`ctx.order_target_percent` | 区分本次增量与最终目标。通过平台桥接提交，保留策略归属和风控。 |

### 无下单示例

原规则是最新收盘价高于此前 20 根收盘价的均值。下面只记录判断。相同事件重放时跳过，最新一根不会进入基准均值。生产策略还需按交易日历验证缺口和时效。

```python
import math


def on_tick(ctx):
    symbol = "USStock:AAPL"
    bars = ctx.get_klines(symbol, "5m", 21, closed_only=True)
    if len(bars) < 21:
        return
    try:
        times = [int(b["time"]) for b in bars[-21:]]
        prices = [float(b["close"]) for b in bars[-21:]]
    except (KeyError, TypeError, ValueError, OverflowError):
        return
    if times[0] <= 0 or any(a >= b for a, b in zip(times, times[1:])):
        return
    if not all(math.isfinite(x) and x > 0 for x in prices):
        return
    key = f"above_mean:v1:{symbol}:5m"
    if times[-1] <= ctx.state.get(key, 0):
        return
    above = prices[-1] > sum(prices[:-1]) / 20
    ctx.log(f"{symbol} bar={times[-1]} above_mean={above}")
    ctx.state.set(key, times[-1], flush=True)
```

离线输入按时间递增，前 20 根均为 100，最后一根 101 应得到 `True`，100 应得到 `False`。两个用例使用独立状态。历史不足、重复时间、NaN 和同一根重放都不应产生新日志。该标记只用于去重计算，不能保证订单只执行一次。[完整参考策略](../examples/open_python_reference_strategy.py) 含下单调用，阅读前先区分用途。

## 3. 本仓库的行情与订单语义

- **Schwab 行情**。由管理员设置 `US_STOCK_DATA_PROVIDER=schwab`，执行券商另选。检查 `quote_source`、`market_session`、`stale` 和事件时间。Schwab 报价 `timestamp` 为毫秒，历史 K 线 `time` 为秒。盘外主价格可能是常规收盘价。禁止把接收时间、旧成交价或新盘口等同于新成交。依赖 L2 深度时检查 `depth_level`，降至 `l1` 时跳过。详见[配置与 OAuth](../trading/SCHWAB_MARKET_DATA_CN.md)和[适配器](../../backend_api_python/app/data_sources/schwab.py)。
- **Alpaca 美股**。增买 0.25 股对应 `ctx.order(symbol, 0.25, side="buy")`，增买 25 美元对应 `ctx.order_notional(symbol, 25, side="buy")`。目标持仓占策略净值 10% 对应 `ctx.order_target_percent(symbol, 0.10)`。禁止将 10 当作 10%。[客户端](../../backend_api_python/app/services/alpaca_trading/client.py)将金额向下截到美分，最低 1 美元，股数最多 9 位小数。检查可交易、可碎股、交易时段和订单类型。市价金额开仓与按股数限额退出分开处理，`qty_available=0` 不可卖出。详见[持仓归属](../../backend_api_python/app/services/live_trading/alpaca_ownership.py)。
- **回执与恢复**。以标的、周期、事件时间和动作生成稳定的 `client_order_id`，区分多次合法决策。`accepted/queued` 只表示提交，目标已满足可能返回 `noop`。超时、重启或部分成交后先查 `get_order_status`、`get_orders`、`get_fills` 与策略持仓。状态未知时暂停加仓并对账。桥接返回 HTTP 410 时退出旧进程，禁止换令牌重试。见[桥接实现](../../backend_api_python/app/services/open_python/bridge.py)。

## 4. 从工作区到停止状态的部署

已审核的美股单文件策略可在预览后选择「Open Python → 检查并另存源码」。服务端要求有效管理员权限和 `OPEN_PYTHON_STRATEGIES_ENABLED=true`。核对源码编号和美元初始资金，仅在获得授权后点击「创建信号策略（不启动）」。新策略不带交易凭据，自动重启次数为零。到策略管理核对策略编号和停止状态。语法和入口检查不验证依赖，Open Python 启动后没有沙箱隔离。

1. 在策略编辑器打开「项目工作区」。指定管理员可通过 GitHub App 设备码读取私库。审查代码与依赖后在终端运行 `uv sync --locked`，用模拟上下文测试。点击「查看已提交版本」并确认导入仅替换单文件草稿，不传递 `.venv`、其他模块或运行模式。工作区令牌与 Agent Token 不通用。
2. 如获授权使用 [Agent Gateway](../agent/agent-openapi.json)，使用管理员名下的 Agent Token 和 W 权限。写操作带 `Idempotency-Key`，同一请求重试复用，不同操作另取。下面是单文件 Open Python 的最小请求。先将其中的 `runtimeMode`、`metadata`、`code` 发往 `POST /api/agent/v1/strategy-sources/compile`，检查返回的 `manifest.runtimeMode`、`handlers`、`universe` 和 `param_schema`。编译不执行导入或验证依赖。

```json
{
  "name": "AAPL observer",
  "runtimeMode": "open_python",
  "metadata": {"runtime_mode": "open_python", "markets": ["USStock"], "symbols": ["USStock:AAPL"]},
  "code": "def on_tick(ctx):\n    ctx.heartbeat({'observed': True})\n"
}
```

3. 仅在获准保存时，将上面的 `code` 换成审核后的完整源码，重新编译，再带上 `name` 调用 `POST /api/agent/v1/strategy-sources`。检查返回源码的 ID、版本及 `asset_type=open_python`。部署使用该来源的最新保存版本，提交前复核版本。以下 `sourceId` 为示例，替换后才可向 `POST /api/agent/v1/strategies` 提交。

```json
{
  "name": "AAPL observer",
  "sourceId": 42,
  "runtimeMode": "open_python",
  "executionMode": "signal",
  "initialCapital": 10000,
  "openPython": {"tick_interval_seconds": 5, "max_restarts": 2, "stop_grace_seconds": 10}
}
```

4. 核对部署为 `stopped`，记录 `strategy_id`。这里结束自动化。平台 `signal` 只发信号。连接 Alpaca Paper 也走 `live` 执行通道，具体账户由凭据决定。不要把切换凭据、启动、撤单或平仓当作验证步骤。Open Python 暂不支持非零 `equityTakeProfitPct` 和 `equityStopLossPct`，迁移依赖这些保护的策略时应明确报告阻塞，不能悄悄去掉保护。

外部项目需设置 `OPEN_PYTHON_PROJECTS_ROOT`，在源码的 `metadata` 中指定 `project_path` 和 `entrypoint`（如 `src/main.py:run`），部署时可在 `openPython` 指定 `python_executable`。配置了 `OPEN_PYTHON_ALLOWED_PYTHON_ROOTS` 时检查解释器符号链接的最终目标。参见[策略检查](../../backend_api_python/app/services/open_python/policy.py)、[启动入口](../../backend_api_python/app/services/open_python/child_bootstrap.py)和[部署字段](../../backend_api_python/app/services/strategy_v2/deployment.py)。

## 5. 验证并交付

在已安装开发依赖的 Linux 环境运行相关回归测试。V2 示例检查命令只适用于 V2，不能代替私有策略自身的离线测试。

```sh
python scripts/contribute.py strategy --check --file library/strategies/001_quantdinger_bollinger_breakout.py
cd backend_api_python
python -m pytest tests/test_open_python_strategy.py tests/test_schwab_market_data.py tests/test_alpaca_notional_and_fractional.py tests/test_alpaca_ownership.py tests/test_pending_order_worker_alpaca_sync.py -q
```

交付原策略与新策略的同输入对照表，覆盖空数据、重复 K 线、停牌或过期报价、部分成交、重启和停止。标明实际跑过的用例、未验证的账户行为、源码版本及回退步骤。回退时先核对未结委托和仓位。恢复代码不会撤销已经成交的交易。
