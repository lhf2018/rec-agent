# API 参考

第三阶段新增接口见本文末尾“持续学习与画像”，完整事件语义见[用户行为事件模型](./用户行为事件模型.md)。旧接口继续兼容。

本文对应当前 Python 实现。默认地址 `http://127.0.0.1:8000`；交互文档 `/docs`，机器可读 schema `/openapi.json`。可复制的业务流程见 [使用与接口](./personal-agent-使用与接口.md)，SSE 接入见 [流式协议](./流式协议.md)。

## 1. 通用约定与身份

请求和响应使用 UTF-8 JSON；SSE 例外使用 text/event-stream。所有时间建议带 UTC `Z` 或明确偏移。当前 naive 时间按 UTC 处理，客户端不要依赖本地时区猜测。

`tenant_id` / `user_id` 是本地 MVP 接受的身份声明，尚未接入登录认证。个人会话、记忆、运行等接口限制对象归属，但不能阻止调用者冒充另一个合法 user_id。原任务读取、Trace 和反馈也没有统一的认证层；当前不应直接暴露公网。

路径中 `{id}` 均使用真实返回值替换；示例 ID 不是可调用资源。已有下述专用午餐计划与后台调度；不存在分页、通用任务取消、恢复任意运行或通用提醒接口，不要从数据模型推断这些接口已存在。

## 持久午餐计划（第四阶段）

所有接口以路径用户和 query `tenant_id=t_demo` 绑定归属；不存在或归属不符返回 404。尚未接入登录身份，不能据此视为生产认证。

| 方法 | 路径 | 行为 |
| --- | --- | --- |
| POST | `/v1/users/{user_id}/plans` | 创建工作日午餐计划；request_id 在当前 owner 内幂等 |
| GET | `/v1/users/{user_id}/plans` | 返回 `{plans:[...]}`，含全部计划与执行时段 |
| GET | `/v1/users/{user_id}/plans/{plan_id}` | 详情、执行结果、事件、消费证据回顾 |
| POST | `/v1/users/{user_id}/plans/{plan_id}/actions` | `{action:pause|resume|cancel}`；终态不可重新启动 |

创建示例：

```json
{
  "request_id": "lunch-plan-001",
  "days": 5,
  "budget_max": 30,
  "local_time": "11:30",
  "utc_offset_minutes": 480,
  "avoid_repeat_category": true,
  "location": {"lng": 121.47, "lat": 31.23}
}
```

days 为 1–30，budget_max 为有限正数且不超过 10000，local_time 必须 HH:MM，时区为 -720 至 840 分钟固定 UTC 偏移；可选 start_date 为计划时区日期，首次创建时不得早于今天或晚于今天后 366 天。重试原 request_id 返回原计划（即使 start_date 已过去），改变参数返回 422，需使用新 request_id。

计划状态 active/paused/completed/cancelled；时段状态 pending/running/delivered/skipped/missed/needs_review/cancelled。详情的 `data` 为计划约束，`occurrences[].result` 为关联推荐结果，`events` 为追加运行事件，`summary` 含 confirmed_consumptions、confirmed_amount、over_budget_count、unknown_slots、evidence_event_ids。完成指全部时段已结算，不保证每次交付或真实消费。

专用计划不绕过主动推荐政策，结果仅保存在应用内，没有外部推送。完整超时、恢复、品类与消费语义见[第四阶段说明](./personal-agent-第四阶段.md)。

## 2. 路由清单

| 方法 | 路径 | 成功响应 | 主要用途 |
| --- | --- | --- | --- |
| GET | `/` | HTML | 当前会话与记忆页面 |
| GET | `/legacy` | HTML | 原推荐实验台 |
| GET | `/health` | JSON | 服务存活 |
| GET | `/v1/client-config` | JSON | 演示用户和实际模型模式 |
| POST | `/v1/recommendation-tasks` | RecommendationResult | 场景任务幂等创建 |
| GET | `/v1/recommendation-tasks/{task_id}` | 已保存任务对象 | 读取结果与原请求 |
| GET | `/v1/recommendation-tasks/{task_id}/trace` | task / steps / trace_summary / run / events | 推荐排查 |
| POST | `/v1/recommendations/{task_id}/feedback` | `{"ok":true}` | impression / click / not_interested |
| POST | `/v1/sessions/{session_id}/messages` | MessageResponse | 同步消息 |
| POST | `/v1/sessions/{session_id}/messages/stream` | SSE | 实时进度和校验后分段回复 |
| GET | `/v1/sessions/{session_id}/messages` | session_id / messages | 当前身份的会话历史 |
| GET | `/v1/users/{user_id}/sessions` | sessions | 该用户的会话列表 |
| GET | `/v1/users/{user_id}/memories` | memories | 查询有效状态记忆 |
| PATCH | `/v1/users/{user_id}/memories/{memory_id}` | 新记忆对象 | 版本化修改 |
| DELETE | `/v1/users/{user_id}/memories/{memory_id}` | `{"ok":true}` | 软删除指定版本 |
| GET | `/v1/users/{user_id}/delivery-preferences` | preferences 等 | 当前主动时机规则 |
| PUT | `/v1/users/{user_id}/delivery-preferences` | 写入结果及 preferences | 保存完整时机设置 |
| GET | `/v1/runs/{run_id}` | run / events | 查询运行状态与事件 |

`/static/*` 是前端静态资源，不是业务数据接口。本文将 MessageResponse 作为说明名称；当前代码直接返回字典，OpenAPI 不会为它生成完整响应模型。

## 3. Scene 和 Location

创建场景任务必须提供 scene；消息可暂不提供，缺少位置时可进入澄清。

| 字段 | 类型 | 默认/要求 |
| --- | --- | --- |
| scene_id | string | 必填，影响场景任务幂等 |
| trigger | enum | 必填：impression / refresh / location_change / time_slot |
| occurred_at | string | 必填，推荐 ISO-8601；策略使用时间，不代表通用未来调度 |
| location | object | 必填 lng、lat；district 默认空字符串 |
| radius_m | integer | 3000 |
| channel | string | nearby |
| meal_period | string | lunch |

```json
{
  "scene_id": "api-demo-unique",
  "trigger": "refresh",
  "occurred_at": "2026-12-22T04:00:00Z",
  "location": {"lng": 121.47, "lat": 31.23, "district": "演示位置"},
  "radius_m": 3000,
  "channel": "nearby",
  "meal_period": "lunch"
}
```

该模型未给所有地理字段设置业务范围限制；字段能通过 Pydantic 不等于位置在服务配送范围内。实际会经过引擎距离与营业过滤。

## 4. 推荐任务与结果

### POST /v1/recommendation-tasks

body：tenant_id 默认 t_demo，user_id 必填，scene 必填。

```json
{
  "tenant_id": "t_demo",
  "user_id": "u_noodle_regular",
  "scene": {
    "scene_id": "task-demo-unique",
    "trigger": "refresh",
    "occurred_at": "2026-12-22T04:00:00Z",
    "location": {"lng": 121.47, "lat": 31.23}
  }
}
```

服务通常在当前请求中完成执行，不是提交到独立后台队列。幂等键由 tenant、user、trigger、scene_id 组成；重复请求返回旧任务，创建新逻辑任务应更换 scene_id。

RecommendationResult 字段：

| 字段 | 含义 |
| --- | --- |
| task_id | 推荐任务 ID；也是 recommendation run 的 ID |
| status | pending / running / succeeded / degraded / suppressed / skipped / empty / failed；枚举可用不代表每个分支都会经过 running |
| route_mode | RULE_ENGINE / DIRECT / REACT / FALLBACK / SKIP，早期结束可为 null |
| opportunity_result | recommend_now / suppress / skip，资格阶段结束可为 null |
| decision_reason_code | 资格、机会、路由或交付的主要原因码 |
| fallback_reason | 降级原因，可为 null |
| source | rule_engine / rule_rerank / agent / ranker_fallback 等，早期结束可为 null |
| merchants | 最终商家列表；为空是有效业务结果之一 |
| self_score | 模型自报置信值或 null，不等于经校准的质量概率 |
| metrics | 调用次数、过滤统计、候选版本、耗时、机会等；不同结束分支可能只含部分字段 |

商家有 merchant_id、name、reason、evidence_ids、memory_ids、products。商品有 product_id、name、reason、evidence_ids、memory_ids。价格与距离主要体现在经校验理由中，不要假定响应额外提供统一数值价格字段。

GET 任务返回持久对象，比创建接口还可能包含 request、trace_summary。GET trace 返回任务、原步骤、通用运行与追加事件；步骤和事件是不同视图，不应按数组位置强行一一配对。

### POST /v1/recommendations/{task_id}/feedback

```json
{"event_type":"not_interested","merchant_id":"从任务返回的商家ID","event_time":"2026-12-22T04:05:00Z"}
```

event_time 可省略，由服务规范成当前 UTC。支持 impression、click、not_interested，均要求 merchant_id；not_interested 还检查商家在该任务已返回集合内。当前 click/impression 没有同等的“必须属于任务”校验，不要把它们当作已验证的交易或偏好事实。
接口沿用原行为，不提供 feedback_id 或反馈请求幂等键。重复提交点击可能产生重复事件；单击事件不会直接形成长期偏好。not_interested TTL 默认从处理时刻起 30 天，与个人记忆软删除独立。

## 5. 用户消息

POST `/v1/sessions/{session_id}/messages` 与 POST `/v1/sessions/{session_id}/messages/stream` 共用 MessageRequest：

| 字段 | 类型 | 必填/限制 |
| --- | --- | --- |
| tenant_id | string | 必填 |
| user_id | string | 必填 |
| message | string | 必填，1–4000 字符 |
| message_id | string 或 null | 可选；1–100 字符，建议 UUID 或会话前缀 |
| task_id | string 或 null | 可选，必须属于当前用户与租户 |
| scene | Scene 或 null | 可选，推荐需要时从请求、会话或任务获得 |

额外顶层字段会被拒绝。HTTP path 的 session_id 是全局会话标识，不是用户局部 ID；跨用户不能复用同一已建立会话。

同步响应示意（ID、指标和商家以实际运行结果为准）：

```json
{
  "session_id": "session-example",
  "run_id": "run_example",
  "state": "completed",
  "reply": "已记住，后续推荐会遵守。",
  "recommendation": null,
  "message_id": "message-example",
  "metrics": {"model_calls": 0, "planner_turns": 2, "tool_calls": 2, "total_tokens": 0, "latency_ms": 20.0},
  "memory_updates": [{"ok": true, "reason": "accepted", "memory_id": "mem_example"}],
  "short_term": {}
}
```

recommendation 为原推荐结果或 null。short_term 可能包含 intent、budget_max、temporary_forbid、intent_expires_at；没有设置的字段可省略。metrics 的模型调用/token/阶段耗时属于会话规划；推荐调用在 recommendation.metrics 中。不要将两层耗时简单相加当作真实端到端耗时。

### 幂等与继续回答

- message_id 在 messages 表中全局唯一；同会话、同文本复用 ID 返回缓存。
- 只改 scene/task_id 而不改 message 文本时，现有缓存不会重新执行这些字段；新的逻辑操作必须换 ID。
- 缓存可能仍为 received。它表示原请求正在处理或曾中断，不是自动恢复能力。
- 回答澄清使用同 session_id、同身份、**新的** message_id；awaiting_user 的运行会恢复同一个 run_id。
- SSE 没传 ID 时由入口生成，首个 status 含该 ID；同步入口也生成并在响应返回。
- 请求响应丢失后，优先按原 ID 重试，不要立刻换 ID 再发，避免重复业务效果。

当前响应缓存不是完整 body 的指纹，也未提供消息取消。实际错误和中断策略见 [流式协议](./流式协议.md)。

## 6. 会话列表与历史

GET `/v1/users/{user_id}/sessions?tenant_id=t_demo` 返回 `{"sessions":[...]}`。每项为 session_id 与持久会话数据，可能包含 task_id、scene、shown、intent、pending_run。最多 50 个，按创建记录逆序，不是按最近一条消息更新时间排序；无分页参数。

GET `/v1/sessions/{session_id}/messages?user_id=u_noodle_regular&tenant_id=t_demo`：user_id 必填。返回 session_id 与 messages；每项有 message_id、session_id、role、content、created_at、response。
用户消息的 response 是该轮结构化结果，assistant 消息的 response 通常为 null。历史按插入顺序返回，未做分页或摘要。
未知且未被他人占用的 session_id 当前返回空 messages，不一定是 404；归属不匹配则 404。

## 7. 记忆查询与管理

### GET /v1/users/{user_id}/memories

| query | 默认 | 当前语义 |
| --- | --- | --- |
| tenant_id | t_demo | 与用户一起限定归属 |
| memory_type | 不限定 | 类型精确匹配；四类：episodic、preference、constraint、instruction |
| keyword | 不限定 | content 序列化后的关键词匹配，忽略大小写 |
| status | active | 只接受 active、superseded、deleted |

响应为 memories 数组。过期记录无论指定哪个 status 都会排除，没有公开 expired/all 过滤项。无分页/排序参数，不能靠该接口完整导出过期审计记录。

```json
{
  "memory_id": "mem_example",
  "user_id": "u_noodle_regular",
  "tenant_id": "t_demo",
  "memory_type": "constraint",
  "content": {"key":"dietary_forbid","value":["辣"]},
  "source": "user_explicit",
  "confidence": 1.0,
  "status": "active",
  "created_at": "2026-12-22T04:00:00Z",
  "updated_at": "2026-12-22T04:00:00Z",
  "expires_at": null,
  "evidence_ref": "关联消息或任务ID"
}
```

### PATCH /v1/users/{user_id}/memories/{memory_id}

query tenant_id 默认 t_demo。body 仅接受 content、expires_at，支持只改有效期；content 的 key/value 必须与该记忆类型兼容。

```json
{"content":{"key":"dietary_forbid","value":["辣","蛋"]},"expires_at":null}
```

数组整体替换；null 有效期表示永久，省略 expires_at 表示保留原期限。未来有效期应带时区；无效或过去时间被策略拒绝。content=null 不是删除，应使用 DELETE。
只允许修改存在且 status=active 的记录；当前实现不会仅因 TTL 过期就把数据库 status 改成别的值。成功返回新记忆 ID，旧 ID 变成 superseded；管理操作 source 设为 user_explicit。

### DELETE /v1/users/{user_id}/memories/{memory_id}

query tenant_id 默认 t_demo。指定 owner 下记录存在则标记 deleted 并返回 ok，不是物理删除；已 deleted 的同一记录再次删除仍返回 ok。无恢复接口。
删除不影响独立的种子、负反馈 TTL、历史消息和备份。status=deleted 可以查询尚未过期的软删除记录供追溯。

记忆内容 key、优先级和冲突规则见 [开发与架构](./开发与架构.md)。没有直接创建任意个人记忆的通用 HTTP POST 接口，明确写入通过用户消息或专门的设置接口完成。

## 8. 主动推荐时机

GET/PUT `/v1/users/{user_id}/delivery-preferences`，query tenant_id 默认 t_demo。PUT body：

```json
{
  "enabled": true,
  "utc_offset_minutes": 480,
  "max_per_day": 2,
  "cooldown_minutes": 180,
  "quiet_hours": [[9,18]],
  "preferred_hours": [[11,12]]
}
```

| 字段 | 默认 | 限制/语义 |
| --- | --- | --- |
| enabled | true | 严格布尔；false 暂停主动请求，不禁止用户主动聊天 |
| utc_offset_minutes | 480 | 严格整数，−720～840；固定偏移，无夏令时 |
| max_per_day | 10 | 严格整数，1～10；复用全局计数窗，默认滚动 24 小时 |
| cooldown_minutes | 0 | 严格整数，0～10080 |
| quiet_hours | [] | 最多 8 个 `[start,end]`，start 0～23、end 1～24，不相等；可跨午夜 |
| preferred_hours | [] | 同上；空数组不增加可触达时段限制 |

小时区间起点包含、终点不包含，22→7 为夜间跨午夜。免打扰优先于允许窗口：上述示例中 11–12 仍落在 9–18 免打扰内，因此不会推荐；如需午饭前允许，需调整 quiet_hours，例如 `[[9,11],[12,18]]`。

GET 返回 preferences、personalization_enabled、global_cap、scope、utc_offset_minutes。PUT 还返回 ok、reason、memory_id。PUT 会填充省略字段的模型默认值；不要把它当作局部 PATCH。自然语言时机表达才采用增量合并。
规则不能放宽全局授权、类目或免打扰，且不会创建后台调度。主动系统信号没有到来时，不会自动在 11 点发起请求。

<a id="timing-decision"></a>

### 时机约定与推荐入口的关系

下图概括用户主动与系统主动两条路径；同一阶段内的精确检查顺序以 Policy 为准。

```mermaid
flowchart TD
    E[推荐请求] --> USER{内部 user_initiated 标志?}
    USER -->|是| ACTIVE[用户主动请求路径]
    USER -->|否| SYSTEM[系统主动触达路径]
    SYSTEM --> AUTH{授权、类目与个人时机都允许?}
    AUTH -->|否| STOP[不主动推荐，记录原因]
    AUTH -->|是| GLOBAL{全局免打扰、频次、冷却允许?}
    GLOBAL -->|否| STOP
    GLOBAL -->|是| OPP[机会判断与场景抑制]
    OPP -->|不值得或重复| STOP
    OPP -->|继续| HARD[引擎候选与全部硬约束]
    ACTIVE --> CATEGORY{类目开关允许?}
    CATEGORY -->|否| STOP
    CATEGORY -->|是| HARD
    HARD --> GUARD[路由、生成、Guard 与交付]
    GUARD --> OUT[可交付结果或明确的空/拒绝结果]
```

preferred_hours 是额外允许范围，不会覆盖 quiet_hours 或全局免打扰；该图描述场景信号的处理，不包含调度。第四阶段专用午餐计划会由后台唤醒，再经过相同主动时机规则；单独保存时机设置不会创建计划。

## 9. 运行、存活与页面配置

GET `/v1/runs/{run_id}?user_id=...&tenant_id=t_demo`：返回 run 与 events，归属不符或不存在为 404。run 有 task_type、state、goal、phase_data、pending、deadline_at、updated_at 及身份关联。
conversation 与 recommendation 是不同运行；读取推荐选品 Trace 用 recommendation.task_id。状态图和恢复边界见 [开发与架构](./开发与架构.md)。

GET `/health` 仅返回 `{"ok":true}`，不探测真实供应商、Key 有效性、模型质量或数据库可写性。不能把它当成全部依赖就绪检查。
GET `/v1/client-config` 返回 mode=mock/live、model、users（user_id / city）；不返回 Key、endpoint 或完整 Settings。它是本地演示配置，不是认证用户目录。

## 10. 错误与结果判断

| 场景 | HTTP/事件 | 处理建议 |
| --- | --- | --- |
| 参数缺失、额外消息字段、非法类型或枚举 | 422 | 修正输入，查看 detail |
| 用户或租户不匹配、会话/任务不属当前身份 | 404 | 核对请求身份与关联对象 |
| 任务不存在 | 任务查询 404；反馈 400 | 不要把随机 ID 当真实任务 |
| 消息编号占用、同 ID 文本不同 | 409 | 新逻辑消息生成新 ID，原请求重试保持原文本 |
| 记忆不存在或 PATCH 指向非 active 记录 | 404 | 重新查询当前有效版本 |
| PATCH/时机写入策略拒绝 | 422 | 检查内容结构、类型和期限 |
| 无可交付商家 | 200 + empty/空列表 | 展示原因，不自动放宽约束 |
| 模型不可用但可降级 | 200 + degraded/降级信息 | 查看业务 status、source、fallback_reason 和运行事件 |
| SSE 开始后出错 | 200 + error 事件 | 不把此前 delta 认作完整结果；按原消息编号恢复查询 |

未捕获的意外异常仍可能返回 500 或使运行停在中间状态；当前没有所有错误都转成终态的全局恢复器。客户端必须分别处理 HTTP 错误、SSE 错误、业务降级与 awaiting_user。


## 持续学习与画像（第三阶段）

所有新用户接口以路径 user_id + query tenant_id=t_demo 校验 Catalog 归属。关联对象必须归属于同一 owner。当前仍是声明身份，不是生产认证。

|方法|路径|请求/返回|
|---|---|---|
|POST|/v1/user-events|UserEvent；返回 ok / duplicate / event|
|GET|/v1/users/{uid}/events|query start/end/event_type；返回 events，包括撤销控制记录|
|GET|/v1/users/{uid}/profile|preferences、explicit_memories、seeded、summary、settings、unknown_dimensions、changes|
|POST|/v1/users/{uid}/profile/rebuild|重放当前owner；返回当前完整画像；学习关闭则冻结推断|
|GET|/v1/users/{uid}/preferences/{pid}/evidence|preference、explanation、真实events、confidence_note|
|POST|/v1/users/{uid}/preferences/{pid}|action=confirm/reject/delete/correct/relearn；correct另传value|
|GET|/v1/users/{uid}/learning-settings|learning_enabled、personalization_enabled|
|PUT|/v1/users/{uid}/learning-settings|完整两个布尔开关，立即用于新请求|
|DELETE|/v1/users/{uid}/learning-data|必须confirm=true；raw_events=false清画像，true清事件及关联副本|
|GET|/v1/users/{uid}/consumption-summary|query start/end；count/total_amount/average_amount/lunch_count/lunch_average/event_refs|

确认判断示例：`POST /v1/users/u_newcomer/preferences/实际pid?tenant_id=t_demo`，body `{"action":"confirm"}`。否定与删除分别传reject、delete；修改示例`{"action":"correct","value":"轻食"}`，值受实际catalog词表校验。恢复受抑制判断传relearn，不会自动清除其他场景条目的独立控制。

关闭学习但继续使用旧画像：

```http
PUT /v1/users/u_newcomer/learning-settings?tenant_id=t_demo
Content-Type: application/json

{"learning_enabled":false,"personalization_enabled":true}
```

清除画像：`DELETE /v1/users/u_newcomer/learning-data?tenant_id=t_demo&confirm=true&raw_events=false`。清除原事件改为raw_events=true。没有confirm=true返回422。返回`{"ok":true,"raw_events_deleted":false,"suppression_retained":true}`，字段按实际操作变化。

事件幂等键与内容冲突、非法金额/商品/时间/目标返回422；归属不匹配返回404，避免暴露他人对象是否存在。旧feedback接口继续使用400错误语义，并新增支持全部统一事件；可选body user_id/tenant_id会与任务核验，旧调用缺省时从任务推导。

推荐商家新增score_details，各得分及applied来自实际Runtime；metrics新增personalization_enabled、personalization_applied。画像中的display_value为人类可读标签，value仍为稳定业务值。旧返回字段保留。Trace里新增personalization_decision，不将检索记忆自动解释成排序因果。

消费汇总仅统计有效consume并按决策链去重；选择、曝光、订单不会计为消费。学习关闭时的手动消费仍可查事实汇总，不进入画像。空金额样本的average_amount/lunch_average为null，不返回虚构的0元习惯。

当前事件接口没有分页；清理不删除历史任务、Trace、聊天与交付计数。接口不是全数据遗忘机制，完整边界见[画像与记忆](./个人画像与记忆体系.md)。
