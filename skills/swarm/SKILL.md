---
name: swarm
description: Delegate complex multi-part tasks to an isolated disposable orchestrator and parallel workers via the `swarm` CLI — keeping the Main session's context clean while supporting mixed Cursor, Claude, Codex, and Agy backends and models.
---

# Swarm Delegation (`swarm`)

Use `swarm` to hand complex, parallelizable, or high-churn multi-part work to a disposable orchestrator so the Main interactive session stays clean and responsive. The orchestrator follows Antigravity-style swarm principles internally — delegating technical work to isolated `--write` workers plus independent verifiers with direct `@mention` peer handoffs and `#seq` references — while absorbing all board and worker churn behind `report.md`.

Skip swarming when a single session or native subagents suffice; use the `swarm-coord` skill instead when Main itself should coordinate workers directly.

## Context Firewall & Core Principles

1. **Distill intent, never dump chat history.** Compress the user's goal, hard constraints, acceptance criteria, and any requested backend/model mix (`cursor`, `claude`, `codex`, `agy`) into a concise plain-markdown brief (`--brief -` or `--brief PATH`) — never raw transcripts or rigid templates. Leave decomposition and worker coordination to the orchestrator.
2. **Isolate without touching Main's tree.** `swarm start` auto-snapshots the latest working state — including uncommitted tracked edits and untracked non-ignored files — onto branch `swarm/<id>` without modifying Main's working tree, index, or stash.
3. **Keep Main across the firewall.** `swarm start` launches asynchronously so Main stays free for conversation. Steer live with one-way `swarm post` messages, and read **only** `swarm result [id] [--wait]` (`report.md`) when finished — never pull worker logs or the full board into Main unless the user explicitly asks.
4. **Use role defaults or mix backends and models freely.** Shipped defaults in `swarm/config.json` (deep-merged with `~/.config/swarm/config.json` / `SWARM_CONFIG_FILE`; inspect via `swarm config show`) set `orchestrator` to `cursor` (`gemini-4-neon-xhigh`) and `worker` to `cursor` (`gpt-6.3-astra-xhigh`), keeping Main untouched. Omit backend/model flags to use those defaults; when the user asks for a custom mix, pass `--backend`/`--model` (orchestrator) and/or `--worker-backend`/`--worker-model` (run worker defaults; pass `""` for CLI default) on `swarm start`, or note per-worker backends/models in the brief for `swarm add` (cross-backend safe — switching backends never leaks another backend's model slug).
5. **Observe at zero Main tokens.** The user can follow live in a split pane (`swarm watch`), open the 100% offline visual Swarm Board (`swarm ui`, read-only by default or `--steer` to post from the browser; `ssh -L 8766:localhost:8766 <host>` for remote runs), check members and turn counts (`swarm status`), steer directly (`swarm post`), or abort and take over (`swarm stop`, which prints safe post-stop `--resume` commands).

## `swarm` CLI Cheat Sheet

```sh
# Launch an isolated 3-tier swarm (uses configured role defaults unless overridden; add --wait to block)
swarm start --brief - [--backend B] [--model M] [--worker-backend B] [--worker-model M] [--max-turns 100] [--wait] <<'EOF'
Goal, scope/constraints, acceptance criteria, and any preferred per-worker backend/model mix.
EOF

swarm config [show [--json] | path | set ...]     # Inspect or update role/backend model defaults
swarm status [id]                                 # Run state, branch, members, models, turn count
swarm post [id] "@orchestrator ..."               # Steer live (--run id also accepted)
swarm result [id] [--wait]                        # Read ONLY report.md across the firewall
swarm watch [id]                                  # Live board tail in a split pane (0 Main tokens)
swarm ui [id] [--port 8766] [--steer] [--no-open] # Offline live visual Swarm Board (0 Main tokens)
swarm stop [id]                                   # Stop run PGID and print safe resume commands
swarm clean [id | --all]                          # Remove finished/stopped state & stray worktrees
```

## Completion, Failure & Landing

- **Clean completion:** The orchestrator lands verified worker branches onto `swarm/<id>` and writes `$SWARM_DIR/report.md`, which automatically stops the runner and prunes ephemeral worktrees while keeping branch `swarm/<id>` intact for review or merge.
- **Deep inspection on demand:** `report.md` cites `#seq` post IDs, commit SHAs, and `$SWARM_DIR/artifacts/` paths; only pull them if the user asks to drill deeper.
- **Crash or stop:** If a run fails or stops before `report.md` exists, `swarm result` returns the exit status and a bounded 20-line tail rather than dumping raw logs.
- **No concurrent `--resume`:** Live steering always goes through `swarm post`; only run interactive `--resume` takeover commands after `swarm stop`.
- **Auto-resolution:** Omitting `[id]` or `--run id` resolves to the latest active run in the current repository.
