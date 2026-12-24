# rec-agent · Python

当前 Python 实现覆盖主动场景推荐、多轮会话、个人记忆、主动时机个性化与 SSE 页面。默认 Mock 无需 API Key；真实模式沿用 OpenAI 兼容客户端。运行时由仓库实现，Java 尚未同步本轮能力。

第三阶段：统一事件账本、持续学习、带证据的个人画像、隐私开关与行为重排已接入现有主链路。见[第三阶段入口](../docs/personal-agent-第三阶段.md)、[完整验收](../docs/第三阶段验收报告.md)。启动后点击顶部“口味与记录”；选择不代表下单，消费需要确认商品及真实金额。

首页现为「主动推荐 / 对话助手」两个独立 Tab，顶部提供 Tool / MCP。最新使用方式见[仓库首页](../README.md)、[场景主动推荐](../docs/场景主动推荐与双区界面.md)与[Tool / MCP](../docs/饮食工具与MCP.md)。

阅读总入口：[文档导航](../docs/README.md)。本文负责安装、演示与日常操作，完整字段见 [API 参考](../docs/API参考.md)，实现细节见 [开发与架构](../docs/开发与架构.md)。

第四阶段：顶部“午餐计划”支持工作日排期、预算、避免相邻批次重复品类、后台唤醒、暂停/恢复/取消、重启对账与消费证据回顾。聊天支持明确创建句式。见[第四阶段](../docs/personal-agent-第四阶段.md)。

## 1. 环境与安装

- Python 3.10+，FastAPI、Pydantic、uvicorn 等版本见 [pyproject.toml](./pyproject.toml)。
- SQLite 随 Python 提供，不需要额外数据库服务。
- Node 18+ 可选，仅用于前端流解析测试；无需 npm install 或前端构建。
- 以下命令均从 `python/` 目录运行。不要混用不同环境的 python 与 pytest。

Windows PowerShell：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m uvicorn rec_agent.api:app --host 127.0.0.1 --port 8000
```

macOS/Linux：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m uvicorn rec_agent.api:app --host 127.0.0.1 --port 8000
```

其他 3.10+ 环境也可直接 `python -m uvicorn ...`。本机已验收解释器为 `G:\software\anaconda\python.exe`，不是其他机器必须安装的路径。

| URL | 用途 |
| --- | --- |
| `/` | 会话、推荐、记忆和时机管理页面 |
| `/legacy` | 原主动推荐实验台 |
| `/docs` / `/openapi.json` | OpenAPI UI / schema |
| `/health` | 进程存活，不检查真实供应商 Key |

默认不必创建 `.env`。如已有 `.env`，其值可能改变普通启动行为。环境变量与入口优先级见 [配置与验证](../docs/配置与验证.md)。

## 2. 第一次页面演示

选择“新朋友”或“面食老客”，新建会话后依次输入：

| 输入或操作 | 应看到什么 |
| --- | --- |
| 今天想吃清淡的 | 实时处理进度；最终出现经过校验的推荐卡片 |
| 30元以内 | 当前预算收紧，商品/商家仍遵守全部硬约束 |
| 为什么推荐这家 | 对应此前任务的理由与证据；卡片可打开依据弹窗 |
| 以后别推辣的 | 明确约束写入个人记忆，顶部「偏好设置 → 个人记忆」可查来源和有效期 |
| 修改这条记忆 | 产生新版本，旧记录保留为 superseded |
| 删除记忆 | 当前记录标记 deleted，后续有效上下文排除 |
| 工作时不要打扰 | 保存 09–18 点额外主动免打扰规则 |
| 推荐时机页签 | 调整时区偏移、频次、冷却、允许/免打扰时段 |

牌面与商家集合受用户画像、已有记忆、库存、位置和曝光影响，不保证每次相同。商家指代必须唯一；没有第二家时不能用“第二家不喜欢”完成绑定。换批为空是允许结果，不自动绕过约束。

在新会话只说“帮我推荐”，会进入 awaiting_user；回答“清淡”可继续。页面默认附上海演示位置；纯 API 调用缺少位置时会继续问位置，不编造坐标。可以在等待与回答之间重启服务，恢复应沿用同一个 run_id。

## 3. 数据怎样区分

| 内容 | 保存位置 | 是否跨会话 |
| --- | --- | --- |
| 原始双方消息 | messages | 保留交互，不全部自动变成个人记忆 |
| 今天的口味、预算、临时忌口 | sessions 的短期字段 | 限当前会话，UTC+08 次日零点后读取时排除 |
| 明确偏好、约束、约定、事件 | memories | 有效状态与 TTL 内可跨会话使用 |
| 负反馈、曝光、交付与场景记录 | 原 Store 动态表 | 独立持久化，参与硬过滤、频控和去重 |

“今天不吃辣”和“以后不吃辣”不是同一生命周期。“不是不吃辣”或含糊条件先澄清。点击只形成事件，不直接写为长期喜欢。

删除 memories 不会删除全部原始消息、任务、Trace 或独立不感兴趣 TTL；也不能移除种子硬约束。修改记忆要使用 PATCH 返回的**新 memory_id**。

## 4. 模型模式与外置 Key

普通启动默认 `REC_AGENT_USE_MOCK_LLM=true`。切换真实模式建议使用专用入口：

```powershell
G:\software\anaconda\python.exe -m rec_agent.live --key-file G:\code\api-key.txt --config-file G:\llm.config.txt --port 8000
```

Key 文件由程序直接读取，不在页面输入，不复制到仓库。外置供应商文件示例：

```text
base_url=https://api.deepseek.com/v1
model=deepseek-chat
```

可传 `--base-url`、`--model` 覆盖。不要输出 Settings 或 Key 文件排查；配置变更需要重启。live 默认仅监听 127.0.0.1，采用较长本地验证预算，与普通入口默认值不同。

如果使用常规入口配环境变量，PowerShell 语法为：

```powershell
$env:REC_AGENT_USE_MOCK_LLM = 'false'
$env:REC_AGENT_LLM_API_KEY_FILE = 'G:\code\api-key.txt'
$env:REC_AGENT_LLM_CONFIG_FILE = 'G:\llm.config.txt'
python -m uvicorn rec_agent.api:app --host 127.0.0.1 --port 8000
```

这只是另一种启动方法，不要在同一端口重复启动两个服务。重启前先确认进程确实属于本项目。更多字段、优先级和失败原因见 [配置与验证](../docs/配置与验证.md)。

## 5. 接口分组

| 分组 | 接口 |
| --- | --- |
| 推荐 | POST /v1/recommendation-tasks；GET 任务与 /trace |
| 反馈 | POST /v1/recommendations/{task_id}/feedback |
| 消息 | POST /v1/sessions/{session_id}/messages；POST 同路径 /stream |
| 历史 | GET /v1/users/{user_id}/sessions；GET /v1/sessions/{session_id}/messages |
| 记忆 | GET /v1/users/{user_id}/memories；PATCH/DELETE 指定 memory_id |
| 时机 | GET/PUT /v1/users/{user_id}/delivery-preferences |
| 运行 | GET /v1/runs/{run_id}?user_id=...&tenant_id=t_demo |
| 页面配置 | GET /v1/client-config |

完整字段、错误、默认值、幂等与 owner 行为见 [API 参考](../docs/API参考.md)；可复制的 PowerShell 全流程见 [使用与接口](../docs/personal-agent-使用与接口.md)。

客户端应区分 HTTP 成功、会话 state 与推荐 status。completed 且 recommendation=null 可能是保存偏好或解释；SSE result 也可能返回 received 缓存，不保证推荐已完成。

## 6. 流式接入

页面默认走 SSE：真实运行进度→已校验回复分段→完整结果。事件为 status、reply_delta、result、error，10 秒空闲心跳；推荐卡片在 result 后展示。

这里没有上游 token 透传，未把内部规划草稿或原始工具参数流给浏览器。回复先完成校验和持久化，再按最多 12 个字符分段，前端按帧绘制。

断线不取消已认领工作；重试复用原 message_id、会话与文本，避免重复写入。没有 Last-Event-ID 断点续传或停止任务按钮。完整客户端示例、事件字段与缓冲排查见 [流式协议](../docs/流式协议.md)。

## 7. 主动时机规则

可以设置暂停、滚动窗口次数上限、冷却、允许时段与额外免打扰。“午饭前推荐”对应 11–12 点允许窗口，“工作时不要打扰”对应每天 09–18 点；目前不接工作日历。

普通场景推荐在收到主动信号时检查规则；第四阶段午餐计划也会后台唤醒并走相同规则，尚无通用延后提醒。个人允许窗口不能覆盖全局/个人免打扰，也不能恢复关闭的个性化授权。用户主动提问可处理当前请求，不恢复系统推送。

当前个人时机用固定 UTC 偏移，不支持完整夏令时规则；“每天最多几次”实际复用全局计数窗，默认滚动 24 小时，不是自然日清零。

## 8. 测试与评测

```powershell
python -m pytest -q
python eval/runner.py
python eval/personal_runner.py
python eval/quality_runner.py
python eval/smoke_llm.py
node tests/stream_client_check.cjs
node --check web/personal.js
```

默认全部无需真实 Key。SSE 测试会在本机随机端口启动临时服务；若端口绑定被拦截，应区分环境失败与业务断言失败。

第三阶段实测为 156 项 pytest、四臂 19/19、原多轮 4/4、新质量 16/16、FakeOpenAI 2/2。本轮完成桌面/移动浏览器验收；新增画像工具未调用真实供应商付费验收，真实供应商记录属于历史阶段。测试数量不代表线上收益或全部中文理解都正确。

需要真实供应商验证时单独运行 `python eval/smoke_llm.py --real --key-file G:\code\api-key.txt`。它会发起实际模型调用，不属于默认离线回归。指标口径与覆盖矩阵见 [配置与验证](../docs/配置与验证.md)。

## 9. 目录与排查

```text
rec_agent/       HTTP、会话、推荐、原话解析、记忆、配置与持久层
  runtime/       两类模型循环、工具、状态机、Guard、Trace 与预算
web/             personal 页面、SSE 解码器与 legacy 实验台
fixtures/        商家、商品与演示用户种子
tests/          自动化用例与 Node 流解码检查
eval/           四臂、多轮、质量与协议冒烟
```

默认数据库 `python/data/rec_agent.db`，已被 Git 忽略；当前没有通用 DB_PATH 环境变量。Store 启动自动执行可重复的 v3 增量表迁移，升级前应备份，见[事件模型与迁移](../docs/用户行为事件模型.md)。备份、运行 ID 关联、进程中断与常见问题见 [运行与排查](../docs/personal-agent-运行与排查.md)。

## 10. 尚未完成

统一登录认证、每会话串行队列、任意崩溃点恢复、通用后台提醒/外部通知、待确认动作/下单/支付、彻底遗忘、Java 同步与线上实验。当前身份来自请求声明，适用于本地可信演示，不应直接作为公网多用户服务。

## 11. 第三阶段验证

```powershell
python eval/long_term_runner.py --days 7 30 90 --seed 20261223
python -m pip install playwright
python eval/browser_acceptance.py
```

浏览器脚本使用已安装的 Chrome，无需把 Playwright 加入服务运行依赖。它在8013端口启动隔离服务，使用临时数据库并在结束时关闭；请确保该端口空闲。报告在 eval/reports，截图在 docs/images/phase3。长周期模拟不真实等待，首次约需数分钟，结果不能证明线上收益。
