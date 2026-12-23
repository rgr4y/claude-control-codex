# control-codex

Claude Code plugin for headless control of Codex desktop/CLI sessions.

## Install

```text
/plugin marketplace add ~/workspace/claude-control-codex
/plugin install control-codex@control-codex
```

## Skills

| Skill | Use it to |
| --- | --- |
| `control-codex:codex-session-read` | Find a Codex session (PR, branch, title, uuid) and read its live state from local files. |
| `control-codex:codex-session-send` | Queue a message into an existing Codex session via `codex queue`. |
| `control-codex:codex-pr-oncall` | Self-paced `/loop` over open PRs: review on leaving draft, nudge stalled workers. |

## Helper

`control-codex/bin/codexctl` — `find|state|msgs|tools|list|send <ref>`. Read-only on Codex state except `send`. Requires `sqlite3`, `jq`, and the `codex` CLI.
