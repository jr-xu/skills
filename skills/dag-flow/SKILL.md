---
name: dag-flow
description: >-
  Plan multi-phase refactors or deliveries as a dependency DAG of parallel
  waves with disjoint file ownership, isolate concurrent tasks in self-contained
  Git staging clones (`git clone --no-hardlinks`), dispatch independent tasks
  concurrently to the best-fit executor available, independently verify and
  merge each wave before advancing, and deploy atomically when touching live
  targets. Skip for single focused tasks.
---

# DAG Flow

Runbook for multi-phase changes structured as parallel, gated execution waves.

## Core Principles

1. **Parallelize independent work by default** via a dependency DAG of waves
   with disjoint file ownership, rather than an artificial serial queue.
2. **Keep orchestration decoupled from executors**: assign each task to the
   best-fit executor available in the environment (delegated external agent,
   subagent, workflow, or direct execution), following that executor's own
   invocation and boundary rules.
3. **Isolate live targets and concurrent writers**: never edit live running
   targets in-place or share a mutable working directory across concurrent
   tasks; use self-contained staging clones, merge independently, and
   deliver/cut over cleanly.
4. **Never trust self-reports**: read the full `git diff`, run unsandboxed
   tests (including post-merge integration tests), and dry-run against a
   read-only live-state copy when compatibility matters.

## Step 1: Align & Write the DAG Plan

1. Inspect real code and live runtime state first (don't ask facts verifiable
   locally).
2. Align priorities, hard boundaries, and migration strategy (progressive
   cutover vs clean break).
3. Write a phased plan artifact as a **DAG of execution waves** (e.g.,
   `Wave 0: Phase 0` -> `Wave 1: Phase 1A || Phase 1B` -> `Wave 2: Phase 2`):
   - Split large phases into parallel sub-tasks (`1A`, `1B`, ...) whenever
     modules, layers, or test suites are independent.
   - For every task specify: `depends_on`, **owned files/directories**,
     **forbidden touches**, and **assigned executor**. Same-wave tasks MUST
     have disjoint write scopes; move shared contracts to an earlier wave or
     serialize via `depends_on`.
   - Document (when applicable) live runtime paths, in-flight formats, rollback
     strategy, and wave gates (e.g., wait for an active workload before dropping
     compat shims).

## Step 2: Prepare Isolated Staging

1. Keep one canonical staging Git repo (`<staging_main>`): start from a clean
   branch (or, when the target is not a Git repo or runs live in-place, copy it
   excluding large caches/data dirs into `<staging_main>` and run
   `git init && git add -A && git commit -m "baseline"`).
2. For parallel waves ($K > 1$), create one self-contained clone per task from
   `<staging_main>`'s latest accepted commit:
   ```sh
   git clone --no-hardlinks "<staging_main>" "<staging_task_i>"
   git -C "<staging_task_i>" checkout -b "phase-<id>"
   ```
   Prefer `--no-hardlinks` over sharing `<staging_main>` or `git worktree` so
   `.git` stays inside each writer's sandbox with no lock or cache contention.
   Because clones omit gitignored local environments/data (`.venv`,
   `node_modules`, `.env`, datasets), reuse shared environments/data strictly
   read-only (never write to them) or specify explicit env setup in task briefs.
   Single-task waves ($K = 1$) may use `<staging_main>` directly.
3. Only when live processes or persistent state could be affected: snapshot the
   target and critical state (under any owning lock) to a timestamped backup
   directory, and audit immovable external runtime paths (symlinks, scheduled
   tasks, hooks, running commands) to list in task briefs.

## Step 3: Dispatch Wave Tasks

1. Write a self-contained brief per task: goals, owned files/targets,
   **forbidden touches** (explicitly listing sibling-owned files), upstream
   contracts, runtime/compat red lines, and required tests.
2. Launch all independent tasks in the wave **concurrently**: give each writer
   its own `<staging_task_i>` clone (plus the live project root reference if
   the executor groups sessions by project), and follow the chosen executor's
   own invocation, tracking, and reporting rules.
3. Wait reactively (no tight polling); start Step 4 per-task audits early as
   individual tasks finish.

## Step 4: Independent Acceptance & Wave Integration

1. **Diff & boundary audit**: inspect `git status`, full production `git diff`,
   and all newly created untracked files in each task clone (confirm no stray
   artifacts), verify the live project root is untouched and ownership is
   disjoint across siblings, and hunt for permission/shebang, append/truncate,
   hot-deploy compat, and doc-vs-code drift issues.
2. **Per-task unsandboxed tests**: run tests outside any nested sandbox so
   OS-level checks genuinely execute and pass 100%.
3. **Parallel wave merge & integration** ($K > 1$): stage only audited changes
   and commit each accepted task on its branch, merge into `<staging_main>`,
   resolve any conflict/interface mismatch explicitly (never guess), run the
   **full unsandboxed test suite** on `<staging_main>`, then remove temporary
   task clones:
   ```sh
   git -C "<staging_main>" fetch "<staging_task_i>" HEAD
   git -C "<staging_main>" merge --no-ff FETCH_HEAD -m "Merge phase-<id>"
   ```
4. **Live-data dry-run** (when touching live tools/state): copy live state
   read-only under lock into a temp dir and verify validation, migration
   parity, hot-deploy hooks, idle vs dirty behavior, and E2E flows.
5. **Targeted rework**: re-dispatch only failing tasks (keeping accepted
   siblings intact unless an interface changed; escalate reasoning depth/effort
   when supported and warranted) and re-verify both task and merged wave. Never
   wave through partial failures.

## Step 5: Deliver / Cut Over & Gate Check

Only after 100% pass on `<staging_main>`:
1. Ensure clean commit(s) for the accepted phase/wave on `<staging_main>`.
2. Apply the delivery/cutover path that fits the target (directly or via a
   delegated ops executor with explicit lock and target boundaries; host
   fallback if sandbox/ACL blocks live targets):
   - e.g., merge into the target branch or open a PR / CI run;
   - e.g., for local live targets, deploy atomically under lock via temp file +
     `fsync` + `os.replace` (preserving executable bits), remove retired files,
     clear stale build/bytecode caches, and run any one-time migration;
   - e.g., for remote or containerized services, run the target's build and
     release pipeline with rollback ready.
3. Run independent post-delivery verification appropriate to the target (e.g.,
   CI status, live read-only smoke checks, or installed test suite).
4. Check next-wave gates: launch newly unblocked phases together as the next
   wave, or pause cleanly with health/backup status if gated on live workloads.

## Platform & Workspace Notes

- **Windows hot-deploy file locking**: `os.replace` raises `PermissionError` /
  `WinError 32` on files held open by running processes (exes, DLLs, active
  SQLite DBs); pause/gate owning processes before cutover.
- **Workspace concurrency rules**: Always honor stricter repository rules
  (e.g., repository `AGENTS.md` concurrency or freeze rules).
