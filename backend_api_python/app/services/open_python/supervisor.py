"""Supervised OS-process lifecycle runner for QuantDinger Open Python strategies."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional

from app.utils.logger import get_logger
from app.utils.redaction import redact_secrets
from app.utils.strategy_runtime_logs import append_strategy_log

from .bridge import OpenPythonBridgeServer
from .policy import (
    resolve_project_path,
    resolve_python_executable,
    resolve_strategy_data_dir,
)

logger = get_logger(__name__)

# Only allow benign non-secret OS/runtime environment variables into the strategy child.
_SAFE_PASSTHROUGH_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
)


def build_sanitized_child_env(
    *,
    rpc_url: str,
    rpc_token: str,
    strategy_id: int,
    strategy_run_id: int,
    execution_mode: str,
    params: Dict[str, Any],
    data_dir: Path,
    default_market: str,
    script_file: Optional[Path] = None,
    project_path: Optional[Path] = None,
    entrypoint: str = "",
    tick_interval: float = 1.0,
    extra_pythonpath: Optional[str] = None,
) -> Dict[str, str]:
    """Construct a clean child env free of QuantDinger DB, secret, and broker credentials."""
    env: Dict[str, str] = {}
    for key in _SAFE_PASSTHROUGH_ENV:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val

    sdk_dir = str((Path(__file__).resolve().parent / "sdk").resolve())
    pp_parts = [sdk_dir]
    if extra_pythonpath:
        pp_parts.append(str(extra_pythonpath))
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)
    env["PYTHONUNBUFFERED"] = "1"
    env["QD_OPEN_RPC_URL"] = str(rpc_url)
    env["QD_OPEN_RPC_TOKEN"] = str(rpc_token)
    env["QD_OPEN_STRATEGY_ID"] = str(int(strategy_id))
    env["QD_OPEN_STRATEGY_RUN_ID"] = str(int(strategy_run_id))
    env["QD_OPEN_EXECUTION_MODE"] = str(execution_mode or "signal")
    env["QD_OPEN_PARAMS_JSON"] = json.dumps(params or {}, ensure_ascii=False, default=str)
    env["QD_OPEN_DATA_DIR"] = str(data_dir)
    env["QD_OPEN_DEFAULT_MARKET"] = str(default_market or "USStock")
    env["QD_OPEN_TICK_INTERVAL"] = str(max(0.05, float(tick_interval or 1.0)))
    if script_file is not None:
        env["QD_OPEN_SCRIPT_FILE"] = str(script_file)
    if project_path is not None:
        env["QD_OPEN_PROJECT_PATH"] = str(project_path)
    if entrypoint:
        env["QD_OPEN_ENTRYPOINT"] = str(entrypoint)
    return env


class OpenPythonSupervisor:
    """Supervises one Open Python strategy process with log streaming, heartbeat, and crash recovery."""

    def __init__(
        self,
        *,
        bridge: OpenPythonBridgeServer,
        code: str = "",
        trading_config: Optional[Dict[str, Any]] = None,
        stop_event: Optional[threading.Event] = None,
        runtime_guard: Optional[Callable[[int], bool]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> None:
        self.bridge = bridge
        self.code = str(code or "")
        self.trading_config = dict(trading_config or {})
        self.stop_event = stop_event or threading.Event()
        self.runtime_guard = runtime_guard
        self.on_heartbeat = on_heartbeat
        self._process: Optional[subprocess.Popen] = None
        self._script_tempdir: Optional[tempfile.TemporaryDirectory] = None

    def _is_still_allowed(self) -> bool:
        if self.stop_event.is_set():
            return False
        if callable(self.runtime_guard) and not self.runtime_guard(self.bridge.strategy_id):
            return False
        return True

    def _stream_pipe(self, pipe, *, level: str) -> None:
        if pipe is None:
            return
        try:
            for raw_line in iter(pipe.readline, b""):
                if not raw_line:
                    break
                text = redact_secrets(raw_line.decode("utf-8", errors="replace").rstrip())
                if text:
                    append_strategy_log(self.bridge.strategy_id, level, text[:4000])
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _terminate_child(self, proc: subprocess.Popen, *, grace_seconds: float) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
        except Exception:
            pass
        deadline = time.monotonic() + max(0.5, float(grace_seconds))
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=3.0)
            except Exception:
                pass

    def run_generator(self):
        """Cooperative generator suitable for TradingExecutor's CooperativeRuntimeScheduler."""
        cfg = self.trading_config
        open_cfg = cfg.get("open_python") if isinstance(cfg.get("open_python"), dict) else {}
        project_path_raw = str(open_cfg.get("project_path") or cfg.get("project_path") or "").strip()
        entrypoint = str(open_cfg.get("entrypoint") or cfg.get("entrypoint") or "").strip()
        python_exec = resolve_python_executable(str(open_cfg.get("python_executable") or cfg.get("python_executable") or ""))
        tick_interval = max(0.05, float(open_cfg.get("tick_interval_seconds") or cfg.get("tick_interval_seconds") or 1.0))
        stop_grace = max(1.0, min(60.0, float(open_cfg.get("stop_grace_seconds") or cfg.get("stop_grace_seconds") or 10.0)))
        max_restarts = max(0, min(20, int(open_cfg.get("max_restarts") if open_cfg.get("max_restarts") is not None else 5)))
        healthy_reset_sec = max(10.0, float(open_cfg.get("healthy_reset_seconds") or 60.0))
        heartbeat_interval = max(1.0, float(open_cfg.get("heartbeat_interval_seconds") or 5.0))

        data_dir = resolve_strategy_data_dir(self.bridge.strategy_id)
        project_path: Optional[Path] = resolve_project_path(project_path_raw) if project_path_raw else None
        script_file: Optional[Path] = None
        if project_path is None:
            self._script_tempdir = tempfile.TemporaryDirectory(prefix=f"qd-open-strategy-{self.bridge.strategy_id}-")
            script_file = Path(self._script_tempdir.name) / "strategy_main.py"
            script_file.write_text(self.code, encoding="utf-8")

        bootstrap = Path(__file__).resolve().parent / "child_bootstrap.py"
        rpc_url = self.bridge.start()
        restarts = 0
        exit_reason = "strategy stopped"

        try:
            while self._is_still_allowed():
                env = build_sanitized_child_env(
                    rpc_url=rpc_url,
                    rpc_token=self.bridge.token,
                    strategy_id=self.bridge.strategy_id,
                    strategy_run_id=self.bridge.strategy_run_id,
                    execution_mode=self.bridge.execution_mode,
                    params=dict(cfg.get("params") or {}),
                    data_dir=data_dir,
                    default_market=self.bridge._default_market,
                    script_file=script_file,
                    project_path=project_path,
                    entrypoint=entrypoint,
                    tick_interval=tick_interval,
                )
                cwd = str(project_path if (project_path and project_path.is_dir()) else data_dir)
                started_at = time.monotonic()
                # Invalidate credentials left behind by any previous child.
                if restarts:
                    self.bridge.rotate_token()
                    env["QD_OPEN_RPC_TOKEN"] = self.bridge.token
                proc = subprocess.Popen(
                    [python_exec, str(bootstrap)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=env,
                    close_fds=True,
                    start_new_session=True,
                )
                self._process = proc
                append_strategy_log(
                    self.bridge.strategy_id,
                    "info",
                    f"Open Python strategy process started (pid={proc.pid}, mode={self.bridge.execution_mode}, restarts={restarts})",
                )
                out_thread = threading.Thread(
                    target=self._stream_pipe,
                    args=(proc.stdout,),
                    kwargs={"level": "info"},
                    name=f"OpenPyOut-{self.bridge.strategy_id}",
                    daemon=True,
                )
                err_thread = threading.Thread(
                    target=self._stream_pipe,
                    args=(proc.stderr,),
                    kwargs={"level": "error"},
                    name=f"OpenPyErr-{self.bridge.strategy_id}",
                    daemon=True,
                )
                out_thread.start()
                err_thread.start()

                last_hb = 0.0
                while proc.poll() is None:
                    if not self._is_still_allowed():
                        self._terminate_child(proc, grace_seconds=stop_grace)
                        exit_reason = "strategy stopped"
                        break
                    now = time.monotonic()
                    if callable(self.on_heartbeat) and (now - last_hb >= heartbeat_interval):
                        last_hb = now
                        self.on_heartbeat()
                    yield 0.25

                out_thread.join(timeout=2.0)
                err_thread.join(timeout=2.0)
                rc = proc.returncode
                self._process = None

                if not self._is_still_allowed():
                    exit_reason = "strategy stopped"
                    break

                uptime = time.monotonic() - started_at
                if rc == 0:
                    append_strategy_log(
                        self.bridge.strategy_id,
                        "info",
                        "Open Python strategy process completed cleanly (exit_code=0)",
                    )
                    exit_reason = "strategy completed"
                    break

                if uptime >= healthy_reset_sec:
                    restarts = 0
                restarts += 1
                append_strategy_log(
                    self.bridge.strategy_id,
                    "error",
                    f"Open Python strategy exited abnormally (exit_code={rc}, attempt={restarts}/{max_restarts})",
                )
                if restarts > max_restarts:
                    exit_reason = f"open_python_crash_limit_exceeded (exit_code={rc})"
                    append_strategy_log(
                        self.bridge.strategy_id,
                        "error",
                        f"Open Python strategy exceeded max restarts ({max_restarts}); stopping without closing positions",
                    )
                    break

                backoff = min(60.0, float(2 ** min(restarts - 1, 5)))
                if open_cfg.get("restart_backoff_seconds") is not None:
                    backoff = max(0.05, float(open_cfg["restart_backoff_seconds"]))
                append_strategy_log(
                    self.bridge.strategy_id,
                    "warning",
                    f"Restarting Open Python strategy in {backoff:.2f}s (reconciling persisted state and positions)",
                )
                wait_until = time.monotonic() + backoff
                while time.monotonic() < wait_until and self._is_still_allowed():
                    yield min(0.25, max(0.05, wait_until - time.monotonic()))
        finally:
            if self._process is not None:
                self._terminate_child(self._process, grace_seconds=stop_grace)
                self._process = None
            self.bridge.close()
            if self._script_tempdir is not None:
                try:
                    self._script_tempdir.cleanup()
                except OSError:
                    pass
                self._script_tempdir = None
        return exit_reason
