# Rules for agents working in this repository

This repository is public.

- **Code here, data elsewhere.** A tool keeps its settings, switches, logs and measurements in `~/.claude/<tool>/` (or the folder its environment variable names), never in this repository. Do not add a file that a run of the tool writes.
- **Nothing of the owner's machine or other work.** No home paths, account names, e-mail addresses, session ids, names of other projects, or numbers measured on real use. Defaults are written from `~`. Tests use invented names (`/Users/someone`, `example.com`).
- **A tool's installer touches only its own entry** in `~/.claude/settings.json`, and keeps a copy of the file as it was.
- **The hooks here run live from this clone.** A change to `gate.py` of either tool takes effect on the owner's machine at once, before any commit. Run the tool's tests before you save such a change, and do not loosen a limit unless the owner asked for exactly that.
- **Never check out a state without the hooks in that clone.** When a hook's file is missing, `python3` ends with exit code 2, and Claude Code reads that as a refusal: every tool call the hook matches is refused in every session. Work on another branch in a separate `git worktree`. After a merge, `git fetch origin main:main` first and `git switch main` second. `gh pr merge --delete-branch` switches the branch by itself, so do not use that flag there.
- **Python 3.9, standard library only** for anything a hook runs: hooks start under `/usr/bin/python3`.
- Each tool has its own README and tests: `python3 -m pytest cold-cache-gate/tests`, `python3 -m pytest claude-usage-guard/tests`.
