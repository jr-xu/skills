---
name: agy-task-dispatch
description: 仅供 AGY 统一入口和已登记的项目统筹使用，负责共享看板上的收件、独立会话派发、项目分工、验收决策和异步回传。
---

# AGY 任务调度

先核对身份。
入口的 `ANTIGRAVITY_CONVERSATION_ID` 必须等于 `~/Library/Application Support/CodexTaskBoard/config.json` 中的 `hosts.agy.hub_id`，负责人须由入口登记在 `统筹`。
普通会话和受派执行会话只完成自身任务，禁止读写 taskboard。

入口读[入口路由](references/entry-router.md)，负责人读[项目统筹](references/project-lead.md)，派发字段见[会话委托](references/agy-dispatch.md#派单参数)。
完成 `taskboard agy`、`lead`、`worker` 或 `audit` 派发登记后立即回复并结束回合，严禁轮询、睡眠或设置定时器等待。
Sidecar 每秒处理 agy_resume 和 ding_message，每 15 秒收取 AGY 会话和 AGY 所属 VM 任务结果，通过 `agentapi send-message --as-user` 唤醒入口或负责人。

## 命令速查

下表省略前缀 `taskboard`。
T-xxx 用实际编号替换，JSON 为单个对象参数，也可用 `-` 从标准输入读取。
其他命令的字段约束以已安装共享核心的帮助和校验为准。

| 命令 | 用途 |
|---|---|
| `boot`、`boot --take`、`boot --resume` | 核对身份，--take 领取新结果，--resume 同时恢复未决项，二者互斥 |
| `boot --resume --expect-project T-xxx` | 负责人核对项目 |
| `find 关键词`、`find --all` | 查重、含归档列举 |
| `brief T-xxx [--full]`、`history T-xxx` | 当前记录、本轮详情、历史 |
| `running [--json]`、`check` | 在途概览、看板校验 |
| `add T-xxx JSON`、`update T-xxx JSON` | 建单、更新 |
| `agy T-xxx JSON`、`lead T-xxx JSON` | 一步派发执行会话或登记统筹 |
| `project T-xxx`、`plan T-xxx JSON` | 查看项目、登记计划 |
| `worker T-xxx JSON`、`audit T-xxx JSON` | 派执行、派独验 |
| `abort-round T-xxx JSON` | 单轮中止在途 VM worker/audit 轮次（保留任务单以便重派） |
| `resolve T-xxx JSON`、`submit T-xxx JSON` | 记录轮次决定、提交项目 |
| `cancel T-xxx JSON`、`reopen T-xxx JSON` | 取消、重开 |
| `prompt T-xxx [JSON]` | 查看委托提示 |
| `batch -` | 从标准输入读取由操作、编号、对象组成的三元组数组 |
| `codex T-xxx JSON` | 共享核心的 Codex 委托命令，AGY 入口默认使用 agy |
| `refresh --host agy` | 由 Sidecar 运行，禁止用作等待手段 |

## 宿主配置

插件默认禁用，部署后由用户在 Antigravity App 界面启用。
共享配置 `config.json["hosts"]` 分别控制 codex 和 agy 的 enabled 与入口身份。
仅开 codex 为 Pure Codex，两者同开为 Dual-Host，仅开 agy 为 Pure AGY，无需改代码。
保留任务原归属，切换前核清在途工作。
关闭 AGY 后侧车暂停投递和刷新，不更新 agy_heartbeat.txt。
