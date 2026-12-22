# Personal Agent 运行与排查

本文记录当前实现的观测和恢复方式，不代表已经具备生产环境的任务调度、任意断点重放或身份认证。

## 1. 先分清标识与结果

| 标识/字段 | 表达什么 | 到哪里看 |
| --- | --- | --- |
| session_id | 某个用户的一段交互历史 | 消息请求路径；sessions / messages 表 |
| message_id | 单条消息的重试身份 | 消息响应；messages 表 |
| 外层 run_id | 本轮消息处理运行；澄清回答可续用同一运行 | GET /v1/runs/{run_id} |
| recommendation.task_id | 消息本轮创建的推荐任务 | 原任务查询及 trace 接口 |
| 推荐运行 ID | 与该 recommendation task_id 相同 | GET /v1/runs/{task_id} |
| memory_id | 某个版本的记忆记录 | 记忆管理接口与 memory_ids 引用 |
| evidence_id | 候选、商品、快照或工具事实证据 | 推荐理由 evidence_ids、推荐 Trace |

一轮消息可能只保存偏好，也可能等待回答，因此没有 recommendation 并不代表失败。消息运行与推荐运行是两个记录；排查选品、Guard、补召回或交付问题时要进入推荐 task_id 对应的 Trace。

```mermaid
flowchart LR
    S[session_id] --> M[message_id]
    M --> C[conversation run_id]
    C --> W[awaiting_user / reply]
    C --> R[recommendation task_id]
    R --> T[推荐运行与 Trace]
    C --> P[记忆提议事件]
    T --> E[evidence_ids / memory_ids]
```

## 2. 一次排查的顺序

1. 保留消息请求、响应中的 session_id / message_id / run_id。诊断材料不要粘贴 Key 或外置配置文件内容。
2. GET 消息 run，查看 state、pending、deadline_at，以及 user_intent、memory_proposal、tool_result、degradation 等 events。
3. 有 recommendation 时，GET 推荐任务及其 `/trace`，查看 route_mode、fallback_reason、filter_stats、Guard 结果与 evidence_ids。
4. 如果涉及记忆，GET 该用户的有效记忆，比较 source、status、expires_at、evidence_ref；PATCH 后注意新旧 ID 的变化。
5. 区分“没有生成”“被 Guard 拒绝”“被交付拒绝”“没有替代候选”，据此再定位对应模块。

示例延续 [接口演示](./personal-agent-使用与接口.md) 中的变量：

```powershell
$run = Invoke-RestMethod "$base/v1/runs/$($chosen.run_id)?user_id=$user&tenant_id=$tenant"
$run.run | ConvertTo-Json -Depth 12
$run.events | ConvertTo-Json -Depth 20
$taskId = $chosen.recommendation.task_id
$trace = Invoke-RestMethod "$base/v1/recommendation-tasks/$taskId/trace"
$trace.trace_summary | ConvertTo-Json -Depth 12
$trace.events | Where-Object { $_.kind -eq 'state_transition' } | ConvertTo-Json -Depth 12
```

## 3. 状态与恢复

| 状态 | 现在如何理解 | 可以做什么 |
| --- | --- | --- |
| received / context_ready | 已接收或已组装上下文 | 请求通常同步执行；异常中断后检查事件，不自动重放 |
| model_turn / tool_pending | 模型提议或工具阶段 | 看 deadline、最后一条事件和工具结果；状态本身不能证明工具尚未产生副作用 |
| awaiting_user | 主动停下等待答案 | 同用户、同会话发送新消息；可跨进程重启继续 |
| validating | 结果验证阶段 | 看 Guard、交付和末尾事件；中断后不自动认定已交付 |
| completed | 该运行正常结束 | 继续检查推荐内部 status / merchants，或查看记忆写入结果 |
| degraded | 该运行采用降级处理 | 根据原因检查模型、预算、候选或协议 |
| failed | 该运行失败结束 | 查看失败原因；修正后发起新的逻辑请求 |

当前自动恢复只实现 awaiting_user。它依赖持久化的 pending 问题、会话 pending_run 与原始消息。恢复时沿用 run_id，为当前回答重新分配 deadline；不会用提问时已经过期的预算继续调用模型。

没有后台 worker 自动扫描未完成运行，没有通用的 resume/retry API、运行租约、心跳、取消接口或 crash 后 exactly-once 保证。状态持久化让中断可见；它本身不足以证明所有外部副作用均可安全重试。
其他阶段的中断，先检查 task、运行事件、deliveries、messages 缓存是否一致，再决定新的业务请求；当前不提供自动修复步骤。不要通过手工改 state 或删除幂等记录来强制执行旧请求。

## 4. SQLite 数据与备份

默认文件为仓库的 `python/data/rec_agent.db`，路径在 `rec_agent/store.py` 中定义。当前没有 DB 路径环境变量。测试通过 `Store(path)` 使用临时文件，通常不会更改演示数据库。

| 表 | 作用 |
| --- | --- |
| tasks / steps | 原推荐任务结果及步骤 |
| feedback / not_interested / exposures | 原反馈、负反馈 TTL、曝光历史 |
| deliveries / scene_seen / opportunity_events | 交付计数、场景去重与机会事件 |
| runs / run_events | 通用运行快照与追加的运行事件 |
| sessions / messages | 会话数据、双方原始消息及消息响应缓存 |
| memories | 个人记忆版本及状态 |

启动会以 `CREATE TABLE IF NOT EXISTS` 创建缺失表；当前没有 schema 版本管理、降级迁移或迁移回滚工具。后续变更字段应先设计迁移，再升级实际数据。

本地演示数据库备份可先停止 uvicorn，再复制已存在的数据库文件。复制后要验证备份可打开并读取运行和记忆；仅拷贝一个正在被写入的数据库文件不作为可靠备份流程。
示例（服务已停止）：

```powershell
$db = 'G:\code\rec-agent\python\data\rec_agent.db'
$backup = "$db.backup-$([DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss'))"
Copy-Item -LiteralPath $db -Destination $backup
```

只读排查可以在 SQLite 客户端运行以下语句；不要把包含用户原话的完整表导出到公共日志：

```sql
SELECT state, COUNT(*) FROM runs GROUP BY state;
SELECT run_id, task_type, state, updated_at FROM runs ORDER BY updated_at DESC LIMIT 20;
SELECT memory_type, status, COUNT(*) FROM memories GROUP BY memory_type, status;
SELECT message_id, session_id, role, created_at FROM messages ORDER BY rowid DESC LIMIT 20;
```

memories 的 deleted 是软删除。原文仍可能存在于旧版本、messages、tasks 或事件中；当前没有用户全部数据导出、保留期清理、备份擦除或彻底遗忘接口。

## 5. 常见现象

| 现象 | 先检查 | 当前应有的理解 |
| --- | --- | --- |
| 默认 python 报缺依赖 | `Get-Command python,pytest`，解释器版本 | 本机默认 python 与 pytest 曾使用不同环境；统一用同一解释器的 `-m pytest` |
| 说“今天清淡”后查不到新偏好 | 消息是否含明确长期表达 | 当下需求通常只保存在会话，未必产生 preference |
| 保存了“少打扰”但频控没变化 | instruction 记录与上下文事件 | 检查是否为结构化 delivery_preferences；该类型已执行规则，其他自由文本 instruction 仍仅进入上下文 |
| 换批结果为空 | shown / exposure 排除、硬过滤、位置、库存 | 不解除约束；本地候选规模有限 |
| 删记忆后仍不推荐某店 | seed 忌口、blocked、not_interested TTL、曝光历史 | DELETE 只停用指定记忆，不清除其他治理数据 |
| PATCH 后旧 ID 再修改返回 404 | 旧记录 status 和 PATCH 返回的新 ID | 版本替代后旧记录为 superseded |
| 解释不再列出历史 memory_id | 删除、过期、当前上下文选取 | 当前无效记忆不会重新作为有效依据引用；原商家证据仍可解释 |
| state=completed 但 recommendation=null | user_intent、reply、memory_proposal | 可能只是偏好纠正或解释 |
| 重试总是 received | 缓存 response、run 状态、是否进程中断 | 同 ID 重试不会绕过缓存自动修复中断任务 |
| HTTP 200 但推荐降级 | 内层 status / source / fallback_reason | HTTP 成功仅代表请求已处理 |
| 用户关闭个性化后主动问仍有结果 | 是否经消息入口 user_initiated | 当前请求可处理；不恢复系统主动推送授权 |

## 6. 验证命令与证据边界

从 python 目录运行：

```powershell
$pythonExe = 'G:\software\anaconda\python.exe'
& $pythonExe -m pytest -q
& $pythonExe eval/runner.py
& $pythonExe eval/personal_runner.py
& $pythonExe eval/smoke_llm.py
```

| 验证 | 能提供的证据 | 不能据此宣称 |
| --- | --- | --- |
| pytest | 当前自动化用例中的状态、隔离、约束、Guard、deadline 与回归行为 | 已覆盖全部中文表达、并发时序或崩溃窗口 |
| 原四臂评测 | 同一推荐链路下固定离线用例的回归结果 | 线上 CTR、满意度或因果收益 |
| personal_runner | 初始记忆→消息/反馈→后续推荐的四组确定性回放 | 长会话、开放域意图、全部记忆冲突均正确 |
| FakeOpenAI smoke | 本地 HTTP 兼容客户端与推荐 DIRECT/REACT 工具协议 | 真实供应商模型质量；完整个人会话协议的供应商验收 |
| 人工 API 演示 | 对应接口流程可运行，响应可观察 | 浏览器 UI 已适配全部个人 Agent 能力 |

第一阶段实现时记录的基线为 77 项 pytest、四臂 19/19、多轮 4/4、协议冒烟 2/2。后续请以实际命令输出为准；新增文档本身不会增加这些覆盖范围。
