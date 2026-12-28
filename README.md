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

`control-codex/bin/codexctl` provides `find`, `state`, `msgs`, `tools`, `list`, `send`, and `deliver`. The base helper uses `sqlite3`, `jq`, and the `codex` CLI. Delivery uses Python 3.10+ with `websockets>=12` and a reachable local Codex app-server owner.

Run this from the sending Codex session to queue a message for another local thread.

```sh
codexctl deliver '<target UUID, short ID, or exact title>' --from-current --wake 'Message text'
```

`--from-current` reads `CODEX_THREAD_ID` from the caller's environment, includes it above the message in the recipient's transcript, and returns it as `senderThreadId` in the initial JSON receipt. This is local message attribution.

Use `--context` in place of `--wake` to save context on an idle, loaded thread without starting a turn. If delivery returns exit 2, use `codexctl deliver '<target>' --check '<clientId>'` to look up the receipt without sending again.
