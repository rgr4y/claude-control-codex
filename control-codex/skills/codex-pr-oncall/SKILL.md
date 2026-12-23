---
name: codex-pr-oncall
description: Self-paced on-call loop over a repo's open PRs worked by Codex sessions — review PRs when they leave draft, nudge stalled workers via `codex queue`. Use for "watch PRs and nudge Codex workers".
---

# PR on-call for Codex workers

**Shortcut:** `"${CLAUDE_PLUGIN_ROOT}/bin/codexctl"` wraps all of this — `find|state|msgs|tools|list|send <ref>`, where ref = thread uuid, PR number, or chat title. `codexctl --help`. The raw commands below are what it runs.

Builds on `codex-session-read` (find/read) and `codex-session-send` (nudge). Run under `/loop` (dynamic) in one Claude session; it dies with that session.

## State file (scratchpad)

```json
{"reviewed": {"<pr>": "<headSha>"}, "nudged": {"<pr>": "<iso>"}, "ignore": [], "ignore_draft_idle": []}
```

## Each tick

1. `gh pr list --state open --json number,isDraft,headRefName,headRefOid,updatedAt,statusCheckRollup`
2. **Review** — non-draft, head sha ≠ `reviewed[pr]`, CI no longer pending: review `gh pr diff` at the project's bar (here: v1 parity + breaking changes only, no nits). Record the sha. Findings ≥ Medium → send to that PR's worker. Never post to GitHub, never merge.
3. **Stall** — open, not ignored, and either (failing CI or unresolved threads, no new commit 45+ min, worker idle) or (draft idle 90+ min). Skip if nudged in last 60 min.
4. **Nudge** — map PR → thread (`grep pull/<N>` in `~/.codex/sessions`), `codex queue` a specific message (what's red / which finding, "fix and push"), verify it landed. No thread found → tell the user, don't guess.
5. Report to the user only on: finding sent, nudge sent, blocked. Otherwise quiet.
6. `ScheduleWakeup` ~900s while CI is pending, ~1800s when idle.

## Judgment calls learned

- `[AT LAUNCH]`-style drafts are parked on purpose — idle ≠ stalled. Put them in `ignore_draft_idle`.
- `claude-review.yml` (or similar) may already auto-review on ready-for-review; this loop's review is the parity/breaking-change pass on top, routed to the worker, not GitHub.
- Ask once which old drafts to ignore; don't nudge long-dead branches.
