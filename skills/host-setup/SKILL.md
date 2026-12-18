---
name: host-setup
description: Unified end-to-end onboarding skill to set up this dotfiles repo (`https://github.com/peelstnac/dotfiles`) — Rex (same-CLI panes + boot persistence/recovery), the `lab` research CLI + offline workbench + ~/.config/research/env.json preconditions, the `swarm` multi-backend agent orchestration CLI, all 6 bundled cross-agent skills + external skill repos in `skills/external.json` (including `CCFA-Skills`), and optional minimal global agent config — on any new local macOS/Linux machine or remote ssh <host>, discovering what it can read-only first and asking concisely only for missing knowledge.
---

# Unified Host Onboarding (`host-setup`)

**Primary 1-Prompt GitHub Onboarding Workflow:** Any coding agent handed `https://github.com/peelstnac/dotfiles` (via [`AGENTS.md`](../../AGENTS.md)) and asked to set everything up follows this single runbook to onboard **any** new local macOS/Linux workstation or remote `ssh <host>` across all layers:

1. **Rex Terminal Layer (`rex/`)** — smart same-CLI pane splits (`agent_panes.lua`), live coding-agent recovery daemon (`agent_keeper.lua`), and native boot persistence (`systemd --user` + linger, `cron @reboot`, or macOS `launchd`).
2. **Research Lab Layer (`research/`)** — zero-dependency Python (3.9–3.15 stdlib) `lab` CLI, NFS-safe atomic ledger, disposable local SQLite query/pivot engine, 100% offline web workbench (`lab ui`), and host preconditions (`~/.config/research/env.json`).
3. **Multi-Backend Swarm Layer (`swarm/`)** — zero-dependency Python (3.9–3.15 stdlib) `swarm` CLI for mixed-backend (`cursor`, `claude`, `codex`, `agy`) multi-agent orchestration with zero-mutation `swarm/<id>` git snapshotting, isolated `--write` author worktrees vs. shared verifier worktrees, append-only `@mention` board wakeups, and 3-tier (`swarm`) / 2-tier (`swarm-coord`) workflows.
4. **Bundled & External Cross-Agent Skills (`skills/` + `skills/external.json`)** — all **6** bundled skills (`host-setup`, `rex-autorestart`, `research-init`, `research`, `swarm`, `swarm-coord`) plus external skill repositories declared in [`skills/external.json`](../external.json) (including [`CCFA-Skills`](https://github.com/mikubaka88/CCFA-Skills)), linked into both `~/.agents/skills/` and `~/.claude/skills/`.
5. **Minimal Global Agent Note (Optional, Non-Destructive)** — a brief 1–2 line note appended (never overwriting existing instructions) to whichever global instructions file the host's coding agent CLI(s) use.

Keep all host-specific units, LaunchAgents, environment bindings (`~/.config/research/env.json`), and local helper skills **on the target host** — never hardcode cluster queues, mount paths, or internal infrastructure into shared dotfiles or research repos.

---

## Step 1 — Read-Only Discovery (Local or Remote `ssh <host>`)

Run non-destructive, read-only probes first (locally when onboarding the current machine, or over `ssh <host>` for a remote host). **Never** modify files, launch jobs, kill active user sessions, overwrite configs, or reboot during discovery.

1. **OS, architecture, host identity, shell, Git & Python 3**:
   - `uname -s`, `uname -m`, `hostname -s`, `id -un`, `id -u`, `$HOME`, `$SHELL`, `$PATH`.
   - `python3 --version` — both `lab` and `swarm` require **Python 3.9+** (stdlib only; zero `pip` installs or virtualenvs required). Note if `python3` is missing or `< 3.9`.
   - `git --version` — used by `lab` multi-worktree resolution and `swarm` snapshotting/worktrees.
2. **Filesystem topology & NFS / shared `$HOME` check (CRITICAL)**:
   - On Linux: `df -Th "$HOME" 2>/dev/null || df -h "$HOME"` (check for `nfs`, `nfs4`, `lustre`, `gpfs`, `ceph`, `cifs`, `fuse.sshfs`, etc.) and inspect `${XDG_STATE_HOME:-$HOME/.local/state}/rex/machines/` for multiple hosts.
   - Probe candidate local fast scratch / bulk storage mounts (read-only): `ls -ld /ssd* /scratch /var/tmp /tmp 2>/dev/null || true`, `df -h /tmp /var/tmp 2>/dev/null || true`, and `$SLURM_TMPDIR` if set.
   - Check `$HOME` quota if available (`quota -s 2>/dev/null || true`) so heavy checkpoints/videos stay off quota-limited NFS `$HOME`.
3. **Init system & boot persistence capabilities**:
   - On Linux over non-interactive SSH, export user systemd bus variables before probing `systemctl --user`:
     ```sh
     export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
     [ -S "$XDG_RUNTIME_DIR/bus" ] && export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
     ```
   - Probe:
     - Linux systemd: `systemctl --user show-environment >/dev/null 2>&1`
     - Linger & polkit: `loginctl show-user "$USER" -p Linger --value 2>/dev/null || true`, `pkaction --action-id org.freedesktop.login1.set-self-linger --verbose 2>/dev/null || true`
     - Fallbacks: `command -v crontab`, or `launchctl` on macOS.
4. **Rex, `lab`, `swarm`, and installed coding agent CLIs**:
   - `PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" command -v rex lab swarm || true`
   - If `rex` exists: `rex version`, `rex --autostart=false server status --json 2>/dev/null || true`.
   - If `lab` exists: `lab env show 2>/dev/null || true`.
   - If `swarm` exists: `swarm --help >/dev/null 2>&1 && printf 'swarm: OK\n'`.
   - Check installed coding agent CLIs and note which supported **`swarm` CLI backends** (`cursor` via `cursor-agent` / `agent`, `claude`, `codex`, `agy`) — plus Rex-supported CLIs (`grok`, `gork`) — are present on the host:
     ```sh
     for cli in cursor-agent agent claude codex agy grok gork; do
       bin="$(PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" command -v "$cli" 2>/dev/null || true)"
       [ -n "$bin" ] && printf '  %s -> %s\n' "$cli" "$bin"
     done
     ```
     *(Note: `swarm` defaults to `cursor` unless `--backend` or `SWARM_BACKEND` is set; if neither `cursor-agent` nor `agent` is installed, note which other `swarm` backends are available.)*
5. **Existing dotfiles clone, cross-agent skills, & repository docs (reuse before inventing)**:
   - Check whether `dotfiles` is already cloned locally (e.g. current working directory, `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles`, `~/dotfiles`, or the symlink target of `~/.local/bin/lab`).
   - List already-installed skills so institutional cluster knowledge is reused, never duplicated:
     ```sh
     ls -1 "$HOME/.agents/skills" "$HOME/.claude/skills" 2>/dev/null || true
     ```
   - If targeting a specific workspace/repo (or sitting inside one), inspect any existing docs (`CLUSTER.md`, `AGENTS.md`, `CLAUDE.md`, `README.md`) and read relevant skill `SKILL.md` files before proposing bindings.
6. **Local compute, storage, and telemetry tools**:
   - **Compute**: `command -v sinfo squeue sacct kubectl ray qstat bjobs || true` (`sinfo -s` if Slurm is present), plus local GPUs: `nvidia-smi -L 2>/dev/null || rocm-smi --showproductname 2>/dev/null || true`.
   - **Telemetry**: `command -v wandb tensorboard trackio mlflow || true` and check whether `WANDB_ENTITY`, `WANDB_PROJECT`, or `WANDB_MODE` is set.

---

## Step 2 — Ask Only for Missing Knowledge (One Concise Batch)

First present a compact bullet summary of what Step 1 auto-discovered (OS/arch/host, Python 3 & Git versions, `$HOME` NFS status + detected scratch mounts, init/linger status, detected Rex/`lab`/`swarm` CLIs and available `swarm` backends, existing skills/docs, compute/telemetry tools).

Then ask the user in **one single concise batch** ONLY the items that could not be inferred:

1. **Layers & external skills to enable**: Set up **all three** layers — Rex (same-CLI panes + boot persistence/recovery), `lab` (research CLI + offline viewer + `env.json`), and `swarm` (multi-backend agent orchestration CLI + `swarm` / `swarm-coord` skills) — plus external skill repos from `skills/external.json` (including `CCFA-Skills`), or a specific subset? *(Default: all three layers + external skills; pass `--skip-external` on air-gapped hosts.)*
2. **Dotfiles clone path** *(ask only if onboarding locally, no existing clone was found, and the default location is ambiguous)*: Clone `https://github.com/peelstnac/dotfiles.git` to `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles` (default) or `~/dotfiles`?
3. **Global agent note**: Whether to add the brief 1-line research note to the global instructions file(s) used by the detected coding agent CLI(s) from Step 1 (default: yes, appending without overwriting existing content).
4. **NFS host scoping** *(ask only if `$HOME` is on NFS/shared storage and enabling Rex boot persistence)*: Which hostname(s) should run Rex (`ConditionHost=`)?
5. **Unmapped capabilities, `cost_gate`, and bulk output storage** *(ask only if enabling `lab` and capabilities are not already covered by an existing skill or repo doc)*:
   - Any missing conventions for `compute`, `storage`, or `telemetry`.
   - Desired `cost_gate` threshold above which agents should pause for fresh eyes or human sign-off (e.g., `> 2 GPU-hours`, `> 1 node`, or `multi-seed / claim runs`).
   - Where heavy `--output-dir` checkpoints/videos/datasets should live (off quota-limited NFS `$HOME`, keeping `<research-root>/experiments/<ID>/` lightweight).
6. **Optional project `lab init`** *(ask only if enabling `lab`)*: Whether to initialize `lab` in a specific research repository right now — using the default `<git-common-dir>/research/` (shared across all git worktrees with 100% clean `git status`) or a custom `--dir <path>`.

Wait for the user's answers before modifying anything on the target host.

---

## Step 3 — Rootless Deploy (Local or Remote SSH)

### Option A — Local Machine (Clone from GitHub or Already Cloned)

If the dotfiles repository is not cloned locally yet, clone it into a clean persistent location (default `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles`, or `~/dotfiles` if preferred):

```sh
DOTFILES_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles"
git clone https://github.com/peelstnac/dotfiles.git "$DOTFILES_DIR"
cd "$DOTFILES_DIR"
```

From the repository root, preview if desired and run the portable installer (add `--skip-external` on air-gapped/offline hosts):

```sh
./scripts/install-local.sh --dry-run
./scripts/install-local.sh
```

This creates **15 local symlinks** safely (backing up any pre-existing non-matching targets with `.bak.<timestamp>`):
- `${XDG_CONFIG_HOME:-$HOME/.config}/rex` -> `<repo>/rex`
- `$HOME/.local/bin/lab` -> `<repo>/research/bin/lab`
- `$HOME/.local/bin/swarm` -> `<repo>/swarm/bin/swarm`
- `$HOME/.agents/skills/<skill>` and `$HOME/.claude/skills/<skill>` for all **6** bundled skills (`host-setup`, `rex-autorestart`, `research-init`, `research`, `swarm`, `swarm-coord`) — 12 skill symlinks

Unless `--skip-external` is passed, `./scripts/install-local.sh` also reads [`skills/external.json`](../external.json), clones/updates each external skill repo (including [`CCFA-Skills`](https://github.com/mikubaka88/CCFA-Skills)) into `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-external-skills/<name>`, and symlinks every skill directory containing `SKILL.md` into **both** `$HOME/.agents/skills/<skill>` and `$HOME/.claude/skills/<skill>` (preserving sibling directories so relative links such as `../ccf-common/references/` resolve cleanly). If a git clone/pull fails on an offline host, `install-local.sh` logs a warning and still completes all 15 local symlinks cleanly.

### Option B — Remote `ssh <host>` (Dotfiles Repo Not Cloned on Target)

If the remote host has GitHub access and the user prefers a persistent repo clone, you can simply run Option A over `ssh <host>`. Otherwise, for air-gapped or no-clone remote deploys, locate the local dotfiles repo (`./research/bin/lab`, `./swarm/bin/swarm`, and `./skills/host-setup/SKILL.md`, or resolve the local symlink target of `~/.local/bin/lab`, `~/.local/bin/swarm`, or `~/.agents/skills/host-setup`).

Deploy `research/`, `swarm/` (excluding `research/tests`, `swarm/tests`, `__pycache__`, `*.pyc`, and `.DS_Store`), and all **6** bundled skills rootlessly via `COPYFILE_DISABLE=1 tar --no-xattrs` (suppressing macOS AppleDouble / extended-attribute warnings on Linux) into `${XDG_DATA_HOME:-$HOME/.local/share}/research-lab/`, then symlink `~/.local/bin/lab`, `~/.local/bin/swarm`, and both skill directories safely:

```sh
COPYFILE_DISABLE=1 tar --no-xattrs \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
  --exclude='research/tests' --exclude='swarm/tests' \
  -C "<repo>" -cf - \
  research swarm \
  skills/host-setup skills/rex-autorestart skills/research-init skills/research skills/swarm skills/swarm-coord \
| ssh <host> '
  set -eu
  home_dir="${HOME%/}"
  data_base="${XDG_DATA_HOME:-$home_dir/.local/share}"
  data="${data_base%/}/research-lab"
  mkdir -p "$data" "$home_dir/.local/bin" "$home_dir/.agents/skills" "$home_dir/.claude/skills"
  tar -xf - -C "$data"
  chmod +x "$data/research/bin/lab" "$data/swarm/bin/swarm"

  link_safe() {
    _src="$1"
    _dst="$2"
    if [ -L "$_dst" ] && [ "$(readlink "$_dst" 2>/dev/null || true)" = "$_src" ]; then
      return 0
    fi
    if [ -e "$_dst" ] || [ -L "$_dst" ]; then
      _bak="${_dst}.bak.$(date +%Y%m%d-%H%M%S)"
      if [ -e "$_bak" ] || [ -L "$_bak" ]; then
        _bak="${_bak}.$$"
      fi
      mv "$_dst" "$_bak"
    fi
    ln -s "$_src" "$_dst"
  }

  link_safe "$data/research/bin/lab" "$home_dir/.local/bin/lab"
  link_safe "$data/swarm/bin/swarm" "$home_dir/.local/bin/swarm"
  for s in host-setup rex-autorestart research-init research swarm swarm-coord; do
    link_safe "$data/skills/$s" "$home_dir/.agents/skills/$s"
    link_safe "$data/skills/$s" "$home_dir/.claude/skills/$s"
  done
'
```

*(If the user opted out of `lab` or `swarm`, omit `research` and/or `swarm` from the `tar` paths, `chmod +x`, and corresponding `link_safe` lines — Rex's `rex/` files are deployed in Step 5A.)*

**External skills (`skills/external.json`, e.g. `CCFA-Skills`) on no-clone remote hosts:**
- If external skill repos are already cloned locally under `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-external-skills/`, you can stream that directory to the remote host via `COPYFILE_DISABLE=1 tar --no-xattrs --exclude='.git' --exclude='.DS_Store' -C "${XDG_DATA_HOME:-$HOME/.local/share}" -cf - dotfiles-external-skills | ssh <host> '...'` and symlink each `<repo>/<skill>` directory containing `SKILL.md` into both `~/.agents/skills/` and `~/.claude/skills/` (keeping sibling directories intact for relative `../ccf-common/...` links).
- If the remote host is air-gapped and external skills are not cached locally, note that external skills were skipped (equivalent to `--skip-external`) and continue.

**Why both `lab` and `swarm` work with zero `pip install` or `PYTHONPATH`:**
- `research/bin/lab` resolves `_REPO_ROOT = Path(__file__).resolve().parents[2]` (`${XDG_DATA_HOME:-$HOME/.local/share}/research-lab`, which contains `research/`) and prepends it to `sys.path`, so `from research.cli import main` imports cleanly from any working directory.
- `swarm/bin/swarm` resolves `_SWARM_ROOT = Path(__file__).resolve().parents[1]` (`${XDG_DATA_HOME:-$HOME/.local/share}/research-lab/swarm`, which contains `config.json` and `swarm_cli/` including the offline `swarm_cli/ui/` web board) and prepends it to `sys.path`, so `from swarm_cli.cli import main` (and detached `swarm_cli.runner` / `swarm ui` server processes) work cleanly from any working directory.
- Both run on any Python 3.9+ stdlib installation with zero third-party packages.

**NFS-shared `$HOME` note:**
- Deploying once into an NFS-shared `$HOME` automatically makes `$HOME/.local/bin/lab`, `$HOME/.local/bin/swarm`, and all **6** skills available on **every** cluster host mounting that `$HOME`.
- Both tools keep hot local state off NFS automatically (`lab`'s disposable SQLite cache in `${RESEARCH_CACHE_DIR:-/tmp/research-cache-<uid>}` and `swarm`'s ephemeral worktrees in `${SWARM_WORKTREE_DIR:-/tmp/swarm-<uid>}`), while keeping shared state inside `<git-common-dir>/{research,swarm}/`.

**`PATH` reminder (never silently edit shell rc files):**
- Check whether `$HOME/.local/bin` is on the target's interactive `PATH`. If not, remind the user to add the following to their shell profile (`~/.bashrc`, `~/.zshrc`, or `~/.profile`) — **do not** edit shell rc files without explicit confirmation:
  ```sh
  export PATH="$HOME/.local/bin:$PATH"
  ```

---

## Step 4 — Minimal Global Agent Note (Non-Destructive)

For whichever coding agent CLI(s) the user confirmed in Step 2 (skip if opted out), add a brief 1–2 line note in **whatever global config/instructions convention that CLI uses** (e.g., global `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Cursor rules, etc.) — **appending cleanly without overwriting any existing content** (and skipping if a similar note is already present):

```text
When conducting research, use lab (the research skill) and the installed CCF-A skills (ccf-*).
```

Keep it that simple so non-research projects remain unaffected and other installed skills (`swarm`, `swarm-coord`, `host-setup`, `rex-autorestart`) stay passive until needed.

---

## Step 5 — Complete All Enabled Layers (Delegate Cleanly — No Duplication)

Follow the specialized runbooks already deployed in `skills/` rather than duplicating their host-specific logic here:

### 5A — Rex Layer (If Requested)

Follow [`skills/rex-autorestart/SKILL.md`](../rex-autorestart/SKILL.md) (installed at `~/.agents/skills/rex-autorestart/SKILL.md` and `~/.claude/skills/rex-autorestart/SKILL.md`) to:
1. Install `rex` rootlessly (`~/.local/bin/rex`) if missing and deploy `rex/` (`init.lua`, `agents.lua`, `agent_panes.lua`, `agent_keeper.lua`) to `${XDG_CONFIG_HOME:-$HOME/.config}/rex/`.
2. Configure the host's native boot persistence mechanism (`systemd --user` + linger with eager `rex.service`, `rex-agent-keeper.service`, and `ConditionHost=` drop-ins if `$HOME` is on NFS; `cron @reboot` with local non-NFS `REX_RUNTIME_DIR` if linger/systemd is unavailable; or macOS `launchd` LaunchAgent).
3. Run the non-destructive live verification checklist in `rex-autorestart`.

### 5B — Research Layer (If Requested)

Follow [`skills/research-init/SKILL.md`](../research-init/SKILL.md) (installed at `~/.agents/skills/research-init/SKILL.md` and `~/.claude/skills/research-init/SKILL.md`) to:
1. Bind `compute`, `storage`, and `telemetry` in `~/.config/research/env.json` using `lab env set` (`DRAFT` -> show `lab env show` to the user -> promote to `LOCKED` after confirmation), reusing discovered `--skill` / `--doc` references, recording the agreed `--cost-gate`, and noting the off-NFS `--output-dir` storage path.
2. **Per-host overrides on NFS `$HOME`**: If heterogeneous hosts share one NFS `$HOME` (e.g., different GPU types or scratch mounts per node/cluster), tell the user they can point `RESEARCH_ENV_FILE` to a host-specific JSON path in their host shell environment rather than overwriting the shared `~/.config/research/env.json`.
3. If the user asked to initialize a research repo now, run `lab init` (default `<git-common-dir>/research/` or `--dir <path>`), draft a concise `charter.md`, and capture settled conventions via `lab decide` — keeping brownfield runs, W&B histories, and spreadsheets completely untouched (zero backfill).
4. For remote SSH hosts, remind the user how to view the 100% offline web workbench locally:
   ```sh
   ssh -L 8765:localhost:8765 <host>
   lab ui --port 8765 --no-open
   ```

### 5C — Multi-Backend Swarm Layer (If Requested)

No per-host daemon is required — `swarm` spawns disposable per-run background runners automatically and stores shared run state in `<git-common-dir>/swarm/<id>/` with ephemeral worktrees on local disk (`${SWARM_WORKTREE_DIR:-/tmp/swarm-<uid>}`).

**Role & backend model defaults (two-layer config):**
- Shipped `swarm/config.json` (automatically included in the remote `swarm` tarball) sets `orchestrator` to `cursor` (`gemini-4-neon-xhigh`) and `worker` to `cursor` (`gpt-6.3-astra-xhigh`), deep-merged with optional per-host/user overrides at `${SWARM_CONFIG_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/swarm/config.json}`.
- Run `swarm config show` to inspect effective defaults. If `cursor-agent`/`agent` is absent on the host (or to match account-specific slugs from `cursor-agent --list-models`), customize persistently via `swarm config set --role orchestrator|worker --backend <B> --model <M>` (or `--default-backend <B>` / `--backend-default <B> --model <M>`).

Point the user to the two installed swarm skills:
- [`skills/swarm/SKILL.md`](../swarm/SKILL.md) — **3-tier delegated orchestration** (`swarm start`, disposable orchestrator + `report.md` context firewall).
- [`skills/swarm-coord/SKILL.md`](../swarm-coord/SKILL.md) — **2-tier direct coordination** (`swarm init`, Main IS Coordinator -> parallel workers).

For remote SSH hosts, remind the user how to view the 100% offline live visual Swarm Board locally (`swarm/swarm_cli/ui/` and `swarm/config.json` are already unpacked in the remote `swarm` tarball):
```sh
ssh -L 8766:localhost:8766 <host>
swarm ui --port 8766 --no-open    # read-only by default; add --steer to post from the browser
```

Optional host shell overrides to mention only if relevant (never edit shell rc files silently):
- `SWARM_CONFIG_FILE` — override `~/.config/swarm/config.json` (useful on NFS-shared `$HOME` with heterogeneous hosts).
- `SWARM_BACKEND` / `SWARM_MODEL`, `SWARM_ORCHESTRATOR_BACKEND` / `SWARM_ORCHESTRATOR_MODEL`, `SWARM_WORKER_BACKEND` / `SWARM_WORKER_MODEL` — temporary shell overrides above `config.json`.
- `SWARM_WORKTREE_DIR=/path/to/local/scratch` — override `/tmp/swarm-<uid>` if `/tmp` is space-constrained on this host.
- `SWARM_CURSOR_CMD` / `SWARM_AGENT_CMD`, `SWARM_CLAUDE_CMD`, `SWARM_CODEX_CMD`, `SWARM_AGY_CMD` — override non-standard backend binary names or paths.

---

## Step 6 — End-to-End Verification (Non-Destructive)

Verify every enabled layer before reporting completion (never reboot or kill active sessions):

1. **`lab` CLI & preconditions** *(if Research layer enabled)*:
   ```sh
   PATH="$HOME/.local/bin:$PATH" lab --help
   PATH="$HOME/.local/bin:$PATH" lab env show
   ```
   Confirm `lab --help` exits `0` and `lab env show` prints `compute`, `storage`, and `telemetry` with the expected status (`LOCKED` once confirmed) and `cost_gate`.
2. **`swarm` CLI, role defaults & available backends** *(if Swarm layer enabled)*:
   ```sh
   PATH="$HOME/.local/bin:$PATH" swarm --help
   PATH="$HOME/.local/bin:$PATH" swarm config show
   ```
   Confirm both exit `0` (independent of current working directory or `PYTHONPATH`), verify the active role/backend defaults, and report which supported CLI backends (`cursor` / `claude` / `codex` / `agy`) are ready on `PATH`.
3. **Bundled & external cross-agent skill symlinks**:
   ```sh
   for dir in "$HOME/.agents/skills" "$HOME/.claude/skills"; do
     for s in host-setup rex-autorestart research-init research swarm swarm-coord; do
       test -f "$dir/$s/SKILL.md" && printf 'OK: %s/%s\n' "$dir" "$s"
     done
   done
   ```
   Confirm all **12** bundled skill symlinks (6 skills × 2 directories) resolve cleanly to readable `SKILL.md` files. Unless `--skip-external` was used, also confirm the external skills from `skills/external.json` (e.g., `ccf-*` from `CCFA-Skills`) are linked into both `~/.agents/skills/` and `~/.claude/skills/` and resolve to readable `SKILL.md` files.
4. **Global agent note** *(if updated in Step 4)*:
   Confirm the brief research note was appended cleanly without overwriting any pre-existing personal instructions.
5. **Rex config & service health** *(if Rex layer enabled)*:
   ```sh
   PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" \
     rex config check "${XDG_CONFIG_HOME:-$HOME/.config}/rex/init.lua"
   ```
   Confirm 0 errors/warnings and verify native boot persistence + `agent_keeper.lua` status per `skills/rex-autorestart/SKILL.md` Step 4.
6. **Repository cleanliness** *(if `lab init` was run)*:
   - Run `git status` in the initialized repo and confirm it remains clean (when using the default `<git-common-dir>/research/`).
   - Run `PATH="$HOME/.local/bin:$PATH" lab brief` and confirm it renders a compact orientation showing bound capabilities, `charter.md`, decisions, and worktrees.
7. **Concise final report**:
   - Summarize what was installed/configured across Rex, `lab`, `swarm`, bundled + external skills (`skills/external.json`), and global agent config files, any `.bak.<timestamp>` backups created, whether `$HOME/.local/bin` needs to be added to `PATH` (or `SWARM_BACKEND` exported), and ready-to-run next commands (`lab brief`, `lab ui --port 8765 --no-open`, `swarm start --brief - ...` / `swarm init`, `swarm ui --port 8766 --no-open`, `systemctl --user status rex.service rex-agent-keeper.service`).
