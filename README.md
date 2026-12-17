# Rex Dotfiles

Portable [Rex](https://www.superlogical.com/rex) configuration, coding-agent recovery daemon, and cross-agent host setup skill for macOS clients and Linux SSH servers.

Supported coding agent CLIs:
- **Antigravity** (`agy`)
- **Cursor Agent** (`agent` / `cursor-agent` / `cursor agent`)
- **Grok Build** (`grok` / `agent` / `gork` / `grok-build`)
- **Claude Code** (`claude`)
- **Codex** (`codex`)

## Repository Structure

```text
.
├── rex/
│   ├── init.lua                    # Modular Rex config entrypoint
│   ├── agents.lua                  # Shared coding-agent catalog, process/status detection, CWD resolver
│   ├── agent_panes.lua             # Feature 1: Smart same-CLI pane splits + plain-shell split overrides
│   └── agent_keeper.lua            # Feature 2: Live agent tracker & post-restart auto-recovery daemon
├── skills/
│   └── rex-autorestart/
│       └── SKILL.md                # Cross-agent skill for setting up native host boot persistence
└── scripts/
    └── install-local.sh            # Portable macOS/Linux installer (links ~/.config/rex + agent skills)
```

---

## Feature 1: Same-CLI New Panes

Splitting a pane while running a supported coding agent CLI opens a new interactive shell pane in **the same working directory** and enters **the same CLI** (working seamlessly on both local and remote SSH sessions). Because the CLI runs inside an interactive login shell, exiting the agent (`Ctrl+C`, `/quit`, `/exit`) returns cleanly to your shell prompt instead of closing the pane. When focused on a normal shell or other program, splits delegate to Rex's native `pane.split`.

### Keyboard Shortcuts

| Shortcut | Action | Behavior |
| --- | --- | --- |
| `Cmd+D`, `Shift+Cmd+Right` | `split_pane` (`right`) | Smart split right (same coding agent if active, else shell) |
| `Shift+Cmd+D`, `Shift+Cmd+Down` | `split_pane` (`down`) | Smart split down |
| `Shift+Cmd+Left` | `split_pane` (`left`) | Smart split left |
| `Shift+Cmd+Up` | `split_pane` (`up`) | Smart split up |
| `Cmd+Enter` | `split_pane` (`auto`) | Smart split using Best Fit pixel geometry |
| `Alt+Shift+Cmd+D`, `Ctrl+Cmd+Right` | `split_shell` (`right`) | Force plain interactive shell split right (no Feature 1) |
| `Ctrl+Shift+Cmd+D`, `Ctrl+Cmd+Down` | `split_shell` (`down`) | Force plain interactive shell split down (no Feature 1) |
| `Ctrl+Cmd+Left` | `split_shell` (`left`) | Force plain interactive shell split left (no Feature 1) |
| `Ctrl+Cmd+Up` | `split_shell` (`up`) | Force plain interactive shell split up (no Feature 1) |
| `Ctrl+Cmd+Enter` | `split_shell` (`auto`) | Force plain interactive shell split (Best Fit, no Feature 1) |

---

## Feature 2: Reboot Persistence & Automatic Agent Recovery

When a host reboots (or the Rex server restarts), Rex restores all sessions, windows, layouts, and pane working directories while preserving `session_id` and `block_id`. `rex/agent_keeper.lua` runs alongside the Rex server via `rex do ~/.config/rex/agent_keeper.lua --all` to track active coding agents and resume them automatically after a restart.

### How `agent_keeper.lua` Works

1. **Live per-PID tracking & NFS-safe per-host state**
   - Listens to `terminal.process_changed`, `terminal.program_status_changed` (rate-limited), `terminal.program_resume_changed`, `terminal.pwd_changed`, and `block_closed`, backed by a periodic 10-second live sweep across all sessions.
   - Captures the exact **per-PID session/conversation ID** so multiple panes in the same directory each resume their own conversation:
     - **Antigravity (`agy`)**: open file descriptor on `~/.gemini/antigravity-cli/presence/<uuid>.lock`.
     - **Claude Code (`claude`)**: Rex OSC 7577 `program_resume_records` or `${CLAUDE_CONFIG_DIR:-~/.claude}/sessions/<pid>.json`.
     - **Codex (`codex`)**: `program_resume_records` (works even when Linux `PR_SET_DUMPABLE=0` hides `/proc/<pid>/fd`) or open file descriptor on `thread-writer-locks/<uuid>.lock` / `sessions/.../rollout-...-<uuid>.jsonl`.
     - **Cursor Agent (`agent`/`cursor-agent`)**: open file descriptor on `~/.cursor/chats/<hash>/<chatId>/store.db`.
     - **Grok Build (`grok`/`agent`/`gork`)**: `program_resume_records` or open file descriptor on `${GROK_HOME:-~/.grok}/sessions/<encoded-cwd>/<uuid>.jsonl`.
   - Saves state atomically (`0600` file inside `0700` dirs) per host at:
     `${XDG_STATE_HOME:-~/.local/state}/rex/agent-keeper/hosts/<host_id>/state.json`
     so NFS-shared `$HOME` mounts across cluster machines never clobber one another (and refuses to load/overwrite another `host_id`'s state).
   - Ignores `block_closed` events with `reason == "session"` (emitted during server shutdown) so tracked agents survive reboots, while cleanly untracking panes that are explicitly closed or return to a plain shell for two consecutive sweeps.

2. **Restart detection (zero false triggers)**
   - Compares `server.status.instance_id` on startup against the saved `instance_id`.
   - Same `instance_id` (e.g. keeper restart/reload) -> no recovery; resumes live monitoring.
   - New `instance_id` -> intersects saved agent `block_id`s with live restored blocks and maintains a per-`(instance_id, block_id)` recovery ledger (pruned to the last 10 instances) so no pane ever double-recovers.

3. **Two-path recovery & prompt delivery**
   - **Case A (Agent already auto-resumed natively, e.g. Claude via Rex OSC 7577)**: Never double-launches. Polls all Case A panes in parallel until ready (`program_status` `idle` — never interrupting `working`/`blocked` — or stabilized TUI screen), then sends the recovery prompt via `block.event` bracketed paste + Enter.
   - **Case B (Pane restored as a plain shell in saved `cwd`)**: Confirms the foreground is a shell, `cd`s if needed, and launches the agent's exact interactive resume command with the recovery prompt (preferring captured session ID, falling back to `--continue` / `resume --last`, with a `<5s` `rc=1` fresh-launch guard for 0-turn `claude`/`cursor` panes):
     - Antigravity: `<cmd> --resume '<sid>' -i '<prompt>'` (fallback `--continue -i '<prompt>'`)
     - Claude Code: `<cmd> --resume='<sid>' '<prompt>'` (fallback `--continue '<prompt>'`)
     - Codex: `<cmd> resume '<sid>' '<prompt>'` (fallback `resume --last '<prompt>'`)
     - Cursor Agent: `<cmd> --resume='<sid>' '<prompt>'` (fallback `--continue '<prompt>'`)
     - Grok Build: launches interactive `<cmd> --resume '<sid>'` (fallback `--continue`, avoiding headless `-p`) and delivers `<prompt>` via Case A TUI readiness + bracketed paste.
   - Default recovery prompt:
     > `The server this session was hosted on may have restarted. Please resume previous activities if existing.`

### Cross-Agent Host Setup Skill (`rex-autorestart`)

Rather than shipping a rigid host-setup script that breaks across distros, NFS cluster homes, or restricted servers, host-specific boot persistence is handled by the portable cross-agent skill [`skills/rex-autorestart/SKILL.md`](skills/rex-autorestart/SKILL.md).

`install-local.sh` symlinks `skills/rex-autorestart` into **both** standard cross-agent skill directories (matching `rex skill setup`, without touching Rex's own `rex` skill):
- `~/.agents/skills/rex-autorestart` — discovered by **Antigravity**, **Codex**, **Cursor**, **Grok Build**, OpenCode, and Pi
- `~/.claude/skills/rex-autorestart` — discovered by **Claude Code**, **Cursor**, and **Grok Build**

Invoke the skill from any supported coding agent (e.g., *"Use the `rex-autorestart` skill to set up Rex boot persistence and agent recovery on `ssh my-server`"* or *"on this machine"*). The agent inspects the target environment first and configures the right native persistence mechanism on that host:
- **Linux `systemd --user` + linger** (preferred): enables linger, switches from lazy `rex.socket` to eager `rex.service`, installs `rex-agent-keeper.service` (`PartOf=rex.service`), and adds `ConditionHost=` drop-ins automatically when `$HOME` is on NFS.
- **Linux without linger/systemd (`cron @reboot`)**: installs a lock-guarded `~/.local/bin/rex-boot-start` supervisor using per-machine state and a local non-NFS `REX_RUNTIME_DIR` (`/tmp/rex-runtime-$(id -u)`), preserving existing crontab entries.
- **macOS (`launchd`)**: installs a user `LaunchAgent` for `agent_keeper.lua`.

---

## Quickstart

### 1. Local Client Setup (macOS or Linux)

Symlinks `~/.config/rex` and both skill directories (`~/.agents/skills/rex-autorestart`, `~/.claude/skills/rex-autorestart`), backs up any pre-existing non-matching paths safely, validates the config, and reloads a running local Rex server:

```sh
./scripts/install-local.sh
```

Preview without making changes:

```sh
./scripts/install-local.sh --dry-run
```

### 2. Setting Up Any Linux SSH Host (or Local Host)

In Antigravity, Claude Code, Codex, or Cursor, invoke the `rex-autorestart` skill targeting your host, for example:

```text
Use the rex-autorestart skill to set up Rex server boot persistence and automatic coding-agent recovery on ssh <your-host>.
```

### 3. Inspecting & Customizing `agent_keeper.lua`

Optional `rex.args` overrides when invoking `agent_keeper.lua` directly:

```sh
rex do ~/.config/rex/agent_keeper.lua --all \
  dry_run=true \
  once=true \
  verbose=true \
  state_dir=/tmp/keeper-test \
  sweep_interval=10 \
  prompt="Custom recovery message."
```

Useful status commands on a `systemd --user` Linux host:

```sh
systemctl --user status rex.service rex-agent-keeper.service
journalctl --user -u rex-agent-keeper.service -n 50 --no-pager
ls -la "${XDG_STATE_HOME:-$HOME/.local/state}/rex/agent-keeper/hosts/"
```
