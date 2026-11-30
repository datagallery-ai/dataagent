<a name="配置操作"></a>

<a name="_1"></a>

<a name="basic-configuration"></a>

# 配置模型并验证首次调用

先配好一个模型，就能开始对话；Skill、插件和外部服务按任务需要添加。已有实例的配置在 Server 所在机器修改，控制面没有修改配置的 REST 接口。

| 现在要做什么 | 从这里开始 |
| --- | --- |
| 第一次安装并提问 | [完成第一次提问](../quick-start.md)；已安装时按本页配模型并验证 |
| 使用已有能力 | [按需添加能力](#optional-services)：Skill、插件、MCP、SemanticLayer 和数据输入 |
| 理解覆盖、继承和优先级 | [配置加载顺序与覆盖规则](configuration-merge.md)，无需先读完它才能启动 |

<a name="_2"></a>

<a name="files-to-edit"></a>

## 配置写在哪里

| 文件 | 用途 |
| --- | --- |
| `<home>/config.yaml` | 产品配置；默认 Home 是 `~/.dataagent` |
| `<home>/.env` | YAML 引用的模型名、地址和密钥等值 |
| 仓库根目录 `.env` | 源码启动器 `npm run start` 或 `./deploy.sh` 会预先读取它 |

在**启动进程的环境**中设置 `DATAAGENT_HOME` 可切换 Home。`--config` 选择产品 YAML，`--env-file` 分别选择环境文件；指定 `--config` 后不会叠加 Home 的 `config.yaml`。配置中省略的产品字段使用程序默认值。进程里非空的同名环境值优先于所选环境文件；只有写了 `$env{NAME}` 的字段才引用它。

文件位置与用途见 [查找 Home 目录与运行文件](home-layout.md)，完整选择顺序见[配置加载顺序与覆盖规则 · 先确定读取哪些文件](configuration-merge.md#select-participating-files)。

<a name="minimum-model"></a>

## 配好第一个模型

将以下内容保存到 `<home>/config.yaml`。省略 `dataagent.model` 时使用默认模型别名 `primary`；它是下面的配置 ID，服务商实际模型名填在 `name`。

```yaml
schema_version: 4
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
```

在 `<home>/.env` 填写对应值：

```dotenv
LLM_MODEL=your-model-name
LLM_BASE_URL=https://your-openai-compatible-host/v1
LLM_API_KEY=replace-with-your-key
```

`provider: openai` 也用于 OpenAI 兼容服务。`base_url` 填服务商要求的 API 根地址，通常以 `/v1` 结尾。完整模板见 [config.example.yaml](../../../config.example.yaml)，字段约束见[配置字段速查 · models.<id>](../reference/configuration.md#model-settings)。真实密钥留在环境文件或进程环境，不提交到仓库。

<a name="start-and-verify"></a>

## 启动并确认配置生效

已按[选择安装方式](deploy-source.md)准备源码环境后，在仓库根目录启动：

```bash
uv run --no-sync dataagent serve
```

安装独立 Server wheel 时运行 `dataagent serve`。如果 YAML 和环境文件放在其他位置，使用 `dataagent serve --config /absolute/path/config.yaml --env-file /absolute/path/model.env`；源码环境在命令前加 `uv run --no-sync`。这两份文件分别选择，Home 仍决定会话状态和用户扩展的位置。

本例省略 `server`，默认监听 `127.0.0.1:8790`。保持 Server 运行，在另一终端检查：

```bash
curl --fail --silent --show-error http://127.0.0.1:8790/healthz
curl --fail --silent --show-error http://127.0.0.1:8790/ready
```

健康接口的 `data.conversation` 可核对模型、Home 和插件；`/ready` 成功表示当前服务已就绪，仍需一次真实提问确认模型连接可用。响应格式见[REST API 参考 · 健康与身份](../reference/rest-api.md#health-and-identity)。

已安装 TUI 时，用 `dataagent-cli --runtime-url http://127.0.0.1:8790` 连接；源码 TUI 按 [在终端使用 DataAgent · 连接已有 Server](tui.md#connect-server)构建后运行：

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

发送“用三句话说明你现在能做什么。”，确认有正常回复。连接已有 Server 的客户端使用该 Server 的配置。故障时查看[查看日志并定位请求](logs.md)和[故障排查 · 模型](troubleshooting.md#models)。使用 Linux 一键部署时，按[完成第一次提问](../quick-start.md)改仓库根目录 `.env` 后执行 `./deploy.sh restart`。

<a name="optional-services"></a>

## 按需添加已有能力

只有模型连接是本页首次对话的必需设置。根据任务选择下面的能力，不需要一次配齐：

| 想做什么 | 配置或文件 | 使用指南 |
| --- | --- | --- |
| 让 Agent 读取本地资料 | `dataagent.input_workspaces`，指定已存在的只读目录 | [选择数据来源](inputs.md) |
| 使用现成 Skill | `<home>/skills/<name>/SKILL.md`，独立 Skill 无需启用插件 | [Skill 安装与使用](skills.md) |
| 使用现成插件 | 安装或定位插件，再写 `plugins.enabled` 和该插件的参数 | [插件安装、启用与配置](plugins.md) |
| 调用已有 MCP 工具 | Home 或已启用插件根目录的 `.mcp.yaml` | [连接 MCP 服务](integrate/extensions/mcp.md) |
| 查询企业语义元数据 | 产品 YAML 的 `semantic`；依赖它的任务还需相应业务参数 | [连接语义层服务](integrate/extensions/semantic-service.md) |
| 查数据库并生成 CSV | 选择已启用的 `nl2sql` 插件和业务库，按案例准备 schema | [用自然语言查订单并导出 CSV](sqlite-tutorial.md)、[比较各地区销售额并生成报告](nl2sql-parent.md) |

MCP 和 SemanticLayer 默认都不是必需服务。未配置 `semantic` 时，运行时不创建语义客户端。NL2SQL 通过 MCP 访问数据库时，使用[连接 MCP 服务 · 区分 NL2SQL 的 MCP 数据库连接](integrate/extensions/mcp.md#nl2sql-mcp)。需要编写新工具、Hook 或子代理时，再看[选择扩展开发方式](integrate/extensions/overview.md)。

<a name="_3"></a>

<a name="common-changes"></a>

## 常见调整与重启

| 调整 | 修改位置与生效方式 |
| --- | --- |
| 换默认模型 | 在 `models` 定义模型 ID，修改 `dataagent.model` 后重启；没有自动回退 |
| 改监听地址或端口 | 修改所选 YAML 的 `server.host`、`server.port` 后重启；TUI 连接地址同步修改 |
| 限制执行 | 用 [`server.run_timeout_seconds`](../reference/configuration.md#server-settings) 设置 Server 的执行时限，用 [`dataagent.limits`](../reference/configuration.md#dataagent) 设置每个 Agent 的模型和工具调用次数。直接使用 Python SDK 时，由调用方控制整轮时限 |
| 改输入目录 | 修改 `dataagent.input_workspaces` 并重启；恢复已有会话仍使用保存的绑定 |
| 改产物根目录 | 修改 `dataagent.output_root` 并重启，只影响新会话；已有会话保留原目录 |
| 选择编译型入口 | 修改 `dataagent.entry`，重启并使用新会话；见[开发子代理 · 入口模式](integrate/extensions/subagents.md#entry-mode) |

例如将新会话产物放到 `~/reports/<user>/<thread>/`：

```yaml
dataagent:
  output_root: ~/reports
```

`output_root` 只接受绝对路径或 `~/` 开头的路径，省略或设为 `null` 时使用 `<home>/outputs`。实际位置保存到 `sessions.sqlite` 的 `session_bindings`；派生目录已有无归属文件时会拒绝创建会话。SDK 可用 `output_dir` 为单个任务指定最终目录，详见[查找会话产物与恢复会话](sessions-and-outputs.md)和 [用 Python SDK 调用 Agent · 每个任务指定产物目录](integrate/sdk.md#task-outputs)。

模型、服务地址、端口、Home、输入目录和 `dataagent.entry` 的变更需要重启。插件、Skill、Hook 和 MCP 声明可在下一轮请求前刷新，具体范围见[扩展生命周期](../../development/architecture/extension-lifecycle.md)。需要确定性验收时，重启后开启新会话再测试。

<a name="优先级"></a>

<a name="precedence"></a>

## 配置合并与优先级

产品 YAML 只选一份；插件的默认业务参数可以参与合并，显式产品值最后覆盖。完整说明与原五来源示例已独立成[配置加载顺序与覆盖规则](configuration-merge.md)。旧章节链接可按下表直接进入对应细节：

| 具体问题 | 详细说明 |
| --- | --- |
| <a name="select-participating-files"></a>哪些文件会参与 | [配置加载顺序与覆盖规则 · 先确定读取哪些文件](configuration-merge.md#select-participating-files) |
| <a name="yaml"></a><a name="yaml-configuration-roles"></a>各类 YAML 的职责 | [配置加载顺序与覆盖规则 · 每类 YAML 负责什么](configuration-merge.md#yaml-configuration-roles) |
| <a name="plugin-merge-order"></a>依赖和配置的叠加顺序 | [配置加载顺序与覆盖规则 · 插件先排序，再逐层合并](configuration-merge.md#plugin-merge-order) |
| <a name="configuration-merge-example"></a>完整配置对照 | [配置加载顺序与覆盖规则 · 完整例子，从五个来源算出最终结果](configuration-merge.md#configuration-merge-example) |
| <a name="hook"></a><a name="merge-value-types"></a>对象、列表、空值和 Hook | [配置加载顺序与覆盖规则 · 对象、列表、空值和 Hook 的区别](configuration-merge.md#merge-value-types) |
| <a name="declaring-paths"></a>相对路径在哪里解析 | [配置加载顺序与覆盖规则 · 每个路径保留自己的声明来源](configuration-merge.md#declaring-paths) |
| <a name="environment-resolution"></a>环境变量何时解析 | [配置加载顺序与覆盖规则 · 环境变量何时生效](configuration-merge.md#environment-resolution) |

<a name="_4"></a>

<a name="settings-in-other-files"></a>

## 写在其他文件里的设置

MCP 连接写在 `.mcp.yaml`；工具、插件内 Skill 和子代理由 `.plugin.yaml` 引用；独立 Skill 放在 Home 的 `skills/`。TUI 显示选项与客户端日志位置见[命令与环境变量 · 环境变量](../reference/cli-and-environment.md#environment-variables)。字段、默认值和错误约束统一见[配置字段速查](../reference/configuration.md)。
