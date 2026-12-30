# skills

Personal collection of reusable agent skills and plugins following `skills/<skill-name>/SKILL.md` and `plugins/<plugin-name>/plugin.json`.

## Included Skills

| Skill | Description |
| --- | --- |
| [`codex-handoff`](skills/codex-handoff/SKILL.md) | Delegate a focused code modification or ops/deployment task to Codex via `codex app-server --stdio` (`scripts/codex_handoff.py`) so threads appear live in Codex Desktop under the matched project group. |
| [`dag-flow`](skills/dag-flow/SKILL.md) | Plan multi-phase refactors or deliveries as a dependency DAG of parallel waves with disjoint file ownership, isolated Git staging clones, independent verification/merging, and atomic cutover. |
| [`codex-phased-delivery`](skills/codex-phased-delivery/SKILL.md) | Plan multi-phase deliveries as a dependency DAG, run independent phases in parallel across concurrent `codex app-server --stdio` sessions with delegator-chosen effort (default `medium`), independently verify and merge each wave, and deploy atomically. |
| [`codex-task-dispatch`](skills/codex-task-dispatch/SKILL.md) | Dual-host (Codex + Antigravity) async task dispatch, shared TaskBoard state engine, background refresher, independent review gates, and local monitoring dashboard. |

## Included Plugins

| Plugin | Description |
| --- | --- |
| [`agy-task-dispatch`](plugins/agy-task-dispatch/plugin.json) | Antigravity plugin pairing with `codex-task-dispatch`: dynamic `PreInvocation` identity & read-only guard hook, persistent refresh/outbox Sidecar, concise hub rules, and AGY dispatch skill docs. |

## Testing

```sh
python3 skills/codex-handoff/scripts/test_codex_handoff.py -v
python3 -m unittest discover -s skills/codex-task-dispatch/tests -q
PYTHONPATH=skills/codex-task-dispatch python3 -m unittest discover -s skills/codex-task-dispatch/dashboard/tests -t skills/codex-task-dispatch -q
python3 -m unittest discover -s plugins/agy-task-dispatch/sidecars/taskboard-sidecar -q
```
