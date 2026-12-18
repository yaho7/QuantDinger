"""Security policy, authorization gates, and metadata inspection for Open Python strategies."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, Mapping, Optional

from app.data_sources.factory import DataSourceFactory
from app.services.strategy_params import canonical_strategy_param_schema
from app.utils.db import get_db_connection

OPEN_PYTHON_RUNTIME_MODE = "open_python"
OPEN_PYTHON_ASSET_TYPE = "open_python"
MAX_OPEN_PYTHON_SOURCE_BYTES = 2 * 1024 * 1024  # 2 MiB for single-file sources


class OpenPythonPolicyError(ValueError):
    """Raised when an Open Python strategy fails authorization, policy, or syntax checks."""


_INITIAL_ENV_MTIME: Optional[float] = None


def _env_file_value(key: str) -> Optional[str]:
    """Read a Settings-managed key from .env if present (supporting live Settings UI saves across workers)."""
    global _INITIAL_ENV_MTIME
    try:
        from app.services.settings.env_file import ENV_FILE_PATH, read_env_file

        if not os.path.exists(ENV_FILE_PATH):
            return None
        mtime = os.path.getmtime(ENV_FILE_PATH)
        if _INITIAL_ENV_MTIME is None:
            _INITIAL_ENV_MTIME = mtime
        # Prefer .env when the process env doesn't set the key or Settings UI updated .env after startup.
        if key not in os.environ or mtime > _INITIAL_ENV_MTIME:
            values = read_env_file(ENV_FILE_PATH)
            if key in values:
                return str(values[key])
    except Exception:
        return None
    return None


def _setting(key: str, *, values: Optional[Mapping[str, str]] = None, default: str = "") -> str:
    if values is not None:
        raw = values.get(key)
        return str(raw if raw is not None else default).strip()
    from_file = _env_file_value(key)
    if from_file is not None:
        return from_file.strip()
    raw = os.getenv(key)
    return str(raw if raw is not None else default).strip()


def is_open_python_enabled(values: Optional[Mapping[str, str]] = None) -> bool:
    """Return whether Open Python strategies are enabled by Admin Settings (or environment)."""
    raw = _setting("OPEN_PYTHON_STRATEGIES_ENABLED", values=values, default="")
    if not raw:
        return False
    return raw.lower() in {"1", "true", "yes", "y", "on"}


def _as_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def is_open_python_source(source: Optional[Mapping[str, Any]], metadata: Optional[Mapping[str, Any]] = None) -> bool:
    if isinstance(source, Mapping):
        if str(source.get("asset_type") or source.get("assetType") or "").strip().lower() in {"open_python", "open-python", "openpython"}:
            return True
        if str(source.get("runtime_mode") or source.get("runtimeMode") or "").strip().lower() == OPEN_PYTHON_RUNTIME_MODE:
            return True
        meta = _as_dict(source.get("metadata"))
    else:
        meta = {}
    if isinstance(metadata, Mapping):
        meta.update(dict(metadata))
    if str(meta.get("runtime_mode") or meta.get("runtimeMode") or "").strip().lower() == OPEN_PYTHON_RUNTIME_MODE:
        return True
    manifest = _as_dict(meta.get("strategy_manifest") or meta.get("manifest"))
    return str(manifest.get("runtimeMode") or manifest.get("runtime_mode") or "").strip().lower() == OPEN_PYTHON_RUNTIME_MODE


def is_open_python_strategy(strategy: Optional[Mapping[str, Any]], trading_config: Optional[Mapping[str, Any]] = None) -> bool:
    if isinstance(strategy, Mapping):
        if str(strategy.get("strategy_type") or "").strip().lower() == "openpython":
            return True
        cfg = _as_dict(strategy.get("trading_config"))
    else:
        cfg = {}
    if isinstance(trading_config, Mapping):
        cfg.update(dict(trading_config))
    if str(cfg.get("runtime_mode") or cfg.get("runtimeMode") or "").strip().lower() == OPEN_PYTHON_RUNTIME_MODE:
        return True
    manifest = _as_dict(cfg.get("strategy_manifest"))
    return str(manifest.get("runtimeMode") or manifest.get("runtime_mode") or "").strip().lower() == OPEN_PYTHON_RUNTIME_MODE


def is_active_admin_user(user_id: int) -> bool:
    """Verify the user is an active administrator directly from PostgreSQL."""
    uid = int(user_id or 0)
    if uid <= 0:
        return False
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT role, status FROM qd_users WHERE id = %s LIMIT 1",
            (uid,),
        )
        row = cur.fetchone() or {}
        cur.close()
    role = str(row.get("role") or "").strip().lower()
    status = str(row.get("status") or "").strip().lower()
    return role == "admin" and status == "active"


def require_open_python_authorized(user_id: int, *, role_hint: Optional[str] = None) -> None:
    """Enforce deployment opt-in and active administrator authorization."""
    if not is_open_python_enabled():
        raise OpenPythonPolicyError("openPython.disabled")
    if role_hint is not None and str(role_hint).strip().lower() != "admin":
        raise OpenPythonPolicyError("openPython.adminRequired")
    if not is_active_admin_user(int(user_id or 0)):
        raise OpenPythonPolicyError("openPython.adminRequired")


def open_python_data_root() -> Path:
    configured = _setting("OPEN_PYTHON_DATA_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    backend_root = Path(__file__).resolve().parents[3]
    return (backend_root / "data" / "open_python_strategies").resolve()


def resolve_strategy_data_dir(strategy_id: int) -> Path:
    sid = int(strategy_id or 0)
    if sid <= 0:
        raise OpenPythonPolicyError("openPython.invalidStrategyId")
    root = open_python_data_root()
    target = (root / f"strategy_{sid}").resolve()
    target.relative_to(root)
    target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_project_path(project_path: str) -> Path:
    """Validate that an external Python strategy project path stays inside OPEN_PYTHON_PROJECTS_ROOT."""
    raw = str(project_path or "").strip()
    if not raw:
        raise OpenPythonPolicyError("openPython.projectPathRequired")
    root_env = _setting("OPEN_PYTHON_PROJECTS_ROOT")
    if not root_env:
        raise OpenPythonPolicyError("openPython.projectsRootNotConfigured")
    root = Path(root_env).expanduser().resolve()
    candidate = Path(raw).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise OpenPythonPolicyError("openPython.projectPathOutsideRoot") from exc
    if not resolved.exists():
        raise OpenPythonPolicyError("openPython.projectPathNotFound")
    return resolved


def resolve_python_executable(python_executable: str = "") -> str:
    """Resolve the Python interpreter for an Open Python strategy."""
    requested = str(python_executable or "").strip()
    if not requested:
        return sys.executable
    # Preserve the virtual environment launcher path even when it is a symlink.
    launcher = Path(requested).expanduser().absolute()
    resolved = launcher.resolve()
    if not resolved.is_file() or not os.access(str(resolved), os.X_OK):
        raise OpenPythonPolicyError("openPython.pythonExecutableInvalid")
    allowed_roots_raw = _setting("OPEN_PYTHON_ALLOWED_PYTHON_ROOTS")
    if allowed_roots_raw:
        allowed_roots = [Path(p.strip()).expanduser().resolve() for p in allowed_roots_raw.split(os.pathsep) if p.strip()]
        if not any(_is_within(resolved, root) for root in allowed_roots):
            raise OpenPythonPolicyError("openPython.pythonExecutableNotAllowed")
    return str(launcher)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _normalize_markets(raw_markets: Any) -> list[str]:
    if isinstance(raw_markets, str):
        items = [raw_markets]
    elif isinstance(raw_markets, (list, tuple, set)):
        items = list(raw_markets)
    else:
        items = []
    out: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        canonical = DataSourceFactory.normalize_market(text)
        if canonical in DataSourceFactory.CANONICAL_MARKETS and canonical not in out:
            out.append(canonical)
    return out or ["USStock"]


def _normalize_symbols(raw_symbols: Any, default_market: str) -> list[dict[str, Any]]:
    if isinstance(raw_symbols, str):
        items = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    elif isinstance(raw_symbols, (list, tuple)):
        items = list(raw_symbols)
    else:
        items = []
    instruments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, Mapping):
            market = DataSourceFactory.normalize_market(str(item.get("market") or default_market))
            symbol = str(item.get("symbol") or "").strip()
            market_type = str(item.get("market_type") or "spot").strip().lower()
            exchange_id = str(item.get("exchange_id") or "").strip().lower()
        else:
            raw = str(item or "").strip()
            if not raw:
                continue
            if ":" in raw:
                mkt, sym = raw.split(":", 1)
                market = DataSourceFactory.normalize_market(mkt)
                symbol = sym.strip()
            else:
                market = default_market
                symbol = raw
            market_type = "spot"
            exchange_id = ""
        if not symbol:
            continue
        key = f"{market}:{symbol}"
        if key in seen:
            continue
        seen.add(key)
        instruments.append({
            "key": key,
            "market": market,
            "symbol": symbol,
            "market_type": market_type,
            "exchange_id": exchange_id,
        })
    return instruments


def inspect_open_python_source(
    code: str,
    *,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate Open Python source syntax (without sandbox restrictions) and build a compatible manifest."""
    meta = dict(metadata or {})
    source = str(code or "")
    project_path = str(meta.get("project_path") or meta.get("projectPath") or "").strip()
    entrypoint = str(meta.get("entrypoint") or meta.get("entryPoint") or "").strip()

    if not source.strip() and not project_path:
        raise OpenPythonPolicyError("openPython.sourceOrProjectRequired")
    if len(source.encode("utf-8")) > MAX_OPEN_PYTHON_SOURCE_BYTES:
        raise OpenPythonPolicyError("openPython.sourceTooLarge")

    handlers: list[str] = []
    if source.strip():
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            raise OpenPythonPolicyError(f"openPython.syntaxError: line {exc.lineno}: {exc.msg}") from exc
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in {"run", "main", "on_start", "on_tick", "on_stop", "initialize", "handle_data"}:
                    handlers.append(node.name)

    if project_path:
        project = resolve_project_path(project_path)
        target = entrypoint.rsplit(":", 1)[0].strip()
        if target.endswith(".py"):
            root = project if project.is_dir() else project.parent
            if not _is_within((root / target).resolve(), root):
                raise OpenPythonPolicyError("openPython.entrypointOutsideProject")

    markets = _normalize_markets(meta.get("markets") or meta.get("market"))
    instruments = _normalize_symbols(meta.get("symbols") or meta.get("universe"), markets[0])
    if any(item["market"] not in markets for item in instruments):
        raise OpenPythonPolicyError("openPython.marketMismatch")
    primary_symbol = instruments[0]["symbol"] if instruments else str(meta.get("symbol") or "DYNAMIC").strip()
    market_type = str(meta.get("market_type") or meta.get("marketType") or "spot").strip().lower()
    if market_type not in {"spot", "swap"}:
        market_type = "spot"
    driving_freq = str(meta.get("timeframe") or meta.get("driving_frequency") or "1s").strip()
    code_hash = hashlib.sha256((source + "|" + project_path + "|" + entrypoint).encode("utf-8")).hexdigest()
    param_schema = canonical_strategy_param_schema(source) if source.strip() else {}

    manifest = {
        "apiVersion": 2,
        "runtimeMode": OPEN_PYTHON_RUNTIME_MODE,
        "codeHash": code_hash,
        "strategyType": "open_python",
        "markets": markets,
        "primaryFrequency": driving_freq,
        "drivingFrequency": driving_freq,
        "timeframes": [driving_freq],
        "warmupBars": 0,
        "leverageAllowed": bool(meta.get("leverage_allowed") or meta.get("leverageAllowed")),
        "maxLeverage": max(1.0, float(meta.get("max_leverage") or meta.get("maxLeverage") or 1.0)),
        "directionMode": str(meta.get("direction_mode") or meta.get("directionMode") or "long_only"),
        "handlers": handlers,
        "universe": {
            "kind": "dynamic" if not instruments else "static",
            "reference": "" if instruments else "open_python",
            "instruments": instruments or [{
                "key": f"{markets[0]}:{primary_symbol}",
                "market": markets[0],
                "symbol": primary_symbol,
                "market_type": market_type,
                "exchange_id": "",
            }],
        },
        "subscriptions": [],
        "schedules": [],
        "metadata": {
            "runtime_mode": OPEN_PYTHON_RUNTIME_MODE,
            "project_path": project_path,
            "entrypoint": entrypoint,
        },
    }
    return {
        "valid": True,
        "runtime_mode": OPEN_PYTHON_RUNTIME_MODE,
        "manifest": manifest,
        "param_schema": param_schema,
        "code_hash": code_hash,
    }
