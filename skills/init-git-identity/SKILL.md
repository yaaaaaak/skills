---
name: init-git-identity
description: >-
  Initialize repo-local Git author/committer identity from GitHub CLI (gh) or
  explicit input, defaulting to a GitHub noreply email. Use when setting up
  local git user.name/user.email, isolating a repo from global Git identity, or
  configuring anonymous GitHub commit emails.
---

# Init Git Identity

Configure repo-local `user.name` and `user.email` in `.git/config` so commits
use the intended account without modifying global Git settings.

## Steps

### 1. Inspect repository and current config

Run read-only checks before making changes:

- Confirm the target directory is a Git working tree (`git rev-parse --is-inside-work-tree`). If not, ask whether to run `git init` or switch directories.
- Inspect existing local config (`git config --local --list`), remotes (`git remote -v`), and whether commits already exist (`git log -n 1 --format="%H %an <%ae>"`).
- Note any global `user.name` / `user.email` or `GIT_AUTHOR_*` / `GIT_COMMITTER_*` environment variables that could mask or clash with local config.

### 2. Resolve target identity

Choose the identity source based on the user's request and repository remote:

- **GitHub CLI (`gh`) source** (default when the remote is on GitHub or the user references `gh` login):
  1. Check `gh auth status` to verify the active account and target host. If `gh` is missing or unauthenticated, ask the user to log in or provide `name` and `email` explicitly.
  2. Query the active user profile: `gh api user --jq '{id, login, name, email}'` (pass `--hostname <host>` for non-`github.com` GitHub Enterprise hosts).
  3. Pick `user.name`: use the user's explicit value if provided; otherwise use `name` when non-empty, falling back to `login`.
  4. Pick `user.email`:
     - **Anonymous / noreply (default)**: `<id>+<login>@users.noreply.github.com` on `github.com`. For custom enterprise hosts, confirm the instance's noreply domain with the user before writing.
     - **Explicit / public email**: only when requested, use the user-provided email or non-null `email` from `gh api user`; ask the user if unavailable rather than falling back to global config.
- **Non-GitHub or manual source**: ask the user for `user.name` and `user.email` before writing.

### 3. Write repo-local config

Set identity strictly at `--local` scope so global Git config stays untouched:

```bash
git config --local user.name "<name>"
git config --local user.email "<email>"
```

- Check exit codes on every write. On Windows, back-to-back writes to `.git/config` can hit transient `Permission denied` lock errors; if a write fails, retry it and verify it succeeded.

### 4. Check remote and credential alignment (read-only)

When a remote is configured, verify there are no obvious account mismatches:

- Compare the remote owner/host with the resolved `gh` account and flag unexpected mismatches.
- To inspect which Git credential username is cached for the remote host without triggering interactive prompts, run `git credential fill` with `GIT_TERMINAL_PROMPT=0` and `GCM_INTERACTIVE=never` and filter output to the `username=` line only. Never print or log `password` or token values.
- Only change `credential.<url>.helper` locally if there is an actual mismatch and the user confirms (for example, delegating that host to `gh auth git-credential`).

### 5. Verify effective identity

The task is complete only when all checks pass:

1. `git config --local --list` contains the exact target `user.name` and `user.email`.
2. Both `git var GIT_AUTHOR_IDENT` and `git var GIT_COMMITTER_IDENT` resolve to `<name> <<email>>` (confirming local config overrides global settings and no environment variable overrides it).
3. Report the applied `user.name`, `user.email`, target `.git/config` scope, and any relevant warnings (such as existing commits already authored with an older identity—keep history untouched unless the user explicitly asks to rewrite it).
