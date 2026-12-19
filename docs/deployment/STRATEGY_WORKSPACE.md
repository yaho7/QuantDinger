# Strategy workspace

From the repository root, with Git, Python 3.10+, Docker Compose v2 and internet access, run

```sh
python3 scripts/workspace.py
```

The launcher fetches the official QuantDinger-Vue commit pinned by `extensions/workspace/vue.rev`, checks and applies the patch in a temporary checkout, runs the existing `bootstrap_env.py` to create or complete the root `.env`, validates Compose and starts the full stack from source. On a fresh installation read the administrator credentials locally from `.env` and change the initial password. Open http://localhost:8888 by default. Before upgrading an existing instance back up its database, configuration and volumes. Schedule downtime since this command may recreate trading services.

Only the designated signed-in administrator (default user ID 1) can use the workspace. To select a different admin set `WORKSPACE_ADMIN_ID` in the root `.env` and rerun the launcher. Open **Project workspace** in the strategy editor. Use HTTPS or loopback and grant terminal access only to trusted operators. Legacy single-user mode lacks the required initial-password status.

## Deploy prebuilt images from Actions

Push to `main` or manually run **Package QuantDinger for deployment** on that branch to publish Linux amd64 and arm64 images. After publication succeeds, check out the same commit on the deployment host and run `python3 scripts/workspace.py deploy`. The launcher pulls the backend, customized Web and workspace images for that commit from `ghcr.io/yaho7` before updating containers. Mobile keeps its existing configuration. Sign in to GHCR first for private images. Forks can set the process environment variable `QD_WORKSPACE_REGISTRY` to their own registry prefix.

Use a Compose version supporting `!reset` and keep using `deploy` for upgrades. Actions has no direct server access. Back up the database, configuration and workspace volume and schedule downtime before upgrading.

## Private GitHub repositories

1. Create a GitHub App with [device flow](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app) enabled and read-only Contents access. Install it on selected repositories.
2. Set `WORKSPACE_GITHUB_CLIENT_ID` to the public client ID in the root `.env` and rerun the launcher. No private key, client secret or personal token is required. Public repositories work without authorization.
3. Choose **Connect GitHub** at the top of the workspace, then **Copy code and open GitHub**. Enter the code manually if clipboard access is unavailable. Confirm only your own code on GitHub. The workspace polls for approval, verifies your login and displays the remaining session time. Reconnect after denial or expiry. Enter a project name and `owner/repo`, then choose **Clone**. Supply the same repository name for pulls. Authenticated Git runs against a temporary bare repository. The project receives a Git bundle. The controller uses the in-memory token for up to an hour. Disconnect or restart to forget it locally. Revoke access in GitHub settings.
4. Commits and branches are local. Pull requires a clean worktree and a fast-forward. Buttons do not push or sync submodules or Git LFS. Review all changes including untracked files for secrets before committing. Terminal Git does not inherit web authorization.

## Run and import

The `workspace-projects` volume stores projects by administrator and project, with separate Linux UIDs. The workspace has no Docker socket, trading database or broker credential mounts, or host bind mounts. Projects have network access and share the container and its resource limits. Use trusted code only. Terminal access is rechecked every 30 seconds and expires after an hour. Closing the terminal may leave background processes running.

In a new project try `uv init --bare`, `uv add pandas`, then `uv run python strategy.py`. For an existing project review dependencies and choose **Sync packages** to run `uv sync --locked`. Each project has its own `.venv` with Python 3.12 by default. Commit `pyproject.toml` and `uv.lock`. Installing packages can execute third-party code.

Enter a project-relative Python path. Preview the working file before overwriting it. Review either the working file or the file at HEAD and confirm replacement of the editor draft. Save, validation, deployment and start use the existing platform workflow. Import copies a single source file. The workspace environment and modules are never mounted into trading processes. For trusted multi-file deployments provision a separately reviewed runtime directory as described in [Open Python](../trading/OPEN_PYTHON_STRATEGIES.md).

For a reviewed single-file US stock strategy, preview the file and choose **Open Python → Check and save new source**. The server requires an active administrator and `OPEN_PYTHON_STRATEGIES_ENABLED=true`. Review the saved source ID and initial capital in USD, then choose **Create stopped signal strategy** only if authorized. This creates a separate signal deployment with no credentials and no automatic restarts. Verify the ID and stopped status in Strategy Management. Syntax and entry-point checks do not verify dependencies. Open Python runs without a sandbox.

## Upstream updates

```sh
python3 scripts/workspace.py check --check-upstream
python3 scripts/workspace.py build
```

The first command checks the frontend patch and Compose, then tests a merge between upstream main and committed HEAD in a temporary bare repository (Git 2.38+). The second builds only the Web and workspace images. Pass `--vue-source /path/to/QuantDinger-Vue` for a local Git mirror. Try a candidate with `check --check-vue <full-commit-sha>` before updating `vue.rev`. If the patch no longer applies, adjust the affected toolbar, package or Nginx hunk in `vue.patch`.

Preserve backend history by merging upstream main into a clean integration branch without squashing. Run strategy, market data, account isolation and workspace tests. Review trading behavior even when the merge is clean. Deploy only after verification. Retain the last verified code and images and check database compatibility before rollback.

```sh
docker run --rm --network none --read-only --tmpfs /projects --tmpfs /tmp \
  -v "$PWD/extensions/workspace/service/test_service.py:/opt/workspace/test_service.py:ro" \
  quantdinger-workspace:local .venv/bin/python -B -m unittest test_service
```

Use the same launcher for upgrades. Default Compose and prebuilt launchers skip the workspace overlay. Run `python3 scripts/workspace.py stop` to stop the full stack and keep volumes.

Append `--overlay /absolute/path/compose.local.yml` to mount independent trusted projects. The script applies this file after all built-in Compose files. Validate with `check` first and supply the same option for each start, upgrade and stop. Review local overrides for changes to container permissions.
