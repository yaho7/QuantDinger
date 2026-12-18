"""Child process bootstrap for QuantDinger Open Python strategies.

Runs in the strategy's chosen Python interpreter/virtualenv using only stdlib
plus the pure-stdlib quantdinger_sdk module.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import inspect
import os
from pathlib import Path
import runpy
import sys
import traceback
from typing import Any, Callable, Optional

from quantdinger_sdk import StrategyContext, connect_from_env


def _load_module_from_file(file_path: Path, module_name: str = "qd_open_strategy_user"):
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load strategy module from {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _invoke_callable(fn: Callable[..., Any], ctx: StrategyContext) -> Any:
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if len(params) == 0:
        res = fn()
    else:
        res = fn(ctx)
    if inspect.isawaitable(res):
        return asyncio.run(res)
    return res


def _run_module_lifecycle(module: Any, ctx: StrategyContext, *, tick_interval: float) -> None:
    entry = getattr(module, "run", None) or getattr(module, "main", None)
    if callable(entry):
        _invoke_callable(entry, ctx)
        return

    on_start = getattr(module, "on_start", None)
    on_tick = getattr(module, "on_tick", None)
    on_stop = getattr(module, "on_stop", None)
    if callable(on_start):
        _invoke_callable(on_start, ctx)
    try:
        if callable(on_tick):
            while not ctx.is_stopping():
                _invoke_callable(on_tick, ctx)
                if not ctx.sleep(tick_interval):
                    break
    finally:
        if callable(on_stop):
            try:
                _invoke_callable(on_stop, ctx)
            except Exception:
                traceback.print_exc()


def _resolve_entrypoint(project_path: Path, entrypoint: str) -> tuple[Optional[Path], Optional[str], Optional[str]]:
    """Parse entrypoint specs like 'main.py:run', 'pkg.mod:run', or 'main.py'."""
    ep = str(entrypoint or "").strip()
    if not ep:
        if project_path.is_file():
            return project_path, None, None
        for candidate in ("main.py", "strategy.py", "run.py"):
            if (project_path / candidate).is_file():
                return project_path / candidate, None, None
        raise RuntimeError("No entrypoint specified and none of main.py/strategy.py/run.py found in project_path")

    if ":" in ep:
        target, func_name = ep.rsplit(":", 1)
        target = target.strip()
        func_name = func_name.strip()
        if target.endswith(".py"):
            return (project_path / target).resolve(), None, func_name
        return None, target, func_name

    if ep.endswith(".py"):
        return (project_path / ep).resolve(), None, None
    return None, ep, None


def main() -> int:
    ctx = connect_from_env()
    script_file = str(os.environ.get("QD_OPEN_SCRIPT_FILE") or "").strip()
    project_path_raw = str(os.environ.get("QD_OPEN_PROJECT_PATH") or "").strip()
    entrypoint = str(os.environ.get("QD_OPEN_ENTRYPOINT") or "").strip()
    tick_interval = max(0.05, float(os.environ.get("QD_OPEN_TICK_INTERVAL", "1.0") or 1.0))

    try:
        if project_path_raw:
            project_path = Path(project_path_raw).resolve()
            root_dir = project_path.parent if project_path.is_file() else project_path
            if str(root_dir) not in sys.path:
                sys.path.insert(0, str(root_dir))
            file_target, mod_target, func_name = _resolve_entrypoint(project_path, entrypoint)
            if file_target is not None:
                file_target = file_target.resolve()
                file_target.relative_to(root_dir)
            if mod_target:
                module = importlib.import_module(mod_target)
                if func_name:
                    fn = getattr(module, func_name)
                    _invoke_callable(fn, ctx)
                else:
                    _run_module_lifecycle(module, ctx, tick_interval=tick_interval)
            elif file_target is not None:
                if func_name:
                    module = _load_module_from_file(file_target)
                    fn = getattr(module, func_name)
                    _invoke_callable(fn, ctx)
                else:
                    module = _load_module_from_file(file_target)
                    has_hooks = any(callable(getattr(module, h, None)) for h in ("run", "main", "on_start", "on_tick"))
                    if has_hooks:
                        _run_module_lifecycle(module, ctx, tick_interval=tick_interval)
                    # Otherwise top-level script execution during module load already completed.
        elif script_file:
            path = Path(script_file).resolve()
            if str(path.parent) not in sys.path:
                sys.path.insert(0, str(path.parent))
            module = _load_module_from_file(path)
            has_hooks = any(callable(getattr(module, h, None)) for h in ("run", "main", "on_start", "on_tick"))
            if has_hooks:
                _run_module_lifecycle(module, ctx, tick_interval=tick_interval)
        else:
            raise RuntimeError("Neither QD_OPEN_SCRIPT_FILE nor QD_OPEN_PROJECT_PATH was provided")
    finally:
        try:
            ctx.state.save(force=False)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
