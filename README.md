# agents_utils

Small tools for working with coding agents.

| Folder | What it is |
|---|---|
| [`cold-cache-gate/`](cold-cache-gate/) | A Claude Code hook that stops a subagent from losing its prompt cache in one long Bash call. |
| [`claude-usage-guard/`](claude-usage-guard/) | Claude Code hooks and helpers that pause an agent loop before it runs into your usage limit, and keep multi-agent runs from sitting idle after one. |
| [`.claude/commands/`](.claude/commands/) | Slash commands for Claude Code: commit message, spec, bug fix, new feature, refactoring, tests, Google Docs comments to Markdown. |
| [`.cursor/commands/`](.cursor/commands/) | Commands for Cursor: spec, test refactoring, aligning a UI with a Figma screenshot. |

Each tool has its own README with the install steps.

The hooks run from the folder you cloned, and keep their settings, switches and logs outside it, in `~/.claude/<tool>/`. So the clone holds all the code and none of your data, and `git pull` is the update.

Keep that clone on a branch that holds the hooks you installed: a hook whose file is missing makes Claude Code refuse every call the hook watches. To stop using a hook, remove it with its installer first.

## License

MIT
