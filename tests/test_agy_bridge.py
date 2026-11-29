"""Unit checks for the Antigravity MCP bridge and stream-json monitor (no live agy required)."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "orchestrate" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_bridge import AgyBridge, BridgeError, build_server  # noqa: E402


CONVERSATION = "055a398f-db14-4c5f-abbb-1bf03f8120a7"


class _FakePopen:
    def __init__(self, lines: list[str], stderr_text: str = "", returncode: int = 0, pid: int = 42424):
        self.pid = pid
        self.returncode = returncode
        self.stdout = io.StringIO("\n".join(lines) + ("\n" if lines else ""))
        self._stderr_text = stderr_text

    def attach_stderr(self, stderr_file) -> None:
        if stderr_file and self._stderr_text:
            stderr_file.write(self._stderr_text)
            stderr_file.flush()

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / "project_a"
        self.workspace_b = self.root / "project_b"
        self.workspace.mkdir()
        self.workspace_b.mkdir()
        self.state_dir = self.root / "state"
        self.brain_dir = self.root / "brain"
        self.bridge = AgyBridge(
            workspace=self.workspace,
            state_dir=self.state_dir,
            allowed_workspaces=[self.root],
            model="gemini-4-hydrogen-high",
            brain_dir=self.brain_dir,
            spawn_worker=False,
        )

    @staticmethod
    def stream_lines(
        conv_id: str | None = CONVERSATION,
        status: str = "SUCCESS",
        response: str = "ok",
    ) -> list[str]:
        events = [
            {"event": "init", "conversation_id": conv_id, "init": {"permission_mode": "request-review"}},
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "duration_seconds": 0.12,
                    "tool_info": {"name": "run_command", "parameters": {"toolSummary": "Check status"}},
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": response,
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                },
            },
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": status,
                    "response": response,
                    "duration_seconds": 1.2,
                    "num_turns": 1,
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                },
            },
        ]
        return [json.dumps(e, ensure_ascii=False) for e in events]

    def _mock_popen(self, popen_mock, lines: list[str], stderr_text: str = "", returncode: int = 0):
        def _factory(argv, **kwargs):
            fake = _FakePopen(lines, stderr_text=stderr_text, returncode=returncode)
            fake.attach_stderr(kwargs.get("stderr"))
            return fake

        popen_mock.side_effect = _factory

    @patch("agy_bridge.subprocess.Popen")
    def test_run_continue_and_params(self, popen_mock):
        self._mock_popen(popen_mock, self.stream_lines())
        first = self.bridge.run_task(
            prompt="Сформировать план",
            session="Сборка",
            action="orchestrate_plan",
            mode="plan",
            effort="high",
        )
        self.assertEqual(first["status"], "SUCCESS")
        self.assertEqual(first["conversation_id"], CONVERSATION)
        self.assertEqual(first["steps_count"], 2)
        self.assertEqual(first["recent_steps"][0]["tool_name"], "run_command")

        argv1 = popen_mock.call_args.args[0]
        self.assertIn("/orchestrate Создай план Сборка", argv1[2])
        self.assertIn("stream-json", argv1)
        self.assertIn("--mode", argv1)
        self.assertEqual(argv1[argv1.index("--mode") + 1], "plan")
        self.assertEqual(argv1[argv1.index("--effort") + 1], "high")
        self.assertEqual(argv1[argv1.index("--model") + 1], "gemini-4-hydrogen-high")
        self.assertNotIn("--dangerously-skip-permissions", argv1)

        # Continue existing conversation in another allowed workspace folder name with custom model override.
        second = self.bridge.run_task(
            prompt="Проверь отчёт",
            session="Сборка",
            workspace="project_b",
            action="raw",
            model="gemini-4-argon-high",
        )
        self.assertEqual(second["status"], "SUCCESS")
        argv2 = popen_mock.call_args.args[0]
        self.assertEqual(argv2[2], "Проверь отчёт")
        self.assertEqual(argv2[argv2.index("--conversation") + 1], CONVERSATION)
        self.assertEqual(argv2[argv2.index("--model") + 1], "gemini-4-argon-high")
        self.assertEqual(popen_mock.call_args.kwargs["cwd"], self.workspace_b)

    @patch("agy_bridge.subprocess.Popen")
    def test_validation_and_workspace_boundaries(self, popen_mock):
        ssh_dir = self.root / ".ssh"
        ssh_dir.mkdir()
        outside = Path(tempfile.gettempdir()).resolve()
        cases = [
            {"prompt": "ok", "session": "../escape"},
            {"prompt": "ok", "session": "a/b"},
            {"prompt": "", "session": "valid"},
            {"prompt": "ok", "session": "valid", "action": "unknown_action"},
            {"prompt": "ok", "session": "valid", "mode": "skip-all"},
            {"prompt": "ok", "session": "valid", "effort": "ultra"},
            {"prompt": "ok", "session": "valid", "model": "--dangerously-skip-permissions"},
            {"prompt": "ok", "session": "valid", "workspace": str(ssh_dir)},
            {"prompt": "ok", "session": "valid", "workspace": str(outside)},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BridgeError):
                    self.bridge.run_task(**kwargs)
        self.assertFalse(popen_mock.called)

    @patch("agy_bridge.subprocess.Popen")
    def test_status_logs_and_failure_modes(self, popen_mock):
        # 1. Soft denial on stderr -> BLOCKED; missing conversation_id -> UNKNOWN.
        cases = [
            (self.stream_lines(), "permission denied: write_file skipped", 0, "BLOCKED"),
            (self.stream_lines(conv_id=None), "", 0, "UNKNOWN"),
            (self.stream_lines(), "fatal error", 2, "ERROR"),
        ]
        for idx, (lines, stderr_text, code, expected) in enumerate(cases):
            with self.subTest(case=expected):
                self._mock_popen(popen_mock, lines, stderr_text=stderr_text, returncode=code)
                res = self.bridge.run_task(prompt="Run", session=f"case-{idx}", new_session=True)
                self.assertEqual(res["status"], expected)

        # 2. Stale lock recovery (dead PID in legacy active.lock and workspace lock) vs live PID lock.
        (self.state_dir / "active.lock").write_text("pid=99999999\n", encoding="utf-8")
        lock_file = self.bridge._workspace_lock_path(self.workspace)
        lock_file.write_text(json.dumps({"pid": 99999999, "workspace": str(self.workspace)}), encoding="utf-8")
        self._mock_popen(popen_mock, self.stream_lines())
        recovered = self.bridge.run_task(prompt="After stale lock", session="recovered")
        self.assertEqual(recovered["status"], "SUCCESS")
        self.assertFalse((self.state_dir / "active.lock").exists())

        # Live PID in workspace lock blocks concurrent turn in the same workspace.
        lock_file.write_text(
            json.dumps({"agy_pid": os.getpid(), "session": "active-s", "run_id": "run-123456", "workspace": str(self.workspace)}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(BridgeError, "turn is active"):
            self.bridge.run_task(prompt="Blocked", session="recovered")
        lock_file.unlink(missing_ok=True)

        # 3. Logs, transcript, list_sessions, and cancel_run.
        t_path = self.brain_dir / CONVERSATION / ".system_generated" / "logs" / "transcript.jsonl"
        t_path.parent.mkdir(parents=True, exist_ok=True)
        t_path.write_text('{"step_index":0,"type":"USER_INPUT"}\n', encoding="utf-8")

        ev_logs = self.bridge.get_logs(session="recovered", stream="events", tail=5)
        self.assertTrue(ev_logs["exists"])
        self.assertEqual(ev_logs["total_lines"], 4)

        tr_logs = self.bridge.get_logs(session="recovered", stream="transcript", tail=5)
        self.assertTrue(tr_logs["exists"])
        self.assertIn("USER_INPUT", tr_logs["lines"][0])

        listed = self.bridge.list_sessions()
        self.assertGreaterEqual(len(listed["sessions"]), 4)

        noop_cancel = self.bridge.cancel_run(session="recovered")
        self.assertEqual(noop_cancel["status"], "SUCCESS")
        self.assertFalse(noop_cancel["killed_agy"])
        self.assertFalse(noop_cancel["killed_worker"])

    def test_cancel_run_final_crashed_and_live(self):
        # 1. Finalized runs (SUCCESS, ERROR, CANCELED) with dead PIDs are untouched by cancel_run.
        for final_status, exit_code in [("SUCCESS", 0), ("ERROR", 2), ("CANCELED", None)]:
            with self.subTest(final_status=final_status):
                run_id = f"20261129-054520-{final_status.lower()}"
                sess = f"final-{final_status.lower()}"
                run_dir = self.state_dir / "runs" / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                other_lock = self.bridge._workspace_lock_path(self.workspace)
                other_lock.write_text(json.dumps({"run_id": "other-active-run"}), encoding="utf-8")

                run_payload = {
                    "run_id": run_id,
                    "session": sess,
                    "conversation_id": CONVERSATION,
                    "workspace": str(self.workspace),
                    "state_dir": str(self.state_dir),
                    "lock_path": str(other_lock),
                    "status": final_status,
                    "exit_code": exit_code,
                    "agy_pid": 99999999,
                    "worker_pid": 99999998,
                    "finished_at": "2026-11-29T05:45:25+00:00",
                }
                (run_dir / "run.json").write_text(json.dumps(run_payload), encoding="utf-8")
                reg = self.bridge._load_sessions()
                reg[sess] = {
                    "conversation_id": CONVERSATION,
                    "workspace": str(self.workspace),
                    "last_run_id": run_id,
                    "status": final_status,
                    "exit_code": exit_code,
                }
                self.bridge._store_sessions(reg)

                before_run = (run_dir / "run.json").read_text(encoding="utf-8")
                before_sessions = (self.state_dir / "sessions.json").read_text(encoding="utf-8")

                for kwargs in [{"session": sess}, {"run_id": run_id}]:
                    res = self.bridge.cancel_run(**kwargs)
                    self.assertEqual(res["status"], final_status)
                    self.assertFalse(res["killed_agy"])
                    self.assertFalse(res["killed_worker"])

                self.assertEqual((run_dir / "run.json").read_text(encoding="utf-8"), before_run)
                self.assertEqual((self.state_dir / "sessions.json").read_text(encoding="utf-8"), before_sessions)
                self.assertTrue(other_lock.exists())
                other_lock.unlink(missing_ok=True)

        # 2. Dead process with status=RUNNING recovers from events.jsonl/stderr.log instead of CANCELED.
        crash_run_id = "20261129-054521-crashed"
        crash_sess = "crashed-running"
        crash_dir = self.state_dir / "runs" / crash_run_id
        crash_dir.mkdir(parents=True, exist_ok=True)
        stale_lock = self.bridge._workspace_lock_path(self.workspace)
        stale_lock.write_text(
            json.dumps({"run_id": crash_run_id, "session": crash_sess, "workspace": str(self.workspace)}),
            encoding="utf-8",
        )
        (crash_dir / "events.jsonl").write_text("\n".join(self.stream_lines()) + "\n", encoding="utf-8")
        (crash_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": crash_run_id,
                    "session": crash_sess,
                    "workspace": str(self.workspace),
                    "state_dir": str(self.state_dir),
                    "lock_path": str(stale_lock),
                    "status": "RUNNING",
                    "agy_pid": 99999999,
                    "worker_pid": 99999998,
                }
            ),
            encoding="utf-8",
        )
        reg = self.bridge._load_sessions()
        reg[crash_sess] = {
            "conversation_id": None,
            "workspace": str(self.workspace),
            "last_run_id": crash_run_id,
            "status": "RUNNING",
            "exit_code": None,
        }
        self.bridge._store_sessions(reg)

        recovered = self.bridge.cancel_run(session=crash_sess)
        self.assertEqual(recovered["status"], "SUCCESS")
        self.assertFalse(recovered["killed_agy"])
        self.assertFalse(recovered["killed_worker"])
        self.assertFalse(stale_lock.exists())
        recovered_json = json.loads((crash_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(recovered_json["status"], "SUCCESS")
        self.assertNotIn("cancel_requested", recovered_json)

        # 3. Live process with status=RUNNING terminates process tree, clears lock, and sets CANCELED.
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=5)) if proc.poll() is None else proc.wait(timeout=5))
        live_run_id = "20261129-054522-liverun"
        live_sess = "live-running"
        live_dir = self.state_dir / "runs" / live_run_id
        live_dir.mkdir(parents=True, exist_ok=True)
        live_lock = self.bridge._workspace_lock_path(self.workspace)
        live_lock.write_text(
            json.dumps({"run_id": live_run_id, "session": live_sess, "agy_pid": proc.pid}),
            encoding="utf-8",
        )
        (live_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": live_run_id,
                    "session": live_sess,
                    "conversation_id": CONVERSATION,
                    "workspace": str(self.workspace),
                    "state_dir": str(self.state_dir),
                    "lock_path": str(live_lock),
                    "status": "RUNNING",
                    "agy_pid": proc.pid,
                    "worker_pid": None,
                }
            ),
            encoding="utf-8",
        )
        reg = self.bridge._load_sessions()
        reg[live_sess] = {
            "conversation_id": CONVERSATION,
            "workspace": str(self.workspace),
            "last_run_id": live_run_id,
            "status": "RUNNING",
            "exit_code": None,
        }
        self.bridge._store_sessions(reg)

        canceled = self.bridge.cancel_run(session=live_sess)
        proc.wait(timeout=5)
        self.assertEqual(canceled["status"], "CANCELED")
        self.assertTrue(canceled["killed_agy"])
        self.assertFalse(canceled["killed_worker"])
        self.assertFalse(live_lock.exists())
        self.assertEqual(json.loads((live_dir / "run.json").read_text(encoding="utf-8"))["status"], "CANCELED")

    @unittest.skipIf(importlib.util.find_spec("mcp") is None, "mcp SDK is optional")
    def test_mcp_server_tools(self):
        from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

        server = build_server(gateway=self.bridge)
        with self.assertRaises(ToolError) as ctx:
            asyncio.run(server.call_tool("agy_status", {"session": "missing"}))
        self.assertNotIsInstance(ctx.exception, UnexpectedToolError)
        self.assertIn("is not registered", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
