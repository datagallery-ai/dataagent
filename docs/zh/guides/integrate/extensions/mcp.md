<a name="mcp"></a>

<a name="mcp-integration"></a>

# 连接 MCP 服务

把已有 MCP 服务提供的工具接入 DataAgent，再从 TUI、HTTP 或 SDK 调用。连接写在 `.mcp.yaml`，不需要为此编写新的 Python 工具或 MCP 服务。下面使用仓库已提供的计算器验证整个流程；真实服务由其提供方给出启动程序或远程端点。

<a name="configuration-locations"></a>

## 先确定连接放在哪里

| 位置 | 适用范围 | 注册名例子 |
| --- | --- | --- |
| `<home>/.mcp.yaml` | 该 Home 的共用工具 | `mcp__user__math__add` |
| 已启用插件根的 `.mcp.yaml` | 随该插件启停的工具 | `mcp__analytics__math__add`，其中 `analytics` 是插件 ID |

只读取这两类来源。产品 YAML 旁的 `.mcp.yaml` 不会因使用 `--config` 而自动读取；插件未启用时也不加载它的 MCP 配置。使用已有插件见[插件安装、启用与配置](../../plugins.md)，完整字段见 [MCP 配置参考](../../../reference/mcp-configuration.md)。

<a name="local-stdio-example"></a>

## 连接已有的本地 stdio 服务

在仓库根目录准备 Python 环境，并用一个独立的 Home 试用。下面复制仓库已实现的服务和连接配置，不需要编写服务源码：

```bash
uv sync --python 3.12
export MCP_PYTHON="$(uv run --no-sync python -c 'import sys; print(sys.executable)')"
export DATAAGENT_HOME="$(mktemp -d)"
cp examples/mcp/.mcp.yaml examples/mcp/math_server.py "$DATAAGENT_HOME/"
```

[这份连接配置](../../../../../examples/mcp/.mcp.yaml)的内容为：

```yaml
mcpServers:
  math:
    type: stdio
    command: $env{MCP_PYTHON}
    args:
    - math_server.py
```

`command` 是服务程序，`args` 是独立的命令行参数。stdio 子进程的工作目录是 `.mcp.yaml` 所在目录，因此这里能找到同目录的 `math_server.py`。接入其他本地服务时，把这两项换成服务提供方的启动方式；不要把整条 shell 命令塞进 `command`。如需额外子进程环境，在该服务条目下配置 `env`。

在已有 Home 中使用时，只合并所需的 `math` 条目，保留原有 `mcpServers`。复制文件前确认没有覆盖已有同名配置或脚本。

<a name="start-server-and-tui"></a>

## 配好模型并启动 Server / TUI

MCP 负责提供工具，模型仍需单独配置。在刚才的独立 Home 中保存最小产品配置：

```bash
cat > "$DATAAGENT_HOME/config.yaml" <<'YAML'
schema_version: 4
dataagent:
  model: primary
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
server:
  host: 127.0.0.1
  port: 8790
YAML
```

在仓库根目录 `.env` 中准备 `LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_KEY`，值的含义见[配置模型并验证首次调用 · 配好第一个模型](../../configuration.md#minimum-model)。在同一个终端启动，沿用刚才导出的 `DATAAGENT_HOME` 和 `MCP_PYTHON`：

```bash
uv run --no-sync dataagent serve \
  --config "$DATAAGENT_HOME/config.yaml" --env-file .env
```

监听地址由 YAML 的 `server` 决定。默认端口已占用时，修改本次配置的 `server.port`，并在下面的 TUI 地址中使用同一端口。另开终端，按 [在终端使用 DataAgent · 连接已有 Server](../../tui.md#connect-server)完成客户端依赖和构建后连接：

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

连接已有 Server 时不再给 TUI 传 `--config`、`--env-file`；服务连接、模型和 MCP 配置由该 Server 加载。在 TUI 中发送：

```text
Use mcp__user__math__add to add 12 and 30.
```

查看实际工具调用是否为 `mcp__user__math__add`、参数是否为 `a: 12`、`b: 30`，并核对工具返回的 `42`。模型直接回答 42 不能证明 MCP 调用成功。完整调用过程可从该 Server Home 的[用执行轨迹对接评测框架](../../trace-evaluation.md)核对。

<a name="remote-mcp"></a>

## 连接远程 MCP 服务

把服务提供方给出的完整 MCP 端点写入 Home 或启用插件的 `.mcp.yaml`。例如 Streamable HTTP：

```yaml
mcpServers:
  analytics:
    type: http
    url: https://mcp.example.com/mcp
    headers:
      Authorization: Bearer $env{ANALYTICS_MCP_TOKEN}
```

按服务要求选择 `type: http` 或 `type: sse`，不要把两种传输的地址混用。替换示例地址，在所选环境文件或启动进程环境中提供认证变量。`headers` 中使用服务要求的认证头；无需认证时可省略。完整三种传输模板见 [mcp.full.yaml](../../../../../examples/mcp/mcp.full.yaml)。

`$env{NAME}` 在配置加载时展开；缺少变量会导致准备失败。启动进程中**非空**的同名环境值优先于 `--env-file` 选中的文件，默认环境文件是 Home `.env`。插件旁 `.env` 不自动加载；修改终端中的变量不会改变已启动进程的环境。完整规则见[MCP 配置参考 · 环境与路径](../../../reference/mcp-configuration.md#environment-and-paths)。

<a name="discovery-and-refresh"></a>

## 发现、更新与调用

Server 在会话引擎就绪前发现 MCP 工具。连接失败时，`dataagent serve` 仍提供 `/healthz`，返回 HTTP 200 且 `data.conversation.ready` 为 `false`；`/ready` 和对话接口返回 503。此时先修复连接或配置，再重启 Server。

| 发生的变化 | 生效方式 |
| --- | --- |
| 本地 MCP 连接映射改变，例如增删服务、修改端点或解析后的认证值 | 已就绪的 Server 在下一轮准备 Agent 时尝试刷新，并在有效映射改变后重新发现工具 |
| 远端工具清单变化，本地连接映射未变 | 重启 Server 重新发现 |
| 正在执行的轮次 | 保留开始时的图和工具；不会在中途换工具集 |
| 刷新失败 | 拒绝触发刷新的这一轮，先修正配置再重新请求；不把失败的新工具集发布给运行中的轮次 |
| 模型、Home、监听地址或 `dataagent.entry` 改变 | 重启 Server；不属于 MCP 下一轮刷新范围 |

工具调用各自建立并关闭 MCP 会话，stdio 服务会随每次调用启动。跨次保留的数据由文件或外部服务保存。指纹和缓存细节见[扩展生命周期](../../../../development/architecture/extension-lifecycle.md)。

<a name="python-sdk"></a>

## 在 Python SDK 中使用

SDK 调用方显式发现工具，再将列表传给 `create_agent`。下面的 `runtime` 由 [用 Python SDK 调用 Agent](../sdk.md)中的 `prepare_runtime` 创建：

```python
from dataagent import create_agent, load_mcp_tools

agent = create_agent(runtime, mcp_tools=await load_mcp_tools(runtime))
```

配置了 MCP 却没传 `mcp_tools` 时，Agent 创建会报告缺失。SDK 调用方负责工具加载和更新，不自动采用 Server 的下一轮刷新流程。

<a name="nl2sql-mcp"></a>

## 区分 NL2SQL 的 MCP 数据库连接

宿主 `.mcp.yaml` 把服务工具加入 Agent 工具列表。NL2SQL 通过 MCP 执行 SQL 则是插件自己的数据库连接：使用 `plugins.config.nl2sql.database.engine: mcp` 与 `database.path`，由插件调用指定的读取工具完成查询和 EXPLAIN。

两处配置不会自动互相替代。宿主的认证头、工具发现、Hook 和调用计数只作用于宿主 MCP 工具；NL2SQL 数据库端点、读取工具及返回结构见 [NL2SQL 插件说明](../../../../../dataagent/plugins/nl2sql/README.md)。

<a name="troubleshooting"></a>

## 验证与排错

| 现象 | 先检查 |
| --- | --- |
| 启动前提示环境变量缺失 | `--env-file` 是否正确、启动进程非空同名变量是否覆盖文件、stdio 的 `MCP_PYTHON` 是否在该进程环境中 |
| `/ready` 为 503 | `backend.log` 中的 `MCP discovery failed` 或 `MCP discovery timed out`；检查程序路径、远端端点、认证和连通性 |
| 服务就绪但没有目标工具 | 是否查错 Home、插件是否启用、`.mcp.yaml` 是否放在读取范围内、注册名是否带正确来源前缀；`dataagent.entry` 若选择编译型直接入口，宿主 MCP 工具不会自动装入该插件图 |
| 远端新增工具未出现 | 本地映射没变时重启，重新执行发现 |
| 工具返回错误 | 查看实际工具结果与[查看日志并定位请求](../../logs.md)，再按服务提供方的错误说明定位 |

无需真实模型也可验证仓库现成计算器的发现、调用和清理：

```bash
uv run --no-sync pytest -q tests/test_mcp.py::test_documented_local_example_is_runnable
```

此测试只验证本地 MCP 通路，不代替真实远端服务的联调。更多故障见[故障排查](../../troubleshooting.md)。
