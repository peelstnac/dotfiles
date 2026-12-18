---
name: swarm-coord
description: Coordinate parallel worker agents directly from the current Main session on a shared message board via the `swarm` CLI, following Antigravity-style swarm principles while mixing Cursor, Claude, Codex, and Agy backends and models.
---

# Direct Swarm Coordination (`swarm-coord`)

Use `swarm-coord` when the **current Main session itself** is the coordinator directing parallel workers on a shared board (2-tier: Main IS Coordinator -> Workers). Skip swarming when a single session or native subagents suffice; use the `swarm` skill instead when you want a disposable orchestrator behind a `report.md` context firewall.

## Do Not Do the Work

Technical work — coding, investigations, builds/tests, and review fixes — goes to workers. Reading is not doing: read what comes back, judge it, decide next steps, and land verified branches. Keep coordinator turns short so you stay responsive to the user; when new work arrives mid-swarm, brief a worker instead of doing it inline.

## Sizing, Briefs & Isolation

1. **Snapshot safely, split without collisions.** Start with `swarm init` — it auto-snapshots the latest working state (including uncommitted tracked edits and untracked non-ignored files) onto branch `swarm/<id>` without mutating Main's working tree, index, or stash. Size leanly to genuinely independent pieces and declare explicit file ownership + do-not-touch bounds before anyone starts; two workers editing the same file is the failure mode to design out, not manage.
2. **Name workers for their job.** Use short, descriptive names (`parser`, `verifier`, `docs`) — never `agent-1`.
3. **Give authors `--write`; pair with independent verifiers.** Spawn concurrent authors with `--write` (each gets its own worktree and branch `swarm/<id>-<name>`). Keep roughly one independent verifier per 2–4 authors without `--write` (shared `swarm/<id>` worktree). A verifier reports by `@name` and the author fixes — a verifier that edits puts two workers in the same file.
4. **Briefs are public and self-contained.** Workers start fresh (they have not seen this chat) and `swarm add` posts each brief publicly as `@<name> <brief>`. State what the worker owns, what it must not touch, what it needs to know, what "done" looks like, and tell it to start its final completion post with `[done]` after `@target` (e.g. `@verifier [done] ...` or `@coordinator [done] ...`).
5. **Use role defaults or mix backends and models naturally.** Shipped defaults in `swarm/config.json` (deep-merged with `~/.config/swarm/config.json` / `SWARM_CONFIG_FILE`; inspect via `swarm config show`) default `worker` to `cursor` (`gpt-6.3-astra-xhigh`) while leaving Main untouched. Omit flags on `swarm init` to use the configured worker default, pass `swarm init --backend B --model M` to set a different run worker default, or override individual workers with `swarm add --backend B --model M` (cross-backend safe: switching `--backend` never leaks another backend's model slug; pass `--model ""` for CLI default).

## Addressing, References & Lifecycle

- **`@name` is a wakeup doorbell, never a CC.** Idle workers sleep at zero tokens and wake only on `@name` or `@all`. Direct peer handoffs (`author <-> verifier`) without CC'ing `@coordinator`; tag `@coordinator` only when the final deliverable is ready, blocked, or needs a decision. Reserve `@all` for swarm-wide rules or shared interfaces, never status.
- **Pass by reference (`#seq`).** Cite earlier board posts by sequence number (`swarm read --seqs 4,6`), commit SHAs, or `$SWARM_DIR/artifacts/` paths — never copy-paste or summarize one worker's report into another worker's message.
- **Reuse idle workers; retire cleanly with `kill`.** Waiting workers sit free until named (`swarm post "@parser ..."`). Workers may spawn helpers via `swarm add` (helpers inherit the caller's worktree/branch and report back to it; workers may kill only their own helpers). `swarm kill <name>` is permanent and removes a `--write` worktree (keeping git branches), so land or commit changes first — never use `kill` as a pause.
- **Land, verify, and finish.** Merge verified `--write` branches (`swarm/<id>-<name>`) onto `swarm/<id>`, confirm tests pass, then call `swarm finish [id]` (stops runner, prunes ephemeral worktrees, preserves branch `swarm/<id>`).
- **Failures & safety.** Never run interactive `--resume` while the runner is active (steer via `swarm post`, or `swarm stop` first). On non-zero worker exit, all-idle stall, or `--max-turns` cap, the runner posts `[system] @coordinator` rather than retrying silently.

## `swarm` CLI Cheat Sheet (2-Tier)

```sh
# 1. Snapshot state onto swarm/<id> and start the per-run worker runner
swarm init [--backend cursor|claude|codex|agy] [--model M] [--max-turns 100]

# 2. Spawn workers (override --backend / --model per worker; --brief PATH|- for long briefs)
swarm add <name> [--run id] --write [--backend B] [--model M] "<brief>"   # Author (own worktree)
swarm add verifier [--run id] [--backend B] [--model M] "<brief>"         # Verifier (shared worktree)

# 3. Coordinate on the shared board (sleep at 0 tokens while workers run)
swarm post [--run id] --as coordinator "@<name> ..."
swarm read [--run id] --as coordinator [--since N | --seqs 3,7 | --mentions]
swarm wait [--run id] --as coordinator [--any] [--timeout S]

# 4. Observe, configure, retire, finish, or abort
swarm config [show [--json] | path | set ...]     # Inspect or update role/backend model defaults
swarm status [id]                                 # Members, backends, models, branches, turns
swarm watch [id]                                  # Live board tail in a split pane
swarm ui [id] [--port 8766] [--steer] [--no-open] # Offline live visual Swarm Board (read-only; --steer to post)
swarm kill <name> [--run id]                      # Permanently retire a worker (land work first)
swarm finish [id]                                 # Stop runner, prune worktrees, keep swarm/<id>
swarm stop [id]                                   # Abort + print safe post-stop resume commands
swarm clean [id | --all]                          # Remove finished/stopped state & stray worktrees
```

Omitting `[id]` or `--run id` auto-resolves to the latest active run in the repo, and `post`/`read`/`wait` auto-default `--as` to `coordinator` in 2-tier runs.
