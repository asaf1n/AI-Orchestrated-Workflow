"""Unit checks for the Antigravity MCP bridge and stream-json monitor (no live agy required)."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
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

        canceled = self.bridge.cancel_run(session="recovered")
        self.assertEqual(canceled["status"], "CANCELED")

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
