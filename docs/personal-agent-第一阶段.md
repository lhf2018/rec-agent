# Personal Agent 第一阶段（Python）

后续更新：[第二阶段](./personal-agent-第二阶段.md) 已接入会话页面、扩展理解、完整个人工具观察循环、可执行时机规则和质量评测。本文保留第一阶段设计与当时验证边界。

本说明扩展技术方案 v1.6。运行时、状态机、记忆策略、工具网关均由仓库实现；未引入 Agent 编排框架。Java 尚未同步本轮能力。

配套文档：[使用与接口](./personal-agent-使用与接口.md) · [运行与排查](./personal-agent-运行与排查.md) · [后续路线建议](./personal-agent-后续路线.md)。后续路线中的能力为建议，不能视为当前实现。

## 架构与运行状态

`ConversationService → RunRuntime / PersonalToolGateway → MemoryPolicy / RecommendationService`。
推荐继续复用 `AgentLoop → ToolExecutor → Guard → Policy`，资格、机会、封闭候选、候选版本、至多一次补召回、交付与反馈语义保持独立。

SQLite 新增 runs、run_events、sessions、messages、memories 表，与原 tasks、feedback、exposures 等表分开。
Run 包含 run_id、tenant_id、user_id、session_id、task_type、state、goal、phase_data、pending、deadline_at、updated_at。
推荐 task_type=recommendation；消息处理为 conversation。推荐任务 ID 同时是其运行 ID；消息运行在结果中返回关联的推荐任务 ID。

合法转移由 `runtime/state.py` 唯一定义：

| 当前状态 | 可转入 |
| --- | --- |
| received | context_ready、failed |
| context_ready | model_turn、validating、awaiting_user、degraded、failed |
| model_turn | tool_pending、validating、awaiting_user、degraded、failed |
| tool_pending | model_turn、validating、awaiting_user、degraded、failed |
| awaiting_user | context_ready、failed |
| validating | completed、degraded、failed、model_turn |
| completed / degraded / failed | 终态 |

每次转移与事件在同一 SQLite 事务中持久化，包含前后状态、原因、UTC 时间；非法转移抛错并留下拒绝事件。
模型仅提出意图与工具参数，不能指定运行状态或直接写表。推荐特定的候选版本与阶段标记放在 phase_data.recommendation，通用状态图不认识这些字段。
推荐步骤、工具观察、Guard 结果另写运行事件，现有 trace 接口保留并增加 run / events。

等待问题保存在 pending，同时保存会话 pending_run。重新创建 Store / Service 后，同会话新消息恢复同一个运行 ID；恢复时清空 pending，并分配新的本轮 deadline。
每次真实模型和工具执行前检查 deadline；推荐子任务沿用消息本轮剩余 deadline。DIRECT 重试、REACT 步数、工具总次数、连续提交失败仲裁与模型异常降级继续受限。
工具失败、模型不可用、协议拒绝都有可检查的事件。Mock 识别使用确定性规则；真实模式沿用 OpenAICompatibleClient 的 function calling，模型提出的记忆仍须与用户原话匹配。

推荐幂等键沿用 tenant+user+trigger+scene_id；执行前事务认领 pending 任务，重复请求返回同一任务。消息可传 message_id，执行前认领并缓存响应，重试不会重复工具写入或交付；不同内容复用 ID 返回冲突。
同一逻辑消息请显式传稳定的 message_id。未传时服务器分配新 ID，每次请求视为新消息。处理中重试可得到 received/pending，应查询运行或任务结果。
进程意外中断时，已持久化运行与 Trace 可检查；本轮自动恢复范围为 awaiting_user。其他中断阶段不自动重放具有副作用的工具，也不自动重新交付。

## 记忆模型与写入规则

每条记忆包含 memory_id、user_id、tenant_id、memory_type、结构化 content、source、confidence、status、created_at、updated_at、expires_at、evidence_ref。时间统一 UTC。

| 类型 | content.key | content.value |
| --- | --- | --- |
| episodic | event | 事件字符串；反馈关联任务 ID |
| preference | preferred_tags / long_term_categories / frequent_merchants | 字符串数组 |
| constraint | dietary_forbid / blocked_merchants | 字符串数组 |
| instruction | instruction | 用户约定文本，本轮仅进入上下文 |

来源优先级：user_explicit > feedback > system_seed > behavior_inferred。同来源置信度更高者优先；相同置信度的新明确表达替代旧值，旧记录为 superseded。记忆类型与 key 必须匹配，长度、值类型、TTL 均校验。
新增硬约束与此前同 key 约束取并集，不能借一次新提议移除旧忌口或拉黑；合并后的 TTL 不短于已有约束，已有永久约束仍为永久。偏好不能改变硬约束；原种子忌口、拉黑、Store 未过期不感兴趣始终独立合并。
用户管理 PATCH 是明确修改，产生新记录并将原记录 superseded；DELETE 将指定记录标为 deleted。修改个人记忆仍不能更改种子硬约束或 Store 负反馈 TTL。

模型只可调用 propose_memory_update 提出提议。网关绑定当前租户与用户，不接受模型传 owner。用户明确来源必须由当前消息的确定性提取结果证明，evidence_ref 强制由网关绑定消息 ID。
未知偏好表达先澄清；当前可可靠提取「以后别推辣的」、清淡/面食/沙拉/汉堡/咖啡偏好，以及打扰约定。模糊表达不自动生成长期画像。模型不能凭空使他人记忆失效，也不能通过修改 source 绕过原话校验。
模型提出 update/invalidate 当前从严拒绝；用户修改、失效走用户管理 API。内部可信反馈/种子管道经同一策略落库。
单次点击、曝光、不感兴趣仅形成 episodic，不提升为 preference；not_interested 原 TTL 不变。会话消息保存在 messages，不默认都提升为长期记忆。

快照读取当前有效记忆；deleted、superseded、已过期记录不进入默认检索或上下文。显式 status 查询可审计 superseded/deleted；过期记录保留数据库供追溯。
硬约束全量合并，不能被长度预算截断。软记忆按当前消息相关性、来源和更新时间选取，至多 20 条、6000 字符，并标明来源；当前消息、原有画像和硬约束独立供应。
本轮实际使用的 memory_id 写入运行阶段与 Trace。推荐结构增加 memory_ids。Guard 校验引用在本轮使用集合内，并实时重查归属、有效状态与 TTL；理由中显式出现的 mem_ ID 同样检查，修复模型草稿不得抹去非法记忆引用。
解释复述关联任务已交付的理由和 evidence_ids；仅仍有效且属于本轮上下文的历史 memory_ids 可以再次引用。不会把记忆内容当作商家价格或库存证据。

## 接口与会话

原五个推荐/反馈/健康接口兼容，新增：

| 方法 | 路径 | 入参与行为 |
| --- | --- | --- |
| POST | /v1/sessions/{session_id}/messages | tenant_id、user_id、message；可选 task_id、message_id、scene |
| GET | /v1/users/{user_id}/memories | tenant_id（默认 t_demo）、memory_type、keyword、status（默认 active） |
| PATCH | /v1/users/{user_id}/memories/{memory_id} | content、expires_at；query tenant_id |
| DELETE | /v1/users/{user_id}/memories/{memory_id} | 软删除；query tenant_id |
| GET | /v1/runs/{run_id} | user_id、tenant_id，返回 run 和 events |

消息响应包含 session_id、run_id、state、reply、recommendation、message_id。recommendation 为原推荐结果结构或 null。
会话首次执行推荐需要 scene，或关联已有 task_id 的 scene；后续复用会话位置，不编造用户坐标。内容太泛或缺位置时通过 ask_user 停止并等待回答。
「今天想吃清淡」只影响本会话短期需求，不默认永久保存。「换一批」排除本会话已展示、关联任务和曝光窗内商家，再走完整推荐链路，无可交付替代则明确说明。
原始双方消息持久保存；真实模型仅接收最近 10 条相关历史，本轮不做历史摘要。会话历史与个人记忆独立。

主动请求仍经过资格、机会、候选、路由、Guard、交付。user_initiated 仅在服务内部设置，外部不能通过原 CreateTaskRequest 打开。
主动请求可绕过主动推送授权、免打扰、频控、冷却与主动机会抑制；类目关闭、忌口、拉黑、未过期不感兴趣仍生效。关闭个性化时，主动处理会清除种子/记忆软偏好，仅使用当前需求、场景与硬约束。不会回写 allow_personalized，后续系统主动任务依旧 not_authorized。
成功交付仍写 Store，用于后续主动治理。类目关闭由引擎硬过滤，同时全局 * / active_recommend 资格开关保持原拒绝语义。

当前 MVP 无登录认证：与原接口一样，user_id / tenant_id 被视为上游已验证的身份声明。实现拒绝跨 owner 访问指定记忆、会话、关联任务与运行；上线前必须由认证中间件绑定身份，不能将任意 URL 用户 ID 当作登录凭证。

## 工具与边界

ToolRegistry 是统一白名单与 schema 真源。未知工具、参数类型/枚举/范围不符会被拒绝。
会话 PersonalToolGateway 只允许 search_memory、propose_memory_update、ask_user；归属由运行时绑定。
推荐 DIRECT 仍仅允许 submit_recommendation；REACT 只开放原推荐工具，不能直接调用个人写入工具。
会话阶段独立使用个人工具，不把它们作为 DIRECT 的推荐查询权限。所有用户消息、记忆、工具观察均作为数据，不得覆盖系统提示、白名单与授权。

为后续预留 schedule_followup（必须有时区、触发时间与去重、撤销）和 propose_action（必须有动作提议、用户确认及执行凭据分离）。本轮未实现延后提醒、待确认动作、下单、支付、向量库、线上实验；Java 未同步。

## 验证

基线：pytest 52 passed；四臂离线评测 19/19。机器默认 python 为缺依赖的 Python 3.7，验证使用 `G:\software\anaconda\python.exe`（Python 3.10）。

```powershell
cd python
G:\software\anaconda\python.exe -m pytest -q
G:\software\anaconda\python.exe eval/runner.py
G:\software\anaconda\python.exe eval/personal_runner.py
G:\software\anaconda\python.exe eval/smoke_llm.py
```

所有验证默认无需真实 Key。新增 personal_cases.json 回放初始记忆、纠正、推荐、解释、换批、点击与重启澄清；断言最终硬约束、来源与替代状态。FakeOpenAI 检查真实客户端协议链路；本轮不访问真实供应商。

本轮最终验证：pytest **77 passed**（原基线 52）；四臂 **19/19**；多轮 **4/4**；FakeOpenAI **2/2**；`git diff --check` 通过。
