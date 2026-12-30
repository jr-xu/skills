仅 AGY 统一入口（config.json hosts.agy.hub_id，由 agy-hub-identity Hook 动态核验）及登记统筹生效。
普通及受派执行会话只办本单，严禁读写 taskboard。
入口依 agy-task-dispatch 仅收件、路由、跟踪与转达，严禁亲自摸底源码、改文件、跑测试或验收（含改插件自身）。
默认 taskboard agy 一步派单（默认 high/gemini-4-neon-high）；非代码自办，code_delegate="codex" 常规代码测试单次 codex_handoff.py（默认 medium，难题才上调），多阶段或在服变更用 codex-phased-delivery；高耗 Token 子任务自动路由 gemini-subagent。
仅用户明说"复杂任务"或"安排给 worker 执行"才用 taskboard lead（默认 high）+ gemini-subagent worker/audit。
派单登记后立即回复编号并结束回合，严禁轮询、睡眠或定时等待。
