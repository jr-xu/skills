---
name: codex-handoff
description: >-
  Delegate a single-turn, focused concrete code modification (feature
  implementation, bug fix, refactor, or directly accompanying test code) or
  ops/deployment task to Codex via `codex app-server --stdio` using the shared
  `codex_handoff.py` launcher (including resuming an existing Codex Desktop
  thread) so the session appears live in Codex Desktop under the matched project
  group. Do not use for pure analysis, reviews, audits, planning, or standalone
  docs; focuses strictly on single-task Codex execution and does not cover
  multi-phase planning, branch merging, or cutover orchestration.
---

# Codex Handoff

Delegate one focused concrete code modification or ops/deployment task to Codex
via `codex_handoff.py`.

## Core Rules

1. **Code edits & ops/deployment only**: Delegate only concrete code edits
   (with directly accompanying test code) or ops/deployment tasks in explicitly
   owned files/targets. Handle research, analysis, planning, reviews/audits,
   standalone docs, and independent host verification directly yourself.
2. **Always use `codex_handoff.py` (`codex app-server --stdio`)**, never
   `codex exec`, so sessions persist with `source='vscode'` in Codex Desktop.
   Fall back to `codex exec -s workspace-write` only if `app-server` is
   unavailable or the user explicitly requests it.
3. **No recursion**: If you are Codex executing a delegated task, do the work
   directly — never invoke `codex_handoff.py` or `codex exec` recursively.
4. **Scope & workspace rules**: Keep this skill focused on single-task handoff
   (leave multi-phase planning, branch merging, and cutover orchestration to the
   caller). Always honor the active repository's `AGENTS.md` alongside prompt
   limits.

## Step 1: Prepare Prompt & Parameters

Write a self-contained prompt with:
- Exact goal and **owned files/targets** to edit or operate on.
- **Read-only whitelist / forbidden touches** (including sibling-owned files in
  parallel waves and live services that must not move).
- Required **acceptance commands** and expected output.

Parameters:
- **`--effort`** (`medium | high | xhigh | max`; default `high`, honoring any
  explicit user preference):
  - `medium`: well-scoped mechanical refactors, simple wiring, targeted test code.
  - `high`: standard features, multi-file edits, moderate integration (default).
  - `xhigh`: complex cross-module, concurrency/locking/migration, subtle bugs, or rework.
  - `max`: highest-stakes state machines, protocol/data invariants, or stubborn bugs.
- **`--sandbox`**: `workspace-write` (add `--network` only when explicitly
  required; fall back to host execution if sandbox/ACL blocks live ops).
- **`--title`**: Short sidebar title (e.g., `Phase 1A: ...` or ≤ 24 Chinese
  chars); auto-derived on new threads if omitted.

## Step 2: Invoke [scripts/codex_handoff.py](./scripts/codex_handoff.py)

Use the skill-bundled script `~/.gemini/config/skills/codex-handoff/scripts/codex_handoff.py`
(`~/.agents/skills/codex-handoff/scripts/codex_handoff.py` and optional
`~/.gemini/tools/codex_handoff.py` resolve to the same file when linked).
Use `python3` on macOS/Linux, or `uv run --no-project python` on Windows when
`python3` is a Store stub:

```sh
python3 ~/.gemini/config/skills/codex-handoff/scripts/codex_handoff.py \
  --cwd "<workspace_dir>" \
  --title "<short sidebar title>" \
  --effort "<medium|high|xhigh|max>" \
  --sandbox "workspace-write" \
  --prompt-file "<task_prompt.md>" \
  -o "<task_reply.md>" \
  --meta-file "<task_meta.json>"
```

- **Optional model**: omit `--model` to follow `~/.codex/config.toml`, or pass
  `--model "<model_id>"` to override.
- **Single-task variants**: `--prompt "<text>"` or `--stdin` instead of
  `--prompt-file`; `-o` and `--meta-file` are optional.
- **Isolated staging / concurrent clones**: replace `--cwd` with
  `--workdir "<staging_task_i>" --project-fallback "<project_root>"`, pass
  `--output-file` and `--meta-file`, and launch independent tasks concurrently
  as parallel background commands.
- **Resume existing thread**: add `--thread-id "<id>" --fallback-new-thread`
  (auto-starts a fresh thread if Codex Desktop holds an active writer lock).
- **Live metadata check**: whenever passing `--meta-file` on a background run,
  verify it right after launch (`verifiedSource='vscode'`, `verifiedCwd`,
  `verifiedEffort`, `status`) and share active `threadId`s + `--effort` levels
  with the user.
- **Guarantees & flags**: enforces `--effort` validation, Desktop project
  grouping, `[Workspace Scope]` (when `workdir != project_root`) +
  `writableRoots=[workdir]`, and atomic
  `<meta_file>` (`status="running"` -> final); supports `--dry-run`,
  `--rename-only --thread-id <id> --title <name>`, `--timeout <sec>` (default
  `1800`), `--show-stream`, and `--json`.

## Step 3: Independent Acceptance & Sandbox Fallback

1. Never trust self-reports alone: inspect `git status`, `git diff`, and any
   new untracked files (for Git repos) or target state & smoke checks (for
   non-Git ops/deployment targets), confirm edits stayed inside owned scope,
   and run acceptance commands on the host.
2. If the executor sandbox hits ACL/permission blocks (e.g., Windows
   `workspaceWrite` ACL or macOS `sandbox-exec`), never elevate or bypass — let
   Codex finish code and synthetic tests inside the sandbox, then run the
   whitelisted host checks yourself.
3. Report `threadId`, `--effort`, key diff summary, and verification results
   concisely (plus `meta` status when written).
