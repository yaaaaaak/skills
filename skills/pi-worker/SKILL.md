---
name: pi-worker
description: Delegate a bounded implementation or investigation subtask to Pi, keep execution noise out of the main context, and independently review the result.
disable-model-invocation: true
---

# Pi Worker

Delegate a bounded subtask to Pi via `scripts/pi_run.py`. You act as orchestrator and reviewer: you own requirements, task boundaries, concurrency coordination, and final verification; Pi handles local exploration, edits, and approved checks in an isolated context.

## Guardrails

- Stop immediately if `PI_WORKER=1` or `CODEX_PI_WORKER=1` is set in the environment (no recursive delegation).
- Never treat `ok: true` or Pi's self-report as final acceptance; inspect actual diffs and verification evidence yourself.
- On failure, timeout, or user interruption, inspect workspace changes (`git status` / `git diff`) first, then resume with `--session <session_file>` rather than starting a fresh session over partial side effects.

## Dispatch

Locate `pi_run.py` beside this skill (`scripts/pi_run.py`). Default model, provider, thinking, and tools inherit from `~/.pi/agent/settings.json`; pass `--model` (optionally with `--provider`), `--thinking`, or `--tools` only when overriding for this run.

Keep prompts concise: state the goal, non-goals, allowed write paths, entry file paths, and which checks (writing tests, running tests, build) are authorized. Point to large specs or logs by absolute path instead of inlining them.

```powershell
# New subtask (--prompt for short text, --prompt - for stdin, or --task-file)
python -X utf8 "<skill-dir>/scripts/pi_run.py" --cwd "<abs-cwd>" --task-file "<task.md>"

# Read-only investigation / review (locks tools to read,grep,find,ls)
python -X utf8 "<skill-dir>/scripts/pi_run.py" --cwd "<abs-cwd>" --mode read-only --prompt "<question>"

# Follow-up / fixup on the exact previous session (send delta feedback only)
python -X utf8 "<skill-dir>/scripts/pi_run.py" --cwd "<abs-cwd>" --session "<session.jsonl>" --prompt "<failure evidence and fix request>"
```

Useful optional flags: `--attach <abs-file>` (repeatable; passes `@file` for screenshots/reference files), `--timeout <sec>` (default `900`), `--idle-timeout <sec>` (default `240`), `--skill <abs-path>` (repeatable; never pass `pi-worker`), `--trust-project` (default `--no-approve`), `--keep-mcp` (default disables MCP on Pi 1.x+), `--out-dir <dir>` (omit by default so runs use `PI_WORKER_RUNS_DIR` or a unique temp dir; pass only when a specific path is requested).

## Concurrency

Multiple `pi_run.py` runs can execute in parallel with no shared state. When running concurrent write tasks, assign disjoint write paths or separate git worktrees, and never resume the same `--session` file concurrently.

## Review and Iteration

`pi_run.py` writes full traces to `<out-dir>/events.jsonl` and `<out-dir>/report.md`, and prints a compact JSON summary to stdout (`ok`, `session_file`, `stop_reason`, `touched_files`, `commands_run`, `tool_calls`, `tokens`, `cost`, `summary`, `error`). Workers open their report with `DONE`, `DONE_WITH_CONCERNS`, or `BLOCKED`.

1. **Spec & scope gate first**: check `ok`, `stop_reason`, the worker status line, `touched_files` (for scope creep), and `commands_run` (confirm authorized checks actually ran). Read `report_file` or targeted `events_file` lines only if details are missing.
2. **Code quality gate second**: inspect the actual `git diff` for touched files and run the narrowest authorized verification yourself if needed.
3. **Targeted iteration**: for fixes, pass only the new failure evidence and expected behavior via `--session <session_file>`. If two consecutive fixup rounds make no progress on the same defect, take over directly or re-scope.
