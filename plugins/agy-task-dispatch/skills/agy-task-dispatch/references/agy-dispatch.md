# AGY 会话委托

## 派单参数

`taskboard agy T-xxx JSON` 与 `taskboard lead T-xxx JSON` 的创建参数均为对象。
下表列出全部可选字段，除复用外均为非空、可打印的单行字符串，不能含 HTML 注释起始符。

| 适用命令 | 字段 | 含义 |
|---|---|---|
| agy、lead | 工作区 | 授权目录，用于匹配 projectId |
| agy、lead | 项目ID | 显式指定 projectId，优先于目录匹配 |
| agy、lead | 本轮、范围、输入、验收 | 本次目标、权限边界、材料位置、可验证标准 |
| agy | 推理强度 | low、medium、high、xhigh、max |
| agy | 继承 | 同一责任范围内另一非项目总单的任务编号 |
| agy | 复用 | JSON 布尔值，false 强制新开，true 仍须健康检查 |

`lead` 另接受完整回执对象 `{"threadId":"<会话ID>","turnId":"<轮次ID>"}`，只登记已有负责人，不得混用创建字段。
仅 AGY 入口可派负责人，强度由 lead_effort 决定（默认 high，对应 gemini-4-neon-high）。

```sh
taskboard lead T-123 '{"工作区":"/path/to/repo","本轮":"拆分并交付","范围":"仅指定模块","输入":"需求文档","验收":"独立复核结果"}'
```

## 强度与会话

AGY 执行会话与项目负责人默认推理强度均为 `high`（`default_effort` / `lead_effort`，对应 `gemini-4-neon-high`）；执行会话仅极简单明确任务按需降档至 `low` / `medium`。
极难问题常规上限为 `xhigh`，`max` 仅在罕见且收益明确时使用。
Neon / Carbon 映射可在 `config.json["hosts"]["agy"]["models"]` 配置，禁止写死模型编号。

一任务一会话，续办先核清上一轮并用 resolve 处理未决决定。
仅紧密关联且允许共享上下文时指定继承。
核心检查占用、轮数、上下文、年龄、跨任务数和运行状态，返回 session_action 和 session_reason。
create_new 通过 CreateConversation 新开，轮换时自动带上交接摘要。
resume 需要近期侧车心跳和完整日志，写入 agy_outbox 的 agy_resume 等待投递。
核心原子登记 AGY委托，勿手工补写或重复发送。
派发后立即回复结束，禁止轮询、睡眠或定时等待。

## 执行会话的分工

非代码任务由受派 AGY 会话直接完成。
`code_delegate="codex"` 时，常规代码、构建和测试通过 `~/.agents/skills/codex-phased-delivery/scripts/codex_handoff.py` 轻量单次委托，无需克隆或 staging；**委托给 Codex 的默认推理强度为 `medium`**，仅在判断问题特别难（如复杂跨模块架构、并发/状态机、隐蔽根因或验收返工）时主动上调（`high`、`xhigh`、`max`），执行会话须核对差异和测试证据。
微小配置或几行调整可自行完成。
仅多阶段并行或修改运行中服务及其现场状态时使用完整 codex-phased-delivery（隔离 staging、分波执行、原子部署），各波委托同样以 `medium` 为默认推理强度，仅难题主动上调。
`code_delegate="self"` 时全部自行完成，禁止转派 Codex。

**高耗 Token 任务自动路由**：AGY 执行会话遇到特别耗 Token 的工作时，自动按 `gemini-subagent` 技能（MCP 或无 MCP 时的 CLI）路由给 VM 中的 `gemini-subagent` 执行，并由本执行会话读取摘要与关键证据后独立核验、汇总回传。
- **适用边界**：大仓库/多文件源码深读与审查、长文档或日志综合分析、大范围研究对比、多轮对抗复核、可并行拆分的重型有界编码/测试等会显著消耗宿主上下文的任务（满足 `gemini-subagent` 预检条件）。
- **挂载外源码的脱敏暂存**：目标源码不在 VM 共享挂载内但可独立只读分析时，不放宽 VM 挂载目录，改为仅将纯源码/文档（`git clone --no-hardlinks` 或只拷贝纯代码文件，严禁带入 `.env`、密钥、凭据、私有配置或运行态数据库）暂存到已挂载共享目录（按 `get_subagent_health`/`vm-doctor` 返回的 `effective_dispatch_roots`）下的临时工作目录交由 `gemini-subagent` 分析，分析结束后务必清理该临时目录。
- **不适用边界**：简单查询、微小改动、交互式调试、依赖宿主本地专用工具/凭据/SSH/浏览器/钉钉/邮件/日历或外网推送的操作，以及 VM 健康检查未通过的场景（遇阻塞如实上报，不擅自放宽权限）。

执行会话（含其路由的 `gemini-subagent` 子任务）严禁读写看板、调用 `taskboard worker`/`audit`、另设负责人、扩大原授权边界或自行唤醒入口。

## 核对输出

优先查看 `taskboard brief T-xxx --full` 中已收取的 1200 字回传摘要；摘要已足够转达时直接 `resolve` 结案，无需读原会话日志。
仅在摘要被截断且确需完整末条正文时，读取 `~/.gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl` 的**最后一行**（例如 `tail -n 1`，或按 `end_step_index` 定位），**严禁从第 1 行起分页通读整份日志**。
若该行含 `truncated_fields`，再按对应 `step_index` 读取同目录 `transcript_full.jsonl` 对应行。
禁止使用 `read_thread`。
