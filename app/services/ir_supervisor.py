"""Supervised local Intelligent Router child process for Domain Content Manager.

Starts an isolated loopback-only `intelligent_router.api_server` process with an
ephemeral per-run application token for `domain_content_manager`, local Whisper
transcription, and local Piper speech synthesis. Never enables remote answer
models and never persists or exposes the application token to browsers.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, Callable, Dict, Optional

import httpx

logger = logging.getLogger(__name__)


def _discover_whisper_model() -> Optional[Path]:
    explicit = os.getenv("DCM_IR_WHISPER_MODEL", "").strip()
    if explicit:
        path = Path(explicit)
        return path if path.is_dir() else None
    snapshots = Path.home() / ".cache" / "huggingface" / "hub" / "models--Systran--faster-whisper-base" / "snapshots"
    if not snapshots.is_dir():
        return None
    candidates = sorted((p for p in snapshots.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


class LocalDCMRouterSupervisor:
    def __init__(
        self,
        *,
        on_ready: Callable[[str, str, Dict[str, Any]], None],
        on_down: Callable[[], None],
        workspace_root: Optional[Path] = None,
    ):
        self._on_ready = on_ready
        self._on_down = on_down
        self._workspace_root = workspace_root or Path(__file__).resolve().parents[3]
        self._lock = Lock()
        self._process: Optional[subprocess.Popen] = None
        self._stop_event = Event()
        self._thread: Optional[Thread] = None

    def should_autostart(self) -> bool:
        if os.getenv("TESTING", "").strip().lower() == "true":
            return False
        if os.getenv("DCM_IR_AUTOSTART", "true").strip().lower() in {"0", "false", "no"}:
            return False
        if os.getenv("DCM_IR_URL", "").strip() and os.getenv("DCM_IR_TOKEN", "").strip():
            return False
        return True

    def _resolve_paths(self) -> tuple[Path, Path, Path, Optional[Path], Optional[Path]]:
        router_root = Path(os.getenv("DCM_IR_ROOT", "").strip() or (self._workspace_root / "intelligent_router"))
        router_site = router_root / ".venv" / "Lib" / "site-packages"
        chef_root = Path(os.getenv("DCM_IR_CHEF_ROOT", "").strip() or (self._workspace_root / "chef_mind"))
        chef_backend = chef_root / "backend"
        chef_python = chef_root / ".venv" / "Scripts" / "python.exe"
        router_python = router_root / ".venv" / "Scripts" / "python.exe"
        python_exe = chef_python if chef_python.is_file() else router_python
        whisper_model = _discover_whisper_model()
        return router_root, router_site, python_exe, (chef_backend if chef_backend.is_dir() else None), whisper_model

    def start_background(self) -> bool:
        if not self.should_autostart():
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()
            self._thread = Thread(target=self._run_loop, name="dcm-ir-supervisor", daemon=True)
            self._thread.start()
            return True

    def _spawn_once(self) -> bool:
        router_root, router_site, python_exe, chef_backend, whisper_model = self._resolve_paths()
        if not (router_root / "intelligent_router" / "api_server.py").is_file():
            logger.warning("DCM local IR skipped: intelligent_router/api_server.py not found")
            return False
        if not python_exe.is_file():
            logger.warning("DCM local IR skipped: Python executable not found")
            return False

        token = secrets.token_urlsafe(32)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        keep_keys = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA")
        env = {k: os.environ[k] for k in keep_keys if k in os.environ}
        py_paths = [str(router_root)]
        if router_site.is_dir():
            py_paths.append(str(router_site))
        env.update(
            IR_APP_TOKENS=json.dumps({"domain_content_manager": token}),
            PYTHONUNBUFFERED="1",
            PYTHONPATH=os.pathsep.join(py_paths),
        )

        args = [str(python_exe), "-m", "intelligent_router.api_server", "--port", str(port)]
        if chef_backend is not None and (chef_backend / "app" / "local_speech.py").is_file():
            args.extend(["--chef-backend", str(chef_backend)])
        if whisper_model is not None:
            args.extend(["--whisper-model", str(whisper_model)])
        if os.name == "nt":
            args.extend(["--parent-pid", str(os.getpid())])

        proc = subprocess.Popen(
            args,
            cwd=router_root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        with self._lock:
            self._process = proc

        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60.0
        try:
            with httpx.Client(timeout=1.5, trust_env=False, verify=False, follow_redirects=False) as client:
                while time.monotonic() < deadline and proc.poll() is None and not self._stop_event.is_set():
                    try:
                        resp = client.get(
                            f"{url}/v1/status",
                            headers={"Authorization": "Bearer " + token},
                        )
                        if resp.status_code == 200:
                            status = resp.json()
                            if isinstance(status, dict) and status.get("app_id") == "domain_content_manager":
                                self._on_ready(url, token, status)
                                return True
                    except (httpx.HTTPError, ValueError):
                        pass
                    self._stop_event.wait(0.35)
        except Exception:
            logger.exception("DCM local IR readiness probe failed")

        self._terminate_process()
        self._on_down()
        return False

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                alive = self._process is not None and self._process.poll() is None
            if not alive:
                self._on_down()
                ok = self._spawn_once()
                if not ok:
                    self._stop_event.wait(10.0)
                    continue
            self._stop_event.wait(5.0)

    def _terminate_process(self) -> None:
        with self._lock:
            proc = self._process
            self._process = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def stop(self) -> None:
        self._stop_event.set()
        self._terminate_process()
        self._on_down()
