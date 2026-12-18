---
name: research-init
description: Non-destructively bootstrap host/cluster preconditions (~/.config/research/env.json) and initialize `lab` in a research repository without hardcoding cluster infrastructure.
---

# Research Environment & Project Bootstrap (`research-init`)

Use this runbook on **any** workstation, SSH server, or HPC/cloud cluster to discover local compute, storage, and telemetry capabilities, bind them cleanly in `~/.config/research/env.json`, and optionally initialize `lab` in the active research project.

Keep all host- and cluster-specific bindings in `~/.config/research/env.json` (or `RESEARCH_ENV_FILE`) and any local helper skills on the target machine — **never** hardcode cluster queues, mount paths, or internal infrastructure into shared dotfiles or research repos.

---

## Step 1 — Discover Existing Skills, Docs & Host Tools (Non-Destructive)

Run read-only probes first. Never launch jobs, mutate cluster configs, overwrite existing skills, or modify tracked repository files without explicit confirmation.

1. **Verify `lab` CLI and existing environment bindings**:
   - Locate `lab`: `PATH="$HOME/.local/bin:$PATH" command -v lab`
   - Inspect existing bindings (safe if none exist yet): `lab env show`
   - Note whether `RESEARCH_ENV_FILE` or `RESEARCH_ROOT` is already set in the environment.
2. **Discover existing cross-agent skills & project docs (reuse before writing)**:
   - List existing skills so you never duplicate institutional cluster knowledge:
     ```sh
     ls -1 "$HOME/.agents/skills" "$HOME/.claude/skills" 2>/dev/null || true
     ```
   - Inspect the active repository for environment or cluster docs (`CLUSTER.md`, `README.md`, `AGENTS.md`, `CLAUDE.md`, `docs/`, Slurm/K8s/Ray wrapper scripts). Read any relevant skill `SKILL.md` or cluster doc before proposing bindings.
3. **Probe local compute, storage, and telemetry (read-only)**:
   - **Compute**: check what actually exists on this host without assuming a specific scheduler:
     - Slurm: `command -v sinfo squeue sacct` (`sinfo -s` if present)
     - Kubernetes / Ray / PBS / LSF: `command -v kubectl ray qstat bjobs`
     - Local accelerators: `nvidia-smi -L 2>/dev/null || rocm-smi --showproductname 2>/dev/null || true`, plus `uname -s`, `uname -m`, CPU count.
   - **Storage & filesystem topology**:
     - Check filesystem types for `$HOME` and the current workspace: `df -Th "$HOME" . 2>/dev/null || df -h "$HOME" .`
     - Identify shared network storage (`nfs`, `nfs4`, `lustre`, `gpfs`, `ceph`) vs fast node-local scratch (`/tmp`, `/scratch`, `$SLURM_TMPDIR`, `/local`) and any durable checkpoint/dataset mounts mentioned in project docs.
     - Note: `lab` uses NFS-safe atomic writes for the ledger and keeps its disposable SQLite cache on local non-NFS storage (`/tmp/research-cache-<uid>`, overridable via `RESEARCH_CACHE_DIR`). Keep `experiments/<ID>/` lightweight on quota-limited NFS `$HOME` and point to bulk checkpoints/videos on fast storage via `--output-dir`.
   - **Telemetry & logging**:
     - Check installed tools/env vars: `command -v wandb tensorboard trackio mlflow` and whether `WANDB_ENTITY`, `WANDB_PROJECT`, or `WANDB_MODE` is configured, or whether the project uses offline local metrics + `lab ui`.

---

## Step 2 — Bind the 3 Capability Preconditions (`~/.config/research/env.json`)

Bind the three portable preconditions — **`compute`**, **`storage`**, and **`telemetry`** — in `~/.config/research/env.json` so every future `lab brief` surfaces them in a few compact lines.

1. **Reuse existing skills or docs first**:
   - If an installed skill (e.g., a cluster GPU orchestration skill in `~/.agents/skills/` or `~/.claude/skills/`) already documents job submission, partitions, or quotas, simply bind its name with `--skill <skill-name>`.
   - If a repo or team doc (`CLUSTER.md`, internal runbook path) holds the source of truth, bind it with `--doc <path>`.
   - Only if **no** existing skill covers a non-trivial local cluster workflow, offer to draft a concise **local** skill (outside shared dotfiles) and wait for user approval before saving it.

2. **Write initial `DRAFT` bindings with a sensible `cost_gate`**:
   - Propose a concrete `cost_gate` on `compute` (the threshold above which an agent should pause for fresh eyes or human sign-off — e.g. `"> 2 GPU-hours"`, `"> 1 node"`, or `"multi-seed / claim runs"`).
   - Record all three capabilities as `DRAFT` first:
     ```sh
     lab env set compute \
       --status DRAFT \
       --environment "<short-host-or-cluster-label>" \
       --skill "<existing-skill-name>" \
       --doc "<optional-cluster-doc>" \
       --cost-gate "<e.g. > 2 GPU-hours>" \
       --notes "<scheduler, partition/GPU summary, launcher caveat>"

     lab env set storage \
       --status DRAFT \
       --doc "<optional-doc>" \
       --notes "<durable checkpoints/datasets path vs fast local scratch; NFS notes>"

     lab env set telemetry \
       --status DRAFT \
       --notes "<W&B/TensorBoard/Trackio setup or offline metrics.json + lab ui>"
     ```
     (Omit `--skill` or `--doc` whenever not applicable.)

3. **Confirm with the user -> promote to `LOCKED`**:
   - Show the output of `lab env show` to the user and ask them to verify the bindings, any caveats, and the `cost_gate`.
   - Only after explicit confirmation, lock each confirmed capability:
     ```sh
     lab env set compute --status LOCKED
     lab env set storage --status LOCKED
     lab env set telemetry --status LOCKED
     ```

---

## Step 3 — Initialize `lab` in the Active Project (Optional, Brownfield-Safe)

If the user is working inside a research repository and wants to initialize `lab`:

1. **Choose where the ledger lives (explain the default first)**:
   - **Default inside a git repo (`lab init`)**: creates `<git-common-dir>/research/`.
     - Automatically shared across **every git worktree** of the repository.
     - Keeps `git status` **100% clean** (zero untracked files or merge noise across branches/worktrees).
   - **Custom / shared / version-controlled directory (`lab init --dir <path>`)**:
     - Initializes the ledger at `<path>` and writes `<git-common-dir>/research.link` so every worktree still resolves `<path>` automatically.
     - Pass `--no-git-link` to skip writing `research.link` (or use a `.research-root` file / `RESEARCH_ROOT` env var).
   - **Outside a git repo**: `lab init` creates `<cwd>/.research/`.
   - Idempotent: safe to run on an already-initialized project; existing `charter.md`, `decisions.md`, and `experiments/` are preserved.

2. **Brownfield zero-backfill rule**:
   - Reassure the user that existing run folders, W&B histories, checkpoints, spreadsheets, and homegrown repo archives (`research/sessions/`, `LIVE_SESSION_STATE.md`, `STUDY.md`) stay completely untouched (link them from `charter.md` if helpful) — and `lab`'s default `<git-common-dir>/research/` never collides with a tracked `repo/research/` directory.
   - Do **not** backfill old experiments during setup. Only register a lightweight `legacy` stub (`lab new "<baseline>" --status legacy --legacy-source "<path-or-url>" --metric k=v`) later when citing an older baseline in a `lab table` comparison.

3. **Draft an initial `charter.md` with the user**:
   - Ask 2–3 brief questions (only what isn't already clear from `README.md` or the conversation):
     1. Core research question / hypothesis being pursued.
     2. Primary evaluation metric(s), dataset/split, and baseline(s).
     3. Hard constraints or non-goals (compute budget, frozen eval harness, deadline).
   - Write a crisp, short `charter.md` (aim for ~15–30 lines so `lab brief` stays scannable) inside the initialized `<research-root>/charter.md`.
   - If the user states settled evaluation or baseline conventions, record them right away with:
     ```sh
     lab decide <scope> "<confirmed convention>"
     ```

---

## Step 4 — Non-Destructive Verification

Confirm everything works cleanly without mutating tracked git files:

1. `lab env show` displays `compute`, `storage`, and `telemetry` with the expected status (`LOCKED` once confirmed) and `cost_gate`.
2. If initialized in a git repo with the default location, `git status` remains clean.
3. `lab brief` renders a compact orientation showing the bound environment capabilities, `charter.md`, any recorded decisions, and the repository's worktrees.
4. For remote SSH hosts, note that the offline web workbench can be viewed locally via:
   ```sh
   ssh -L 8765:localhost:8765 <host>
   lab ui --port 8765 --no-open
   ```
