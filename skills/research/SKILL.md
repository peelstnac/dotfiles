---
name: research
description: Conduct structured scientific and ML experiments with the `lab` CLI — preserving provenance, measurement integrity, cold-start review, and clean comparisons without bureaucracy.
---

# Research Workbench (`lab`)

Use `lab` to keep experiments legible, honest, and comparable across sessions, branches, and git worktrees without rigid process overhead.

## 0-Context Startup

Run `lab brief` first in every session:

```sh
lab brief
```

It prints the project Charter (`charter.md`), confirmed conventions (`decisions.md`), bound host skills and cost gates (`~/.config/research/env.json`), canonical/active worktrees (summarized cleanly even across 100-worktree repos), and recent runs. If the project or host preconditions are not set up yet, use the `research-init` skill.

## The 4 Timeless Principles

1. **Scale caution with irreversibility and claim weight.** Move freely on cheap, reversible probes. Pause and surface ambiguity before burning serious compute, touching evaluation/measurement/baseline code, or running paper-claim experiments.
2. **Creative in method, conservative in measurement.** Improvise boldly on hypotheses, architectures, and training recipes; never silently inherit, guess, or alter evaluation protocols, data splits, or baseline fairness. Record confirmed conventions explicitly in `decisions.md` via `lab decide`.
3. **Seek fresh eyes before big commitments.** Before major compute or claim runs, step outside your own chat context — generate `lab review-context <id>` for a cold-start review, or send a brief note to the human — to catch confounders, silent assumptions, or charter drift.
4. **Leave a legible, honest trail.** Record provenance and negative results, mark flawed or stale runs `invalidated` (never silently delete or overwrite), emit structured metrics once instead of re-scraping logs, and keep active worktrees and threads clear so any 0-context newcomer can orient in seconds.

## Non-OCD & Brownfield Adoption

`lab` works mid-project with **zero backfill**. Existing run directories, W&B/TensorBoard logs, and spreadsheets coexist untouched. Only if you need to cite an older baseline in a table, register a 3-line `legacy` stub:

```sh
lab new "<baseline>" --status legacy --legacy-source "<path-or-url>" --metric acc=0.812
```

## `lab` CLI Cheat Sheet

```sh
lab init [--dir PATH]
lab env [show [--json] | set <cap> ...]
lab brief [--thread T]
lab new "<title>" [--thread T] [--parent ID] [--status idea|planned|running|done|failed|legacy] \
        [--tier probe|ablation|claim] [--decision-rule "..."] [--cost "..."] \
        [--host H] [--output-dir PATH] [--param k=v] [--metric k=v]
lab log <id> [--status S] [--host H] [--output-dir PATH] [--param k=v] [--metric k=v] [--live k=v] \
        [--verdict supports|refutes|inconclusive] [--takeaway "..."] [--capture-patch]
lab decide <scope> "<confirmed convention>" [--supersede MATCH]
lab invalidate <id> --reason "..." [--superseded-by ID]
lab ls [--by date|topic|id|tree|worktrees]
lab show <id> [--json]
lab table [--thread T] [--status S] [--rows R] [--cols C] [--val metric:mean_std] \
          [--delta-vs k=v] [--format md|csv|latex|json]
lab sql "<SQL>"
lab review-context <id>
lab ui [--port 8765]
lab pdf <paper.pdf> [--host 127.0.0.1] [--port 8777] [--no-open] [--rex]
```

- Link follow-ups with `--parent ID` so `lab ls --by tree` and `lab review-context` preserve lineage; pass `--capture-patch` when logging from a dirty tree, `--host` for remote SSH launches, and `--supersede MATCH` on `lab decide` to retire an older convention cleanly.
- Keep `experiments/<ID>/` lightweight on quota-limited NFS `$HOME`: leave bulk checkpoints and raw outputs on fast local/shared storage and point to them with `--output-dir`.
- `lab table` excludes `invalidated` runs by default (`--include-invalidated` to view them) and warns automatically when `mean_std` pivot cells have uneven seed counts.
- `lab sql` queries the auto-rebuilt local `runs` table (flattened params/metrics/live as SQL columns).

## Zero-HTML Visual & Aggregation Conventions

- **Emit metrics once:** Write `metrics.json` directly from train/eval scripts (or attach with `lab log <id> --metrics-file <path>`). If parsing legacy or cluster logs, save **one** reusable extractor under `<research-root>/extractors/` instead of rewriting inline bash.
- **Drop conventional files, never custom HTML:** Put standard files inside `<research-root>/experiments/<ID>/` and `lab ui` renders them automatically offline:
  - `metrics.json` & `table.csv` — structured params/metrics cards and sortable tables
  - `curves.jsonl` — interactive multi-series charts with EMA smoothing and multi-run overlays
  - `samples.jsonl` — searchable qualitative side-by-side diff inspector (`input`, `baseline`, `output`, `ref`, `score`, `tags`)
  - `artifacts/*` (+ optional `artifacts/grid.json`) — responsive media grid, before/after image slider, and `.svg`/`.png`/`.vl.json` figure gallery
- **Live PDF preview for LaTeX papers:** When editing a LaTeX paper (especially on a remote server), offer or start `lab pdf <paper.pdf>` (works standalone without `lab init`; validates `%PDF-...%%EOF` so mid-compile `pdflatex`/`latexmk` writes never flash a broken PDF). Inside a Rex session it automatically runs `rex forward open 8777` unless `--no-open` is passed (`--rex` forces it explicitly; or pass `--no-open` and forward via `rex forward open 8777` / `ssh -L 8777:localhost:8777 <host>`).
