#!/usr/bin/env python3
"""Lightweight cross-platform runner for delegating bounded subtasks to Pi CLI."""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

SCRIPT = Path(__file__).resolve()
SKILL_ROOT = SCRIPT.parent.parent
DEFAULT_ERROR_PATTERNS = SCRIPT.with_name("error_patterns.json")
GUARD_VARS = ("PI_WORKER", "CODEX_PI_WORKER")
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
DEFAULT_TIMEOUT = 900.0
DEFAULT_IDLE_TIMEOUT = 240.0
DEFAULT_SUMMARY_CHARS = 1200

READ_ONLY_TOOLS = "read,grep,find,ls"
MAX_COMMANDS_SUMMARY = 10

WORKER_GUARD_TEXT = (
    "You are a delegated Pi worker. Stay strictly within the assigned scope, "
    "working directory, and authorized checks. Do not delegate to other agents "
    "or modify outer task plans. Start your final report with the exact uppercase "
    "token DONE, DONE_WITH_CONCERNS, or BLOCKED on line 1 (keep the token in English). "
    "Then briefly list changed files, commands run and results, failures/unverified items, "
    "and blockers. Write verbose logs to local files and reference their paths instead of pasting them.\n"
)

READ_ONLY_GUARD_TEXT = (
    "Read-only mode: inspect and report only; do not modify files or make state changes.\n"
)

_ERROR_RULES_CACHE: list[tuple[str, bool, re.Pattern[str]]] | None = None


def load_error_rules() -> list[tuple[str, bool, re.Pattern[str]]]:
    global _ERROR_RULES_CACHE
    if _ERROR_RULES_CACHE is not None:
        return _ERROR_RULES_CACHE
    raw_path = os.environ.get("PI_WORKER_ERROR_PATTERNS")
    path = abs_path(raw_path, must_exist=True) if raw_path else DEFAULT_ERROR_PATTERNS
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    compiled: list[tuple[str, bool, re.Pattern[str]]] = []
    for entry in data.get("rules", []):
        kind = str(entry["kind"])
        abort_retry = bool(entry.get("abort_retry", False))
        patterns = [p for p in entry.get("patterns", []) if isinstance(p, str) and p]
        if patterns:
            compiled.append((kind, abort_retry, re.compile("|".join(f"(?:{p})" for p in patterns), re.I)))
    _ERROR_RULES_CACHE = compiled
    return compiled


def match_error(message: str, default: str = "worker_error") -> tuple[str, bool]:
    text = str(message)
    try:
        rules = load_error_rules()
    except (OSError, ValueError, KeyError, re.error):
        return default, False
    for kind, abort_retry, pattern in rules:
        if pattern.search(text):
            return kind, abort_retry
    return default, False


def classify_error(message: str, default: str = "worker_error") -> str:
    return match_error(message, default)[0]


def emit(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False), flush=True)


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def abs_path(raw: str, must_exist: bool = False) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError(f"Absolute path required: {raw}")
    resolved = path.resolve()
    if must_exist and not resolved.exists():
        raise ValueError(f"Path does not exist: {resolved}")
    return resolved


def check_positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return float(value)


def resolve_pi_cmd(override: list[str] | None = None) -> list[str]:
    if override:
        return list(override)
    if os.name == "nt":
        for name in ("pi.cmd", "pi.exe", "pi"):
            found = shutil.which(name)
            if not found:
                continue
            found_path = Path(found)
            launcher = found_path.parent / "pi-launcher.js"
            node = shutil.which("node")
            if launcher.is_file() and node:
                return [node, str(launcher)]
            if found_path.suffix.lower() in {".cmd", ".bat"}:
                comspec = os.environ.get("COMSPEC", "cmd.exe")
                return [comspec, "/d", "/c", str(found_path)]
            if found_path.suffix.lower() != ".ps1":
                return [str(found_path)]
        raise ValueError("Pi CLI not found on PATH; install pi or pass --pi-cmd")
    found = shutil.which("pi")
    if not found:
        raise ValueError("Pi CLI not found on PATH; install pi or pass --pi-cmd")
    return [found]


def validate_session_file(session_path: Path) -> dict:
    if not session_path.is_file():
        raise ValueError(f"Session file does not exist: {session_path}")
    with session_path.open("r", encoding="utf-8-sig") as fh:
        first_line = fh.readline(1024 * 1024)
    try:
        header = json.loads(first_line)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid or empty session header: {session_path}") from None
    if not isinstance(header, dict) or header.get("type") != "session" or not header.get("id"):
        raise ValueError(f"Not a valid Pi session file: {session_path}")
    return header


def content_text(content: object) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text")


class WindowsJob:
    """Bind child process tree to a kernel Job Object with KILL_ON_JOB_CLOSE."""

    def __init__(self, proc: subprocess.Popen) -> None:
        class Limits(ctypes.Structure):
            _fields_ = [
                ("user_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                ("flags", ctypes.c_ulong), ("min_ws", ctypes.c_size_t),
                ("max_ws", ctypes.c_size_t), ("process_limit", ctypes.c_ulong),
                ("affinity", ctypes.c_size_t), ("priority", ctypes.c_ulong),
                ("scheduling", ctypes.c_ulong),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [
                ("basic", Limits), ("io", ctypes.c_ulonglong * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t),
            ]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        sigs = {
            "CreateJobObjectW": ([ctypes.c_void_p, ctypes.c_wchar_p], ctypes.c_void_p),
            "SetInformationJobObject": ([ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong], ctypes.c_int),
            "AssignProcessToJobObject": ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
            "TerminateJobObject": ([ctypes.c_void_p, ctypes.c_uint], ctypes.c_int),
            "CloseHandle": ([ctypes.c_void_p], ctypes.c_int),
        }
        for name, (argtypes, restype) in sigs.items():
            fn = getattr(self.kernel, name)
            fn.argtypes, fn.restype = argtypes, restype
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = Extended()
            info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not self.kernel.AssignProcessToJobObject(self.handle, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            self.close()
            raise

    def terminate(self) -> None:
        if self.handle:
            self.kernel.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def pi_supports_no_mcp(pi_cmd: list[str], is_custom: bool) -> bool:
    if is_custom:
        return True
    try:
        kwargs: dict = {"capture_output": True, "text": True, "encoding": "utf-8", "timeout": 5}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        res = subprocess.run([*pi_cmd, "--version"], **kwargs)
        if res.returncode != 0:
            return False
        match = re.search(r"\b(\d+)\.\d+", res.stdout)
        return bool(match and int(match.group(1)) >= 1)
    except (OSError, subprocess.SubprocessError):
        return False


def _posix_preexec(parent_pid: int):
    def _setup() -> None:
        os.setsid()
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
                if os.getppid() != parent_pid:
                    os._exit(1)
            except OSError:
                pass
    return _setup


def terminate_tree(proc: subprocess.Popen | None, job: WindowsJob | None) -> None:
    if proc is None:
        return
    if job is not None:
        try:
            job.terminate()
        except OSError:
            pass
    if os.name == "nt":
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError):
                proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def find_session_file(sessions_dir: Path, session_id: str | None) -> str | None:
    if not sessions_dir.is_dir():
        return None
    files = sorted(sessions_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if session_id:
        for f in files:
            if session_id in f.name:
                return str(f.resolve())
    return str(files[0].resolve()) if files else None


def format_touched_path(raw: str, cwd: Path) -> str:
    try:
        p = Path(raw)
        if not p.is_absolute():
            p = (cwd / p).resolve()
        else:
            p = p.resolve()
        if p.is_relative_to(cwd):
            return p.relative_to(cwd).as_posix()
        return str(p)
    except (OSError, ValueError):
        return raw


def compact_command(raw: str) -> str:
    one_line = " ".join(raw.split())
    return one_line[:120] + ("..." if len(one_line) > 120 else "")


def run_worker(args: argparse.Namespace) -> tuple[dict, int]:
    for var in GUARD_VARS:
        if os.environ.get(var) == "1":
            raise ValueError("Recursive Pi worker delegation is disabled")

    cwd = abs_path(args.cwd, must_exist=True)
    if not cwd.is_dir():
        raise ValueError(f"cwd must be a directory: {cwd}")

    timeout = check_positive(args.timeout, "timeout")
    idle_timeout = check_positive(args.idle_timeout, "idle-timeout")
    if args.summary_chars < 1:
        raise ValueError("summary-chars must be a positive integer")

    if args.mode == "read-only" and args.tools:
        raise ValueError("Cannot combine --mode read-only with --tools; omit --tools or use --mode edit")
    if args.provider and not args.model:
        raise ValueError("--provider requires --model (omit both to inherit Pi's default model)")
    load_error_rules()

    if args.task_file:
        prompt_text = abs_path(args.task_file, must_exist=True).read_text(encoding="utf-8-sig")
    elif args.prompt == "-":
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        prompt_text = sys.stdin.read()
    else:
        prompt_text = args.prompt
    if not prompt_text or not prompt_text.strip():
        raise ValueError("Prompt/task text is empty")

    attachments: list[Path] = []
    for raw_attach in args.attach:
        attach_path = abs_path(raw_attach, must_exist=True)
        if not attach_path.is_file():
            raise ValueError(f"Attachment must be a file: {attach_path}")
        attachments.append(attach_path)

    session_file: Path | None = None
    session_id: str | None = None
    if args.session:
        session_file = abs_path(args.session, must_exist=True)
        header = validate_session_file(session_file)
        session_id = header.get("id")

    for raw_skill in args.skill:
        skill_path = abs_path(raw_skill, must_exist=True)
        if skill_path == SKILL_ROOT or skill_path.is_relative_to(SKILL_ROOT):
            raise ValueError("Cannot pass pi-worker itself via --skill")

    if args.out_dir:
        out_dir = abs_path(args.out_dir)
        if out_dir == SKILL_ROOT or out_dir.is_relative_to(SKILL_ROOT):
            raise ValueError("out-dir must not be inside the installed pi-worker skill")
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        raw_runs_dir = os.environ.get("PI_WORKER_RUNS_DIR", "").strip()
        if raw_runs_dir:
            runs_root = abs_path(raw_runs_dir)
            if runs_root == SKILL_ROOT or runs_root.is_relative_to(SKILL_ROOT):
                raise ValueError("PI_WORKER_RUNS_DIR must not be inside the installed pi-worker skill")
            runs_root.mkdir(parents=True, exist_ok=True)
            prefix = time.strftime("%Y%m%d-%H%M%S-")
            out_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(runs_root))).resolve()
        else:
            out_dir = Path(tempfile.mkdtemp(prefix="pi-worker-")).resolve()

    sessions_dir = out_dir / "sessions"
    guard_file = out_dir / "worker-guard.txt"
    guard_text = WORKER_GUARD_TEXT + (READ_ONLY_GUARD_TEXT if args.mode == "read-only" else "")
    guard_file.write_text(guard_text, encoding="utf-8")

    pi_cmd = resolve_pi_cmd(args.pi_cmd)
    cmd = [
        *pi_cmd,
        "-p",
        "--mode", "json",
        "--no-skills",
        "--no-extensions",
        "--no-prompt-templates",
        "--no-themes",
        "--offline",
        "--approve" if args.trust_project else "--no-approve",
        "--append-system-prompt", str(guard_file),
    ]
    if not args.keep_mcp and pi_supports_no_mcp(pi_cmd, bool(args.pi_cmd)):
        cmd.append("--no-mcp")
    if args.provider:
        cmd += ["--provider", args.provider]
    if args.model:
        cmd += ["--model", args.model]
    if args.thinking:
        cmd += ["--thinking", args.thinking]
    effective_tools = READ_ONLY_TOOLS if args.mode == "read-only" else args.tools
    if effective_tools:
        cmd += ["--tools", effective_tools]
    for raw_skill in args.skill:
        cmd += ["--skill", str(abs_path(raw_skill, must_exist=True))]
    if session_file:
        cmd += ["--session", str(session_file)]
    else:
        sessions_dir.mkdir(exist_ok=True)
        cmd += ["--session-dir", str(sessions_dir)]
    for attach_path in attachments:
        cmd.append("@" + str(attach_path))

    env = dict(os.environ)
    for var in GUARD_VARS:
        env[var] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")

    events_path = out_dir / "events.jsonl"
    stderr_path = out_dir / "stderr.log"
    meta_path = out_dir / "meta.json"
    report_path = out_dir / "report.md"
    result_path = out_dir / "result.json"

    popen_kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        popen_kwargs["preexec_fn"] = _posix_preexec(os.getpid())

    started = time.monotonic()
    proc = subprocess.Popen(cmd, **popen_kwargs)
    job: WindowsJob | None = None
    if os.name == "nt":
        try:
            job = WindowsJob(proc)
        except OSError:
            job = None

    def save_meta() -> str | None:
        resolved_session = str(session_file) if session_file else find_session_file(sessions_dir, session_id)
        write_json(meta_path, {
            "pid": proc.pid,
            "cwd": str(cwd),
            "out_dir": str(out_dir),
            "session_id": session_id,
            "session_file": resolved_session,
            "started_at": time.time(),
        })
        return resolved_session

    tracked_session_file = save_meta()

    incoming: queue.Queue[dict] = queue.Queue()
    stderr_chunks: list[str] = []

    def feed_stdin() -> None:
        try:
            assert proc.stdin is not None
            payload_text = prompt_text if prompt_text.endswith("\n") else prompt_text + "\n"
            proc.stdin.write(payload_text.encode("utf-8"))
            proc.stdin.flush()
            proc.stdin.close()
        except OSError:
            pass

    def read_stdout() -> None:
        try:
            assert proc.stdout is not None
            with events_path.open("w", encoding="utf-8", newline="\n") as ev_fh:
                for raw in iter(proc.stdout.readline, b""):
                    text = raw.decode("utf-8", errors="replace")
                    ev_fh.write(text)
                    ev_fh.flush()
                    stripped = text.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                        if isinstance(obj, dict):
                            incoming.put(obj)
                    except ValueError:
                        incoming.put({"type": "_non_json", "line": stripped[:500]})
        finally:
            incoming.put({"type": "_eof"})

    def read_stderr() -> None:
        assert proc.stderr is not None
        with stderr_path.open("wb") as err_fh:
            for raw in iter(proc.stderr.readline, b""):
                err_fh.write(raw)
                err_fh.flush()
                stderr_chunks.append(raw.decode("utf-8", errors="replace"))
                if sum(len(c) for c in stderr_chunks) > 8000:
                    joined = "".join(stderr_chunks)[-4000:]
                    stderr_chunks[:] = [joined]

    threads = [
        threading.Thread(target=feed_stdin, daemon=True),
        threading.Thread(target=read_stdout, daemon=True),
        threading.Thread(target=read_stderr, daemon=True),
    ]
    for t in threads:
        t.start()

    interrupted = False

    def handle_signal(_signum, _frame) -> None:
        nonlocal interrupted
        interrupted = True
        terminate_tree(proc, job)

    prev_sigterm = signal.signal(signal.SIGTERM, handle_signal) if hasattr(signal, "SIGTERM") else None
    prev_sigint = signal.signal(signal.SIGINT, handle_signal)

    provider = args.provider
    model = args.model
    stop_reason: str | None = None
    summary = ""
    worker_error: str | None = None
    error_kind: str | None = None
    tool_calls = 0
    tool_errors = 0
    last_tool_error: str | None = None
    touched_files: list[str] = []
    touched_seen: set[str] = set()
    commands_run: list[str] = []
    commands_total = 0
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0}
    has_usage = False
    cost_total = 0.0
    has_cost = False
    last_activity = time.monotonic()

    try:
        while True:
            if interrupted:
                worker_error = "Interrupted by signal"
                error_kind = "interrupted"
                break
            now = time.monotonic()
            if now - started > timeout:
                worker_error = f"Run exceeded timeout ({timeout}s)"
                error_kind = "timeout"
                terminate_tree(proc, job)
                break
            if now - last_activity > idle_timeout:
                worker_error = f"No events received within idle timeout ({idle_timeout}s)"
                error_kind = "idle_timeout"
                terminate_tree(proc, job)
                break
            try:
                ev = incoming.get(timeout=0.5)
            except queue.Empty:
                continue

            kind = ev.get("type")
            if kind == "_eof":
                break
            last_activity = time.monotonic()

            if kind == "session":
                session_id = ev.get("id") or session_id
                tracked_session_file = save_meta()
            elif kind == "auto_retry_start":
                retry_err = str(ev.get("errorMessage") or "")
                matched_kind, abort_retry = match_error(retry_err)
                if abort_retry:
                    worker_error = f"Aborted non-retryable error during retry: {retry_err}"
                    error_kind = matched_kind
                    terminate_tree(proc, job)
                    break
            elif kind == "extension_ui_request" and ev.get("method") in {"select", "confirm", "input", "editor"}:
                worker_error = f"Pi requested interactive UI input ({ev.get('method')}); aborted"
                error_kind = "needs_input"
                terminate_tree(proc, job)
                break
            elif kind == "tool_execution_start":
                tool_calls += 1
                tool_name = str(ev.get("toolName") or "").lower()
                tool_args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
                if tool_name in {"edit", "write"}:
                    raw_target = tool_args.get("path") or tool_args.get("file_path")
                    if isinstance(raw_target, str) and raw_target.strip():
                        formatted = format_touched_path(raw_target.strip(), cwd)
                        if formatted not in touched_seen:
                            touched_seen.add(formatted)
                            touched_files.append(formatted)
                elif tool_name in {"bash", "powershell"}:
                    raw_cmd = tool_args.get("command")
                    if isinstance(raw_cmd, str) and raw_cmd.strip():
                        commands_total += 1
                        if len(commands_run) < MAX_COMMANDS_SUMMARY:
                            commands_run.append(compact_command(raw_cmd))
            elif kind == "tool_execution_end" and ev.get("isError"):
                tool_errors += 1
                last_tool_error = content_text(ev.get("result", {}).get("content"))[:400]
            elif kind == "message_start":
                msg = ev.get("message") or {}
                if msg.get("role") == "assistant":
                    provider = msg.get("provider") or provider
                    model = msg.get("model") or model
            elif kind == "message_end":
                if not tracked_session_file:
                    tracked_session_file = save_meta()
                msg = ev.get("message") or {}
                if msg.get("role") == "assistant":
                    provider = msg.get("provider") or provider
                    model = msg.get("model") or model
                    stop_reason = msg.get("stopReason") or stop_reason
                    text = content_text(msg.get("content"))
                    if text:
                        summary = text
                    if stop_reason in {"error", "aborted", "length"}:
                        worker_error = msg.get("errorMessage") or f"Assistant stopped with stopReason={stop_reason}"
                    elif stop_reason in {"stop", "toolUse"}:
                        worker_error = None
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        has_usage = True
                        tokens["input"] += int(usage.get("input") or 0)
                        tokens["output"] += int(usage.get("output") or 0)
                        tokens["cache_read"] += int(usage.get("cacheRead") or 0)
                        tokens["cache_write"] += int(usage.get("cacheWrite") or 0)
                        tokens["total"] += int(usage.get("totalTokens") or usage.get("total") or 0)
                        cost = usage.get("cost")
                        if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)):
                            has_cost = True
                            cost_total += float(cost["total"])
    finally:
        if proc.poll() is None:
            terminate_tree(proc, job)
        for t in threads:
            t.join(timeout=2)
        if job is not None:
            job.close()
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)

    exit_code = proc.returncode
    stderr_tail = "".join(stderr_chunks)[-1500:].strip()
    resolved_session_file = str(session_file) if session_file else find_session_file(sessions_dir, session_id)

    if worker_error is None:
        if exit_code != 0:
            worker_error = stderr_tail or f"Pi exited with code {exit_code}"
        elif stop_reason != "stop":
            worker_error = stderr_tail or f"Assistant did not finish cleanly (stop_reason={stop_reason})"

    ok = worker_error is None
    report_path.write_text(summary, encoding="utf-8")

    payload: dict = {
        "ok": ok,
        "session_id": session_id,
        "session_file": resolved_session_file,
        "out_dir": str(out_dir),
        "provider": provider,
        "model": model,
        "stop_reason": stop_reason,
        "exit_code": exit_code,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "touched_files": touched_files,
        "commands_run": commands_run,
        "tokens": tokens if has_usage else None,
        "cost": round(cost_total, 6) if has_cost else None,
        "summary": summary[:args.summary_chars],
        "summary_chars": len(summary),
        "summary_truncated": len(summary) > args.summary_chars,
        "report_file": str(report_path),
        "events_file": str(events_path),
        "stderr_file": str(stderr_path),
    }
    if commands_total > len(commands_run):
        payload["commands_truncated"] = True
    if last_tool_error:
        payload["last_tool_error"] = last_tool_error
    if not ok:
        payload["error"] = str(worker_error)[:600]
        payload["error_kind"] = error_kind or classify_error(str(worker_error))
        if stderr_tail:
            payload["stderr_tail"] = stderr_tail[:400]

    write_json(result_path, payload)
    save_meta()
    return payload, (0 if ok else 1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", required=True, help="Absolute working directory for Pi")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--task-file", help="Absolute path to UTF-8 task/feedback file")
    source.add_argument("--prompt", help="Inline prompt/feedback text, or '-' to read from stdin")
    parser.add_argument("--session", help="Absolute path to existing session.jsonl to resume")
    parser.add_argument("--out-dir",
                        help="Absolute directory for artifacts (default: unique subdir under PI_WORKER_RUNS_DIR or system temp dir)")
    parser.add_argument("--mode", choices=("edit", "read-only"), default="edit",
                        help="Tool preset: 'edit' inherits Pi settings; 'read-only' restricts to read/grep/find/ls")
    parser.add_argument("--attach", action="append", default=[],
                        help="Absolute path to image or file to attach via Pi @file (repeatable)")
    parser.add_argument("--provider", help="Override Pi provider")
    parser.add_argument("--model", help="Override Pi model ID")
    parser.add_argument("--thinking", choices=THINKING_LEVELS, help="Override thinking level")
    parser.add_argument("--tools", help="Override comma-separated Pi tool allowlist")
    parser.add_argument("--skill", action="append", default=[], help="Extra skill path to load (repeatable)")
    parser.add_argument("--trust-project", action="store_true", help="Pass --approve instead of --no-approve")
    parser.add_argument("--keep-mcp", action="store_true", help="Keep MCP enabled (default disables MCP)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"Max run seconds (default {int(DEFAULT_TIMEOUT)})")
    parser.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT, help=f"Idle seconds (default {int(DEFAULT_IDLE_TIMEOUT)})")
    parser.add_argument("--summary-chars", type=int, default=DEFAULT_SUMMARY_CHARS, help=f"Stdout summary preview cap (default {DEFAULT_SUMMARY_CHARS})")
    parser.add_argument("--pi-cmd", nargs="+", help="Override Pi command argv (for custom installs or tests)")
    return parser


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args()
    try:
        payload, code = run_worker(args)
        emit(payload)
        return code
    except (OSError, ValueError, RuntimeError, KeyError, re.error) as exc:
        emit({"ok": False, "error": str(exc), "error_kind": classify_error(str(exc))})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
