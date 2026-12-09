#!/usr/bin/env python3
"""Unit tests for scripts/pi_run.py using an inline fake Pi process."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SKILL_ROOT = Path(__file__).resolve().parent.parent
RUNNER = SKILL_ROOT / "scripts" / "pi_run.py"

FAKE_PI_CODE = r"""
import json, os, pathlib, subprocess, sys, time

args = sys.argv[1:]
mode = os.environ.get("FAKE_PI_MODE", "ok")
prompt = sys.stdin.read()

def get_arg(flag):
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None

session_dir = get_arg("--session-dir")
session_arg = get_arg("--session")
sid = "fake-sess-001"

if session_dir:
    sdir = pathlib.Path(session_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    sfile = sdir / f"2026-01-01T00-00-00Z_{sid}.jsonl"
    sfile.write_text(json.dumps({"type": "session", "version": 3, "id": sid, "cwd": os.getcwd()}) + "\n", encoding="utf-8")
elif session_arg:
    first = json.loads(pathlib.Path(session_arg).read_text(encoding="utf-8").splitlines()[0])
    sid = first["id"]

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

emit({"type": "session", "version": 3, "id": sid, "cwd": os.getcwd()})
emit({"type": "agent_start"})

if mode == "ok":
    emit({"type": "tool_execution_start", "toolName": "read", "args": {"path": "README.md"}})
    emit({"type": "tool_execution_end", "toolName": "read", "isError": False})
    emit({"type": "tool_execution_start", "toolName": "write", "args": {"path": str(pathlib.Path(os.getcwd()) / "src" / "app.py")}})
    emit({"type": "tool_execution_end", "toolName": "write", "isError": False})
    emit({"type": "tool_execution_start", "toolName": "edit", "args": {"path": "src/app.py"}})
    emit({"type": "tool_execution_end", "toolName": "edit", "isError": False})
    emit({"type": "tool_execution_start", "toolName": "powershell", "args": {"command": "pytest -q\n"}})
    emit({"type": "tool_execution_end", "toolName": "powershell", "isError": False})
    emit({"type": "message_end", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
        "stopReason": "toolUse", "content": [],
        "usage": {"input": 100, "output": 20, "cacheRead": 10, "cacheWrite": 0, "totalTokens": 120, "cost": {"total": 0.001}},
    }})
    reply = ("RESUMED:" if session_arg else "DONE:") + prompt.strip() + ("X" * 50)
    emit({"type": "message_end", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
        "stopReason": "stop", "content": [{"type": "text", "text": reply}],
        "usage": {"input": 200, "output": 30, "cacheRead": 20, "cacheWrite": 0, "totalTokens": 230, "cost": {"total": 0.002}},
    }})
    emit({"type": "agent_settled"})
elif mode == "echo_args":
    emit({"type": "message_end", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
        "stopReason": "stop", "content": [{"type": "text", "text": json.dumps({"args": args, "prompt": prompt.strip()})}],
    }})
    emit({"type": "agent_settled"})
elif mode == "json_error_exit0":
    emit({"type": "message_end", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
        "stopReason": "error", "errorMessage": "Upstream 500 failure", "content": [],
    }})
    emit({"type": "agent_settled"})
elif mode == "non_retryable":
    err_msg = os.environ.get("FAKE_PI_ERROR", "429 insufficient_quota: You exceeded your current quota")
    emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 60000,
          "errorMessage": err_msg})
    time.sleep(30)
elif mode == "retry_recovered":
    emit({"type": "message_end", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
        "stopReason": "error", "errorMessage": "429 rate_limit_exceeded", "content": [],
    }})
    emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 50,
          "errorMessage": "429 rate_limit_exceeded"})
    emit({"type": "auto_retry_end", "success": True, "attempt": 1})
    emit({"type": "message_end", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
        "stopReason": "stop", "content": [{"type": "text", "text": "Recovered OK"}],
    }})
    emit({"type": "agent_settled"})
elif mode == "hang_with_child":
    emit({"type": "message_start", "message": {
        "role": "assistant", "provider": "mock-provider", "model": "mock-model",
    }})
    pid_file = pathlib.Path(os.environ["CHILD_PID_FILE"])
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pid_file.write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
"""


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def load_runner_module():
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("pi_run_mod", RUNNER)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = prev


class PiRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pi-run-test-"))
        self.fake_pi = self.tmp / "fake_pi.py"
        self.fake_pi.write_text(FAKE_PI_CODE, encoding="utf-8")
        self.cwd = self.tmp / "work"
        self.cwd.mkdir()

    def run_cli(
        self,
        extra_args: list[str],
        env_patch: dict[str, str] | None = None,
        stdin_text: str | None = None,
    ) -> tuple[int, dict]:
        env = dict(os.environ)
        env.pop("PI_WORKER", None)
        env.pop("CODEX_PI_WORKER", None)
        env.pop("PI_WORKER_ERROR_PATTERNS", None)
        env.pop("PI_WORKER_RUNS_DIR", None)
        if env_patch:
            env.update(env_patch)
        cmd = [
            sys.executable, "-X", "utf8", str(RUNNER),
            "--cwd", str(self.cwd),
            "--pi-cmd", sys.executable, str(self.fake_pi),
            *extra_args,
        ]
        res = subprocess.run(
            cmd, input=stdin_text, capture_output=True, text=True, encoding="utf-8", env=env, timeout=20,
        )
        return res.returncode, json.loads(res.stdout)

    def test_ok_and_resume_and_truncation(self) -> None:
        out1 = self.tmp / "run1"
        code, data = self.run_cli(["--prompt", "hello", "--out-dir", str(out1), "--summary-chars", "20"])
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["tool_calls"], 4)
        self.assertEqual(data["touched_files"], ["src/app.py"])
        self.assertEqual(data["commands_run"], ["pytest -q"])
        self.assertEqual(data["tokens"]["total"], 350)
        self.assertAlmostEqual(data["cost"], 0.003)
        self.assertTrue(data["summary_truncated"])
        self.assertEqual(len(data["summary"]), 20)
        self.assertTrue(Path(data["report_file"]).read_text(encoding="utf-8").startswith("DONE:hello"))
        self.assertTrue(Path(data["session_file"]).is_file())

        out2 = self.tmp / "run2"
        code2, data2 = self.run_cli([
            "--session", data["session_file"],
            "--prompt", "fixup",
            "--out-dir", str(out2),
        ])
        self.assertEqual(code2, 0)
        self.assertTrue(data2["ok"])
        self.assertEqual(data2["session_id"], data["session_id"])
        self.assertTrue(data2["summary"].startswith("RESUMED:fixup"))

    def test_inherits_pi_default_model_when_unspecified(self) -> None:
        code, data = self.run_cli(["--prompt", "default-model"], {"FAKE_PI_MODE": "echo_args"})
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        echoed_args = json.loads(data["summary"])["args"]
        for flag in ("--provider", "--model", "--thinking", "--tools"):
            self.assertNotIn(flag, echoed_args)

        code_bad, data_bad = self.run_cli(["--provider", "openai", "--prompt", "missing-model"])
        self.assertEqual(code_bad, 2)
        self.assertFalse(data_bad["ok"])

    def test_json_error_with_zero_exit_is_failure(self) -> None:
        code, data = self.run_cli(["--prompt", "fail"], {"FAKE_PI_MODE": "json_error_exit0"})
        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["stop_reason"], "error")
        self.assertIn("Upstream 500", data["error"])

    def test_non_retryable_fast_abort(self) -> None:
        t0 = time.monotonic()
        code, data = self.run_cli(
            ["--prompt", "quota"],
            {"FAKE_PI_MODE": "non_retryable", "FAKE_PI_ERROR": "429 insufficient_quota: exceeded current quota"},
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_kind"], "billing")
        self.assertLess(elapsed, 5.0)

    def test_error_patterns_template_classification(self) -> None:
        mod = load_runner_module()
        cases = [
            ("401 invalid_api_key: Incorrect API key provided", "authentication", True),
            ("429 insufficient_quota: You exceeded your current quota", "billing", True),
            ("400 credit balance is too low", "billing", True),
            ("402 Payment Required: Insufficient credits", "billing", True),
            ("403 PERMISSION_DENIED: API key lacks access", "model_access", True),
            ("AccessDeniedException: You don't have access to the model", "model_access", True),
            ("404 model_not_found: The model does not exist", "model_access", True),
            ("429 error code 1311: subscription lacks model access", "model_access", True),
            ("context_length_exceeded: maximum context length is 128000", "context_length", True),
            ("content_policy_violation: blocked by safety filter", "content_policy", True),
            ("PermissionError: [Errno 13] Permission denied: '/etc/hosts'", "filesystem_permission", False),
            ("429 rate_limit_exceeded: Too Many Requests", "rate_limit", False),
            ("529 overloaded_error: Anthropic API overloaded", "rate_limit", False),
            ("429 RESOURCE_EXHAUSTED: retry later", "rate_limit", False),
            ("fetch failed: ECONNRESET socket hang up", "network", False),
            ("line 1311 syntax error in script", "worker_error", False),
        ]
        for msg, expected_kind, expected_abort in cases:
            with self.subTest(msg=msg):
                kind, abort = mod.match_error(msg)
                self.assertEqual(kind, expected_kind)
                self.assertEqual(abort, expected_abort)

    def test_custom_error_patterns_env_override(self) -> None:
        custom = self.tmp / "custom_errors.json"
        custom.write_text(
            json.dumps({"rules": [{"kind": "custom_block", "abort_retry": True, "patterns": ["MY_CUSTOM_ERR"]}]}),
            encoding="utf-8",
        )
        t0 = time.monotonic()
        code, data = self.run_cli(
            ["--prompt", "custom"],
            {
                "FAKE_PI_MODE": "non_retryable",
                "FAKE_PI_ERROR": "Upstream MY_CUSTOM_ERR happened",
                "PI_WORKER_ERROR_PATTERNS": str(custom),
            },
        )
        self.assertEqual(code, 1)
        self.assertEqual(data["error_kind"], "custom_block")
        self.assertLess(time.monotonic() - t0, 5.0)

        # Invalid or missing override file fails fast instead of silently disabling rules
        bad_json = self.tmp / "bad_errors.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        for bad_path in (bad_json, self.tmp / "missing_errors.json"):
            code_bad, data_bad = self.run_cli(
                ["--prompt", "custom"],
                {"PI_WORKER_ERROR_PATTERNS": str(bad_path)},
            )
            self.assertEqual(code_bad, 2)
            self.assertFalse(data_bad["ok"])

    def test_retry_recovered_is_ok(self) -> None:
        code, data = self.run_cli(["--prompt", "transient"], {"FAKE_PI_MODE": "retry_recovered"})
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary"], "Recovered OK")

    def test_timeout_kills_descendant_tree(self) -> None:
        pid_file = self.tmp / "child.pid"
        code, data = self.run_cli(
            ["--prompt", "hang", "--timeout", "1.2", "--idle-timeout", "10"],
            {"FAKE_PI_MODE": "hang_with_child", "CHILD_PID_FILE": str(pid_file)},
        )
        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_kind"], "timeout")
        self.assertEqual(data["provider"], "mock-provider")
        self.assertEqual(data["model"], "mock-model")
        self.assertTrue(pid_file.is_file())
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.3)
        self.assertFalse(pid_alive(child_pid), f"Descendant process {child_pid} survived timeout cleanup")

    def test_recursion_and_self_skill_blocked(self) -> None:
        for var in ("PI_WORKER", "CODEX_PI_WORKER"):
            code, data = self.run_cli(["--prompt", "nested"], {var: "1"})
            self.assertEqual(code, 2)
            self.assertFalse(data["ok"])
        code, data = self.run_cli(["--prompt", "self-skill", "--skill", str(SKILL_ROOT)])
        self.assertEqual(code, 2)
        self.assertFalse(data["ok"])

    def test_invalid_session_rejected(self) -> None:
        bad = self.tmp / "bad.jsonl"
        bad.write_text("", encoding="utf-8")
        code, data = self.run_cli(["--session", str(bad), "--prompt", "hi"])
        self.assertEqual(code, 2)
        self.assertFalse(data["ok"])

    def test_read_only_mode_stdin_prompt_and_attach(self) -> None:
        img = self.tmp / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        code, data = self.run_cli(
            ["--mode", "read-only", "--prompt", "-", "--attach", str(img)],
            env_patch={"FAKE_PI_MODE": "echo_args"},
            stdin_text="inspect this screenshot\n",
        )
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        echoed = json.loads(data["summary"])
        self.assertEqual(echoed["prompt"], "inspect this screenshot")
        self.assertIn("--tools", echoed["args"])
        idx = echoed["args"].index("--tools")
        self.assertEqual(echoed["args"][idx + 1], "read,grep,find,ls")
        self.assertIn("@" + str(img.resolve()), echoed["args"])

        # Reject --mode read-only combined with --tools
        code_bad, data_bad = self.run_cli(["--mode", "read-only", "--tools", "read", "--prompt", "x"])
        self.assertEqual(code_bad, 2)
        self.assertFalse(data_bad["ok"])

        # Reject directory passed to --attach
        code_dir, data_dir = self.run_cli(["--attach", str(self.cwd), "--prompt", "x"])
        self.assertEqual(code_dir, 2)
        self.assertFalse(data_dir["ok"])

    def test_runs_dir_env_and_validation(self) -> None:
        runs_root = (self.tmp / "saved-runs").resolve()
        code1, data1 = self.run_cli(["--prompt", "first"], {"PI_WORKER_RUNS_DIR": str(runs_root)})
        code2, data2 = self.run_cli(["--prompt", "second"], {"PI_WORKER_RUNS_DIR": str(runs_root)})
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        dir1, dir2 = Path(data1["out_dir"]).resolve(), Path(data2["out_dir"]).resolve()
        self.assertEqual(dir1.parent, runs_root)
        self.assertEqual(dir2.parent, runs_root)
        self.assertNotEqual(dir1, dir2)

        # Explicit --out-dir overrides PI_WORKER_RUNS_DIR
        explicit = (self.tmp / "explicit-out").resolve()
        code3, data3 = self.run_cli(
            ["--prompt", "override", "--out-dir", str(explicit)],
            {"PI_WORKER_RUNS_DIR": str(runs_root)},
        )
        self.assertEqual(code3, 0)
        self.assertEqual(Path(data3["out_dir"]).resolve(), explicit)

        # Relative path or skill root rejected
        for bad in ("relative/runs", str(SKILL_ROOT)):
            code_bad, data_bad = self.run_cli(["--prompt", "bad"], {"PI_WORKER_RUNS_DIR": bad})
            self.assertEqual(code_bad, 2)
            self.assertFalse(data_bad["ok"])


if __name__ == "__main__":
    unittest.main()
