# rec-agent · Python

场景触发的**主动推荐 Agent** MVP（Python / FastAPI）。用户不搜索、不对话时，系统根据场景与用户状态判断是否值得推荐；由推荐引擎产出封闭候选，再按路由走规则 / 一次模型决策 / ReAct；经独立校验与交付治理后站内展示，并支持反馈闭环。

设计文档见仓库根目录 [`docs/技术方案.md`](../docs/技术方案.md)。

## 它解决什么问题

| 决策 | 问题 | 谁负责 |
| --- | --- | --- |
| 主动决策 | 现在能不能推、值不值得推？ | 资格 Eligibility + 机会 Opportunity |
| 推荐决策 | 推哪些商家/商品、理由是什么？ | 引擎 + RULE / DIRECT / REACT |
| 交付决策 | 算出来的结果能不能给用户看？ | Guard + 交付治理 |

推荐形态：以**商家**为主，每家关联 **1–3** 个商品。第一版使用本地种子数据 + **Mock LLM**（无需 API Key）。

## 目录

```text
rec_agent/          # 核心代码
  policy.py          # 资格 / 机会 / 路由 / 交付
  snapshot.py        # 只读用户快照
  engine.py          # 召回 · 硬过滤 · 排序
  feedback.py        # 负向反馈（不经 Agent）
  runtime/           # loop · guard · registry · trace · budget
  api.py             # FastAPI
  service.py         # 任务编排
fixtures/            # 商家与用户种子
tests/               # 单测
eval/                # 离线评测（含规则重排基线）
web/                 # 本地演示页
```

## 环境要求

- Python ≥ 3.10
- Windows / macOS / Linux

## 快速开始

在本目录（`python/`）下：

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\activate
# macOS / Linux
# source .venv/bin/activate

pip install -e ".[dev]"
cp .env.example .env   # 可选；默认已是 mock
```

### 测试与评测

```bash
pytest -q
python eval/runner.py
```

### 启动服务

```bash
uvicorn rec_agent.api:app --reload --port 8000
```

浏览器打开 <http://127.0.0.1:8000/>  
API 文档：<http://127.0.0.1:8000/docs>

## 演示用户（fixtures）

| user_id | 说明 |
| --- | --- |
| `u_noodle_regular` | 面食老客 |
| `u_dietary` | 忌口「辣」+ 拉黑店 |
| `u_newcomer` | 新客（偏场景/热门） |
| `u_budget` | 低客单价 |
| `u_conflict` | 长期汉堡 vs 短期面食 → 易走 REACT |
| `u_opt_out` | 关闭个性化 → `skipped` |

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/recommendation-tasks` | 创建推荐任务（幂等） |
| GET | `/v1/recommendation-tasks/{id}` | 查询结果 |
| GET | `/v1/recommendation-tasks/{id}/trace` | 结构化步骤 |
| POST | `/v1/recommendations/{id}/feedback` | 曝光 / 点击 / 不感兴趣 |
| GET | `/health` | 健康检查 |

## 配置

见 `.env.example`。环境变量前缀 `REC_AGENT_`。

## 真实 LLM（可选）

默认 `REC_AGENT_USE_MOCK_LLM=true`。**密钥不要放进仓库**，放在盘符外置文件：

| 文件 | 内容 |
| --- | --- |
| `G:\code\api-key.txt` | 一行 API Key，由程序读取，不复制到仓库 |
| `G:\llm.config.txt` | `base_url=https://api.deepseek.com/v1` · `model=deepseek-chat` |

```bash
# 外置文件冒烟（不把 key 写入本仓库）
python eval/smoke_llm.py --real

# 或环境变量
REC_AGENT_USE_MOCK_LLM=false
REC_AGENT_LLM_API_KEY_FILE=G:\code\api-key.txt
REC_AGENT_LLM_CONFIG_FILE=G:\llm.config.txt
```

独立真实模式启动入口（默认 Mock 的原启动方式保留）：

```powershell
G:\software\anaconda\python.exe -m rec_agent.live --key-file G:\code\api-key.txt
```

程序读取该文件和现有外置 `G:\llm.config.txt`，不输出 Key；文件修改后重启生效。供应商地址和模型必须与 Key 匹配，可通过 `--base-url`、`--model` 或 `--config-file` 指定，不根据 Key 猜测供应商。默认只监听 `127.0.0.1:8000`。

未配置 key/base 时 Agent 会降级为 `llm_not_configured`；官方 OpenAI 401 时为 `llm_invalid_api_key` → 引擎基线。

无 Key 也可冒烟协议路径（本地 FakeOpenAI）：`python eval/smoke_llm.py`

## 里程碑（MVP）

- [x] 引擎硬过滤 + 资格 / 机会 / 路由
- [x] DIRECT / REACT（mock）+ Guard + Store 动态状态
- [x] deadline 预算 + 统一评测（含规则重排）
- [x] 真实 Tool-Calling LLM（保留 mock）+ submit 协议 / 仲裁
- [x] 曝光 / 商品工具进决策；机会事件埋点；Trace 时间线
- [ ] 线上小流量实验（有真实行为后再做；清单见 `eval/human_review_checklist.md`）


## Personal Agent 第一阶段

新增能力仅在 Python 实现，Java 尚未同步。设计、状态转移、权限与边界见 [第一阶段设计](../docs/personal-agent-第一阶段.md)。默认 Mock 无需 API Key。

完整阅读入口：[文档导航](../docs/README.md) · [使用与接口](../docs/personal-agent-使用与接口.md) · [运行与排查](../docs/personal-agent-运行与排查.md) · [后续路线建议](../docs/personal-agent-后续路线.md)。

| 方法 | 新接口 | 说明 |
| --- | --- | --- |
| POST | `/v1/sessions/{session_id}/messages` | 消息、多轮需求、纠正、换批、解释、澄清恢复 |
| GET | `/v1/users/{user_id}/memories` | 查询本人有效记忆；支持 tenant_id / memory_type / keyword / status |
| PATCH | `/v1/users/{user_id}/memories/{memory_id}` | 修改 content / expires_at，保留被替代记录 |
| DELETE | `/v1/users/{user_id}/memories/{memory_id}` | 标记 deleted，后续默认检索排除 |
| GET | `/v1/runs/{run_id}?user_id=...&tenant_id=t_demo` | 当前状态、阶段数据、问题与事件 Trace |

演示：启动 uvicorn 后，在 `/docs` 调用消息接口（session_id 任取稳定值）：

```json
{"tenant_id":"t_demo","user_id":"u_noodle_regular","message":"以后别推辣的","message_id":"demo-correction"}
```

再 GET `/v1/users/u_noodle_regular/memories` 查看返回的 memory_id。下一条消息提供位置：

```json
{
  "tenant_id":"t_demo", "user_id":"u_noodle_regular",
  "message":"今天想吃清淡的", "message_id":"demo-recommendation",
  "scene": {
    "scene_id":"demo", "trigger":"refresh", "occurred_at":"2026-12-22T12:00:00Z",
    "location":{"lng":121.47,"lat":31.23}, "radius_m":3000
  }
}
```

同一 session 继续发「为什么推荐这家」「换一批」；解释含原推荐证据与有效 memory_id，运行事件可对应查看。DELETE 对应 memory_id 后，该条记忆不再进入新上下文；种子硬约束与未过期负反馈独立生效。

新会话发「帮我推荐」会返回 awaiting_user，再发「清淡」并附带 scene 即可恢复同一 run_id；可以在两条消息之间重启服务。客户端重试同一消息请复用 message_id，改变内容时使用新的 ID。

用户主动请求可以在关闭个性化时处理当前需求，不恢复系统主动推送；硬约束、类目关闭仍生效。会话与记忆按 user_id / tenant_id 限定归属。本地 MVP 依赖上游验证身份，未提供登录认证。

验证新增多轮回放：

```bash
python eval/personal_runner.py
```

Windows 若 `python` 指向旧环境，可统一使用 `G:\software\anaconda\python.exe` 执行 pytest 与 eval。本轮未实现延后提醒、待确认动作、Java 同步与线上实验。


## 第二阶段：会话页面、自然理解与时机个性化

启动后访问 `/` 使用会话和记忆管理页面；原推荐实验台保留在 `/legacy`。详细实现与边界见 [第二阶段说明](../docs/personal-agent-第二阶段.md)。

可以连续尝试「今天想吃清淡的」→「30元以内」→「第二家以前吃过，不喜欢」→「为什么推荐这家」。临时忌口、预算和品类到 UTC+08 次日零点过期；明确长期表达走受控记忆策略。复杂否定或含糊指代先澄清。

右侧可搜索、修改、删除记忆，并设置主动推荐的频次、冷却、允许时段与免打扰。设置由 Policy 实际执行；当前只约束已有主动信号，不创建定时提醒。原个性化授权、类目开关和全局规则继续生效。

新增 `GET /v1/users/{user_id}/sessions`、`GET /v1/sessions/{session_id}/messages`、`GET/PUT /v1/users/{user_id}/delivery-preferences` 与页面配置接口。个人会话现支持模型→工具→观察→继续决策，保留白名单、步数、deadline 和确定性写入校验。

新增质量回归：`python eval/quality_runner.py`，16 组多轮用例，输出约束/记忆/状态检查及调用、工具、token、消息端到端延迟、降级率。会话与推荐的模型调用指标分层保存；不按 Mock 延迟推断线上表现。


聊天页面已默认使用 SSE 流式接口：发送后立即显示处理进展，最终回复校验落库后分段显示，推荐卡片随最终结果展示。接口为 `POST /v1/sessions/{session_id}/messages/stream`，与原消息入口使用相同请求体；原 JSON 接口保留。事件为 status / reply_delta / result / error，不透传模型未校验草稿。断线重试复用原 message_id，后台已认领工作继续执行；详情见第二阶段说明的“流式会话反馈”。

前端流解码检查：`node tests/stream_client_check.cjs`（Node 18+，无需安装 npm 依赖）。
