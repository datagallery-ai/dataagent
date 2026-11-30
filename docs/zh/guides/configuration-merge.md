<a name="优先级"></a>

<a name="precedence"></a>

<a name="configuration-merge"></a>

# 配置加载顺序与覆盖规则

需要解释默认值从哪里来、为什么某个值没有生效时，按本页查证。首次模型连接与启动步骤见[配置模型并验证首次调用](configuration.md)。

下面按实际启动过程说明文件选择、插件加载和字段合并。先确定会参与的文件，再按顺序叠加其中的值。

<a name="select-participating-files"></a>

## 先确定读取哪些文件

| 对象 | 未指定参数时 | 显式指定后 |
| --- | --- | --- |
| Home | `~/.dataagent` | 在启动进程中设置 `DATAAGENT_HOME` |
| 产品 YAML | `<home>/config.yaml` | `--config /srv/demo/config.yaml` 选择这一份产品文件 |
| 环境文件 | `<home>/.env` | `--env-file /srv/demo/model.env` 选择这一份环境文件 |

例如显式选择两份文件：

```bash
uv run --no-sync dataagent serve \
  --config /srv/demo/config.yaml \
  --env-file /srv/demo/model.env
```

本次产品配置来自 `/srv/demo/config.yaml`，环境文件来自 `/srv/demo/model.env`。Home 仍由 `DATAAGENT_HOME` 或默认值确定，会话状态和用户扩展仍在这个 Home 中。

**产品 YAML 只选一份。** 指定 `--config` 后，Home `config.yaml` 中的模型、插件、Hook、监听地址都不参与本次配置。所选文件省略的产品字段使用程序默认值。例如 Home 的 `server` 段写了 `host: 0.0.0.0` 和 `run_timeout_seconds: 90`，而所选文件省略这两项，最终取 `127.0.0.1` 和 900 秒（15 分钟）。所选文件需要自行提供必需的模型连接。

`--config` 和 `--env-file` 分别选择。只指定 `--config` 时，环境文件仍取 Home `.env`。工作目录里的 `config.yaml`、输入目录里的配置，以及 `--config` 旁边的 `.env` 都不会因此自动加入。

<a name="yaml"></a>

<a name="yaml-configuration-roles"></a>

## 每类 YAML 负责什么

| 文件 | 负责的内容 | 在合并中的位置 |
| --- | --- | --- |
| 所选产品 `config.yaml`，版本 `4` | `dataagent`、`models`、`plugins`、`server`、`semantic`、`a2a` | 决定插件选择，并在插件默认参数之后覆盖业务参数 |
| 插件 `.plugin.yaml`，版本 `3` | 插件 ID、依赖、工具、Skill、子代理、Hook，以及可选 `params` 和 `defaults_file` | `params` 转为当前插件的 `plugins.config.<id>` 默认值 |
| 插件 `defaults_file` 指向的 YAML | 只允许 `plugins.config`，可给本插件和依赖插件提供默认业务参数 | 紧接该插件的 `params`，按插件加载顺序参与叠加 |
| 子代理 YAML，版本 `1` | 标准或编译型子代理声明 | 扩展装配时读取，声明格式见[开发子代理](integrate/extensions/subagents.md) |
| `.mcp.yaml` | MCP 连接声明 | 按 Home 和已启用插件的来源读取，详见 [MCP 配置参考](../reference/mcp-configuration.md) |

`defaults_file` 写入 `models`、`server`、`dataagent`、`plugins.enabled` 或 `plugins.paths` 会报错。模型连接、监听地址和插件选择由所选产品 YAML 控制。

<a name="plugin-merge-order"></a>

## 插件先排序，再逐层合并

1. 读取所选产品 YAML，得到 `plugins.enabled` 和 `plugins.paths`。这一步先准备有效的产品设置。
2. 在内置、Home 和显式路径的候选目录中定位启用的插件。`plugins.paths` 每项是插件自身目录，候选目录的来源不构成覆盖优先级。同一启用 ID 对应多个真实目录时直接报错。
3. 按 `plugins.enabled` 的顺序遍历。每个插件先按清单 `requires` 的顺序递归加载依赖，再加载自身。重复遇到同一 ID 时只处理一次。
4. 按最终插件顺序，依次应用**该插件的 `params`，紧接该插件的 `defaults_file`**。没有声明的来源跳过。
5. 最后叠加所选产品 YAML 的值，再为缺省的产品字段补程序默认值。插件工厂使用业务参数时，其参数模型还会补齐缺省业务字段。

例如产品只启用 `d`，`d` 依赖 `[b, c]`，`b` 和 `c` 都依赖 `a`，最终插件顺序是 `a → b → c → d`。配置层按下列顺序应用，越靠后的值优先：

```text
a.params → a.defaults_file
→ b.params → b.defaults_file
→ c.params → c.defaults_file
→ d.params → d.defaults_file
→ 所选产品 YAML
```

`plugins.config.<id>` 只提供参数。插件需要出现在显式启用列表或某个插件的 `requires` 中，才会加载。

<a name="configuration-merge-example"></a>

## 完整例子，从五个来源算出最终结果

下面用两个示例插件 `base` 和 `app` 演示配置准备。它们的业务字段是为说明合并规则定义的。调用 `prepare_runtime` 可以检查结果，实际执行 Hook 和业务任务还需要对应的代码与图声明。

```text
<home>/plugins/
  base/
    .plugin.yaml
    defaults.yaml
  app/
    .plugin.yaml
    defaults.yaml
/srv/demo/
  config.yaml
  model.env
```

**来源一，`base/.plugin.yaml`。** `params` 直接写当前插件的业务参数，无需再套 `plugins.config.base`。

```yaml
schema_version: 3
id: base
defaults_file: defaults.yaml
params:
  limit: 100
  format:
    header: true
    delimiter: ","
  tags: [raw]
  nullable: inherited
  run_hooks:
    before_run:
      - entrypoint: hooks.py:record
        params: {source: params}
```

**来源二，`base/defaults.yaml`。** 默认文件使用完整的 `plugins.config` 包装。

```yaml
plugins:
  config:
    base:
      limit: 80
      format:
        delimiter: "\t"
      tags: [default]
      run_hooks:
        before_run:
          - entrypoint: hooks.py:record
            params: {source: defaults}
```

**来源三，`app/.plugin.yaml`。** `app` 声明依赖 `base`，自己的 `params` 只贡献 `app` 的业务参数。

```yaml
schema_version: 3
id: app
requires: [base]
defaults_file: defaults.yaml
params:
  mode: batch
```

**来源四，`app/defaults.yaml`。** 依赖方为 `base` 调整默认参数，并增加一条运行 Hook。

```yaml
plugins:
  config:
    base:
      limit: 60
      format:
        encoding: utf-8
      run_hooks:
        before_run:
          - entrypoint: hooks.py:record
            params: {source: app-defaults}
```

**来源五，`/srv/demo/config.yaml`。** 产品只需显式启用 `app`，`base` 会按依赖加载。`model.env` 填写前文的三个 `LLM_*` 值。

```yaml
schema_version: 4
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
plugins:
  enabled: [app]
  config:
    base:
      limit: 20
      format: {}
      tags: []
      nullable: null
      run_hooks:
        before_run: []
        after_run:
          - entrypoint: audit.py:done
```

按这五个来源顺序合并后，`plugins.config.base` 的结果如下：

```yaml
limit: 20
format:
  header: true
  delimiter: "\t"
  encoding: utf-8
tags: []
nullable: null
run_hooks:
  before_run:
    - entrypoint: hooks.py:record
      params: {source: params}
    - entrypoint: hooks.py:record
      params: {source: defaults}
    - entrypoint: hooks.py:record
      params: {source: app-defaults}
  after_run:
    - entrypoint: audit.py:done
```

| 最终值 | 如何得到 |
| --- | --- |
| `limit: 20` | 按顺序经历 `100 → 80 → 60 → 20`，最后由产品配置决定 |
| `format.header: true` | 来源一提供，后续来源均保留它 |
| `format.delimiter: "\t"` | 来源二覆盖逗号，后续来源保留它 |
| `format.encoding: utf-8` | 来源四增加这个字段 |
| `format` 的三个字段都保留 | 产品的 `{}` 贡献零个字段，保留已有对象内容 |
| `tags: []` | 普通列表整体替换，产品配置清空列表 |
| `nullable: null` | 显式 `null` 覆盖 `inherited`，这里的示例业务参数允许它 |
| 三条 `before_run` | 来源一、二、四依次追加，产品的空列表追加零项 |
| 一条 `after_run` | 来源五添加 |

最终启用顺序为 `[base, app]`，`plugins.config.app` 为 `{mode: batch}`。省略的 `server.host`、`server.port` 和 `server.run_timeout_seconds` 分别补为 `127.0.0.1`、`8790`、`900`。

<a name="hook"></a>

<a name="merge-value-types"></a>

## 对象、列表、空值和 Hook 的区别

| 高优先级来源写法 | 合并含义 |
| --- | --- |
| 省略字段 | 保留低优先级来源已有值，仍缺省时才补字段默认值 |
| 对象里只写部分键 | 递归覆盖这些键，其他键保留 |
| `{}` | 为已有对象增加零个键，不能用它清空继承对象 |
| 普通列表，如 `tags: [new]` | 整体替换旧列表，元素不按 ID 合并 |
| 普通列表 `[]` | 清空旧列表 |
| 合法标量，如 `false`、`0`、字符串 | 直接覆盖旧值，最终值仍需通过字段校验 |
| `null` | 显式覆盖成空值，只有允许 `null` 的字段才接受 |
| 指定的 Hook 列表 | 按来源顺序追加，重复注册也保留 |

追加只适用于 `dataagent.hooks`、`plugins.config.<id>.run_hooks.before_run` 和 `after_run`。其他业务列表即使也叫 `hooks`，仍按普通列表处理。`dataagent.hooks` 支持分组写法，读取时规范化为事件列表。

插件清单里的 `hooks` 是独立的扩展声明，随插件装配。产品 `dataagent.hooks: []` 只声明零条产品 Hook。要移除上例中的既有运行 Hook，应修改提供该条目的来源，或停用提供它的插件。Hook 的函数和实际运行边界见 [编写 Hook](integrate/extensions/hooks.md)。

<a name="declaring-paths"></a>

## 每个路径保留自己的声明来源

合并后，即使两条 Hook 的 `entrypoint` 文本相同，它们仍可能指向不同的文件。上例中前三条 `before_run` 的基准目录分别为 `base/`、`base/`、`app/`，`after_run` 的基准目录是 `/srv/demo/`。

| 路径 | 基准目录或要求 |
| --- | --- |
| 命令行的相对 `--config`、`--env-file` | 启动命令的当前工作目录 |
| 产品 `plugins.paths`、`input_workspaces[].path`、语义 TLS 文件 | 所选产品 YAML 所在目录 |
| 插件清单中的资源和 `defaults_file` | 插件根目录，声明资源须留在该目录内 |
| 清单 `params`、`defaults_file` 中的运行 Hook | 声明它的插件根目录，即使参数属于依赖插件 |
| 产品 YAML 中的 Agent Hook 和运行 Hook | 所选产品 YAML 所在目录 |
| 普通插件业务参数里的路径字符串 | 由该插件解释 |
| `dataagent.output_root` | 绝对路径或 `~/` 开头的路径 |

<a name="environment-resolution"></a>

## 环境变量何时生效

先读所选环境文件，再用进程环境中的非空值覆盖同名变量。空进程变量会跳过。例如文件中有 `LLM_MODEL=file-model`，进程中有 `LLM_MODEL=process-model`，配置 `name: $env{LLM_MODEL}` 得到 `process-model`。若 YAML 直接写 `name: fixed-model`，该字段取 `fixed-model`。

非 `models` 字段的环境引用在各来源加载时展开并校验。低优先级来源里缺少变量、字段类型错误或默认文件结构非法，都可能在后续覆盖发生前报错。把正确值写在更高层，仍需要先修正已参与加载的非法来源。

模型字段在合并后解析选中的默认模型。其他模型在首次 `get_model("别名")` 时使用启动环境快照解析。改环境文件后重启 Server。环境文件的空值、源码启动器预载和进程专用变量规则见[命令与环境变量 · 环境变量](../reference/cli-and-environment.md#environment-variables)。

可以通过 `prepare_runtime` 的 `report.configs` 查看参与来源及 `applied` 标记，通过 `settings.plugins.enabled` 看依赖展开后的顺序，通过 `settings.plugins.config` 检查最终业务参数。示例只取 `base` 参数，避免打印模型密钥等完整设置：

```python
from dataagent import LaunchOptions, prepare_runtime

runtime = prepare_runtime(
    LaunchOptions(
        config="/srv/demo/config.yaml",
        env_file="/srv/demo/model.env",
    )
)
for source in runtime.report.configs:
    print(source.scope, source.path, source.applied)
print(runtime.settings.plugins.enabled)
print(runtime.settings.plugins.config["base"])
```

实现和测试依据见[启动准备](../../../dataagent/bootstrap/startup.py)、[字段合并](../../../dataagent/bootstrap/config_files.py)、[依赖解析](../../../dataagent/config/plugins.py)、[配置合并测试](../../../tests/test_plugin_configuration.py)与[文件选择测试](../../../tests/test_launch.py)。规则速查见[配置字段速查 · 合并](../reference/configuration.md#configuration-merge)。

改模型、服务地址、端口、Home、输入目录或 `dataagent.entry` 后，重新启动进程。插件、Skill、Hook 和 MCP 声明可以在下一轮请求前刷新，见 [扩展生命周期](../../development/architecture/extension-lifecycle.md)。`refresh_extensions` 不改 `entry`。
