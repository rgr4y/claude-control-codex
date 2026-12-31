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

`control-codex/bin/codexctl` provides `find`, `state`, `msgs`, `tools`, `list`, `send`, `deliver`, `run`, `watch`, and `interrupt`. The base helper uses `sqlite3`, `jq`, and the `codex` CLI. `deliver`, `run`, `watch`, and `interrupt` use Python 3.10+ with `websockets>=12` and a reachable local Codex app-server owner. If no Python with `websockets` is found and `uv` is installed, `codexctl` sets one up with it.

Run this from the sending Codex session to queue a message for another local thread.

```sh
codexctl deliver '<target UUID, short ID, or exact title>' --from-current --wake 'Message text'
```

`--from-current` reads `CODEX_THREAD_ID` from the caller's environment, includes it above the message in the recipient's transcript, and returns it as `senderThreadId` in the initial JSON receipt. This is local message attribution.

Use `--context` in place of `--wake` to save context on an idle, loaded thread without starting a turn. If delivery returns exit 2, use `codexctl deliver '<target>' --check '<clientId>'` to look up the receipt without sending again.

### Install as a package

```sh
uv tool install codex-control   # or: pipx install codex-control
```

This puts `codexctl` on your `PATH`, with `websockets` included. `sqlite3`, `jq`, and the `codex` CLI still come from your system.

For Node projects, `npm install codex-control` links `codexctl` into `node_modules/.bin`.

### Headless turns for job runners

```sh
echo 'Prompt' | codexctl run --cwd DIR --sandbox read-only --approval never
codexctl watch THREAD_ID TURN_ID
codexctl interrupt THREAD_ID TURN_ID
```

`run` starts a new thread and turn, and `watch` reattaches to one. Both print one JSON event per line: `accepted`, `progress`, `alive`, `completed`. SIGTERM or SIGINT interrupts the turn; if the client dies any other way, the turn keeps running and `watch` can pick it up. Approval requests are declined. `run` refuses to start the turn if the server did not apply the requested sandbox, approval policy and directory.

## Release

Bump `version` in `control-codex/.claude-plugin/plugin.json` (the PyPI package reads it from there) and in `package.json`, commit, then push a matching tag:

```sh
git tag v1.1.2 && git push origin main v1.1.2
```

`.github/workflows/publish.yml` tests, builds, and publishes to PyPI through trusted publishing. npm is separate: run `npm publish`.
