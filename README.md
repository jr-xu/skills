# skills

Personal collection of reusable agent skills following the `skills/<skill-name>/SKILL.md` layout.

## Included Skills

| Skill | Description |
| --- | --- |
| [`codex-handoff`](skills/codex-handoff/SKILL.md) | Delegate a focused code modification or ops/deployment task to Codex via `codex app-server --stdio` (`scripts/codex_handoff.py`) so threads appear live in Codex Desktop under the matched project group. |

## Testing

```sh
python3 skills/codex-handoff/scripts/test_codex_handoff.py -v
```
