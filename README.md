# rec-agent

一个自研的个人推荐 Agent：既能根据场景判断是否主动推荐，也能通过多轮消息理解当下需求、管理个人记忆，并解释推荐依据。

第三阶段已加入统一行为事件、可解释偏好学习、个性化排序和个人画像中心。顶部“个人画像”可以查看依据、纠正判断与控制学习；推荐卡片支持选择、收藏和手动确认真实消费。见[第三阶段说明](./docs/personal-agent-第三阶段.md)、[验收与截图](./docs/第三阶段验收报告.md)、[长期模拟实测](./docs/长周期模拟评测.md)。

当前完整可运行实现是 **Python / FastAPI / SQLite**，默认 Mock 无需 API Key。真实模型使用现有 OpenAI 兼容客户端；Agent 循环、工具白名单、状态机、记忆写入和交付校验都在本仓库实现，没有引入外部 Agent 编排框架。

仓库：[lhf2018/rec-agent](https://github.com/lhf2018/rec-agent)。

第四阶段已加入 **持久午餐计划与后台唤醒**：跨会话排期、暂停/恢复/取消、进程重启对账、应用内推荐历史和真实消费回顾。启动后点击顶部“午餐计划”，或输入“未来5个工作日，午餐每次不超过30元，11:30给我建议，不要连续两天同品类”。见[第四阶段说明](./docs/personal-agent-第四阶段.md)。

## 一图了解

![个人推荐 Agent 的入口、受控执行、校验交付与 SQLite 状态](./docs/images/personal-agent-overview.svg)

模型提出下一步，运行时决定工具许可、记忆写入与交付；详见 [图解导览](./docs/图解导览.md)。

## 能做什么

| 能力 | 当前行为 |
| --- | --- |
| 会话推荐 | 输入今天的口味、预算，继续要求换批、解释或纠正偏好 |
| 可管理的记忆 | 查看来源和有效期，修改产生新版本，删除后不再进入新上下文 |
| 临时与长期区分 | “今天不吃辣”作用于会话，“以后别推辣的”经过策略写入长期约束 |
| 多轮工具观察 | 模型查记忆或提出写入后，读取工具返回，再继续决策；信息不足时等待用户 |
| 主动时机规则 | 额外限制频次、冷却、允许时段与免打扰，不恢复已关闭的个性化授权 |
| 流式体验 | 实时运行进度、校验后分段回复，最终结果到达后展示推荐卡片 |
| 可追溯推荐 | 封闭候选、证据/记忆引用、独立 Guard、运行状态与 Trace |
| 离线验证 | 原四臂对照、多轮回放、质量用例、SSE 与 FakeOpenAI 协议检查 |

**当前边界**：已有专用午餐计划调度；没有通用延后提醒、服务离线唤醒、外部消息通知、自动下单/支付、通用动作确认、统一登录认证、任意中断点自动恢复或线上收益结论。自然语言支持有范围，歧义表达先澄清。Java 保留已有实现，尚未同步个人 Agent 与流式页面能力。

## 五分钟启动 Python

从仓库根目录，在 Windows PowerShell 执行（需要已安装的 Python 3.10+）：

```powershell
cd python
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m uvicorn rec_agent.api:app --host 127.0.0.1 --port 8000
```

没有 py 启动器时，用自己的 Python 3.10+ 解释器替换第一条 Python 命令。macOS/Linux 与其他安装方式见 [配置与验证](./docs/配置与验证.md)。

打开 [会话页面](http://127.0.0.1:8000/)；原实验台在 [/legacy](http://127.0.0.1:8000/legacy)，接口文档在 [/docs](http://127.0.0.1:8000/docs)。默认 Mock 不需要准备 `.env` 或真实 Key。

可依次尝试：

1. “今天想吃清淡的”——获得推荐。
2. “30元以内”——收紧当前会话预算。
3. “为什么推荐这家”——查看原结果的证据。
4. “以后别推辣的”——保存明确约束，在右侧查看和管理。
5. “帮我推荐”——在新会话体验澄清；回答后继续同一运行。

“第二家不喜欢”需要上一轮确实有第二家；换批无合格替代时会明确说明，不解除硬约束凑数。

## 真实模型（可选）

在 `python/` 运行：

```powershell
python -m rec_agent.live --key-file G:\code\api-key.txt --config-file G:\llm.config.txt
```

两个文件位于仓库外，由程序读取。Key 不要复制到代码、日志或 Git。供应商地址与模型应显式配置；现有本机示例为 DeepSeek，其他供应商需匹配自己的 Key、endpoint 和模型，不能根据 Key 外观猜测。

真实启动入口与普通 Mock 入口有预算和循环参数差异，完整配置说明见 [配置与验证](./docs/配置与验证.md)。

## 阅读文档

| 目标 | 入口 |
| --- | --- |
| 第一次使用或演示 | [Python README](./python/README.md)、[使用与接口](./docs/personal-agent-使用与接口.md) |
| 理解架构、状态机、记忆和开发边界 | [开发与架构](./docs/开发与架构.md) |
| 接入全部 HTTP 接口 | [API 参考](./docs/API参考.md) |
| 接入流式聊天、处理中断与重试 | [流式协议](./docs/流式协议.md) |
| 配置、启动、验证及指标 | [配置与验证](./docs/配置与验证.md) |
| 定位卡住运行、空推荐和记忆问题 | [运行与排查](./docs/personal-agent-运行与排查.md) |
| 找到历史方案与迭代证据 | [文档导航](./docs/README.md)、[迭代记录](./docs/迭代记录.md) |

## 验证

从 `python/` 使用同一个解释器执行：

```bash
python -m pytest -q
python eval/runner.py
python eval/personal_runner.py
python eval/quality_runner.py
python eval/smoke_llm.py
node tests/stream_client_check.cjs
```

最后一项需 Node 18+；服务本身不依赖 Node。上述默认使用 Mock 或本地 fake，不调用真实供应商。第三阶段实测 156 项 pytest、四臂 19/19、多轮 4/4、质量 16/16；具体覆盖与局限见 [验证说明](./docs/配置与验证.md)。

## 仓库布局与 Java

```text
docs/        当前参考文档、历史设计、评审与迭代记录
python/      完整可运行实现、页面、fixtures、测试与评测
java/        既有 Java 实现，本轮个人 Agent 能力尚未同步
```

Java 的独立使用方式见 [java/README.md](./java/README.md)，不要把 Python 的会话、记忆或 SSE 接口视为 Java 已有能力。
