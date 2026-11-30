<a name="_1"></a>

<a name="write-plugins"></a>

# 编写插件

本页面向插件作者，说明怎样声明资源、依赖和业务参数，以及开发时如何验证变更。安装已有插件、选择候选目录和启停插件，见[插件安装、启用与配置](../../plugins.md)。

<a name="manifest"></a>

## 组织目录与最小清单

插件是一个目录，根上有 `.plugin.yaml`。目录名、清单 `id` 与 `plugins.enabled` 中的 ID 必须一致。下面的最小清单注册一个 Python 工具：

```yaml
schema_version: 3
id: common
tools:
  summarize_numbers:
    entrypoint: tools/statistics.py:summarize_numbers
```

`tools/statistics.py` 相对于插件根解析，函数编写方法见[编写可供 Agent 调用的工具](tools.md)。资源路径解析后必须仍在插件根内。清单的完整字段、工具作用域和版本约束见[插件与扩展配置参考 · 插件 .plugin.yaml](../../../reference/extension-schema.md#plugin-manifest)。包含工具、Skill、子代理和 Hook 的完整开发示例见 [common](../../../../../examples/plugins/common/README.md)；它不随 wheel 分发，也不默认启用。

<a name="_2"></a>

<a name="load-and-verify"></a>

## 开发时加载与验证

按[插件安装、启用与配置](../../plugins.md)将开发目录加入候选并启用其 ID，再使用同一份产品配置启动 Server 或创建 SDK Agent。`plugins.paths` 指向插件自身目录，放入候选并不等于启用。不要同时启用 Home 副本与开发目录中两个同 ID 的来源。

调用最小工具时，模型看到的注册名是 `common__summarize_numbers`。使用 `dataagent.entry` 为空的默认根 Agent 试用；编译型直接入口不装入根工具，见[开发子代理 · 入口模式](subagents.md#entry-mode)。确认工具实际返回预期值，再检查当前会话产物、[查看日志并定位请求](../../logs.md)和[用执行轨迹对接评测框架](../../trace-evaluation.md)。需要查看插件资源怎样组合时，从[选择扩展开发方式](overview.md)进入。

<a name="dependencies-and-parameters"></a>

## 声明依赖与参数默认值

清单 `requires` 声明本地依赖。宿主从已有候选中查找，按依赖优先顺序加载，每个 ID 只加载一次。依赖缺失、重复来源或循环依赖会使加载失败；不会联网安装，也不建立跨插件 Python import 路径。

```yaml
schema_version: 3
id: de-agent
requires:
- nl2sql
defaults_file: config.yaml
```

`params` 可声明当前插件的业务参数默认值；`defaults_file` 是只包含 `plugins.config` 的 YAML 片段，可为当前插件及其已声明依赖提供默认参数。使用者在所选产品 YAML 的 `plugins.config` 中覆盖。字段规则见[配置字段速查 · 合并](../../../reference/configuration.md#configuration-merge)，完整算例见[配置模型并验证首次调用 · 配置合并与优先级](../../configuration.md#优先级)。

工具和 Hook 通过 `runtime.context.get_plugin_config("de-agent")` 获取最终配置的独立副本，通过 `runtime.context.session.outputs` 访问会话产物目录。模型与语义客户端使用宿主管理的 `get_model(alias)`、`semantic_client`，不要在插件中重新读取 `.env` 或自行创建同配置的共享客户端。类型与资源所有权见 [Python API 参考 · AgentContext](../../../reference/python-api.md#agent-context)。

<a name="_3"></a>

<a name="discovery-and-refresh"></a>

## 验证修改与刷新

Server 在下一轮准备 Agent 时检查本地扩展指纹并尝试刷新，已开始的轮次继续使用原图。声明或 Python 实现修改后，用一个明确触发相应工具或 Hook 的任务验证实际行为；刷新失败先修正文件，再重新请求。

SDK 调用方重新执行 `prepare_runtime`、`create_agent`；自建长驻宿主使用 [Python API 参考 · 宿主接口（dataagent.host）](../../../reference/python-api.md#host-api) 的刷新接口。修改模型、Home、监听地址或 `dataagent.entry` 需要重启，不能仅靠下一轮扩展刷新。指纹、缓存和发布边界见[扩展生命周期](../../../../development/architecture/extension-lifecycle.md)。
