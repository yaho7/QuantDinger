# 策略工作区

在项目根目录执行以下命令。需要 Git、Python 3.10+、Docker Compose v2 和网络连接。

```sh
python3 scripts/workspace.py
```

脚本从官方 QuantDinger-Vue 获取 `extensions/workspace/vue.rev` 固定的提交，在临时目录检查和应用补丁，用项目的 `bootstrap_env.py` 初始化或补全根目录 `.env`，验证 Compose 配置并构建启动整个项目。首次登录请在本机查看 `.env` 的管理员凭据并修改初始密码。默认地址为 http://localhost:8888 。原有实例升级前请备份数据库、配置和卷，安排维护时间，启动命令可能重建交易服务。

旧版单用户模式缺少初始密码状态，工作区会拒绝访问。仅限指定的已登录管理员使用，默认用户 ID 为 1。可在根目录 `.env` 设置 `WORKSPACE_ADMIN_ID` 后重跑命令。在策略编辑器打开「项目工作区」。使用 HTTPS 或本机回环地址，切勿把终端开放给不受信任的用户。

## 使用 Actions 预构建镜像

推送到 `main` 或从该分支手动运行 **Package QuantDinger for deployment** 将发布 Linux amd64 和 arm64 镜像。等发布成功后，在部署机检出同一提交，执行 `python3 scripts/workspace.py deploy`。脚本从 `ghcr.io/yaho7` 拉取该提交的后端、定制 Web 和工作区镜像，全部拉取成功后才更新容器。移动端仍使用原配置。私有镜像需要先在部署机登录 GHCR。其他仓库可通过进程环境变量 `QD_WORKSPACE_REGISTRY` 指定自己的仓库前缀。

部署需要支持 `!reset` 的 Docker Compose。首次部署后，升级时仍使用 `deploy`。Actions 不直接连接服务器。升级前请备份数据库、配置与工作区卷并安排维护时间。

## GitHub 私库

1. 在 GitHub 创建 GitHub App，开启 [Device Flow](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app)，只授予 Contents 只读权限，安装到需要读取的仓库。
2. 把公开的 Client ID 写入根目录 `.env` 的 `WORKSPACE_GITHUB_CLIENT_ID` 并重跑启动命令。无需配置私钥、Client Secret 或个人令牌。公开仓库可以跳过授权。
3. 在项目工作区顶部点击「绑定 GitHub」，选择「复制设备码并打开 GitHub」。若浏览器禁止复制，请手动输入显示的设备码。只在 GitHub 页面确认自己刚申请的设备码。工作区自动轮询并显示绑定账号和剩余时间。拒绝或过期后可重新绑定。输入项目名和 `owner/repo`，点击「克隆」。拉取时填写原仓库名。认证在临时裸仓库中完成，项目只收到 Git bundle。服务最多使用内存中的授权一小时。断开或重启会清除本地授权，彻底撤销请在 GitHub 设置中操作。
4. 支持本地提交和分支，拉取要求工作区干净且只能快进。按钮不提供推送、子模块或 Git LFS 同步。提交前检查包含未跟踪文件的列表，避免提交密钥。终端里的 Git 不会获得网页授权。

## 运行和导入

项目在 `workspace-projects` 卷持久化，按管理员和项目分目录，每个项目使用独立的 Linux UID。工作区容器没有 Docker 套接字、交易数据库、券商密钥或宿主机目录挂载。它允许网络访问，各项目共享容器和资源配额，仅适合可信代码。终端每 30 秒复核权限，单次最长一小时。关闭终端并不保证所有后台任务退出。

新项目可在终端执行 `uv init --bare`、`uv add pandas`、`uv run python strategy.py`。已有项目审核依赖后可点击「同步依赖」执行 `uv sync --locked`，每个项目使用自己的 `.venv`，默认使用 Python 3.12。提交 `pyproject.toml` 与 `uv.lock`。安装依赖可能执行第三方代码。

填写项目内的 Python 文件路径。写入已有文件前先查看工作文件。可预览当前文件或 HEAD 提交的文件，并确认替换 IDE 草稿。保存、验证、部署和启动沿用平台原有流程。导入只复制单个源文件，不会把工作区的虚拟环境或其他模块挂给交易进程。多文件可信策略需单独准备经审核的运行目录，参见[开放式 Python](../trading/OPEN_PYTHON_STRATEGIES_CN.md)。

已审核的美股单文件策略可在预览后选择「Open Python → 检查并另存源码」。服务端要求有效管理员权限和 `OPEN_PYTHON_STRATEGIES_ENABLED=true`。核对源码编号和美元初始资金，仅在获得授权后点击「创建信号策略（不启动）」。新策略不带交易凭据，自动重启次数为零。到策略管理核对策略编号和停止状态。语法和入口检查不验证依赖，Open Python 启动后没有沙箱隔离。

## 同步上游

```sh
python3 scripts/workspace.py check --check-upstream
python3 scripts/workspace.py build
```

第一条命令检查前端补丁和 Compose，并在临时裸仓库中试合并官方 main 与本地 HEAD（Git 2.38+，不含未提交文件）。第二条只构建 Web 和工作区镜像。可用 `--vue-source /path/to/QuantDinger-Vue` 读取已有 Git 仓库。用 `check --check-vue <完整提交SHA>` 试验新版本。通过后再更新 `vue.rev`。补丁失败时仅调整 `vue.patch` 中对应的工具栏、依赖或 Nginx 接入点。

后端保留上游历史，在干净的集成分支合并官方 main，避免压缩上游提交。运行策略、行情、账号隔离测试以及下列工作区测试。无文本冲突仍需检查交易语义。通过后再部署。保留最近验证过的代码和镜像，回退时先检查数据库兼容性。

```sh
docker run --rm --network none --read-only --tmpfs /projects --tmpfs /tmp \
  -v "$PWD/extensions/workspace/service/test_service.py:/opt/workspace/test_service.py:ro" \
  quantdinger-workspace:local .venv/bin/python -B -m unittest test_service
```

启动和更新使用同一个脚本。单独运行默认 Compose 或官方预构建启动器会跳过工作区。用 `python3 scripts/workspace.py stop` 停止整个项目并保留卷。

如需挂载独立的受信项目，可追加 `--overlay /absolute/path/compose.local.yml`。脚本将该文件放在所有内置 Compose 文件之后。先用 `check` 验证。每次启动、升级和停止都要带上同一参数。覆盖文件可以修改容器权限，仅使用已审核的本地文件。
