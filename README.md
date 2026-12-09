# Agent Skills

A collection of lightweight, harness-agnostic [Agent Skills](https://agentskills.io) (`SKILL.md`) designed to work across Antigravity, Claude Code, Codex CLI, Cursor, and other compatible coding agents.

## Skills

| Skill | Invocation | Description | Requirements |
| --- | --- | --- | --- |
| [`pi-worker`](skills/pi-worker/SKILL.md) | Explicit only | Delegate bounded implementation or investigation subtasks to [Pi](https://pi.dev) in an isolated context, then independently review the diff and evidence. | Python 3.10+ (stdlib only), `pi` CLI |
| [`init-git-identity`](skills/init-git-identity/SKILL.md) | Explicit only | Initialize repo-local Git `user.name` / `user.email` from `gh` or explicit input, defaulting to a GitHub noreply email without touching global Git config. | `git`, optional `gh` CLI |

## Installation

### Via Skills CLI (recommended)

```bash
# Install all skills from this repository
npx skills add yaaaaaak/skills

# Or install a single skill
npx skills add yaaaaaak/skills --skill pi-worker
```

### Manual installation

Clone the repository and copy the desired folder(s) under `skills/` into your agent's user-level skills directory (for example `~/.agents/skills/` or `~/.claude/skills/`):

```bash
git clone https://github.com/yaaaaaak/skills.git
cp -r skills/skills/pi-worker ~/.agents/skills/
```

## Skill Details & Configuration

### `pi-worker`

A thin, cross-platform wrapper (`scripts/pi_run.py`) around `pi -p --mode json` that keeps exploration noise out of the orchestrator's context window while preserving exact `--session` follow-ups, `touched_files` / `commands_run` summaries, process-tree cleanup on timeout or abort (Windows Job Object / POSIX process groups + Linux `PR_SET_PDEATHSIG`), and vendor-neutral error classification.

- **Explicit invocation**: Configured with `disable-model-invocation: true` in `SKILL.md` and `allow_implicit_invocation: false` in `agents/openai.yaml` so it incurs zero idle context overhead and never auto-triggers on regular coding requests.
- **Model defaults**: Inherits your default provider, model, thinking level, and tools from `~/.pi/agent/settings.json`. Pass `--model` (optionally with `--provider`), `--thinking`, `--mode read-only`, or `--tools` only when overriding for a single run.
- **Optional environment variables**:
  - `PI_WORKER_RUNS_DIR`: Absolute parent directory for run artifacts (`events.jsonl`, `report.md`, `result.json`, `sessions/`). When set, each run creates a unique timestamped subdirectory underneath it (safe for concurrent runs). When unset, runs default to a unique system temporary directory (`--out-dir` always takes precedence).
  - `PI_WORKER_ERROR_PATTERNS`: Absolute path to a custom JSON file overriding [`scripts/error_patterns.json`](skills/pi-worker/scripts/error_patterns.json), which defines ordered error classification and `abort_retry` rules across mainstream LLM providers.

Run unit tests:

```bash
python3 skills/pi-worker/tests/test_pi_run.py -v
```

### `init-git-identity`

Safely configures repository-local Git commit identity (`.git/config`) so personal or project-specific repos stay isolated from global Git settings:

- Resolves `user.name` and `<id>+<login>@users.noreply.github.com` from `gh api user` (or uses explicit input for non-GitHub hosts).
- Performs read-only checks on remote alignment and cached credential usernames without printing secrets.
- Verifies effective identity via `git var GIT_AUTHOR_IDENT` and `git var GIT_COMMITTER_IDENT`.

## Repository Layout

```text
.
├── README.md
├── .gitignore
└── skills/
    ├── init-git-identity/
    │   ├── SKILL.md
    │   └── agents/
    │       └── openai.yaml
    └── pi-worker/
        ├── SKILL.md
        ├── agents/
        │   └── openai.yaml
        ├── scripts/
        │   ├── pi_run.py
        │   └── error_patterns.json
        └── tests/
            └── test_pi_run.py
```
