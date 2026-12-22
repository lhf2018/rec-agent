# Personal Agent 使用与接口

本文提供当前 Python 接口的操作流程。完整字段见 [API 参考](./API参考.md)，流式客户端见 [流式协议](./流式协议.md)，模型循环与时机实现见 [第二阶段说明](./personal-agent-第二阶段.md)。架构见 [第一阶段设计](./personal-agent-第一阶段.md)，故障定位见 [运行与排查](./personal-agent-运行与排查.md)。示例面向本地可信环境；当前接口未实现登录认证。

## 1. 启动与准备

在仓库根目录打开 PowerShell。使用已经安装项目依赖的 Python 3.10 或以上环境：

```powershell
Set-Location G:\code\rec-agent\python
$pythonExe = 'G:\software\anaconda\python.exe'
$env:REC_AGENT_USE_MOCK_LLM = 'true'
& $pythonExe -m uvicorn rec_agent.api:app --host 127.0.0.1 --port 8000
```

其他机器把 `$pythonExe` 换成自己的虚拟环境解释器路径。该窗口保留服务进程；下面的请求在第二个 PowerShell 窗口执行。

```powershell
$base = 'http://127.0.0.1:8000'
$tenant = 't_demo'
$user = 'u_noodle_regular'
$session = 'doc-' + [guid]::NewGuid().ToString('N')
function Send-AgentMessage {
    param([string]$Text, [string]$MessageId, $Scene = $null)
    $payload = @{
        tenant_id = $tenant
        user_id = $user
        message = $Text
        message_id = $MessageId
    }
    if ($null -ne $Scene) { $payload.scene = $Scene }
    $json = $payload | ConvertTo-Json -Depth 12
    Invoke-RestMethod -Method Post -Uri "$base/v1/sessions/$session/messages" `
        -ContentType 'application/json; charset=utf-8' `
        -Body ([System.Text.Encoding]::UTF8.GetBytes($json))
}
Invoke-RestMethod "$base/health"
```

使用随机会话前缀，是为了避免示例重复执行时复用上一次的消息 ID、会话状态或推荐历史。个人记忆仍按用户共享，创建新会话不会清空记忆。

## 2. 完整演示

### 2.1 保存明确约束

```powershell
$correction = Send-AgentMessage '以后别推辣的' "$session-correction"
$correction | ConvertTo-Json -Depth 12
$listed = Invoke-RestMethod "$base/v1/users/$user/memories?tenant_id=$tenant&memory_type=constraint"
$memory = $listed.memories | Where-Object { $_.content.key -eq 'dietary_forbid' } | Select-Object -First 1
$memory | ConvertTo-Json -Depth 12
```

检查返回记忆的 `source=user_explicit`、`status=active`、`content.key=dietary_forbid`，以及 value 包含“辣”。如果用户已有同类有效约束，新增约束会合并，不保证只剩一个值。

### 2.2 表达当下需求

```powershell
$scene = @{
    scene_id = "$session-scene"
    trigger = 'refresh'
    occurred_at = [DateTime]::UtcNow.ToString('o')
    location = @{ lng = 121.47; lat = 31.23 }
    radius_m = 3000
}
$chosen = Send-AgentMessage '今天想吃清淡的' "$session-need" $scene
$chosen.recommendation | ConvertTo-Json -Depth 12
```

当前需求影响本会话排序，不自动变成长期偏好。“今天清淡”也不会移除已有忌口。检查 merchants、products 和 `memory_ids`；不要依赖固定商家顺序或固定 route_mode。

### 2.3 解释与换一批

```powershell
$why = Send-AgentMessage '为什么推荐这家' "$session-why"
$why.reply
$whyRun = Invoke-RestMethod "$base/v1/runs/$($why.run_id)?user_id=$user&tenant_id=$tenant"
$whyRun.events | Where-Object { $_.kind -eq 'explanation' } | ConvertTo-Json -Depth 12
$next = Send-AgentMessage '换一批' "$session-refresh"
$next | ConvertTo-Json -Depth 12
```

解释目前针对关联任务中的推荐商家逐项复述理由，并附实际证据 ID；不提供任意商家的开放式事实问答。查看 `explanation` 事件中的 evidence_ids / memory_ids，与回复对应。
换批会排除会话已展示、关联任务以及曝光窗内的商家，之后重新经过硬过滤与交付校验。没有合格替代是有效结果，不应为了凑数解除约束。

### 2.4 修改与删除记忆

PATCH 传完整的 content 对象，value 数组整体替换；不是在旧数组后追加。接口只开放 content、expires_at。

```powershell
$patch = @{ content = @{ key = 'dietary_forbid'; value = @('辣', '蛋') } }
$edited = Invoke-RestMethod -Method Patch `
    -Uri "$base/v1/users/$user/memories/$($memory.memory_id)?tenant_id=$tenant" `
    -ContentType 'application/json; charset=utf-8' `
    -Body ([System.Text.Encoding]::UTF8.GetBytes(($patch | ConvertTo-Json -Depth 8)))
$edited | ConvertTo-Json -Depth 12
Invoke-RestMethod -Method Delete `
    -Uri "$base/v1/users/$user/memories/$($edited.memory_id)?tenant_id=$tenant"
```

PATCH 成功返回的是**新 memory_id**，旧记录为 superseded；后续删除应使用新 ID。DELETE 是软删除，不清除原始消息、旧任务、Trace 或负反馈表。删除记忆也不保证某商家马上出现：种子约束、负反馈 TTL、曝光排除、位置与库存仍独立生效。

## 3. 澄清与重启恢复

换一个新会话，先执行初始化脚本中的变量与 Send-AgentMessage 函数，再运行：

```powershell
$session = 'clarify-' + [guid]::NewGuid().ToString('N')
$waiting = Send-AgentMessage '帮我推荐' "$session-start"
$waiting | ConvertTo-Json -Depth 12
```

预期 state=awaiting_user，recommendation=null，reply 提出问题。此时可在服务窗口按 Ctrl+C，使用相同工作目录和启动命令重启；保留请求窗口中的 `$session`、`$waiting` 和 `$scene`。

```powershell
$continued = Send-AgentMessage '清淡' "$session-answer" $scene
$continued.run_id -eq $waiting.run_id
$continued | ConvertTo-Json -Depth 12
```

应恢复相同 run_id。回答口味但仍未提供位置时，可以再次 awaiting_user；后续补 scene 可继续。每次回答是新消息，需要新 message_id。

## 4. 消息契约

`POST /v1/sessions/{session_id}/messages`：

| 字段 | 必填 | 当前行为 |
| --- | --- | --- |
| tenant_id / user_id | 是 | 必须匹配 Catalog 中的用户；会话已有归属不能变更 |
| message | 是 | 1–4000 字符；Mock 使用确定性规则 |
| message_id | 否 | 1–100 字符；省略时自动生成，无法用它识别客户端重试 |
| task_id | 否 | 指向该用户与租户的已有推荐任务；用于解释、换批或取得场景 |
| scene | 否 | 首次真正执行推荐需要位置；也可从关联任务或会话读取 |

场景选择当前依次为：本次显式 scene、会话保存的 scene、关联/会话上一推荐任务的 scene。客户端位置变化时应显式传新 scene。服务为消息触发的推荐创建新的 scene_id，并将 occurred_at 设为当前 UTC。

响应示意，仅表示结构，ID 需替换成实际返回值：

```json
{
  "session_id": "doc-example",
  "run_id": "run_example",
  "state": "completed",
  "reply": "已记住，后续推荐会遵守。",
  "recommendation": null,
  "message_id": "doc-example-correction"
}
```

有推荐时，recommendation 包含原 RecommendationResult 的 task_id、status、route_mode、merchants、metrics 等字段。**外层 state 描述消息处理，内层 status 描述推荐任务**；不能只看到外层 completed 就认定已产生可交付商家。

## 5. 记忆查询与错误处理

`GET /v1/users/{user_id}/memories` 返回 `{"memories": [...]}`：

| query | 默认 | 说明 |
| --- | --- | --- |
| tenant_id | t_demo | 与路径用户一起限定归属 |
| memory_type | 不限定 | episodic / preference / constraint / instruction |
| keyword | 不限定 | 结构化 content 序列化后的关键词匹配，忽略大小写 |
| status | active | 可选 active / superseded / deleted；无“全部”或 expired 枚举 |

已过期记录在这些查询中仍会被排除，包括 status=deleted/superseded；记录物理保留不代表存在公开的过期审计接口。当前没有分页或排序参数。
expires_at 接受可解析时间，建议显式 UTC；PATCH 设置未来时间或 null。过去/无效时间被策略拒绝；需要立即停用时使用 DELETE。

| HTTP / detail | 常见原因 | 客户端处理 |
| --- | --- | --- |
| 404 user_not_found / user not found | 用户不存在或租户不匹配 | 校验身份声明与演示用户 |
| 404 session_owner_mismatch / task_owner_mismatch | 会话或关联任务不属于当前身份 | 修正关联对象，不复用他人的会话 |
| 404 memory not found / run not found | ID 不存在或不属于查询用户；PATCH 也拒绝非 active 记录 | 重新查询当前用户的数据 |
| 409 message_id_conflict | 全局消息 ID 已占用，或同会话同 ID 的 message 文本不同 | 新逻辑消息换新 ID；原请求重试保持同一文本 |
| 422 请求校验错误 | 缺字段、长度或字段类型不符 | 按 /docs 的 schema 修正 |
| 422 invalid_memory_proposal 等 | PATCH 未通过记忆策略 | 检查 content 类型/key/value 和有效期 |
| 200 + awaiting_user | 尚需用户提供信息 | 展示问题，下一条回答使用新 ID |
| 200 + degraded / 空推荐 | 发生降级或没有可交付候选 | 查看运行和推荐 Trace，不能仅按 HTTP 成功率判断质量 |

message_id 当前为 messages 表的全局主键，客户端应包含会话前缀或使用 UUID。同一 ID、同一 message 文本重试会返回缓存响应；不要通过只修改 scene/task_id 的方式复用该 ID，当前缓存命中不重新执行这些参数。
处理中重试可能得到缓存的 received；重启后的中断请求也可能保留该响应。此时查询 run 与 task，不能无限重发同一个 ID 期待自动重算。恢复边界见 [运行与排查](./personal-agent-运行与排查.md)。

## 6. 当前能理解到什么程度

Mock 可稳定演示上述用语。当前口味/品类识别覆盖清淡、面食、沙拉、汉堡、咖啡；明确“别推辣的”可保存为约束。支持有限的商家序号/名称指代、多项忌口和分句作用域；复杂否定、条件与歧义会先澄清，不应视为支持开放域理解。
结构化 delivery_preferences 约定已实际限制主动时机和频次；其他自由文本 instruction 仍只进入上下文。临时需求当前按 UTC+08 次日零点到期。
真实模型可提出意图和个人工具调用，但长期记忆仍受确定性原话校验约束；切换真实模型不等于获得任意自然语言记忆写入能力。


## 7. 主动时机的 API 演示

下面沿用前文 `$base`、`$user`、`$tenant`。先读取，再保存一份完整设置；PUT 不是局部 PATCH，未传字段会补默认值。

```powershell
$currentTiming = Invoke-RestMethod "$base/v1/users/$user/delivery-preferences?tenant_id=$tenant"
$currentTiming | ConvertTo-Json -Depth 12
$timingBody = @{
    enabled = $true
    utc_offset_minutes = 480
    max_per_day = 2
    cooldown_minutes = 180
    quiet_hours = @(@(9, 11), @(12, 18))
    preferred_hours = ,@(11, 12)
}
$timingJson = $timingBody | ConvertTo-Json -Depth 12
$savedTiming = Invoke-RestMethod -Method Put `
    -Uri "$base/v1/users/$user/delivery-preferences?tenant_id=$tenant" `
    -ContentType 'application/json; charset=utf-8' `
    -Body ([System.Text.Encoding]::UTF8.GetBytes($timingJson))
$savedTiming.preferences | ConvertTo-Json -Depth 12
```

PowerShell 中单个嵌套数组用一元逗号 `,@(11, 12)` 保持二维结构，避免序列化成 `[11,12]` 而被接口拒绝。

此设置在 UTC+08 的 11–12 点允许主动推荐，09–11、12–18 额外免打扰；两次成功交付至少间隔 180 分钟，默认滚动 24 小时最多两次。全局免打扰和个性化授权仍独立生效。

注意：若把 quiet_hours 写成 `[[9,18]]`，那么 11–12 也在免打扰范围，preferred_hours 无权覆盖它。时机规则是多个条件共同限制，不是后面的设置覆盖前面的限制。

保存设置本身不产生推荐，也不预约未来任务。用户现在主动聊天不受这些主动时机约束；若要验证主动规则，应调用原场景推荐接口并检查 decision_reason_code。选择 u_opt_out 时，即便允许时段到来也仍然不恢复主动推送。

## 8. 会话与运行关联

```powershell
$sessionList = Invoke-RestMethod "$base/v1/users/$user/sessions?tenant_id=$tenant"
$sessionList | ConvertTo-Json -Depth 8
$history = Invoke-RestMethod "$base/v1/sessions/$session/messages?user_id=$user&tenant_id=$tenant"
$history.messages | Select-Object role, content, created_at
```

会话列表最多 50 项，当前按创建记录逆序，不按最近消息活动排序。用户消息的 response 字段保留该轮结构化结果；assistant 消息通常只保存原文。没有独立的历史分页、搜索或摘要接口。

外层 run_id 是会话运行；需要检查商家筛选和 Guard 时，用 recommendation.task_id 查询原任务 `/trace`。澄清回答可续用外层运行 ID，后续推荐任务有自己的 ID。不要把 session_id、message_id、run_id 和 task_id 互换。

## 9. 流式方式怎样使用

页面已默认采用 `/messages/stream`。纯 API 调用时，body 与前文相同，客户端需请求 text/event-stream 并逐帧读取。PowerShell 的 Invoke-RestMethod 示例适合原 JSON 接口，不作为证明即时流到达的工具。

完整可执行的标准库客户端和浏览器示例见 [流式协议](./流式协议.md)。如果中断，不要只把已收到的 reply_delta 当完整回复；收到 result 后才确认最终业务状态，卡片也在这之后展示。
