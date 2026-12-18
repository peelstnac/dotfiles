# Dotfiles Agent Entrypoint (`https://github.com/peelstnac/dotfiles`)

Bundles **Rex** (`rex/`), the **`lab`** research CLI (`research/`, including standalone `lab pdf <paper.pdf>` with `rex forward open` for live remote LaTeX PDF viewing), the **`swarm`** multi-backend CLI (`swarm/`), **6 bundled skills** (`skills/*/SKILL.md`), and external skill pointers (`skills/external.json`, including [`CCFA-Skills`](https://github.com/mikubaka88/CCFA-Skills)).

When asked to set up a local machine or remote `ssh <host>` from this repo:

1. **Follow [`skills/host-setup/SKILL.md`](skills/host-setup/SKILL.md):** run read-only discovery first, then ask concisely in one batch only for missing host knowledge.
2. **Install locally or remotely:** locally clone this repo (default `${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles` or `~/dotfiles`) and run `./scripts/install-local.sh` (`--skip-external` if offline) to install the 15 local symlinks plus external skill repos from `skills/external.json` into `~/.agents/skills/` and `~/.claude/skills/`. For no-clone remote `ssh <host>`, follow Option B in `skills/host-setup/SKILL.md`.
3. **Add a short global agent note (non-destructive):** in whatever global instructions file the user's coding agent CLI(s) use (e.g., global `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Cursor rules, etc. — appending without overwriting existing content), add:
   `When conducting research, use lab (the research skill) and the installed CCF-A skills (ccf-*).`
4. **Finish & verify:** delegate Rex persistence to [`skills/rex-autorestart/SKILL.md`](skills/rex-autorestart/SKILL.md) and `~/.config/research/env.json` to [`skills/research-init/SKILL.md`](skills/research-init/SKILL.md), then run the verification checks in `skills/host-setup/SKILL.md`.

Never hardcode host-specific queues, mount paths, or secrets into this shared repository.
