<a name="_1"></a>

<a name="语义服务客户端"></a>

# 连接语义层服务

本文说明如何连接已经部署的 SemanticLayer、验证元数据查询，并在插件工具中使用连接。服务由外部部署，本仓库提供客户端。

配置 `semantic` 后，Server 或 SDK 为工具提供共享客户端，工具通过 `runtime.context.semantic_client` 访问。客户端由创建它的宿主关闭。方法、参数与生命周期见 [Python API 参考 · SemanticLayer 客户端](../../../reference/python-api.md#semantic-client)。

<a name="_2"></a>

<a name="配置"></a>

## 配置

先确认服务根地址、认证方式和已有业务库名，再将下面的连接段加入完整的产品 YAML。按服务要求填写认证和证书字段；模型和插件仍在各自配置段中设置。

```yaml
semantic:
  base_url: https://semantic.example.com
  username: $env{SEMANTIC_USERNAME}
  password: $env{SEMANTIC_PASSWORD}
  timeout_seconds: 30
  semantic_scenario: business_twin
  tls:
    verify_server: true
    ca_file: certs/ca.pem
    client_cert: certs/client.pem
    client_key: certs/client.key
```

把 `base_url` 填成语义服务根地址。客户端会向 `/api/semantic/v1/...` 发请求。使用 HTTP Basic 时，从环境提供用户名和密码。`semantic_scenario` 只在部署要求指定场景时填写。字段、默认值与路径规则见[配置字段速查 · semantic](../../../reference/configuration.md#semantic)。

<a name="tls"></a>

## TLS

1. 连接 HTTPS 服务时，将 `verify_server` 设为 `true`，验证服务端证书。配置默认值为 `false`，本页示例显式开启校验。
2. 服务使用私有 CA 时，填写 `ca_file`；否则使用系统信任的 CA。
3. 服务要求双向 TLS 时，同时填写 `client_cert` 和 `client_key`。证书文件路径按所选 YAML 的路径规则解析。
4. 服务要求指定加密套件时填写 `ciphers`。完整字段约束见[配置字段速查 · semantic](../../../reference/configuration.md#semantic)，客户端构造规则见 [Python API 参考 · SemanticLayer 客户端](../../../reference/python-api.md#semantic-client)。

<a name="通过-tui-交互验证"></a>

## 通过 TUI 交互验证

仓库保留了和 `main_legacy` 语义服务测试 Agent 用途对应的
[专用配置](../../../../../examples/semantic-service.yaml)及随附的
[示例插件](../../../../../examples/plugins/semantic-service/.plugin.yaml)。
使用当前产品配置和插件格式，通过自然语言调用现行客户端，查询 SemanticLayer 元数据；不需要启用 NL2SQL 或 de-agent。
这些示例工具不执行 SQL，也不修改业务数据库。

先完成[手动源码部署 · 2. 安装依赖](../../deploy-source-manual.md#manual-dependencies)，在仓库根目录创建 `semantic.env`：

```dotenv
LLM_MODEL=your-model-name
LLM_BASE_URL=https://your-model-service.example.com/v1
LLM_API_KEY=replace-with-your-key
SEMANTIC_BASE_URL=https://your-semantic-service.example.com
SEMANTIC_DATABASE=your_database
```

`SEMANTIC_DATABASE` 是服务中已有的业务库名，不是本地数据库文件路径。
`semantic` 配置连接、认证、超时和 TLS；`plugins.config.semantic-service.database` 指定业务表清单及自然语言召回使用的数据库。
`models.primary` 供 Agent 理解问题、选择工具和解释结果。配置里的 `plugins.paths` 相对 YAML 文件所在目录解析，复制示例时需同时保留 `plugins/semantic-service/`。

需要 HTTP Basic 时，在 YAML 中取消 `username`、`password` 的注释，并在环境文件中同时提供 `SEMANTIC_USERNAME`、`SEMANTIC_PASSWORD`。
示例开启服务端证书校验；私有 CA 或双向 TLS 按上节配置证书，不要直接照搬旧版 `SEMANTIC_LAYER` 配置段。
进程中非空的同名环境变量优先于 `--env-file`；指定 YAML 不会自动读取它旁边的 `.env`。完整规则见[配置模型并验证首次调用 · 配置合并与优先级](../../configuration.md#优先级)。

从仓库根目录启动源码 TUI：

```bash
npm run build:tui
npm run start:tui -- --config examples/semantic-service.yaml --env-file ./semantic.env
```

它会使用这份配置启动后端，不要同时传 `--runtime-url`。如已有服务占用配置端口，先停止该服务或在 YAML 中设置其他 `server.port`。
若使用独立安装的 TUI，则先在源码仓中启动后端，再连接：

```bash
uv run dataagent serve --config examples/semantic-service.yaml --env-file ./semantic.env
# 在另一个终端中执行：
dataagent-cli --runtime-url http://127.0.0.1:8790
```

可依次提问：

| 提问示例 | 工具与含义 |
| --- | --- |
| 列出语义层的检索表，再查看其中一张表的结构。 | `list_semantic_layer_tables`、`get_semantic_layer_table_schema`；查询语义服务自身的检索表 |
| 列出配置的业务数据库中的表，查看某张表的字段。 | `list_database_tables`、`get_table_schema`；使用实际返回的 `db.table` 名称 |
| 查询这两张业务表的关联关系。 | `get_join_relations`；使用已确认的完整表名 |
| 在 `metric_instance` 中搜索“销售额”；在 `udf_function` 中搜索“日期”。 | `search_semantic_entities`；有关键词时全文检索，省略关键词时按类型分页枚举 |
| 用自然语言查找“最近一个月订单金额”的语义依据。 | `semantic_retrieve`；将配置的库名作为 `db_name` 传入 |
| 执行我提供的语义服务 DSL 查询。 | `search_semantic_dsl`；实体类型和属性须以服务实际定义为准 |

注册后的完整工具名带 `semantic-service__` 前缀。检索表结构与业务表结构是两类不同接口；返回空结果表示本次没有匹配，不能据此认定服务不可达。
指标和 UDF 的实体类型取决于服务部署。这份示例提供基础查询，没有恢复旧版指标检索中的多阶段召回、模型精筛等业务流程。

TUI 中按 `Ctrl+O` 查看实际工具输入和输出。后端日志在服务端 Home 的 `runtime/logs/backend.log`，TUI 自身日志在客户端 Home 的 `runtime/logs/tui.log`。
一轮图执行结束后，本地轨迹位于服务端 Home 的 `runtime/users/<user>/sessions/<thread>/traces/<native-root-run-id>.json`；文件名不是 AG-UI 的 `runId`。
这些工具直接返回结果，不默认生成 CSV 等产物。具体查看方式见 [在终端使用 DataAgent](../../tui.md)、[故障排查](../../troubleshooting.md)和[执行轨迹与 OTLP 文件格式](../../../../development/architecture/execution-traces.md)。

<a name="_3"></a>

<a name="在工具里调用"></a>

## 在工具里调用

```python
from langchain.tools import ToolRuntime
from dataagent import AgentContext


def lookup(query: str, runtime: ToolRuntime[AgentContext]) -> str:
    """Retrieve semantic metadata for a natural-language query."""
    client = runtime.context.semantic_client
    if client is None:
        raise RuntimeError("semantic service is not configured")
    payload = client.semantic_retrieve(query)
    return str(payload)
```

这是同步工具的最小示例。异步工具需把同步客户端调用放到线程中，完整实现可参考[示例插件](../../../../../examples/plugins/semantic-service/tools/semantic.py)。工具声明方式见[编写插件](plugins.md)。方法表、参数约束、场景视图和客户端所有权统一见 [Python API 参考 · SemanticLayer 客户端](../../../reference/python-api.md#semantic-client)。
