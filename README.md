# Rex, Research Lab & Swarm Dotfiles

Portable agent-terminal, scientific research, and multi-agent swarm infrastructure for macOS clients, Linux SSH hosts, and HPC/cloud clusters:

- **Rex (`rex/`)** — modular [Rex](https://www.superlogical.com/rex) terminal configuration, same-CLI pane splits, live coding-agent recovery daemon, and cross-agent host boot persistence skill (`rex-autorestart`).
- **Research Lab (`research/`)** — zero-dependency Python (3.9–3.15 stdlib) experiment ledger, 0-context orientation & review packet generator, Excel-style pivot/SQL query engine, and 100% offline web workbench (`lab` CLI + `research` and `research-init` cross-agent skills).
- **Multi-CLI Swarm (`swarm/`)** — zero-dependency Python (3.9–3.15 stdlib) multi-agent coordinator supporting mixed Cursor, Claude, Codex, and Agy backends, git worktree auto-snapshotting, an append-only `@mention` cursor board, and both 3-tier (context-firewall orchestrator) and 2-tier (direct coordinator) workflows (`swarm` CLI + `swarm` and `swarm-coord` cross-agent skills).
- **1-Prompt GitHub Onboarding & Bundled + External Skills (`AGENTS.md`, `skills/host-setup/`, `skills/external.json`)** — link `https://github.com/peelstnac/dotfiles` to any coding agent to onboard any local machine or remote `ssh <host>` end-to-end (Rex + `lab` + `swarm` + 6 bundled skills + external skill repos like [`CCFA-Skills`](https://github.com/mikubaka88/CCFA-Skills) + optional non-destructive minimal global agent config + `env.json`).
- **Interactive Offline Docs (`docs/`)** — zero-CDN, single-file guides covering a 5-minute quickstart & CLI reference ([`docs/index.html`](docs/index.html)) and a first-principles architectural deep dive into `lab` & `swarm` internals ([`docs/primitives.html`](docs/primitives.html)).

## Quickstart: 1-Prompt GitHub Onboarding

To onboard **any** brand-new local macOS/Linux machine or remote `ssh <host>` in one shot — without hardcoding cluster infrastructure — just link this repository to any coding agent (it reads [`AGENTS.md`](AGENTS.md) and [`skills/host-setup/SKILL.md`](skills/host-setup/SKILL.md)):

```text
Set up this machine from https://github.com/peelstnac/dotfiles following AGENTS.md and skills/host-setup/SKILL.md. Discover everything you can read-only first, then ask me concisely only for missing details before making changes.
```

*(Replace `this machine` with `ssh <your-host>` to onboard a remote host. If `host-setup` is already installed locally, you can also invoke it directly: `Use the host-setup skill to onboard ssh <your-host> with Rex, the lab research CLI, the swarm multi-backend CLI, all 6 cross-agent skills, and host environment bindings. Discover everything you can read-only first and ask me concisely only for missing details.`)*

What onboarding automates:
1. **Read-only discovery**: probes OS/arch, Python 3 (3.9+ stdlib) & Git, NFS/shared `$HOME` and scratch mounts, init/linger capabilities, installed Rex/`lab`/`swarm` CLIs and available `swarm` backends (`cursor` via `cursor-agent`/`agent`, `claude`, `codex`, `agy`), existing `~/.agents/skills/` & `~/.claude/skills/`, repo docs (`CLUSTER.md`, `AGENTS.md`, `README.md`), and local compute/storage/telemetry tools.
2. **One concise batch of questions**: asks ONLY for missing knowledge (layers & external skills to enable; clone path if ambiguous; whether to append the brief global research note; NFS `ConditionHost=`; unmapped capabilities/`cost_gate`/off-NFS `--output-dir` storage; optional `lab init`).
3. **Rootless deploy**: clones this repo if needed and runs `./scripts/install-local.sh` locally (15 local symlinks + external skill repos from `skills/external.json` including `CCFA-Skills`, or pass `--skip-external` offline), or streams `research/`, `swarm/`, and all 6 bundled skills over `COPYFILE_DISABLE=1 tar --no-xattrs | ssh <host>` into `~/.local/share/research-lab/` with safe symlinks (zero `pip install` needed).
4. **Minimal global agent note (optional, non-destructive)**: appends a 1-line research note to whichever global instructions file your coding agent CLI uses (e.g. global `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Cursor rules, etc.) without overwriting existing content.
5. **Delegates cleanly & verifies**: follows `rex-autorestart` and `research-init` for host persistence and `env.json` binding, then verifies `lab --help`, `lab env show`, `swarm --help`, bundled & external skill symlinks, `rex config check`, and clean `git status`.

Supported coding agent CLIs:
- **Antigravity** (`agy`)
- **Cursor Agent** (`agent` / `cursor-agent` / `cursor agent`)
- **Grok Build** (`grok` / `agent` / `gork` / `grok-build`)
- **Claude Code** (`claude`)
- **Codex** (`codex`)

## Repository Structure

```text
.
├── AGENTS.md                       # Concise repo-root agent entrypoint for 1-prompt GitHub onboarding
├── rex/
│   ├── init.lua                    # Modular Rex config entrypoint
│   ├── agents.lua                  # Shared coding-agent catalog, process/status detection, CWD resolver
│   ├── agent_panes.lua             # Feature 1: Smart same-CLI pane splits + plain-shell split overrides
│   └── agent_keeper.lua            # Feature 2: Live agent tracker & post-restart auto-recovery daemon
├── research/
│   ├── bin/
│   │   └── lab                     # Executable CLI entrypoint (symlinked to ~/.local/bin/lab)
│   ├── store.py                    # NFS-safe atomic ledger, multi-worktree root resolution, env.json
│   ├── brief.py                    # 0-context orientation (`lab brief`) & cold-start review packets
│   ├── index.py                    # Disposable local non-NFS SQLite cache (`runs`, `experiments`, `kv`)
│   ├── query.py                    # Filtering, Excel-style pivots (`mean_std`, `--delta-vs`), MD/CSV/LaTeX/JSON
│   ├── cli.py                      # `lab` subcommand parser and dispatcher
│   ├── server.py                   # Read-only stdlib HTTP server for `lab ui`
│   ├── pdf_watch.py                # Standalone LaTeX-safe live PDF watcher for `lab pdf`
│   ├── ui/
│   │   └── index.html              # Single-file 100% offline workbench (zero CDN, zero build step)
│   └── tests/                      # Stdlib unittest suite
├── swarm/
│   ├── config.json                 # Shipped role/backend model defaults (merged with ~/.config/swarm/config.json)
│   ├── bin/
│   │   └── swarm                   # Executable CLI entrypoint (symlinked to ~/.local/bin/swarm)
│   ├── swarm_cli/
│   │   ├── __init__.py             # Package metadata
│   │   ├── config.py               # Two-layer config loader, cross-backend-safe model resolution, atomic writer
│   │   ├── board.py                # NFS-safe append-only JSONL board, @mention parsing, atomic cursors
│   │   ├── git_ops.py              # Auto-snapshot onto swarm/<id> (no tree/index mutation) & local worktrees
│   │   ├── backends.py             # Pluggable CLI adapters (cursor, claude, codex, agy, mock)
│   │   ├── runner.py               # Disposable per-run PGID runner, serialized --resume turns, --max-turns fuse
│   │   ├── cli.py                  # Unified `swarm` subcommand parser and dispatcher
│   │   ├── server.py               # Stdlib HTTP server for `swarm ui` (read-only by default; optional `--steer`)
│   │   └── ui/
│   │       └── index.html          # Single-file 100% offline live Swarm Board SPA (zero CDN, zero build step)
│   └── tests/                      # Stdlib unittest suite
├── skills/
│   ├── external.json               # Declarative external skill repo manifest (e.g., CCFA-Skills)
│   ├── host-setup/
│   │   └── SKILL.md                # Unified 1-prompt host onboarding skill (local machine or ssh <host>)
│   ├── rex-autorestart/
│   │   └── SKILL.md                # Cross-agent skill for native host Rex boot persistence
│   ├── research-init/
│   │   └── SKILL.md                # Non-destructive host/cluster env binding & project bootstrap skill
│   ├── research/
│   │   └── SKILL.md                # Principle-driven experiment workflow & `lab` CLI skill
│   ├── swarm/
│   │   └── SKILL.md                # 3-tier context-firewall swarm delegation skill (Main -> Orchestrator -> Workers)
│   └── swarm-coord/
│       └── SKILL.md                # 2-tier direct swarm coordination skill (Main IS Coordinator -> Workers)
├── docs/
│   ├── index.html                  # 5-minute interactive mastery guide & CLI reference (100% offline)
│   └── primitives.html             # First-principles deep dive into `lab` & `swarm` internals (100% offline)
└── scripts/
    └── install-local.sh            # Portable macOS/Linux installer (15 local symlinks + external skills sync)
```

## Local Install

Symlinks `${XDG_CONFIG_HOME:-$HOME/.config}/rex`, `~/.local/bin/lab`, `~/.local/bin/swarm`, and all six bundled cross-agent skills (`host-setup`, `rex-autorestart`, `research-init`, `research`, `swarm`, `swarm-coord`) into both `~/.agents/skills/` and `~/.claude/skills/` (**15 local symlinks total**), syncs external skill repos listed in [`skills/external.json`](skills/external.json) (including [`CCFA-Skills`](https://github.com/mikubaka88/CCFA-Skills)) into `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-external-skills/<name>` and symlinks all skill directories containing `SKILL.md` into both skill dirs, backs up any pre-existing non-matching paths safely, checks `~/.local/bin` on `PATH`, and validates/reloads a running local Rex server:

```sh
./scripts/install-local.sh
```

Preview without modifying files or cloning/updating external repos:

```sh
./scripts/install-local.sh --dry-run
```

Skip external skill repo syncing (useful on air-gapped or offline hosts):

```sh
./scripts/install-local.sh --skip-external
```

*(Optional env overrides: `EXTERNAL_SKILLS_MANIFEST` defaults to `<repo>/skills/external.json`; `EXTERNAL_SKILLS_DIR` defaults to `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-external-skills`. If an external git clone/pull fails offline, `install-local.sh` logs a warning and still completes all 15 local symlinks cleanly.)*

Skill discovery directories populated by `install-local.sh`:
- `~/.agents/skills/<skill>` — discovered by **Antigravity**, **Codex**, **Cursor**, **Grok Build**, OpenCode, and Pi
- `~/.claude/skills/<skill>` — discovered by **Claude Code**, **Cursor**, and **Grok Build**

### Cross-Agent Skills

| Skill | File | When to use |
| --- | --- | --- |
| **`host-setup`** | [`skills/host-setup/SKILL.md`](skills/host-setup/SKILL.md) | **Start here** to onboard any new local machine or remote `ssh <host>` end-to-end (Rex + `lab` + `swarm` + 6 bundled skills + `skills/external.json` + optional minimal global agent config + `env.json`). |
| **`rex-autorestart`** | [`skills/rex-autorestart/SKILL.md`](skills/rex-autorestart/SKILL.md) | Set up or verify Rex boot persistence (`systemd --user` + linger, `cron @reboot`, or macOS `launchd`) and `agent_keeper.lua` recovery on a single host. |
| **`research-init`** | [`skills/research-init/SKILL.md`](skills/research-init/SKILL.md) | Bind `~/.config/research/env.json` (`compute`/`storage`/`telemetry` + `cost_gate`) and optionally run `lab init` + draft `charter.md` in a repo. |
| **`research`** | [`skills/research/SKILL.md`](skills/research/SKILL.md) | Daily experiment workflow: `lab brief` 0-context startup, the 4 principles, CLI cheat sheet, and zero-HTML file-drop conventions. |
| **`swarm`** | [`skills/swarm/SKILL.md`](skills/swarm/SKILL.md) | 3-tier swarm delegation: offload complex multi-part work to a disposable orchestrator behind the `report.md` context firewall. |
| **`swarm-coord`** | [`skills/swarm-coord/SKILL.md`](skills/swarm-coord/SKILL.md) | 2-tier direct swarm coordination: act as coordinator from the current Main session across parallel multi-CLI workers. |

### External Bundled Skills (`skills/external.json`)

[`skills/external.json`](skills/external.json) declares external skill repositories installed automatically alongside the 6 bundled skills by `./scripts/install-local.sh`:

- **[`CCFA-Skills`](https://github.com/mikubaka88/CCFA-Skills)** (`https://github.com/mikubaka88/CCFA-Skills.git`) — CCF-A academic paper research, experiment, review, and writing skill family (specialist skills + `ccf-common`/`ccf-humanization` preflights). Every skill directory containing `SKILL.md` is symlinked alongside its sibling directories into both `~/.agents/skills/` and `~/.claude/skills/` so relative `../ccf-common/...` references resolve cleanly.

### Minimal Global Agent Note (Optional, Non-Destructive)

During onboarding, [`skills/host-setup/SKILL.md`](skills/host-setup/SKILL.md) (Step 4) optionally appends a brief note in whatever global instructions file your coding agent CLI uses (e.g., global `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Cursor rules, etc.) without overwriting existing content:

```text
When conducting research, use lab (the research skill) and the installed CCF-A skills (ccf-*).
```

## Interactive Offline Docs (`docs/`)

Two 100% self-contained, zero-CDN HTML pages live under `docs/` (open directly in any browser or serve locally with `python3 -m http.server 8787 -d docs`):

- **[`docs/index.html`](docs/index.html)** — 5-minute mastery tutorial, copyable `host-setup` & skill prompts, and filterable `lab` / `swarm` / Rex CLI reference.
- **[`docs/primitives.html`](docs/primitives.html)** — first-principles architectural deep dive with interactive explorables covering how `lab` (worktree root resolution, NFS-safe ledger, disposable SQLite read-cache) and `swarm` (zero-mutation git plumbing, `@mention` doorbells, runner & backend adapters) work under the hood.

---

# Part 1: Research Lab (`lab`)

`lab` is a minimalist, zero-dependency (Python 3.9–3.15 stdlib only) research workbench designed for multi-worktree git repositories, NFS-shared cluster filesystems, air-gapped hosts, and brownfield projects.

## The 4 Timeless Primitives

1. **Shared Atomic Ledger (`store.py`)**
   - Inside a git repo, `lab init` defaults to `<git-common-dir>/research/` — shared automatically across every git worktree while keeping `git status` 100% clean. Use `lab init --dir <path>` to store the ledger elsewhere and link all worktrees via `<git-common-dir>/research.link` (or override via `.research-root` / `RESEARCH_ROOT`).
   - All writes use atomic temp-file + `os.replace()` and atomic `mkdir` ID claiming (`EXP-001`, `EXP-002`, ...) so concurrent workers on NFS never corrupt state. Keep `experiments/<ID>/` lightweight on quota-limited NFS `$HOME` and point to bulk checkpoints/videos on fast local or shared storage via `--output-dir` (and record remote compute nodes via `--host`).
   - **Brownfield-safe with zero backfill:** only `id` and `title` are required in any `exp.json`; existing W&B runs, directories, and spreadsheets coexist untouched, and old baselines can be cited via lightweight `--status legacy` stubs.

2. **0-Context Orientation & Review Packets (`brief.py`)**
   - `lab brief` prints a compact ~1-page orientation covering `charter.md`, active `decisions.md` conventions, host capability bindings (`~/.config/research/env.json`), canonical/active worktrees (summarizing quiet/historical worktrees cleanly even in 100-worktree repos), and recent runs.
   - `lab review-context <id>` assembles a self-contained cold-start review packet (Charter, Decisions, target metadata/params/metrics/assumptions/notes, parent summary, thread history including `failed`/`invalidated` runs, and git diff highlighting touched eval/metric/data files).

3. **Disposable Local Query & Pivot Engine (`index.py`, `query.py`)**
   - Maintains an auto-rebuilt SQLite cache on local non-NFS storage (`${RESEARCH_CACHE_DIR:-/tmp/research-cache-<uid>}/`), exposing flattened params/metrics/live keys directly as SQL columns in `runs` for `lab sql`.
   - `lab table` supports flat filtering/sorting and Excel-style pivots (`--rows`, `--cols`, `--val metric:mean_std`, `--delta-vs k=v`) with automatic uneven-seed warnings, default exclusion of `invalidated` runs, and `md`/`csv`/`latex`/`json` export.

4. **100% Offline Zero-HTML Workbench & Live PDF Watcher (`server.py`, `ui/index.html`, `pdf_watch.py`)**
   - Read-only stdlib HTTP server + single-file HTML/CSS/vanilla-JS UI with zero external CDNs or build steps — works directly over `ssh -L 8765:localhost:8765 <host>`.
   - Provides By Date, By Topic/Thread, Registry & Interactive Pivot Builder (with 2-run side-by-side diff), Lineage Tree, and Context & Worktrees views.
   - Auto-renders conventional files dropped inside `experiments/<ID>/` so neither humans nor agents write custom HTML dashboards: `metrics.json`, `table.csv`, `curves.jsonl`, `samples.jsonl`, and `artifacts/*` (+ optional `artifacts/grid.json`).
   - **Live remote LaTeX PDF viewing (`lab pdf`):** `lab pdf paper.pdf` watches a single PDF standalone (no `lab init` needed) with `%PDF-...%%EOF` validation so mid-compile `pdflatex`/`latexmk` writes never flash a broken PDF, automatically invoking `rex forward open 8777` inside a Rex session unless `--no-open` is passed (`--rex` forces it explicitly, or tunnel via `ssh -L 8777:localhost:8777 <host>`).

## The 4 Timeless Principles

1. **Scale caution with irreversibility and claim weight** — move freely on cheap/reversible probes; pause and surface ambiguity before burning serious compute, touching measurement/evaluation/baselines, or making paper claims.
2. **Creative in method, conservative in measurement** — improvise boldly on hypotheses and methods; never silently inherit, guess, or alter evaluation protocols or baseline fairness. Record confirmed conventions via `lab decide`.
3. **Seek fresh eyes before big commitments** — before major compute or claim runs, step outside your own context using `lab review-context <id>` (cold-start agent review or a brief note to the human).
4. **Leave a legible, honest trail** — record provenance and negative results, mark flawed/stale runs `invalidated`, emit structured metrics once (or keep one reusable parser under `<research-root>/extractors/`), and keep active worktrees/threads clear.

## Research Quickstart

```sh
# 1. Initialize in any git repo (shared across all worktrees, keeps `git status` clean)
lab init

# 2. Bind host preconditions once per machine (~/.config/research/env.json)
lab env set compute --skill my-cluster-gpu --status LOCKED --cost-gate "> 2 GPU-hours"
lab env set storage --status LOCKED --notes "Checkpoints on /shared/ckpts; fast scratch on /tmp"
lab env set telemetry --status LOCKED --notes "Offline metrics.json + lab ui"

# 3. Orient at the start of any session
lab brief

# 4. Record confirmed conventions and track experiments
lab decide eval "GSM8K exact-match on test split (n=1319), temperature=0"
lab new "Baseline QLoRA r=16" --thread lora --status running --tier ablation \
  --param method=baseline --param seed=0
lab log EXP-001 --status done --metric acc=0.742 --verdict supports \
  --takeaway "Matches reference baseline within 0.2%" --capture-patch

# 5. Pivot across seeds/datasets, export LaTeX, or run ad-hoc SQL
lab table --thread lora --rows method --cols dataset --val acc:mean_std \
  --delta-vs method=baseline --format md
lab sql "SELECT id, status, method, acc FROM runs ORDER BY acc DESC"

# 6. Prepare a cold-start review packet or open the offline workbench
lab review-context EXP-001
lab ui --port 8765
```

## `lab` CLI Overview

Global option: `--root PATH` (or `RESEARCH_ROOT` env var). Override host env file via `RESEARCH_ENV_FILE`.

| Command | Purpose |
| --- | --- |
| `lab init [--dir PATH] [--no-git-link]` | Initialize ledger (`charter.md`, `decisions.md`, `experiments/`, `extractors/`) |
| `lab env [show [--json] \| set <cap> [--status S] [--skill S] [--doc D] [--notes N] [--cost-gate G] [--environment E]]` | Inspect or bind host `compute`, `storage`, and `telemetry` preconditions |
| `lab decide <scope> "<text>" [--supersede MATCH]` | Append a dated confirmed convention to `decisions.md` (optionally marking matching active entries in the same scope `[SUPERSEDED]`) |
| `lab brief [--thread T] [--max-recent N]` | Compact 0-context orientation (Charter, Decisions, env, worktrees, recent runs) |
| `lab new "<title>" [--thread T] [--parent ID] [--status S] [--tier T] [--decision-rule R] [--cost C] [--assumption A] [--command CMD] [--host H] [--output-dir PATH] [--job-id J] [--telemetry-url U] [--legacy-source S] [--tag T] [--param k=v] [--metric k=v] [--notes TEXT]` | Create a new experiment entry (`idea`, `planned`, `running`, `done`, `failed`, `invalidated`, `legacy`) |
| `lab log <id> [--status S] [--tier T] [--title T] [--thread T] [--parent P] [--verdict V] [--takeaway T] [--decision-rule R] [--cost C] [--command CMD] [--host H] [--output-dir PATH] [--job-id J] [--telemetry-url U] [--param k=v] [--metric k=v] [--live k=v] [--params-file F] [--metrics-file F] [--live-file F] [--notes TEXT] [--append-notes] [--capture-patch]` | Update metadata, structured metrics/live stats, notes, or `git.patch` |
| `lab invalidate <id> --reason "..." [--superseded-by ID]` | Mark a flawed/stale run `invalidated` (excluded from `lab table` by default) |
| `lab ls [--by date\|topic\|thread\|id\|tree\|worktrees] [--thread T] [--status S] [--include-invalidated]` | List runs by date, thread, ID, lineage tree, or git worktree |
| `lab show <id> [--json]` | Inspect full metadata, params, metrics, live state, and artifacts for one run |
| `lab table [--thread T] [--status S] [--tier T] [--where EXPR] [--include-invalidated] [--rows R] [--cols C] [--val V] [--delta-vs k=v] [--sort COL] [--limit N] [--format md\|csv\|latex\|json]` | Flat comparison table or Excel-style pivot with uneven-seed detection and deltas |
| `lab sql "<SQL>" [--format md\|csv\|latex\|json]` | Read-only SQL over the local SQLite cache (`runs`, `experiments`, `kv`) |
| `lab review-context <id>` | Generate a cold-start review packet (charter, decisions, lineage, diff) |
| `lab ui [--host 127.0.0.1] [--port 8765] [--no-open]` | Serve the 100% offline read-only web workbench |
| `lab pdf <file> [--host 127.0.0.1] [--port 8777] [--no-open] [--rex]` | Watch a single PDF with LaTeX-safe live reload over SSE (standalone, no `lab init`); auto-runs `rex forward open <port>` inside Rex unless `--no-open` (`--rex` forces it) |

## Cross-Agent Research Skills (`host-setup`, `research-init`, `research`)

- **`host-setup`** ([`skills/host-setup/SKILL.md`](skills/host-setup/SKILL.md)): unified 1-prompt onboarding skill for any new local host or remote `ssh <host>` (deploys Rex, `lab`, `swarm`, 6 bundled skills, and external skill repos in `skills/external.json` rootlessly, optionally appends the minimal global agent config snippet, then delegates to `rex-autorestart` and `research-init`).
- **`research-init`** ([`skills/research-init/SKILL.md`](skills/research-init/SKILL.md)): non-destructive bootstrap runbook that discovers existing host skills/docs and compute/storage/telemetry tools, binds `~/.config/research/env.json` (`DRAFT` -> user-confirmed `LOCKED` with `cost_gate`), and optionally initializes `lab` and drafts `charter.md`.
- **`research`** ([`skills/research/SKILL.md`](skills/research/SKILL.md)): concise principle-driven workflow, `lab brief` 0-context startup, CLI cheat sheet, and zero-HTML file-drop conventions.

Run the stdlib test suite:

```sh
python3 -m unittest discover -s research/tests -v
```

---

# Part 2: Rex Terminal Infrastructure (`rex/`)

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

Invoke the skill from any supported coding agent targeting your host, for example:

```text
Use the rex-autorestart skill to set up Rex server boot persistence and automatic coding-agent recovery on ssh <your-host>.
```

The agent inspects the target environment first and configures the right native persistence mechanism on that host:
- **Linux `systemd --user` + linger** (preferred): enables linger, switches from lazy `rex.socket` to eager `rex.service`, installs `rex-agent-keeper.service` (`PartOf=rex.service`), and adds `ConditionHost=` drop-ins automatically when `$HOME` is on NFS.
- **Linux without linger/systemd (`cron @reboot`)**: installs a lock-guarded `~/.local/bin/rex-boot-start` supervisor using per-machine state and a local non-NFS `REX_RUNTIME_DIR` (`/tmp/rex-runtime-$(id -u)`), preserving existing crontab entries.
- **macOS (`launchd`)**: installs a user `LaunchAgent` for `agent_keeper.lua`.

### Inspecting & Customizing `agent_keeper.lua`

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

---

# Part 3: `swarm` — Multi-Backend Agent Orchestration

`swarm` is a lightweight, zero-dependency (Python 3.9–3.15 stdlib) multi-agent coordinator built on stateless-sleep resumable CLI turns, git worktree isolation, and an append-only `@mention` board. It supports mixing **`cursor`** (default), **`claude`**, **`codex`**, and **`agy`** backends and models per agent (configurable via `--backend` / `--model` or `SWARM_BACKEND`).

## When to Use 3-Tier vs. 2-Tier (and Core Mechanics)

Skip swarming when a single session or native subagents suffice; otherwise choose the mode that fits how much context Main should hold:

- **3-Tier Delegated (`swarm start` / [`skills/swarm/SKILL.md`](skills/swarm/SKILL.md)):** Use when you want to offload complex, parallelizable, or high-churn multi-part work while keeping the Main session clean and responsive. Main distills intent into `brief.md`, delegates to a disposable `orchestrator`, steers live via one-way `swarm post` messages, and reads **only** `report.md` across the context firewall via `swarm result [ID] [--wait]`. Writing `$SWARM_DIR/report.md` automatically stops the runner and prunes ephemeral worktrees while preserving branch `swarm/<id>`.
- **2-Tier Direct (`swarm init` / [`skills/swarm-coord/SKILL.md`](skills/swarm-coord/SKILL.md)):** Use when Main itself should act as `coordinator`, spawning parallel workers (`swarm add`), coordinating on the shared board (`swarm post` / `read` / `wait`), landing verified `--write` branches onto `swarm/<id>`, and completing via `swarm finish`.
- **Role/Backend Model Defaults & Cross-Backend Safety (`config.py`):** Shipped [`swarm/config.json`](swarm/config.json) defaults `orchestrator` to `cursor` (`gemini-4-neon-xhigh`) and `worker` to `cursor` (`gpt-6.3-astra-xhigh`) while keeping Main untouched, deep-merged with user/host overrides at `${SWARM_CONFIG_FILE:-${XDG_CONFIG_HOME:-~/.config}/swarm/config.json}` (inspect/edit via `swarm config show|path|set`, or override via `SWARM_ORCHESTRATOR_*` / `SWARM_WORKER_*` / `SWARM_BACKEND` / `SWARM_MODEL`). On `swarm start`, `--backend`/`--model` override the orchestrator and `--worker-backend`/`--worker-model` override run worker defaults; on `swarm add`, `--backend B --model M` overrides individual workers cleanly without leaking another backend's model slug (pass `""` for CLI default). *(After `cursor-agent login`, run `cursor-agent --list-models` and adjust via `swarm config set` if your account uses different slugs.)*
- **Zero-Mutation `swarm/<id>` Snapshotting & Worktree Isolation:** Both `swarm start` and `swarm init` snapshot the latest working tree (including uncommitted tracked edits and untracked non-ignored files) onto `swarm/<id>` via a temporary `GIT_INDEX_FILE` + `git commit-tree` without modifying your working tree, real index, or stash. Shared run state lives in `<git-common-dir>/swarm/<id>/` (invisible to `git status`); ephemeral worktrees live on local non-NFS disk (`${SWARM_WORKTREE_DIR:-/tmp/swarm-<uid>}/<id>/<agent>`). Concurrent authors (`--write`) get isolated `swarm/<id>-<name>` branches/worktrees; readers and independent verifiers (omit `--write`) share the `swarm/<id>` worktree.
- **Zero-Token `@mention` Wakeups & Safe Runner Lifecycle:** `board.jsonl` + per-agent atomic cursors use NFS-safe `mkdir` locking. A disposable per-run PGID runner serializes `<=1` active turn per agent, wakes idle agents only on `@name` or `@all` (ignoring self-mentions — `@name` is a wakeup doorbell, never a CC; cite prior posts by `#seq`), advances cursors only on `exit 0`, enforces a `--max-turns` fuse (default `100`), and posts `[system]` notices on worker failure or all-idle stalls. Never run interactive `--resume` while the runner is active: steer live via `swarm post`, or run `swarm stop` first to print safe post-stop resume commands.
- **100% Offline Live Visual Swarm Board (`swarm ui`):** Single-file stdlib web UI (`server.py` + `ui/index.html`, zero external CDNs) displaying live runs, agent roster/cursor states, incremental board feed with clickable `#seq` jumps, `brief.md`/`report.md`, worker log tails, and artifacts at 0 agent tokens. Read-only by default (pass `--steer` to enable the live composer); works over `ssh -L 8766:localhost:8766 <host>` with `swarm ui --port 8766 --no-open`.

## Swarm Quickstart

```sh
# Inspect or customize role/backend model defaults (~/.config/swarm/config.json)
swarm config show
swarm config set --role worker --backend cursor --model gpt-6.3-astra-xhigh

# 3-tier: delegate to an isolated disposable orchestrator (uses configured role defaults; async by default)
swarm start --brief - <<'EOF'
Implement feature X, add unit tests, and verify with an independent verifier.
EOF
# Or override orchestrator/worker backends & models per run:
# swarm start --brief - --backend cursor --model gemini-4-neon-xhigh --worker-backend codex --worker-model ""
swarm watch                             # Live board tail in a split pane (0 Main tokens)
swarm ui --port 8766                    # Or open the 100% offline live visual Swarm Board
swarm post "@orchestrator Focus on edge case Y."
swarm result --wait                     # Read ONLY report.md across the context firewall

# 2-tier: coordinate parallel workers directly from the current Main session
swarm init --backend claude
swarm add impl --write --backend codex "Implement X in src/x.py; hand off to @verifier."
swarm add verifier --backend claude "Review impl's branch and run pytest; report to @coordinator."
swarm wait --as coordinator
swarm finish                            # Stop runner, prune worktrees, keep swarm/<id> branch

# Remote SSH tunnel for the offline Swarm Board (read-only; add --steer for live composer)
ssh -L 8766:localhost:8766 <host>
swarm ui --port 8766 --no-open
```

## `swarm` CLI Overview

Omitting `[ID]` or `--run ID` auto-resolves from `$SWARM_DIR` -> `$SWARM_RUN_ID` -> latest active run in `<git-common-dir>/swarm/`.

| Command | Purpose |
| --- | --- |
| `swarm start [--brief PATH\|-] [--backend B] [--model M] [--worker-backend B] [--worker-model M] [--max-turns 100] [--wait] [brief...]` | Start a 3-tier swarm with a disposable orchestrator on `swarm/<id>` (uses configured role defaults unless overridden) |
| `swarm init [--backend B] [--model M] [--max-turns 100]` | Initialize a 2-tier swarm where Main acts as external `coordinator` |
| `swarm add <name> [--run ID] [--write] [--backend B] [--model M] [--brief PATH\|- \| <brief...>]` | Spawn a worker (`--write` creates an isolated worktree/branch; omit to share `swarm/<id>`) |
| `swarm post [ID] [text...] [--run ID] [--as NAME]` | Post a message to `board.jsonl` (also reads stdin if `-` or piped; `--as` defaults to `coordinator` in 2-tier, `user` in 3-tier) |
| `swarm read [--run ID] [--as NAME] [--since N] [--seqs 3,7] [--mentions]` | Read board posts incrementally, filtered to `@mentions`, or by exact `#seq` IDs |
| `swarm wait [--run ID] [--as NAME] [--any] [--timeout S]` | Block at 0 tokens until a matching `@mention` (or any non-self post with `--any`) arrives |
| `swarm status [ID] [--run ID]` | Show run state, branch, members, backends/models, and turn counts |
| `swarm result [ID] [--run ID] [--wait]` | Print ONLY `report.md` (or exit status + bounded 20-line tail if failed/stopped) |
| `swarm watch [ID] [--run ID] [--no-follow]` | Tail `board.jsonl` live from a separate pane (or dump existing posts with `--no-follow`) |
| `swarm kill <name> [--run ID]` | Permanently retire a worker and remove its isolated worktree (keeps git branches) |
| `swarm finish [ID] [--run ID]` | Complete a 2-tier run: stop runner, prune worktrees, keep `swarm/<id>` branch |
| `swarm stop [ID] [--run ID]` | Stop the run PGID and print safe post-stop interactive resume commands |
| `swarm clean [ID \| --all]` | Remove finished/stopped run state and any stray worktrees |
| `swarm ui [ID] [--run ID] [--host 127.0.0.1] [--port 8766] [--steer] [--no-open]` | Launch 100% offline live visual Swarm Board (read-only by default; add `--steer` for live composer) |
| `swarm config [show [--json] \| path \| set [--default-backend B] [--role orchestrator\|worker] [--backend B] [--backend-default B] [--model M]]` | Show active config paths & resolved defaults, print user config path, or atomically update `~/.config/swarm/config.json` |

## Cross-Agent Swarm Skills (`swarm` & `swarm-coord`)

- **`swarm`** ([`skills/swarm/SKILL.md`](skills/swarm/SKILL.md)): 3-tier delegation workflow keeping Main behind the `report.md` context firewall while mixing backends/models freely.
- **`swarm-coord`** ([`skills/swarm-coord/SKILL.md`](skills/swarm-coord/SKILL.md)): 2-tier direct coordination workflow for running parallel `--write` workers and an independent verifier from Main.

Run the stdlib test suite:

```sh
python3 -m unittest discover -s swarm/tests -v
```
