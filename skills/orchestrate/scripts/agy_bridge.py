"""MCP bridge and process monitor between external LLM clients (Claude Desktop) and Antigravity CLI (agy).

Supports profile-wide workspace allowlists, detached background execution, real-time stream-json step
monitoring, automatic stale lock recovery via PID liveness checks, and /orchestrate preset actions.
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Sequence
import uuid


class BridgeError(RuntimeError):
    """An actionable dispatch or monitoring error; never interpreted as execution success."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def _is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            raw = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen != -1 and raw[rparen + 1 :].lstrip().startswith("Z"):
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
                return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid_tree(pid: int | None) -> bool:
    if not _is_pid_alive(pid):
        return False
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
            timeout=10,
        )
    else:
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _is_pid_alive(pid):
            try:
                waited_pid, _ = os.waitpid(int(pid), os.WNOHANG)
                if waited_pid == int(pid):
                    return True
            except ChildProcessError:
                pass
            time.sleep(0.02)
        if _is_pid_alive(pid):
            try:
                os.kill(int(pid), 9)
            except OSError:
                pass
            try:
                os.waitpid(int(pid), os.WNOHANG)
            except ChildProcessError:
                pass
    return not _is_pid_alive(pid)


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.chmod(name, 0o600)
        except OSError:
            pass
        for attempt in range(5):
            try:
                os.replace(name, target)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(name):
            try:
                os.unlink(name)
            except OSError:
                pass


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    for attempt in range(3):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if attempt == 2:
                return default
            time.sleep(0.03)
    return default


class AgyBridge:
    ACTIONS = {"raw", "orchestrate_plan", "orchestrate_run", "orchestrate_resume", "orchestrate_status"}
    MODES = {"plan", "accept-edits", "auto"}
    EFFORTS = {"low", "medium", "high", "xhigh", "max"}
    SESSION_RE = re.compile(r"^[\w.-]{1,80}$", re.UNICODE)
    RUN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{6,80}$")
    CONVERSATION_RE = re.compile(r"^[a-zA-Z0-9_-]{8,128}$")
    MODEL_RE = re.compile(r"^[A-Za-z0-9._() -]{1,120}$")
    DENIAL_RE = re.compile(
        r"permission.{0,90}(denied|skipped)|soft.?deny|approval required|not approved",
        re.IGNORECASE,
    )
    FORBIDDEN_PARTS = {".ssh", ".gnupg", ".aws", ".kube", "appdata"}

    def __init__(
        self,
        workspace: Path | str | None = None,
        state_dir: Path | str | None = None,
        allowed_workspaces: Sequence[Path | str] | None = None,
        agy_binary: str = "agy",
        model: str | None = None,
        mode: str | None = None,
        effort: str | None = None,
        timeout_seconds: int = 1200,
        brain_dir: Path | str | None = None,
        spawn_worker: bool = True,
    ) -> None:
        roots: list[Path] = []
        if allowed_workspaces:
            for item in allowed_workspaces:
                if str(item).strip():
                    roots.append(Path(item).expanduser().resolve(strict=True))
        if workspace is not None and str(workspace).strip():
            ws_path = Path(workspace).expanduser().resolve(strict=True)
            if not ws_path.is_dir():
                raise BridgeError(f"Workspace is not a directory: {ws_path}")
            if not any(ws_path == r or ws_path.is_relative_to(r) for r in roots):
                roots.insert(0, ws_path)
            self.default_workspace = ws_path
        elif roots:
            self.default_workspace = roots[0]
        else:
            home = Path.home().resolve(strict=True)
            roots.append(home)
            self.default_workspace = home

        for root in roots:
            if not root.is_dir():
                raise BridgeError(f"Allowed workspace root does not exist: {root}")
        self.allowed_workspaces = roots

        resolved_state = Path(
            state_dir or (Path.home() / ".local" / "state" / "ai-orchestrated-workflow")
        ).expanduser().resolve()
        resolved_state.mkdir(mode=0o700, parents=True, exist_ok=True)
        (resolved_state / "locks").mkdir(mode=0o700, parents=True, exist_ok=True)
        (resolved_state / "runs").mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state_dir = resolved_state

        self.agy_binary = agy_binary
        self.default_model = self._validate_model(model) if model else None
        self.default_mode = self._validate_mode(mode) if mode else None
        self.default_effort = self._validate_effort(effort) if effort else None
        if not 1 <= int(timeout_seconds) <= 7200:
            raise ValueError("timeout_seconds must be between 1 and 7200")
        self.timeout_seconds = int(timeout_seconds)
        self.brain_dir = Path(
            brain_dir or (Path.home() / ".gemini" / "antigravity-cli" / "brain")
        ).expanduser()
        self.spawn_worker = spawn_worker

    @classmethod
    def _validate_text(cls, value: str, field: str, max_len: int = 24000) -> str:
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= max_len:
            raise BridgeError(f"{field} must contain 1..{max_len} nonblank characters")
        return value.strip()

    @classmethod
    def _validate_session(cls, session: str) -> str:
        if not isinstance(session, str) or not cls.SESSION_RE.fullmatch(session) or session in {".", ".."}:
            raise BridgeError("Invalid session name")
        return session

    @classmethod
    def _validate_run_id(cls, run_id: str) -> str:
        if not isinstance(run_id, str) or not cls.RUN_ID_RE.fullmatch(run_id):
            raise BridgeError("Invalid run_id")
        return run_id

    @classmethod
    def _validate_mode(cls, mode: str | None) -> str | None:
        if mode is None or mode == "":
            return None
        if mode not in cls.MODES:
            raise BridgeError(f"mode must be one of: {', '.join(sorted(cls.MODES))}")
        return mode

    @classmethod
    def _validate_effort(cls, effort: str | None) -> str | None:
        if effort is None or effort == "":
            return None
        if effort not in cls.EFFORTS:
            raise BridgeError(f"effort must be one of: {', '.join(sorted(cls.EFFORTS))}")
        return effort

    @classmethod
    def _validate_model(cls, model: str | None) -> str | None:
        if model is None or model == "":
            return None
        if not isinstance(model, str) or not cls.MODEL_RE.fullmatch(model.strip()) or model.strip().startswith("-"):
            raise BridgeError("Invalid model identifier")
        return model.strip()

    def _resolve_workspace(self, requested: str | Path | None = None, session_entry: dict[str, Any] | None = None) -> Path:
        candidate: Path | None = None
        if requested is not None and str(requested).strip():
            raw = Path(str(requested).strip()).expanduser()
            if raw.is_absolute():
                try:
                    candidate = raw.resolve(strict=True)
                except OSError as exc:
                    raise BridgeError(f"Workspace not found: {requested}") from exc
            else:
                for base in [self.default_workspace, *self.allowed_workspaces]:
                    probe = base / raw
                    if probe.exists():
                        candidate = probe.resolve(strict=True)
                        break
                if candidate is None:
                    raise BridgeError(f"Workspace not found under allowed roots: {requested}")
        elif session_entry and session_entry.get("workspace"):
            stored = Path(session_entry["workspace"])
            if stored.is_dir():
                candidate = stored.resolve(strict=True)
        if candidate is None:
            candidate = self.default_workspace

        if not candidate.is_dir():
            raise BridgeError(f"Workspace is not a directory: {candidate}")

        matched_root: Path | None = None
        for root in self.allowed_workspaces:
            if candidate == root or candidate.is_relative_to(root):
                matched_root = root
                break
        if matched_root is None:
            raise BridgeError(f"Workspace is outside allowed roots: {candidate}")

        rel_parts = {p.lower() for p in candidate.relative_to(matched_root).parts}
        if rel_parts & self.FORBIDDEN_PARTS:
            raise BridgeError(f"Workspace path is restricted: {candidate}")
        return candidate

    def _workspace_lock_path(self, workspace: Path) -> Path:
        norm = str(workspace).lower() if os.name == "nt" else str(workspace)
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
        slug = re.sub(r"[^a-zA-Z0-9_.-]+", "_", workspace.name).strip("_")[:32] or "root"
        return self.state_dir / "locks" / f"{slug}-{digest}.lock"

    def _load_sessions(self) -> dict[str, Any]:
        path = self.state_dir / "sessions.json"
        if not path.exists():
            return {}
        data = _read_json(path, default=None)
        if not isinstance(data, dict):
            raise BridgeError("Invalid session registry")
        return data

    def _store_sessions(self, data: dict[str, Any]) -> None:
        _atomic_write_json(self.state_dir / "sessions.json", data)

    def _run_dir(self, run_id: str) -> Path:
        return self.state_dir / "runs" / self._validate_run_id(run_id)

    def _clean_legacy_lock(self) -> None:
        legacy = self.state_dir / "active.lock"
        if not legacy.exists():
            return
        try:
            text = legacy.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        pid: int | None = None
        for line in text.splitlines():
            if line.startswith("pid="):
                try:
                    pid = int(line.split("=", 1)[1].strip())
                except ValueError:
                    pid = None
        if not _is_pid_alive(pid):
            legacy.unlink(missing_ok=True)

    def _inspect_workspace_lock(self, workspace: Path) -> dict[str, Any] | None:
        self._clean_legacy_lock()
        legacy = self.state_dir / "active.lock"
        if legacy.exists():
            return {"lock_path": str(legacy), "legacy": True, "workspace": str(workspace)}

        lock_path = self._workspace_lock_path(workspace)
        if not lock_path.exists():
            return None
        info = _read_json(lock_path, default={})
        if not isinstance(info, dict):
            info = {}
        run_id = info.get("run_id")
        if isinstance(run_id, str) and self.RUN_ID_RE.fullmatch(run_id):
            run_data = self._reconcile_run(run_id)
            if run_data and run_data.get("status") != "RUNNING":
                lock_path.unlink(missing_ok=True)
                return None
        agy_pid = info.get("agy_pid")
        worker_pid = info.get("worker_pid") or info.get("pid")
        if _is_pid_alive(agy_pid) or _is_pid_alive(worker_pid):
            return info
        lock_path.unlink(missing_ok=True)
        return None

    def _acquire_workspace_lock(self, workspace: Path, payload: dict[str, Any]) -> Path:
        active = self._inspect_workspace_lock(workspace)
        if active is not None:
            session = active.get("session", "unknown")
            run_id = active.get("run_id", "unknown")
            pid = active.get("agy_pid") or active.get("worker_pid") or active.get("pid")
            raise BridgeError(
                f"An orchestration turn is active in workspace '{workspace}' "
                f"(session={session}, run_id={run_id}, pid={pid})"
            )
        lock_path = self._workspace_lock_path(workspace)
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise BridgeError(f"An orchestration turn is active in workspace '{workspace}'") from exc
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        return lock_path

    @classmethod
    def _build_prompt(cls, session: str, prompt: str, action: str, continuing: bool) -> str:
        if action not in cls.ACTIONS:
            raise BridgeError(f"action must be one of: {', '.join(sorted(cls.ACTIONS))}")
        if action == "raw":
            return prompt
        if continuing:
            if action == "orchestrate_plan":
                return f"Корректировка текущей сессии плана {session}. Не запускай отдельную оркестрацию. {prompt}"
            if action == "orchestrate_run":
                return (
                    f"Корректировка текущей сессии плана {session}. "
                    f"Не запускай отдельную оркестрацию. Запусти утверждённый план {session}. {prompt}"
                )
            if action == "orchestrate_resume":
                return (
                    f"Корректировка текущей сессии плана {session}. "
                    f"Не запускай отдельную оркестрацию. Продолжи запущенный план {session}. Сверь состояние и процессы. {prompt}"
                )
            return (
                f"Корректировка текущей сессии плана {session}. "
                f"Не запускай отдельную оркестрацию. Доложи подтверждённое состояние плана {session}. Исполнение не запускай. {prompt}"
            )
        prompts = {
            "orchestrate_plan": f"/orchestrate Создай план {session}. Цель: {prompt}. Исполнение не запускай.",
            "orchestrate_run": f"/orchestrate Запусти утверждённый план {session}. {prompt}",
            "orchestrate_resume": f"/orchestrate Продолжи запущенный план {session}. Сверь состояние и процессы. {prompt}",
            "orchestrate_status": f"/orchestrate Доложи подтверждённое состояние плана {session}. Исполнение не запускай. {prompt}",
        }
        return prompts[action]

    def _build_argv(
        self,
        full_prompt: str,
        conversation_id: str | None,
        model: str | None,
        mode: str | None,
        effort: str | None,
        timeout_seconds: int,
        cli_log_path: Path,
    ) -> list[str]:
        argv = [
            self.agy_binary,
            "-p",
            full_prompt,
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{timeout_seconds}s",
            "--log-file",
            str(cli_log_path),
        ]
        if model:
            argv.extend(["--model", model])
        if mode:
            argv.extend(["--mode", mode])
        if effort:
            argv.extend(["--effort", effort])
        if conversation_id:
            argv.extend(["--conversation", conversation_id])
        return argv

    def run_task(
        self,
        prompt: str,
        session: str = "default",
        workspace: str | Path | None = None,
        action: str = "raw",
        mode: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        new_session: bool = False,
        timeout_seconds: int | None = None,
        wait_seconds: int = 25,
    ) -> dict[str, Any]:
        session = self._validate_session(session)
        prompt = self._validate_text(prompt, "prompt")
        if action not in self.ACTIONS:
            raise BridgeError(f"action must be one of: {', '.join(sorted(self.ACTIONS))}")
        explicit_model = self._validate_model(model)
        effective_mode = self._validate_mode(mode) if mode is not None else self.default_mode
        effective_effort = self._validate_effort(effort) if effort is not None else self.default_effort
        effective_timeout = int(timeout_seconds) if timeout_seconds is not None else self.timeout_seconds
        if not 1 <= effective_timeout <= 7200:
            raise BridgeError("timeout_seconds must be between 1 and 7200")
        wait_seconds = max(0, min(int(wait_seconds), 120))

        registry = self._load_sessions()
        existing = registry.get(session) if not new_session else None
        if existing and existing.get("last_run_id"):
            self._reconcile_run(existing["last_run_id"])
            registry = self._load_sessions()
            existing = registry.get(session) if not new_session else None

        if (
            existing
            and existing.get("status") == "UNKNOWN"
            and not existing.get("conversation_id")
            and not new_session
        ):
            raise BridgeError(
                f"Session '{session}' is in UNKNOWN state without conversation_id; "
                "inspect workspace before retrying with new_session=True"
            )

        resolved_ws = self._resolve_workspace(workspace, existing)
        conversation_id = existing.get("conversation_id") if existing else None
        if conversation_id and not self.CONVERSATION_RE.fullmatch(str(conversation_id)):
            conversation_id = None

        # Only pass default_model on initial session turn unless caller explicitly overrides model.
        effective_model = explicit_model if explicit_model is not None else (None if conversation_id else self.default_model)
        full_prompt = self._build_prompt(session, prompt, action, continuing=bool(conversation_id))

        run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        cli_log_path = run_dir / "cli.log"
        argv = self._build_argv(
            full_prompt=full_prompt,
            conversation_id=conversation_id,
            model=effective_model,
            mode=effective_mode,
            effort=effective_effort,
            timeout_seconds=effective_timeout,
            cli_log_path=cli_log_path,
        )

        started_at = _utc_now()
        lock_payload = {
            "run_id": run_id,
            "session": session,
            "workspace": str(resolved_ws),
            "started_at": started_at,
            "pid": os.getpid(),
            "worker_pid": None,
            "agy_pid": None,
        }
        lock_path = self._acquire_workspace_lock(resolved_ws, lock_payload)

        run_meta: dict[str, Any] = {
            "run_id": run_id,
            "session": session,
            "workspace": str(resolved_ws),
            "state_dir": str(self.state_dir),
            "lock_path": str(lock_path),
            "action": action,
            "prompt_preview": prompt[:500],
            "argv": argv,
            "conversation_id": conversation_id,
            "model": effective_model or (existing.get("model") if existing else self.default_model),
            "mode": effective_mode,
            "effort": effective_effort,
            "timeout_seconds": effective_timeout,
            "status": "RUNNING",
            "started_at": started_at,
            "finished_at": None,
            "worker_pid": None,
            "agy_pid": None,
            "steps_count": 0,
            "current_step": None,
            "recent_steps": [],
            "partial_response": "",
            "response": "",
            "truncated": False,
            "exit_code": None,
            "diagnostic": "",
            "usage": None,
            "duration_seconds": None,
        }
        _atomic_write_json(run_dir / "run.json", run_meta)

        registry[session] = {
            "conversation_id": conversation_id,
            "workspace": str(resolved_ws),
            "model": run_meta["model"],
            "mode": effective_mode,
            "effort": effective_effort,
            "last_run_id": run_id,
            "status": "RUNNING",
            "updated_at": started_at,
            "exit_code": None,
            "response": existing.get("response", "") if existing else "",
            "truncated": existing.get("truncated", False) if existing else False,
            "diagnostic": "",
        }
        self._store_sessions(registry)

        try:
            if self.spawn_worker:
                worker_pid = self._spawn_detached_worker(run_dir)
                run_meta["worker_pid"] = worker_pid
                _atomic_write_json(run_dir / "run.json", run_meta)
                lock_payload["worker_pid"] = worker_pid
                _atomic_write_json(lock_path, lock_payload)
            else:
                execute_worker(run_dir)
        except Exception as exc:
            lock_path.unlink(missing_ok=True)
            run_meta["status"] = "ERROR"
            run_meta["finished_at"] = _utc_now()
            run_meta["diagnostic"] = str(exc)
            _atomic_write_json(run_dir / "run.json", run_meta)
            registry[session]["status"] = "UNKNOWN" if not conversation_id else "ERROR"
            registry[session]["diagnostic"] = str(exc)
            self._store_sessions(registry)
            if isinstance(exc, BridgeError):
                raise
            raise BridgeError(f"Failed to launch agy worker: {exc}") from exc

        return self.get_status(run_id=run_id, wait_seconds=wait_seconds)

    def _spawn_detached_worker(self, run_dir: Path) -> int:
        kwargs: dict[str, Any] = {
            "cwd": self.state_dir,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--worker", str(run_dir)],
            **kwargs,
        )
        return proc.pid

    def _reconcile_run(self, run_id: str) -> dict[str, Any] | None:
        run_dir = self._run_dir(run_id)
        run_file = run_dir / "run.json"
        data = _read_json(run_file, default=None)
        if not isinstance(data, dict):
            return None
        if data.get("status") != "RUNNING":
            return data

        agy_pid = data.get("agy_pid")
        worker_pid = data.get("worker_pid")
        started_ts = _parse_iso(data.get("started_at"))
        age = (time.time() - started_ts) if started_ts else 999.0

        # Allow a brief window right after spawn before worker writes agy_pid.
        if _is_pid_alive(agy_pid) or _is_pid_alive(worker_pid) or (age < 1.5 and worker_pid is not None):
            return data

        # Re-read in case the worker just finished writing run.json before exiting.
        latest = _read_json(run_file, default=data)
        if isinstance(latest, dict) and latest.get("status") != "RUNNING":
            return latest

        # Worker and agy exited without finalizing run.json: recover from events.jsonl & stderr.log.
        recovered = _finalize_from_files(run_dir, latest if isinstance(latest, dict) else data)
        return recovered

    def get_status(
        self,
        session: str | None = None,
        run_id: str | None = None,
        tail_steps: int = 10,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        tail_steps = max(1, min(int(tail_steps), 50))
        wait_seconds = max(0, min(int(wait_seconds), 120))

        registry = self._load_sessions()
        target_run_id: str | None = None
        target_session: str | None = None

        if run_id:
            target_run_id = self._validate_run_id(run_id)
        elif session:
            target_session = self._validate_session(session)
            entry = registry.get(target_session)
            if entry is None:
                raise BridgeError(f"Session '{target_session}' is not registered")
            target_run_id = entry.get("last_run_id")
        else:
            raise BridgeError("Provide session or run_id")

        if target_run_id:
            deadline = time.monotonic() + wait_seconds
            run_data = self._reconcile_run(target_run_id)
            while (
                run_data
                and run_data.get("status") == "RUNNING"
                and time.monotonic() < deadline
            ):
                time.sleep(0.25)
                run_data = self._reconcile_run(target_run_id)
            if run_data is not None:
                return self._format_run_status(run_data, tail_steps=tail_steps)

        # Fallback for sessions created before run tracking existed.
        if target_session is None:
            raise BridgeError(f"Run '{target_run_id}' not found")
        entry = self._load_sessions().get(target_session)
        if entry is None:
            raise BridgeError(f"Session '{target_session}' is not registered")
        ws = Path(entry.get("workspace") or self.default_workspace)
        active_lock = self._inspect_workspace_lock(ws) if ws.exists() else None
        return {
            "session": target_session,
            "run_id": entry.get("last_run_id"),
            "conversation_id": entry.get("conversation_id"),
            "workspace": str(ws),
            "status": entry.get("status", "UNKNOWN"),
            "active_turn": active_lock is not None,
            "pid_alive": active_lock is not None,
            "exit_code": entry.get("exit_code"),
            "response": entry.get("response", ""),
            "truncated": entry.get("truncated", False),
            "diagnostic": entry.get("diagnostic", ""),
            "workflow_state": self._read_workflow_state(ws, target_session),
        }

    def _format_run_status(self, run_data: dict[str, Any], tail_steps: int = 10) -> dict[str, Any]:
        session = run_data.get("session", "default")
        ws = Path(run_data.get("workspace") or self.default_workspace)
        agy_pid = run_data.get("agy_pid")
        worker_pid = run_data.get("worker_pid")
        is_running = run_data.get("status") == "RUNNING"
        pid_alive = is_running and (_is_pid_alive(agy_pid) or _is_pid_alive(worker_pid))

        started_ts = _parse_iso(run_data.get("started_at"))
        finished_ts = _parse_iso(run_data.get("finished_at"))
        elapsed: float | None = None
        if started_ts is not None:
            end_ts = finished_ts if finished_ts is not None else time.time()
            elapsed = round(max(0.0, end_ts - started_ts), 2)

        recent = run_data.get("recent_steps") or []
        return {
            "session": session,
            "run_id": run_data.get("run_id"),
            "conversation_id": run_data.get("conversation_id"),
            "workspace": str(ws),
            "action": run_data.get("action", "raw"),
            "model": run_data.get("model"),
            "mode": run_data.get("mode"),
            "effort": run_data.get("effort"),
            "status": run_data.get("status", "UNKNOWN"),
            "active_turn": is_running,
            "agy_pid": agy_pid,
            "worker_pid": worker_pid,
            "pid_alive": pid_alive,
            "started_at": run_data.get("started_at"),
            "finished_at": run_data.get("finished_at"),
            "elapsed_seconds": elapsed,
            "steps_count": run_data.get("steps_count", 0),
            "current_step": run_data.get("current_step"),
            "recent_steps": recent[-tail_steps:],
            "usage": run_data.get("usage"),
            "response": run_data.get("response") or run_data.get("partial_response", ""),
            "truncated": run_data.get("truncated", False),
            "exit_code": run_data.get("exit_code"),
            "diagnostic": run_data.get("diagnostic", ""),
            "workflow_state": self._read_workflow_state(ws, session),
        }

    @staticmethod
    def _read_workflow_state(workspace: Path, session: str) -> str | None:
        state_file = workspace / "orchestrate_workflow" / session / "state.md"
        if not state_file.is_file():
            return None
        try:
            return state_file.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            return None

    def list_sessions(self, workspace: str | Path | None = None, include_runs: int = 10) -> dict[str, Any]:
        self._clean_legacy_lock()
        filter_ws = self._resolve_workspace(workspace) if workspace else None
        include_runs = max(0, min(int(include_runs), 50))

        # Reconcile any active locks first.
        locks_dir = self.state_dir / "locks"
        active_locks: list[dict[str, Any]] = []
        if locks_dir.is_dir():
            for lf in sorted(locks_dir.glob("*.lock")):
                info = _read_json(lf, default={})
                ws_str = info.get("workspace") if isinstance(info, dict) else None
                if ws_str and Path(ws_str).exists():
                    inspected = self._inspect_workspace_lock(Path(ws_str))
                    if inspected is not None:
                        if filter_ws is None or Path(ws_str).resolve() == filter_ws:
                            active_locks.append(inspected)
                else:
                    lf.unlink(missing_ok=True)

        registry = self._load_sessions()
        sessions_out: list[dict[str, Any]] = []
        for name, entry in sorted(registry.items()):
            if not isinstance(entry, dict):
                continue
            last_run_id = entry.get("last_run_id")
            if isinstance(last_run_id, str) and self.RUN_ID_RE.fullmatch(last_run_id):
                self._reconcile_run(last_run_id)
        registry = self._load_sessions()

        for name, entry in sorted(registry.items()):
            if not isinstance(entry, dict):
                continue
            ws_str = entry.get("workspace") or str(self.default_workspace)
            if filter_ws is not None:
                try:
                    if Path(ws_str).resolve() != filter_ws:
                        continue
                except OSError:
                    continue
            sessions_out.append(
                {
                    "session": name,
                    "conversation_id": entry.get("conversation_id"),
                    "workspace": ws_str,
                    "status": entry.get("status", "UNKNOWN"),
                    "model": entry.get("model"),
                    "mode": entry.get("mode"),
                    "effort": entry.get("effort"),
                    "last_run_id": entry.get("last_run_id"),
                    "updated_at": entry.get("updated_at"),
                    "exit_code": entry.get("exit_code"),
                    "response_preview": (entry.get("response") or "")[:300],
                }
            )

        recent_runs: list[dict[str, Any]] = []
        runs_dir = self.state_dir / "runs"
        if include_runs > 0 and runs_dir.is_dir():
            run_dirs = sorted(
                (d for d in runs_dir.iterdir() if d.is_dir()),
                key=lambda d: d.name,
                reverse=True,
            )
            for rd in run_dirs:
                if len(recent_runs) >= include_runs:
                    break
                r_data = self._reconcile_run(rd.name)
                if not isinstance(r_data, dict):
                    continue
                if filter_ws is not None:
                    try:
                        if Path(r_data.get("workspace", "")).resolve() != filter_ws:
                            continue
                    except OSError:
                        continue
                recent_runs.append(
                    {
                        "run_id": r_data.get("run_id"),
                        "session": r_data.get("session"),
                        "conversation_id": r_data.get("conversation_id"),
                        "workspace": r_data.get("workspace"),
                        "status": r_data.get("status"),
                        "started_at": r_data.get("started_at"),
                        "finished_at": r_data.get("finished_at"),
                        "steps_count": r_data.get("steps_count", 0),
                        "exit_code": r_data.get("exit_code"),
                    }
                )

        return {
            "default_workspace": str(self.default_workspace),
            "allowed_workspaces": [str(p) for p in self.allowed_workspaces],
            "active_locks": active_locks,
            "sessions": sessions_out,
            "recent_runs": recent_runs,
        }

    def get_logs(
        self,
        run_id: str | None = None,
        session: str | None = None,
        stream: str = "events",
        tail: int = 50,
    ) -> dict[str, Any]:
        if stream not in {"events", "stderr", "cli", "transcript"}:
            raise BridgeError("stream must be events, stderr, cli or transcript")
        tail = max(1, min(int(tail), 300))

        target_run_id = run_id
        conversation_id: str | None = None
        if not target_run_id:
            if not session:
                raise BridgeError("Provide run_id or session")
            session = self._validate_session(session)
            entry = self._load_sessions().get(session)
            if not entry:
                raise BridgeError(f"Session '{session}' is not registered")
            target_run_id = entry.get("last_run_id")
            conversation_id = entry.get("conversation_id")

        run_data: dict[str, Any] | None = None
        if target_run_id:
            run_data = self._reconcile_run(target_run_id)
            if run_data and not conversation_id:
                conversation_id = run_data.get("conversation_id")

        if stream == "transcript":
            if not conversation_id or not self.CONVERSATION_RE.fullmatch(str(conversation_id)):
                raise BridgeError("No valid conversation_id available to read transcript")
            path = self.brain_dir / str(conversation_id) / ".system_generated" / "logs" / "transcript.jsonl"
        else:
            if not target_run_id:
                raise BridgeError("No run_id available for this session")
            run_dir = self._run_dir(target_run_id)
            filename = {"events": "events.jsonl", "stderr": "stderr.log", "cli": "cli.log"}[stream]
            path = run_dir / filename

        if not path.is_file():
            return {
                "run_id": target_run_id,
                "conversation_id": conversation_id,
                "stream": stream,
                "path": str(path),
                "exists": False,
                "total_lines": 0,
                "lines": [],
            }

        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        selected = [line[:2000] for line in raw_lines[-tail:]]
        return {
            "run_id": target_run_id,
            "conversation_id": conversation_id,
            "stream": stream,
            "path": str(path),
            "exists": True,
            "total_lines": len(raw_lines),
            "lines": selected,
        }

    @staticmethod
    def _clear_run_lock(lock_path_str: str | None, run_id: str) -> None:
        if not lock_path_str:
            return
        lock_path = Path(lock_path_str)
        if not lock_path.exists():
            return
        info = _read_json(lock_path, default=None)
        if not isinstance(info, dict) or info.get("run_id") in {None, run_id}:
            lock_path.unlink(missing_ok=True)

    def cancel_run(
        self,
        session: str | None = None,
        run_id: str | None = None,
        clear_stale_lock: bool = True,
    ) -> dict[str, Any]:
        self._clean_legacy_lock()
        target_run_id = run_id
        if not target_run_id and session:
            session = self._validate_session(session)
            entry = self._load_sessions().get(session)
            if not entry:
                raise BridgeError(f"Session '{session}' is not registered")
            target_run_id = entry.get("last_run_id")

        if not target_run_id:
            raise BridgeError("Provide run_id or a session with an associated run")

        run_dir = self._run_dir(target_run_id)
        run_file = run_dir / "run.json"
        data = _read_json(run_file, default=None)
        if not isinstance(data, dict):
            raise BridgeError(f"Run '{target_run_id}' not found")

        def _result(
            payload: dict[str, Any], *, killed_agy: bool = False, killed_worker: bool = False
        ) -> dict[str, Any]:
            return {
                "run_id": target_run_id,
                "session": payload.get("session"),
                "conversation_id": payload.get("conversation_id"),
                "status": payload.get("status"),
                "killed_agy": killed_agy,
                "killed_worker": killed_worker,
            }

        agy_pid = data.get("agy_pid")
        worker_pid = data.get("worker_pid")
        agy_alive = _is_pid_alive(agy_pid)
        worker_alive = _is_pid_alive(worker_pid)
        process_alive = agy_alive or worker_alive

        if data.get("status") != "RUNNING":
            if not process_alive and clear_stale_lock:
                self._clear_run_lock(data.get("lock_path"), target_run_id)
            return _result(data)

        # Process exited without finalizing run.json: recover status instead of forcing CANCELED.
        if not process_alive:
            latest = _read_json(run_file, default=data)
            if isinstance(latest, dict) and latest.get("status") != "RUNNING":
                reconciled = latest
            else:
                reconciled = _finalize_from_files(run_dir, latest if isinstance(latest, dict) else data)
            if clear_stale_lock:
                self._clear_run_lock(reconciled.get("lock_path"), target_run_id)
            return _result(reconciled)

        latest = _read_json(run_file, default=data)
        if isinstance(latest, dict) and latest.get("status") != "RUNNING":
            return _result(latest)

        data = latest if isinstance(latest, dict) else data
        data["cancel_requested"] = True
        _atomic_write_json(run_file, data)

        killed_agy = _terminate_pid_tree(agy_pid) if (agy_alive and agy_pid != os.getpid()) else False
        killed_worker = _terminate_pid_tree(worker_pid) if (worker_alive and worker_pid != os.getpid()) else False

        if clear_stale_lock:
            self._clear_run_lock(data.get("lock_path"), target_run_id)

        reconciled = _finalize_from_files(run_dir, data)
        return _result(reconciled, killed_agy=killed_agy, killed_worker=killed_worker)


def _summarize_step(step: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "step_index": step.get("step_index"),
        "state": step.get("state"),
        "step_type": step.get("step_type"),
    }
    if step.get("tool_name"):
        summary["tool_name"] = step["tool_name"]
    if step.get("duration_seconds") is not None:
        summary["duration_seconds"] = step["duration_seconds"]
    tool_info = step.get("tool_info")
    if isinstance(tool_info, dict):
        if isinstance(tool_info.get("error"), dict):
            summary["tool_error"] = str(tool_info["error"].get("message", ""))[:300]
        params = tool_info.get("parameters")
        if isinstance(params, dict):
            for key in ("toolSummary", "Path", "CommandLine", "focus"):
                if key in params and isinstance(params[key], str):
                    summary[key] = params[key][:200]
    subagent_info = step.get("subagent_info")
    if isinstance(subagent_info, dict) and isinstance(subagent_info.get("subagents"), list):
        summary["subagents"] = [
            {
                "role": s.get("role"),
                "type_name": s.get("type_name"),
                "conversation_id": s.get("conversation_id"),
            }
            for s in subagent_info["subagents"]
            if isinstance(s, dict)
        ]
    return summary


def _apply_stream_line(raw_line: str, state: dict[str, Any], result_holder: dict[str, Any]) -> bool:
    line = raw_line.strip()
    if not line:
        return False
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False

    changed = False
    raw_conv = payload.get("conversation_id")
    if isinstance(raw_conv, str) and AgyBridge.CONVERSATION_RE.fullmatch(raw_conv):
        if state.get("conversation_id") != raw_conv:
            state["conversation_id"] = raw_conv
            changed = True

    event = payload.get("event")
    if event == "init":
        init_obj = payload.get("init")
        if isinstance(init_obj, dict) and init_obj.get("model") and not state.get("model"):
            state["model"] = init_obj["model"]
            changed = True
    elif event == "step_update":
        step = payload.get("step_update")
        if isinstance(step, dict):
            s_conv = step.get("conversation_id")
            if isinstance(s_conv, str) and AgyBridge.CONVERSATION_RE.fullmatch(s_conv):
                state["conversation_id"] = s_conv
            delta = step.get("text_delta")
            if isinstance(delta, str) and delta:
                current_text = state.get("partial_response", "")
                if len(current_text) < 20000:
                    state["partial_response"] = (current_text + delta)[:20000]
            if isinstance(step.get("usage"), dict):
                state["usage"] = step["usage"]
            summary = _summarize_step(step)
            state["current_step"] = summary
            recent: list[dict[str, Any]] = list(state.get("recent_steps") or [])
            if recent and recent[-1].get("step_index") == summary.get("step_index"):
                recent[-1] = summary
            else:
                recent.append(summary)
                state["steps_count"] = int(state.get("steps_count", 0)) + 1
            state["recent_steps"] = recent[-30:]
            changed = True
    elif event == "result" and isinstance(payload.get("result"), dict):
        result_holder["result"] = payload["result"]
        r_conv = payload["result"].get("conversation_id")
        if isinstance(r_conv, str) and AgyBridge.CONVERSATION_RE.fullmatch(r_conv):
            state["conversation_id"] = r_conv
        changed = True
    elif event is None and ("status" in payload or "response" in payload):
        # Single-object JSON envelope compatibility (e.g. startup errors or non-streaming stubs).
        result_holder["result"] = payload
        changed = True

    return changed


def _finalize_from_files(
    run_dir: Path,
    run_data: dict[str, Any],
    exit_code: int | None = None,
    timed_out: bool = False,
) -> dict[str, Any]:
    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"
    result_holder: dict[str, Any] = {}

    if events_path.is_file():
        run_data["partial_response"] = ""
        run_data["recent_steps"] = []
        run_data["steps_count"] = 0
        for raw_line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            _apply_stream_line(raw_line, run_data, result_holder)

    stderr_text = ""
    if stderr_path.is_file():
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()[:2000]

    res = result_holder.get("result")
    if isinstance(res, dict):
        r_conv = res.get("conversation_id")
        if isinstance(r_conv, str) and AgyBridge.CONVERSATION_RE.fullmatch(r_conv):
            run_data["conversation_id"] = r_conv
        raw_resp = res.get("response", "")
        resp_str = raw_resp if isinstance(raw_resp, str) else json.dumps(raw_resp, ensure_ascii=False)
        run_data["response"] = resp_str[:20000]
        run_data["truncated"] = len(resp_str) > 20000
        if isinstance(res.get("usage"), dict):
            run_data["usage"] = res["usage"]
        if res.get("duration_seconds") is not None:
            run_data["duration_seconds"] = res["duration_seconds"]
        if res.get("error"):
            err_msg = str(res["error"]).strip()
            stderr_text = f"{err_msg}\n{stderr_text}".strip()[:2000] if stderr_text else err_msg[:2000]
        raw_status = str(res.get("status", "UNKNOWN")).upper()
    else:
        partial = run_data.get("partial_response", "")
        run_data["response"] = partial[:20000]
        run_data["truncated"] = len(partial) > 20000
        raw_status = "UNKNOWN"

    if exit_code is not None:
        run_data["exit_code"] = exit_code

    eff_exit = run_data.get("exit_code")
    if run_data.get("cancel_requested"):
        status = "CANCELED"
    elif timed_out:
        status = "TIMEOUT"
        stderr_text = f"agy timed out after {run_data.get('timeout_seconds')}s\n{stderr_text}".strip()[:2000]
    elif AgyBridge.DENIAL_RE.search(stderr_text):
        status = "BLOCKED"
    elif res is None and eff_exit is None:
        status = "CRASHED"
    else:
        status = raw_status
        if eff_exit is not None and eff_exit != 0 and status == "SUCCESS":
            status = "ERROR"

    conv_id = run_data.get("conversation_id")
    if conv_id is not None and (
        not isinstance(conv_id, str) or not AgyBridge.CONVERSATION_RE.fullmatch(conv_id)
    ):
        conv_id = None
        run_data["conversation_id"] = None
    if conv_id is None and status == "SUCCESS":
        status = "UNKNOWN"

    run_data["status"] = status
    run_data["diagnostic"] = stderr_text
    run_data["finished_at"] = run_data.get("finished_at") or _utc_now()
    _atomic_write_json(run_dir / "run.json", run_data)

    state_dir = Path(run_data["state_dir"]) if run_data.get("state_dir") else run_dir.parent.parent
    sessions_path = state_dir / "sessions.json"
    registry = _read_json(sessions_path, default={})
    if isinstance(registry, dict) and run_data.get("session") in registry:
        s_name = run_data["session"]
        entry = registry[s_name]
        if isinstance(entry, dict) and entry.get("last_run_id") in {None, run_data.get("run_id")}:
            if conv_id:
                entry["conversation_id"] = conv_id
            entry["status"] = status
            entry["exit_code"] = run_data.get("exit_code")
            entry["response"] = run_data.get("response", "")
            entry["truncated"] = run_data.get("truncated", False)
            entry["diagnostic"] = stderr_text
            entry["updated_at"] = run_data["finished_at"]
            _atomic_write_json(sessions_path, registry)

    if run_data.get("lock_path"):
        Path(run_data["lock_path"]).unlink(missing_ok=True)

    return run_data


def execute_worker(run_dir: Path) -> dict[str, Any]:
    run_file = run_dir / "run.json"
    run_data = _read_json(run_file, default=None)
    if not isinstance(run_data, dict):
        raise BridgeError(f"Missing run.json in {run_dir}")

    argv = run_data["argv"]
    workspace = Path(run_data["workspace"])
    timeout_seconds = int(run_data.get("timeout_seconds", 1200))
    lock_path = Path(run_data["lock_path"]) if run_data.get("lock_path") else None
    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"

    popen_kwargs: dict[str, Any] = {
        "cwd": workspace,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    timed_out = False
    exit_code: int | None = None
    result_holder: dict[str, Any] = {}

    try:
        with open(stderr_path, "w", encoding="utf-8", errors="replace") as stderr_file, open(
            events_path, "a", encoding="utf-8", errors="replace"
        ) as events_file:
            popen_kwargs["stderr"] = stderr_file
            proc = subprocess.Popen(argv, **popen_kwargs)
            run_data["worker_pid"] = os.getpid()
            run_data["agy_pid"] = proc.pid
            _atomic_write_json(run_file, run_data)
            if lock_path and lock_path.exists():
                lock_info = _read_json(lock_path, default={})
                if isinstance(lock_info, dict):
                    lock_info["worker_pid"] = os.getpid()
                    lock_info["agy_pid"] = proc.pid
                    _atomic_write_json(lock_path, lock_info)

            def _on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                _terminate_pid_tree(proc.pid)

            timer = threading.Timer(timeout_seconds + 15, _on_timeout)
            timer.daemon = True
            timer.start()
            try:
                assert proc.stdout is not None
                last_flush = 0.0
                for raw_line in proc.stdout:
                    events_file.write(raw_line if raw_line.endswith("\n") else raw_line + "\n")
                    events_file.flush()
                    prev_conv = run_data.get("conversation_id")
                    changed = _apply_stream_line(raw_line, run_data, result_holder)
                    now = time.monotonic()
                    if changed and (run_data.get("conversation_id") != prev_conv or now - last_flush >= 0.2):
                        _atomic_write_json(run_file, run_data)
                        last_flush = now
                        if run_data.get("conversation_id") != prev_conv and run_data.get("state_dir"):
                            s_path = Path(run_data["state_dir"]) / "sessions.json"
                            reg = _read_json(s_path, default={})
                            if isinstance(reg, dict) and run_data.get("session") in reg:
                                reg[run_data["session"]]["conversation_id"] = run_data["conversation_id"]
                                _atomic_write_json(s_path, reg)
                exit_code = proc.wait(timeout=5)
            finally:
                timer.cancel()
                if proc.poll() is None:
                    _terminate_pid_tree(proc.pid)
                    exit_code = proc.wait(timeout=5)
    except OSError as exc:
        stderr_path.write_text(f"agy could not start: {exc}\n", encoding="utf-8")
        exit_code = 127

    latest = _read_json(run_file, default=run_data)
    if isinstance(latest, dict) and latest.get("cancel_requested"):
        run_data["cancel_requested"] = True

    return _finalize_from_files(run_dir, run_data, exit_code=exit_code, timed_out=timed_out)


def build_server(gateway: AgyBridge | None = None):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    if gateway is None:
        raw_allowed = os.environ.get("AGY_ALLOWED_WORKSPACES", "")
        allowed = [p for p in raw_allowed.split(os.pathsep) if p.strip()] if raw_allowed else None
        workspace = os.environ.get("ORCHESTRATE_WORKSPACE") or None
        state_dir = os.environ.get(
            "ORCHESTRATE_STATE_DIR",
            str(Path.home() / ".local" / "state" / "ai-orchestrated-workflow"),
        )
        gateway = AgyBridge(
            workspace=workspace,
            state_dir=state_dir,
            allowed_workspaces=allowed,
            agy_binary=os.environ.get("AGY_BIN", "agy"),
            model=os.environ.get("AGY_MODEL") or None,
            mode=os.environ.get("AGY_MODE") or None,
            effort=os.environ.get("AGY_EFFORT") or None,
            timeout_seconds=int(os.environ.get("AGY_TIMEOUT_SECONDS", "1200")),
        )

    server = MCPServer("Antigravity-Bridge")

    def _call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BridgeError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def agy_run(
        prompt: str,
        session: str = "default",
        workspace: str | None = None,
        action: str = "raw",
        mode: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        new_session: bool = False,
        timeout_seconds: int | None = None,
        wait_seconds: int = 25,
    ) -> dict:
        """Start or continue an Antigravity CLI (agy) session with real-time stream-json monitoring.

        session: Logical session or plan name (continues existing conversation_id unless new_session=True).
        action: raw (default), orchestrate_plan, orchestrate_run, orchestrate_resume, or orchestrate_status.
        workspace: Absolute path or folder name inside allowed workspace roots.
        mode: plan, accept-edits, or auto.
        model: Optional agy model slug.
        effort: low, medium, high, xhigh, or max.
        wait_seconds: Seconds (0..120) to wait before returning RUNNING status with run_id for polling via agy_status.
        """
        return _call(
            gateway.run_task,
            prompt=prompt,
            session=session,
            workspace=workspace,
            action=action,
            mode=mode,
            model=model,
            effort=effort,
            new_session=new_session,
            timeout_seconds=timeout_seconds,
            wait_seconds=wait_seconds,
        )

    @server.tool()
    def agy_status(
        session: str | None = None,
        run_id: str | None = None,
        tail_steps: int = 10,
        wait_seconds: int = 0,
    ) -> dict:
        """Inspect live progress or final outcome of an agy session/run (PID liveness, steps, tools, subagents, response).

        Read-only; automatically recovers stale locks if the underlying process exited.
        Set wait_seconds (1..120) to wait for an active RUNNING turn to advance or finish.
        """
        return _call(
            gateway.get_status,
            session=session,
            run_id=run_id,
            tail_steps=tail_steps,
            wait_seconds=wait_seconds,
        )

    @server.tool()
    def agy_list_sessions(workspace: str | None = None, include_runs: int = 10) -> dict:
        """List registered agy sessions, active workspace locks, and recent runs across allowed workspaces."""
        return _call(gateway.list_sessions, workspace=workspace, include_runs=include_runs)

    @server.tool()
    def agy_logs(
        run_id: str | None = None,
        session: str | None = None,
        stream: str = "events",
        tail: int = 50,
    ) -> dict:
        """Read the tail of a run's log stream: events (stream-json), stderr, cli, or transcript."""
        return _call(gateway.get_logs, run_id=run_id, session=session, stream=stream, tail=tail)

    @server.tool()
    def agy_cancel(
        session: str | None = None,
        run_id: str | None = None,
        clear_stale_lock: bool = True,
    ) -> dict:
        """Terminate an active agy run process tree and release its workspace lock."""
        return _call(
            gateway.cancel_run,
            session=session,
            run_id=run_id,
            clear_stale_lock=clear_stale_lock,
        )

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP bridge and monitor for Antigravity CLI (agy)")
    parser.add_argument("--worker", type=str, help=argparse.SUPPRESS)
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.worker:
        execute_worker(Path(args.worker).resolve())
        return

    server = build_server()
    if args.transport == "stdio":
        server.run(transport="stdio")
        return

    hostname = os.environ.get("MCP_PUBLIC_HOST")
    security: dict[str, Any] = {}
    if hostname:
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", hostname):
            raise ValueError("MCP_PUBLIC_HOST must be a DNS hostname")
        from mcp.server.transport_security import TransportSecuritySettings

        security["transport_security"] = TransportSecuritySettings(
            allowed_hosts=[hostname, hostname + ":443", "127.0.0.1:*", "localhost:*"],
            allowed_origins=["https://" + hostname],
        )
    server.run(transport="streamable-http", host="127.0.0.1", port=args.port, **security)


if __name__ == "__main__":
    main()
