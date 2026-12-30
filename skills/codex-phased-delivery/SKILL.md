---
name: codex-phased-delivery
description: >-
  Plan multi-phase deliveries as a dependency DAG, run independent phases in
  parallel across concurrent `codex app-server --stdio` sessions with
  delegator-chosen effort (`medium`, `high`, `xhigh`, `max`), independently
  verify and merge each wave, and deploy atomically. Use when planning phases
  to hand off to Codex for implementation.
---

# Codex Phased Delivery & Acceptance

Orchestrate multi-phase engineering changes where **you own planning,
dependency scheduling, isolated staging, independent acceptance, integration,
and deployment**, and **Codex owns isolated per-phase/per-task implementation**
in Codex Desktop-visible sessions.

## Core Principles

1. **Always use `codex app-server --stdio` (never `codex exec`)** so every
   delegated session persists with `source='vscode'` and appears live in the
   Codex Desktop sidebar.
2. **Parallelize independent work by default.** Model phases and sub-tasks as a
   dependency DAG grouped into execution waves, not an artificial serial queue.
   Whenever two or more phases (or sub-tasks within a phase) have no
   upstream/downstream dependency and can be given disjoint file ownership,
   delegate multiple Codex tasks concurrently in the same wave.
3. **Choose reasoning effort intentionally per delegated task.** The delegator
   explicitly selects `--effort` for each Codex task from the allowed range
   `medium`, `high`, `xhigh`, `max` based on task complexity, ambiguity, and
   blast radius (honoring any explicit user preference).
4. **Never let Codex edit live running targets in-place** when daemons, cron
   jobs, or active workers depend on them, and **never let concurrent Codex
   tasks share the same mutable working directory**. Always use isolated
   staging Git repos (one isolated clone per concurrent task), verify and merge
   independently, then deploy atomically.
5. **Never trust self-reports as acceptance.** Always read the production
   `git diff`, run full tests outside Codex's nested sandbox (including
   combined integration tests after merging parallel tasks), and run a
   read-only live-data dry-run when state/schema compatibility matters.

## Step 1: Align & Write the Dependency-Aware Phased Plan

1. Inspect the real codebase and live runtime state first (do not ask the user
   facts you can verify locally).
2. Align priorities, hard boundaries, and migration strategy with the user
   (e.g., in-place progressive cutover vs clean break).
3. Produce a phased plan artifact structured as a **DAG of execution waves**
   (e.g., `Wave 0: Phase 0` -> `Wave 1: Phase 1A || Phase 1B` -> `Wave 2: Phase 2`):
   - **Maximize safe parallelism**: Place phases with no dependency on each
     other in the same parallel wave. If a large phase contains independent
     modules or layers (e.g., separate services, endpoints, frontend views, or
     isolated test/doc tracks), split it into parallel sub-tasks (`1A`, `1B`,
     ...) so multiple Codex sessions can execute them simultaneously.
   - **Explicit dependencies & disjoint ownership**: For every phase/task, list
     `depends_on`, **owned files/directories**, and **forbidden touches**.
     Tasks in the same parallel wave MUST have disjoint file-write scopes; if
     two tasks must modify the same shared interface or file, either put the
     interface contract in an earlier foundation wave or serialize them via
     `depends_on`.
   - **Per-task reasoning effort**: Assign each task a planned `--effort` in
     `{medium, high, xhigh, max}` with a short rationale.
   - **Compatibility red lines & gates**: Document live runtime paths,
     in-flight formats, rollback strategy, and gate conditions between waves
     (e.g., wait for an active workload to finish or pause before deleting
     legacy compat shims).

## Step 2: Prepare Isolated Staging & Backup

Before each wave:
1. Snapshot the live target directory (and critical state files, under any
   owning file lock) to a timestamped backup directory.
2. Maintain one canonical staging Git repo (`<staging_main>`):
   - For the initial wave, copy the target into `<staging_main>` and run
     `git init && git add -A && git commit -m "baseline"` (or start from a
     clean branch of the repository) so every phase/wave yields a clean diff
     and commit history.
3. **Isolate each concurrent task in a parallel wave ($K > 1$)**:
   - Create one self-contained clone per concurrent task from `<staging_main>`'s
     latest accepted commit:
     ```sh
     git clone --no-hardlinks "<staging_main>" "<staging_task_i>"
     git -C "<staging_task_i>" checkout -b "phase-<id>"
     ```
   - Prefer `git clone --no-hardlinks` over sharing `<staging_main>` or using
     `git worktree`: each Codex turn runs inside `workspaceWrite` limited to
     `--workdir`, so a self-contained clone keeps `.git` inside `writableRoots`,
     eliminates shared `.git` lock contention, and isolates build/test caches
     across concurrent sessions.
   - A single-task wave ($K = 1$) can work directly in `<staging_main>` (or in
     a per-task clone merged back the same way).
4. Audit external runtime path invariants (symlinks, launchd plists, hooks,
   running subprocess commands) and list any paths that MUST NOT move yet in
   the task prompts.

## Step 3: Delegate Task(s) via `codex app-server --stdio`

1. Write a self-contained prompt file per task **in English** (including any
   follow-up rework prompts) specifying:
   - Exact task goals, **owned files**, and **forbidden touches** (for parallel
     waves, explicitly list sibling-owned files as forbidden so tasks do not
     collide).
   - Shared contract/interface assumptions established by prior waves.
   - Hard compatibility & runtime path red lines.
   - Required tests and self-check expectations.
2. **Select reasoning effort (`--effort`) for each task** (allowed values
   strictly: `medium`, `high`, `xhigh`, `max`):
   - `medium`: Default reasoning effort for delegated tasks (CLI default when
     unspecified) — routine implementation, mechanical refactors, UI/CRUD
     wiring, targeted docs, or tests. Keep `medium` unless the problem is
     judged genuinely difficult.
   - `high`: Escalate only when the problem is notably difficult (multi-file
     module redesign, non-trivial integration, or subtle edge cases).
   - `xhigh`: Complex cross-module architecture, concurrency/locking/migration
     logic, subtle bug fixes, or rework after a failed acceptance check.
   - `max`: Highest-stakes or deeply intricate reasoning (critical state
     machines, protocol invariants, security/data-integrity paths, or stubborn
     multi-factor bugs where maximum depth justifies extra runtime).
   - When the user explicitly asks for a specific effort level (globally or per
     phase), use that value as long as it is within `medium`, `high`, `xhigh`,
     or `max`.
3. Invoke the bundled launcher [scripts/codex_handoff.py](./scripts/codex_handoff.py)
   (use the script path inside this skill's directory, e.g.
   `<skill_dir>/scripts/codex_handoff.py` or
   `~/.agents/skills/codex-phased-delivery/scripts/codex_handoff.py`):

```sh
python3 "<skill_dir>/scripts/codex_handoff.py" \
  --workdir "<staging_dir_or_task_clone>" \
  --project-fallback "<active_workspace_or_registered_project_root>" \
  --title "<short sidebar title for this phase/task>" \
  --model "gpt-6.3-astra" \
  --effort "<medium|high|xhigh|max>" \
  --prompt-file "<task_prompt.md>" \
  --output-file "<task_reply.md>" \
  --meta-file "<task_meta.json>"
```

4. **Parallel wave launch**:
   - When a wave contains multiple independent tasks, launch **all of them
     concurrently** in the same turn (separate parallel background commands),
     each with its own `--workdir` (`<staging_task_i>`), `--prompt-file`,
     `--output-file`, `--meta-file`, distinct `--title` (e.g., `Phase 1A: ...`,
     `Phase 1B: ...`), and task-specific `--effort`.
   - Each invocation spawns an independent `codex app-server --stdio` process
     and starts a fresh `thread/start`, so all parallel sessions run
     concurrently without writer-lock conflicts and appear side-by-side in
     Codex Desktop under the matched project group.

What `codex_handoff.py` guarantees automatically:
- Validates `--effort` against `medium`, `high`, `xhigh`, `max` and passes it
  to `turn/start`.
- Handshakes `initialize` with honest `clientInfo` (`agent-handoffs`) ->
  persisted as `source='vscode'` (visible in Codex Desktop sidebar).
- Read-only matches `~/.codex/.codex-global-state.json` / `.sqlite`
  registered project roots and sets `cwd` on both `thread/start` and
  `turn/start` to the matched Desktop project root so every thread lands in the
  right sidebar group.
- Prepends `[Working Directory Scope]` pointing strictly to `--workdir` and adds
  `--workdir` to `sandboxPolicy.writableRoots`.
- Defaults to a fresh `thread/start` per task (and if `--thread-id` hits
  `already has an active writer` because Codex Desktop opened the thread,
  can automatically fall back to a fresh thread with `--fallback-new-thread`).
- Sets a clean sidebar title via `thread/name/set` and writes `<meta_file>`
  atomically with `threadId`, `effort`, `verifiedSource`, `verifiedCwd`, and
  `verifiedEffort`.

5. Immediately verify every launched task's `<meta_file>` (checking
   `verifiedSource='vscode'`, `verifiedCwd`, and `effort`), share all active
   `threadId`s (and their chosen `effort` levels) with the user so they can
   watch in Codex Desktop, and wait reactively for completions (no tight
   polling). If one task in a parallel wave finishes before its siblings, you
   may start Step 4 per-task auditing for it immediately while siblings finish.

## Step 4: Independent Plan Acceptance & Parallel Wave Integration

When a task or wave exits, run ALL checks yourself before deploying:
1. **Per-Task Diff & Boundary Audit**:
   - Inspect `git status` and full production `git diff` in each task's
     staging directory (`<staging_task_i>` or `<staging_main>`).
   - Verify the matched Desktop project root (if distinct from `--workdir`)
     has zero unintended edits (`git status`).
   - For parallel waves, confirm **disjoint file ownership** across sibling
     tasks (no unauthorized edits outside each task's owned scope).
   - Hunt for subtle failure modes: file permissions/shebangs (e.g.,
     `python -I`), POSIX append/truncate semantics, hot-deploy compatibility
     with already-running processes, and doc-vs-code drift.
2. **Per-Task Unsandboxed Test Run**:
   - Run tests outside Codex's nested sandbox in each task's staging directory
     so OS-level tests (e.g., macOS `sandbox-exec`) genuinely execute and pass
     100%.
3. **Parallel Wave Merge & Combined Integration Verification** (when $K > 1$):
   - Commit each accepted task cleanly on its branch in `<staging_task_i>`,
     then fetch and merge all accepted wave branches into `<staging_main>`:
     ```sh
     git -C "<staging_main>" fetch "<staging_task_i>" HEAD
     git -C "<staging_main>" merge --no-ff FETCH_HEAD -m "Merge phase-<id>"
     ```
   - If a merge conflict or cross-task interface mismatch appears, resolve it
     explicitly or delegate a focused integration/rework task rather than
     guessing.
   - Run the **full unsandboxed test suite** on the merged `<staging_main>`
     tree to verify all parallel changes work together.
   - Remove temporary per-task clones after the wave merges and passes.
4. **Real-Data Dry-Run & E2E Check** (when modifying live tools/state):
   - Copy live state read-only (under lock) into a temp directory.
   - Verify validation, migration parity, hot-deploy hooks, idle vs dirty
     behavior, and representative end-to-end flows against the merged
     `<staging_main>` tree.
5. **Targeted Rework or Pass**:
   - If any acceptance check fails, send a focused rework prompt to Codex for
     the failing task only (keeping already-accepted sibling branches intact
     unless an interface changed), stepping up `--effort` (e.g., `high` ->
     `xhigh` or `max`) when deeper reasoning is warranted, and re-verify both
     the reworked task and the merged wave. Never wave through partial failures.

## Step 5: Atomic Deploy & Gate Check

Only after the phase or merged wave passes 100% on `<staging_main>`:
1. Ensure `<staging_main>` has clean commit(s) for the accepted phase/wave.
2. Under the target's lock (if applicable), atomically deploy updated files
   via temp file + `fsync` + `os.replace` preserving executable bits, remove
   retired files, clear stale caches (`__pycache__`), and run any required
   one-time state migration under the same lock.
3. Run live read-only smoke checks and the installed test suite.
4. Check the gate conditions for the next wave:
   - Identify all remaining phases whose `depends_on` are now satisfied and
     launch them together as the next parallel wave (Step 2 -> Step 4).
   - If gated on an active external workload, pause cleanly, report current
     health and backup paths, and wait for the user's go-ahead.
