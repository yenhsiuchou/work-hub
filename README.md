# Work Hub

A local page for my daily work: design projects; the PRs to review, ranked,
and my own PRs with their review state; my issues; the weekly retro; and the
agent setup. It runs as a localhost server and opens as a VS Code tab.

## Setup

Work Hub needs `gh` (signed in), the `claude` CLI on PATH (a native install
at `~/.local/bin/claude`), and Graphviz `dot`. Session titles and states need
the `title-session.py` and `record-session-process` hooks from the agent
config repository.

Copy `config.example.json` to `config.local.json` and fill in the paths. git
ignores `config.local.json`; `settings.py` reads it.

| Key                 | Meaning                                                         |
| ------------------- | --------------------------------------------------------------- |
| `workspace`         | the git checkout whose PRs, sessions, and branches are tracked  |
| `notes_root`        | the folder that holds `projects/`, `retros/`, `reviews/`, and `memory-archive/` |
| `agent_config_root` | the agent config repository (default `<notes_root>/ai-agent-config`) |
| `worktrees_dir`     | project worktrees (default `<workspace>-worktrees`)              |
| `push_env`          | environment variables added to each `git push` the watcher runs |

Copy `profile.example.md` to `profile.md` (git ignores it) to say what counts
as my domain when PRs are ranked. Without it, every PR gets medium domain
fit; editing it makes Claude summarize every PR again.

Environment variables override these defaults:

| Variable | Default |
| -------- | ------- |
| `PR_TRIAGE_MODEL` | `sonnet` (alias for the latest Sonnet), the PR summary model |
| `RETRO_DRAFT_MODEL` | `opus` (alias for the latest Opus), the retro draft model |
| `PROJECTS_ROOT` | `<notes_root>/projects` |
| `RETROS_ROOT` | `<notes_root>/retros` |
| `BUILD_SLOTS` | `2`, builds that may run at once |

Enable the public-content check once per clone. It rejects home paths,
credentials, PR numbers, commit hashes, and the private words in
`~/.agent-config-local/public-content.txt`:

```bash
git config core.hooksPath githooks
```

`scripts/check-public-content.py` is a copy of the one in the agent config
repository; update both together.

## Open

Click **Work Hub** in the VS Code status bar. It starts the server when it is
not running. Set these VS Code settings first:

- `prTriage.toolDir`: this folder.
- `prTriage.reviewWorkspace`: the window where the session buttons work
  (default: `workspace` from `config.local.json`).

Then:

- After changing any `.py` file that `server.py` imports, or `server.py`
  itself: run **Work Hub: Restart Server** from the Command Palette. First
  check that `data/prepare_jobs.json` has no running job; a restart cuts it
  off. `index.html` is read on each request and needs only a page reload.
  The log is `data/server.log`.
- After changing `vscode-extension/extension.js`: rebuild and reinstall it.

  ```bash
  cd vscode-extension
  "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code" \
    --install-extension "$(python3 build_vsix.py)" --force
  ```

- Without VS Code: `python3 server.py`, then open `http://localhost:8765`.

## Tabs

- **Projects.** Tracks design projects from `<notes_root>/projects/*.project.yaml`.
  Each project has a design view (decisions, invariants, courses) and an
  implementation view (the PR board). **Needs you** lists what waits on me
  across projects. `projects.py` is the CLI (`check`, `status`, `sync`,
  `split`, `block`). Its docstring has the YAML syntax; `PROJECT_KEYS` and
  the other `*_KEYS` sets list the allowed keys. `build_slot.py`
  limits how many sessions build at once.
- **PRs.** Lists my own PRs, the PRs to review, and authors' replies to my
  reviews. Claude summarizes each PR in 2-3 lines. `priority_score` in
  `triage.py` ranks them by domain fit, how many open PRs are stacked on
  them, waiting time, size, CI, and draft state. Buttons open review and
  comment-analysis sessions. Press **Refresh** once on a new setup; after
  that, a poller refetches every 3 minutes.
- **Auto-merge** (on an approved PR of mine) hands it to a watcher in the
  server, which updates it from `main`, rebases stacked PRs, and notifies me.
  It runs only while the server runs. After it rebases a branch, a local
  checkout of that branch needs `git fetch` and a reset to the remote branch.
  `python3 auto_merge.py --dry-run <PR URL>` prints what it would do. State:
  `data/auto_merge.json`.
- **Issues.** Lists the issues I opened or am assigned, grouped by the area
  that owns the fix. **Start project** creates an empty project for an issue.
- **Retro.** Runs the weekly retro of my development and agent workflow:
  collect facts, let Claude draft frictions and experiments, choose, apply,
  and close. Each week is a directory under `<notes_root>/retros`. Same steps
  from the command line: `python3 retro.py collect|run|state|close`.
- **Toolkit.** Shows the agent setup: skill usage and call flows, hooks, the
  global rules, and memories. **Review** proposes rules to retire and
  memories to archive or promote; nothing changes until I choose. A retired
  rule is copied to `<notes_root>/rule-archive/<date>.md`, and an archived
  memory moves to `<notes_root>/memory-archive/<date>/`; to undo, add it back
  by hand (for a memory, also its `MEMORY.md` line).

## Files

| File | Holds |
| ---- | ----- |
| `server.py` | the localhost server and its pollers |
| `index.html` | the page |
| `settings.py` | the paths from `config.local.json` |
| `triage.py` | PR fetch, ranking, and summaries |
| `auto_merge.py` | the auto-merge watcher |
| `review_sessions.py` | finds the Claude session of a PR or project |
| `projects.py` | project files, status, and generated pages |
| `build_slot.py` | the machine's build slots |
| `retro.py` | the weekly retro |
| `issues.py` | issue fetch and area classification |
| `toolkit.py`, `rule_review.py`, `memory_review.py` | the Toolkit tab |
| `state_files.py` | atomic reads and writes of the state files |
| `agent_clis.py` | the `claude` and `codex` CLI version checks and their one-button update |
| `data/` | cached results and state |

For behavior details, read the module's docstring and code.
