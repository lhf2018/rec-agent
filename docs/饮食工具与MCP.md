# 饮食工具与本地 MCP

聊天、HTTP 与 MCP 共用 `python/rec_agent/assistant_tools.py` 中的业务实现。没有新增运行时依赖，不需要额外 API Key，也没有新增代理编排框架。

## 在页面使用

顶部点击 **Tool**，选择「填入对话」，检查输入后发送；也可以直接输入下列句子。顶部 **MCP** 可查看服务与当前用户的接入配置。工具结果保存在当前会话，可在「查看本轮记录」检查调用与结果。明确支持的句式通过运行时直接执行，不调用收费模型。

| 工具 | 示例 | 结果与边界 |
| --- | --- | --- |
| 餐费怎么算 | `150元分5餐，帮我算餐费` | 每餐最多 30 元；按分向下取整，不修改推荐预算、记忆或计划 |
| 最近吃过什么 | `最近7天吃过什么` | 当前用户确认且未撤销的消费，按消费链去重；未确认保持未知 |
| 附近有什么 | `查附近餐厅，30元以内` | 使用页面经纬度与本地样例目录，继续遵守预算、忌口、拉黑和会话临时限制 |
| 这家怎么走 | `清汤面馆怎么走` 或 `第一家怎么走` | 生成外部地图链接，不自动访问地图，不查询路况或到达时间 |

地图链接基于样例坐标，不保证与真实商家匹配。附近查询不是实时 POI 搜索，样例营业状态和价格不代表实时信息。只有用户点击链接才会打开外部地图，地图服务会收到链接中的目标坐标。

餐费计算目前支持上表的明确聊天句式；缺少参数时会询问。HTTP/MCP 还可传 `already_spent` 扣除已花金额。其他复杂表达仍走原有会话解析，不宣称是通用自然语言计算器。

## HTTP 接口

- `GET /v1/assistant-tools`：四个工具的说明和输入 JSON Schema。
- `POST /v1/users/{user_id}/assistant-tools/{tool_name}?tenant_id=t_demo`：请求体就是工具参数对象。

例如 `calculate_meal_budget`：

```json
{"total_budget": 150, "already_spent": 30, "meals": 5}
```

结果包括剩余 120 元、每餐 24 元。金额参数最多两位小数；拒绝无穷值、NaN、零餐数、错误类型和额外字段。工具业务错误返回 `ok: false`，未知工具为 HTTP 404；用户和租户沿用现有归属检查。HTTP 仍是可信本地演示接口，没有新增登录认证。

## 接入 MCP 客户端

实现标准 JSON-RPC 行消息的 **stdio** 服务，支持初始化、能力协商、工具发现、工具调用和 ping。支持协议版本 `2024-11-05`、`2025-03-26`、`2025-06-18`；较新版本客户端可协商到已支持版本。没有 HTTP MCP 端口、订阅、资源接口或外部 MCP 管理器。

四个工具是 `calculate_meal_budget`、`get_recent_meals`、`search_local_merchants` 和 `get_navigation_links`。每个进程启动时明确绑定一个用户和租户，调用参数不能切换身份，不暴露写记忆、改学习开关、下单、支付或执行任意代码的接口。身份绑定是本地进程配置，不等于多用户认证。

常见支持 `mcpServers` 的客户端可使用下面的配置；具体配置文件位置以客户端为准。默认读取与网页相同的 SQLite 数据库，不需要网页服务同时运行。

```json
{
  "mcpServers": {
    "zhiwei-meal-tools": {
      "command": "G:\\code\\rec-agent\\python\\.venv\\Scripts\\python.exe",
      "args": ["-m", "rec_agent.mcp_server", "--user-id", "u_noodle_regular", "--tenant-id", "t_demo"],
      "env": {"PYTHONPATH": "G:\\code\\rec-agent\\python"}
    }
  }
}
```

`--db` 可显式指定其他 SQLite 文件。进程只在标准输出写协议消息，不打印密钥；不读取 API Key 来调用模型。客户端关闭输入后进程退出，由 MCP 客户端按需启动，不需要额外常驻启动。

MCP 消费记录只对你配置的客户端开放；本轮没有修改桌面客户端的全局 MCP 配置，也没有假装外部客户端已连接。配置后需要在相应客户端查看工具连接状态。

实现依据：[MCP stdio 传输](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)、[工具协议](https://modelcontextprotocol.io/specification/2025-06-18/server/tools)、[初始化与版本协商](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle)。

## 验证

从 `python/` 执行：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_assistant_tools.py -q
.\.venv\Scripts\python.exe -m pytest -q
node --check web/toolbox.js
```

测试覆盖金额取整、非法参数、用户绑定、消费确认/撤销/去重、预算忌口、聊天/SSE、消息重试、MCP 握手与进程间调用、畸形和超长消息。新增测试使用隔离数据库，不调用收费供应商。

官方 Python MCP 客户端互操作检查使用独立可选环境，不改变应用依赖：

```powershell
uv run --no-project --with mcp python eval/mcp_client_smoke.py --server-python .venv/Scripts/python.exe
```

该脚本只在临时数据库调用四个工具，验证标准客户端能完成握手、列工具、读文本/结构化结果，以及拒绝通过参数覆盖用户。

本轮验证结果：新增工具测试 20 项、全部 pytest 212 项通过；四臂 19/19、多轮 4/4、质量 16/16、FakeOpenAI 2/2、SSE 客户端检查通过。官方 MCP 客户端互操作检查通过，四个工具都完成真实子进程调用。网页实际完成四种工具请求，验证餐费结果、样例数据标识、消费未知状态和可点击地图入口；390px 手机宽度无横向溢出，页面脚本错误为 0。网页仍运行原真实模型配置，新增明确工具请求的模型调用数为 0；未点击外部地图链接。
