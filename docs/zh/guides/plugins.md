<a name="use-plugins"></a>

# 插件安装、启用与配置

插件把已有工具、Skill、提示和子代理等能力打包在一个目录中。使用插件时，先取得完整目录并满足它的运行前提，再在产品 YAML 中启用。编写 `.plugin.yaml`、工具或 Hook 属于[编写插件](integrate/extensions/plugins.md)，不是安装已有插件的前置步骤。

<a name="choose-a-plugin"></a>

## 先选需要的能力

| 插件 | 提供的能力 | 运行前提与使用入口 |
| --- | --- | --- |
| `common`，源码示例 | 对明确数字列表计算数量、合计、均值、最小值、最大值；附带 Skill 和通用子代理 | 支持工具调用的模型，不需要数据库或额外服务；按本页安装。[完整包说明](../../../examples/plugins/common/README.md) |
| `nl2sql`，随产品提供 | 由编译型 SQL 工作流生成 SQL，并按配置校验、执行和生成 CSV | 模型别名、业务库配置；本地提供 schema 或按任务配置语义服务。先跑[用自然语言查订单并导出 CSV](sqlite-tutorial.md)或[比较各地区销售额并生成报告](nl2sql-parent.md)，详细参数以[插件 README](../../../dataagent/plugins/nl2sql/README.md)为准 |
| `nl2sql-react`，随产品提供 | 子代理迭代探索 SQLite、审查与执行查询，主代理继续处理结果 | 支持工具调用的模型、可读 SQLite 文件；当前数据库探索入口仅支持 SQLite。参数和可选能力见[插件 README](../../../dataagent/plugins/nl2sql-react/README.md) |
| `de-agent`，随产品提供 | 数据工程中的建表、加列、元数据召回、口径澄清及 SQL 交付 | 模型与企业语义元数据服务，自动依赖 `nl2sql`；试算和校验另按相应服务前提配置，不等于默认直接执行交付 SQL。启用和业务参数见[插件 README](../../../dataagent/plugins/de-agent/README.md)，人工交互见[示例：为 de-agent 的 SQL 任务加入人工复核](integrate/extensions/de-agent-hitl.md) |

上表是常见选择，不把所有插件视作同一种运行方式。内置插件已在产品包内，通常只需启用和配置，不要再复制一份同名目录到 Home。`common` 在源码的 `examples/` 中，不随 Server wheel 分发；包安装用户需另行取得对应版本的完整示例目录。

<a name="prerequisites"></a>

## 准备最小实例

本页用 `common` 验证安装。需要已可运行的 [选择安装方式](deploy-source.md)、支持工具调用的模型，以及含 `LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_KEY` 的仓库根 `.env`。先选择独立 Home：

```bash
export DATAAGENT_HOME="$HOME/.dataagent-plugin-demo"
mkdir -p "$DATAAGENT_HOME"
```

将以下最小配置保存到 `$DATAAGENT_HOME/config.yaml`。已有实例应保留自己的模型等设置，只合入后续的 `plugins` 改动。

```yaml
schema_version: 4
dataagent:
  model: primary
  entry: null
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
plugins:
  enabled: []
```

先启动 Server，在另一个终端连接 TUI 并确认普通问题能回复：

```bash
uv run --no-sync dataagent serve --env-file .env
```

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

TUI 依赖与构建见 [在终端使用 DataAgent · 连接已有 Server](tui.md#connect-server)。监听端口由 YAML 的 `server.port` 决定，默认 `8790`；更改时同步更新 TUI URL。

<a name="install-directory"></a>

## 放入完整目录

在刚才设置 Home 的终端，从源码仓库根目录复制完整示例。若已有同名插件，先核对版本，不要直接覆盖自己的文件。

```bash
mkdir -p "$DATAAGENT_HOME/plugins"
cp -R examples/plugins/common "$DATAAGENT_HOME/plugins/"
```

复制后应能找到以下位置，隐藏的清单文件也必须保留：

```text
<home>/plugins/common/
  .plugin.yaml
  tools/statistics.py
  skills/
  prompts/
  subagents/
  hooks/
```

也可以保留外部插件的原目录，通过所选 YAML 的 `plugins.paths` 引用它：

```yaml
plugins:
  enabled: [common]
  paths:
    - /absolute/path/to/common
```

两种方式任选一种。`paths` 必须指向插件自身的目录，不是其父目录；相对路径以声明它的 YAML 文件目录为基准。向候选路径添加目录不会自动启用插件。Home 和外部路径同时提供不同的 `common` 目录会产生同 ID 冲突，不按路径先后覆盖。

<a name="enable-and-configure"></a>

## 显式启用，保留原来的配置

使用 Home 安装方式时，把同一份产品 YAML 中已有的 `plugins.enabled` 改为：

```yaml
plugins:
  enabled: [common]
```

这是对完整配置的局部修改，不要用这三行替换模型等其他段，也不要重复新增第二个 `plugins` 键。已有其他插件时保留其 ID。`common` 不要求额外业务参数。

其他插件需要的参数放在 `plugins.config.<id>`，例如 `plugins.config.nl2sql`；按对应 README 填写，不把业务参数写入 `models` 或照搬别的插件的键。产品 YAML、插件默认值与环境引用的优先级见[配置加载顺序与覆盖规则](configuration-merge.md)。若 Server 通过 `--config` 启动，修改的是那份文件，Home `config.yaml` 不会再与它叠加。

清单中的 `requires` 只解析本地已存在的依赖插件，不联网下载或安装 Python 包。`de-agent` 会自动加载已随产品提供的 `nl2sql`，无需重复列出。第三方插件所需的 Python 包和服务按提供方说明准备，Python 包要装进运行 Server 的同一个环境；依赖安装或版本变更后重启 Server。

<a name="verify-tools"></a>

## 用实际工具结果验证生效

安装和启用完成后，在同一 TUI 发起下一轮：

```text
请调用 common__summarize_numbers，统计 [10, 20, 30]。
请报告工具返回的 count、sum、mean、min、max，不要只用心算回答。
```

展开工具调用，应看到 `common__summarize_numbers` 收到 `numbers: [10, 20, 30]`，返回数值为：

```json
{"count":3,"sum":60,"mean":20,"min":10,"max":30}
```

小数显示形式可以不同，数值应一致。模型给出正确答案但没有工具调用，不能证明插件已加载。需要回看时，在当前会话的 Trace 中查工具名称、输入与返回，再核对最终回复；路径与格式见[用执行轨迹对接评测框架](trace-evaluation.md)。

<a name="update-and-disable"></a>

## 更新与停用

`dataagent serve` 在下一轮准备 Agent 时检查启用列表、插件资源等变化；已开始的轮次继续使用原图。刷新失败的请求会报错，先修正目录或配置再重试；旧运行时不会被失败结果替换。直接使用 Python SDK 时，重新执行 `prepare_runtime` 和 `create_agent`。模型连接、Home、`dataagent.entry`、监听地址和 `semantic` 连接等启动设置仍需重启，见[扩展生命周期](../../development/architecture/extension-lifecycle.md)。

停用时，先从 `plugins.enabled` 移除 ID，并确认其他启用插件没有通过 `requires` 依赖它，再发起下一轮验证工具已不再提供。需要移除文件时，再将目录移出候选范围；不要先删仍被依赖的目录。停用 `common` 会一并停用它提供的工具、Skill 和 Hook；独立 Home Skill 不受影响。

<a name="troubleshooting"></a>

## 常见问题

| 现象 | 先检查 |
| --- | --- |
| 找不到插件 ID | 是否取得完整目录，目录名与清单 ID 是否一致，`plugins.paths` 是否误填父目录 |
| 已复制但模型没有工具 | 是否在实际生效的产品 YAML 中启用；是否连接了另一个 Server；是否使用不挂主代理工具的直接编译型入口 |
| 同一个 ID 对应多个目录 | Home、包内和显式路径是否存在不同副本，只保留一个明确来源 |
| 缺依赖或导入失败 | `requires` 指向的插件是否可发现，Python 包是否安装到 Server 的环境，所需服务是否可达 |
| 已移除 `enabled` 项却仍加载 | 另一个启用插件是否仍通过 `requires` 依赖它 |
| 下一轮报 `Extension reload failed` | Server 的 `backend.log` 中的具体错误，修正后再请求，不继续删除会话数据 |

日志位置与查询见[查看日志并定位请求](logs.md)，Skill 的独立安装见[Skill 安装与使用](skills.md)。需要开发新能力时再进入[选择扩展开发方式](integrate/extensions/overview.md)。
