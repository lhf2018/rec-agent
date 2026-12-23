# Personal Agent 运行与排查

第四阶段已有专用午餐计划调度，详见[计划与恢复](./personal-agent-第四阶段.md)。计划未执行时检查：服务/lifespan 是否运行、调度开关、due_at/expires_at、计划是否暂停、主动授权/免打扰/频控、时段租约和 needs_review。missed 不补发，needs_review 不自动重跑；这些行为与本文原会话恢复边界分开。

本文记录当前实现的观测和恢复方式，不代表已经具备生产环境的任务调度、任意断点重放或身份认证。配置真源与入口差异见 [配置与验证](./配置与验证.md)，流式中断见 [流式协议](./流式协议.md)。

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

没有后台 worker 自动扫描未完成运行，没有通用的 resume/retry API、运行租约、任务租约心跳、取消接口或 crash 后 exactly-once 保证。SSE 注释心跳只维持连接，不是任务心跳。状态持久化让中断可见；它本身不足以证明所有外部副作用均可安全重试。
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
& $pythonExe eval/quality_runner.py
node tests/stream_client_check.cjs
```

| 验证 | 能提供的证据 | 不能据此宣称 |
| --- | --- | --- |
| pytest | 当前自动化用例中的状态、隔离、约束、Guard、deadline 与回归行为 | 已覆盖全部中文表达、并发时序或崩溃窗口 |
| 原四臂评测 | 同一推荐链路下固定离线用例的回归结果 | 线上 CTR、满意度或因果收益 |
| personal_runner | 初始记忆→消息/反馈→后续推荐的四组确定性回放 | 长会话、开放域意图、全部记忆冲突均正确 |
| FakeOpenAI smoke | 本地 HTTP 兼容客户端与推荐 DIRECT/REACT 工具协议 | 真实供应商模型质量；完整个人会话协议的供应商验收 |
| 人工 API 演示 | 对应接口流程可运行，响应可观察 | 浏览器 UI 已适配全部个人 Agent 能力 |

第一阶段实现时记录的基线为 77 项 pytest、四臂 19/19、多轮 4/4、协议冒烟 2/2。后续请以实际命令输出为准；新增文档本身不会增加这些覆盖范围。


## 7. 更具体的故障定位

### 7.1 HTTP 活着，但真实模型没有工作

`/health` 只验证路由存活。先查看页面的实际模式，再区分普通 uvicorn 与 live 启动入口：前者默认 Mock，后者显式启用真实模式。检查外置文件是否存在和有读取权限即可，不输出内容。

如果推荐结果为 ranker_fallback，继续看 recommendation.fallback_reason 与对应任务 Trace；会话层也可能有独立 degradation 事件。不要只看外层 state=completed。供应商认证失败与不兼容工具协议需要分别解决，不能靠降低 Guard 绕过。

### 7.2 运行停在 model_turn 或 tool_pending

先核对最后事件时间、deadline 与服务进程是否仍在执行。状态只记录阶段，不是活跃线程探针。模型 HTTP 等待、工具失败、进程中断和未捕获异常都可能留下中间状态。

当前没有自动扫描器替你判断原调用是否产生副作用；也没有通用 resume API。先看 messages.response、任务结果、deliveries 和相关事件，再决定新的业务请求。不要直接 UPDATE runs.state 或删除 messages 记录来“解锁”。

### 7.3 同一消息重试没有再次处理

这通常是幂等缓存。检查 message_id 是否用于原来的 session 和原文；修改 scene 或 task_id 而复用同一 ID，当前不会重新执行。要改变业务参数，使用新的逻辑消息 ID。

如果是网络断开，用原编号重试是正确做法；如果原进程中断且缓存仍是 received，重复同一编号不会自动修复任务。查看运行和历史，按当前恢复边界处理。

### 7.4 SSE 一直有心跳但没有结果

心跳仅说明传输仍在等队列内容，不证明模型依赖正常。对照同一运行事件、剩余预算和日志时间；不要把每次心跳当成新的模型进度。浏览器关闭连接不会取消后台已认领工作。

若所有 status 和 result 最后一次性出现，优先检查代理/压缩缓冲和客户端整段读取；ASGI TestClient 的最终 body 也可能缓冲，不是网络增量证明。仓库真实 TCP 测试用于验证这一点。

### 7.5 “少打扰”设置看着正确却没有推荐

Policy 采用共同限制：全局授权、类目、免打扰、个人暂停、允许窗口、额外免打扰、次数、冷却及机会抑制均可能阻断。preferred_hours 不覆盖 quiet_hours。

没有主动信号时，本地不会因为时钟到点自动推荐。若本来通过消息主动询问，它又会走用户主动请求规则，而不是主动触达时机。两类入口需要分别验证。

## 8. 本地演示升级与回退

1. 记录当前 Git 提交与服务启动命令，确认数据库路径，停止属于本项目的服务进程。
2. 备份静止的 SQLite 文件，在隔离文件上验证可以打开与读取，不把备份提交 Git。
3. 更新代码和依赖后，先运行默认 Mock 与离线验证，再使用备份副本做读写回归。
4. 启动服务检查 health、页面、会话历史、有效记忆、等待态恢复和 SSE；新功能涉及真实供应商时才单独做真实冒烟。
5. 若需回退，必须同时判断数据库结构是否兼容。当前没有 schema 版本迁移工具，不能保证只切 Git 提交就能回退任意数据库。

上述是本地受控操作顺序，不是已实现的一键发布或容灾系统。共享环境应先补身份、资源治理、备份保留与恢复策略。
