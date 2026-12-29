# skills

Personal collection of reusable agent skills following the `skills/<skill-name>/SKILL.md` layout.

## Included Skills

| Skill | Description |
| --- | --- |
| [`codex-handoff`](skills/codex-handoff/SKILL.md) | Delegate a focused code modification or ops/deployment task to Codex via `codex app-server --stdio` (`scripts/codex_handoff.py`) so threads appear live in Codex Desktop under the matched project group. |
| [`dag-flow`](skills/dag-flow/SKILL.md) | Plan multi-phase refactors or deliveries as a dependency DAG of parallel waves with disjoint file ownership, isolated Git staging clones, independent verification/merging, and atomic cutover. |
| [`codex-phased-delivery`](skills/codex-phased-delivery/SKILL.md) | Plan multi-phase deliveries as a dependency DAG, run independent phases in parallel across concurrent `codex app-server --stdio` sessions with delegator-chosen effort, independently verify and merge each wave, and deploy atomically. |

## Testing

```sh
python3 skills/codex-handoff/scripts/test_codex_handoff.py -v
```
