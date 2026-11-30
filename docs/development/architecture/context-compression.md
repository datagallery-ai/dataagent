# 上下文压缩机制

本文说明当前 Python 运行时怎样控制发给模型的上下文，包括长消息卸载、历史工具参数裁剪、自动摘要和上下文溢出恢复。上下文的其他来源见[上下文与提示](context-management.md)，运行状态和业务文件的保存方式见[状态与存储](state-and-storage.md)及[查找会话产物与恢复会话](../../zh/guides/sessions-and-outputs.md)。

## 设计与适用范围

长对话中的历史问题、工具参数和工具结果会不断增加模型输入。运行时让模型保留近期工作内容，把较早的对话概括成摘要，并把可按需读取的长正文写入会话文件。模型需要细节时，通过 `read_file` 按 `offset`、`limit` 分页读取文件。

默认 Deep Agents 根图、标准声明式子代理和默认 `general-purpose` 子代理均装配文件系统与摘要中间件。各 Agent 使用自身模型的上下文信息选择摘要阈值，摘要也由该模型生成。编译型子代理或 `dataagent.entry` 指定的编译型入口拥有自己的图，其内部上下文策略由插件实现决定。装配位置见[核心图](../../../dataagent/core/graph.py)和[一轮任务如何执行](execution.md)。

| 机制 | 处理对象 | 触发位置 | 模型继续看到什么 |
| --- | --- | --- | --- |
| 工具结果卸载 | 超大的工具返回文本 | 工具调用返回时 | 文件路径、头尾预览和分页读取提示 |
| 长用户消息卸载 | 最新一条超长用户消息的文本 | 模型调用前 | 文件路径、头尾预览，保留非文本内容块 |
| 历史工具参数裁剪 | 较早的 `write_file`、`edit_file` 调用参数 | 摘要检查前 | 长字符串的开头和截断标记 |
| 自动摘要 | 较早的一段有效对话 | 达到触发条件或输入预算不足时 | 摘要消息、历史文件路径和保留的近期消息 |
| 溢出恢复 | 保留消息末尾连续的工具结果 | 输入仍超预算或模型明确报告上下文溢出时 | 缩短后的结果及取回正文的路径 |

## 一次模型调用中的顺序

文件系统中间件先处理需要卸载的长用户消息。摘要中间件随后按下面的顺序准备请求。

1. 根据上次保存的摘要事件，构造本次有效消息列表。
2. 检查历史工具参数裁剪条件，对保留窗口之前的长参数制作缩短副本。
3. 计数本次有效输入。系统提示参与计数，计数器支持工具参数时也计入工具声明。
4. 检查摘要触发条件和输入安全预算。满足条件时切分旧历史和近期消息，保存旧历史并生成摘要。
5. 用摘要和近期消息组成模型请求。若仍超预算，尝试缩短末尾工具结果，再检查输入是否容得下。
6. 调用模型。模型明确返回上下文溢出时，也会进入恢复路径。恢复后仍无法容纳则抛出 `ContextOverflowError`。

同步与异步入口采用相同策略。异步自动摘要会并发进行历史文件保存与摘要生成。实现见[摘要中间件](../../../dataagent/core/middleware/summarization.py)。

## 自动摘要何时触发

默认值由 `compute_summarization_defaults` 根据模型对象的 `profile.max_input_tokens` 选择。

| 模型信息 | 自动摘要触发条件 | 摘要后保留的近期消息 | 历史工具参数裁剪 |
| --- | --- | --- | --- |
| `profile` 提供整数 `max_input_tokens` | 到模型输入上限的约 85% | 约占输入上限 10% 的近期消息 | 使用相同的 85% 触发条件及 10% 保留窗口 |
| 缺少可用的输入上限信息 | 约 170,000 token | 最近 6 条消息 | 达到 20 条消息后，处理最近 20 条之前的历史参数 |

计数用于运行时判断，与服务商最终计算的 token 可能有差异。LangChain 还会检查最近一条 AI 消息的用量记录，当其提供商匹配摘要模型、且报告的 `total_tokens` 达到阈值时，也可触发摘要。保留范围由 LangChain 摘要中间件选择有效切点，工具调用和工具回复的边界也会影响实际保留条数。最近 6 条消息按消息对象计数。

模型名和连接地址写在产品 YAML 中。摘要阈值依赖模型对象实际携带的 profile，连接自定义 OpenAI 兼容服务时，应核对该对象是否有输入上限信息。服务商有较小的上下文窗口而 profile 缺失时，可能在固定阈值之前就收到溢出错误，随后由恢复逻辑处理。

摘要生成需要额外的模型调用，摘要调用自身也可能重试并增加等待时间。默认工厂将 `trim_tokens_to_summarize` 设为 `None`，摘要前需要处理的历史量也会影响耗时。调用次数限制与宿主执行时限的作用范围见[一轮任务如何执行](execution.md)。

### 输入安全预算

除上面的摘要触发条件外，已知模型输入上限时还有一个预算检查。

```text
输入安全预算 = floor(max_input_tokens × 0.95) − 已配置的输出 token 预留
```

输出预留取模型请求设置或模型对象中的 `max_tokens`、`max_completion_tokens`、`max_output_tokens` 的最大有效值。输入估算超过预算时，会提前尝试摘要或工具结果裁剪。profile 缺失时跳过这项前置预算检查。

例如，假设实际模型 profile 提供 `max_input_tokens=128000`，并设置 `max_tokens=4096`。

| 项目 | 计算结果 |
| --- | --- |
| 常规摘要触发点 | 约 108,800 token |
| 近期消息保留目标 | 约 12,800 token |
| 输入安全预算 | 121,600 − 4,096 = 117,504 token |

这些数字是该假设下的计算示例。系统提示、工具声明和保留消息仍占输入空间，因此摘要后还会检查预算。

## 摘要怎样影响消息和 Checkpoint

自动摘要用私有状态记录“模型应从哪里继续读”。主要字段如下。

| 状态字段 | 内容 |
| --- | --- |
| `_summarization_event.cutoff_index` | 原消息列表中已被摘要覆盖的截止位置 |
| `_summarization_event.summary_message` | 本次生成的摘要消息，带 `lc_source=summarization` 标记 |
| `_summarization_event.file_path` | 历史正文保存成功后的路径，失败时为 `None` |
| `_summarization_session_id` | 当前摘要历史文件的内部标识 |

默认自动摘要保留原 `messages` 列表，通过这些私有字段为后续模型请求构造“摘要 + 截点之后的消息”。这些字段属于图状态，使用持久化 checkpointer 的宿主会随图状态保存它们。摘要事件的内部标识与用户的 `threadId` 分别管理。

例如，原状态有消息 `m1` 至 `m20`，本次选中的切点为前 14 条之后。

```text
状态消息       m1 … m14 | m15 … m20
保存的历史     m1 … m14 → conversation_history/<内部摘要标识>.md
模型本次输入   摘要与历史路径 | m15 … m20
后续新增消息   继续追加到状态，下一次请求沿用摘要事件
```

同一摘要实例的历史会累积写到同一个 Markdown 文件，按 `Summarized at` 时间分节。写历史时会过滤旧摘要消息。再次摘要时，将先前摘要和新增历史一起纳入本次摘要输入，再把切点换算回原消息列表的位置。

长工具结果、长用户消息和溢出恢复会分别处理其对应消息，保存状态的细节见下面各节。恢复对话所需的 Checkpoint、绑定关系和引用文件应一起保留。[状态与存储](state-and-storage.md)

## 长正文和历史参数怎样处理

### 工具结果与用户消息

文件系统中间件按文本字符数估算长度，采用约 4 字符对应 1 token 的换算。

| 内容 | 默认卸载阈值 | 保存位置 |
| --- | --- | --- |
| 符合卸载条件的工具返回文本 | 大于约 20,000 token，即 80,000 字符 | `artifacts/large_tool_results/<tool_call_id>` |
| 最新用户消息的文本 | 大于约 50,000 token，即 200,000 字符 | `artifacts/conversation_history/<UUID>.md` |

普通卸载后的预览保留开头 5 行和末尾 5 行，每行最多约 1,000 字符，并给出全文路径及 `read_file` 分页提示。非文本内容块继续保留在消息中。

`ls`、`glob`、`grep`、`read_file`、`edit_file`、`write_file`、`delete` 在普通工具结果卸载的排除列表中，文件读取工具使用自身的分页与显示限制。达到输入预算时，对末尾工具结果的应急处理见下一节。

长用户消息成功保存后，在状态中为原消息登记 `lc_evicted_to` 路径标记，发给模型时再构造预览。普通大工具结果在成功写盘后用路径和预览替换返回的工具消息。写盘返回失败时保留原消息。实现见[文件系统中间件](../../../dataagent/core/middleware/filesystem/filesystem.py)和[工具结果卸载](../../../dataagent/core/middleware/context/_message_eviction.py)。

### 历史工具参数

`write_file` 和 `edit_file` 的参数可能带着整段文件内容。达到“自动摘要何时触发”表中的参数裁剪条件后，中间件只检查保留窗口之前的这些调用。

默认检查参数中的字符串值。超过 2,000 字符时，在发给模型的副本中保留前 20 个字符并附加 `...(argument truncated)`。其他工具的参数和近期窗口中的调用保持原值。处理作用于消息里的历史参数副本，已经执行的写文件操作不会因此再次执行。

## 上下文已经溢出时怎样恢复

模型调用前估算超预算，或模型明确报告上下文溢出时，摘要中间件会尝试进一步减少输入。服务商异常需是 `ContextOverflowError`，或带 400、413、422 状态和已知上下文溢出标记，才进入此恢复逻辑。

若保留下来的消息末尾是连续的 `ToolMessage`，恢复逻辑按它们关联的原工具调用处理。

- `read_file` 返回值保留前 4,000 字符，附加原文件路径和分页读取提示。
- 其他末尾工具结果尝试保存到 `large_tool_results/`，再用预览替换正文。

缩短后重新计算请求大小。恢复后仍超已知预算、实际输入未缩小，或恢复后的模型调用再次报告溢出时，会抛出 `ContextOverflowError`。该路径的处理次数有上限。系统提示、工具声明或最新用户内容本身过大时，也可能无法靠裁剪末尾工具结果解决。

此机制与 HTTP 客户端的 `max_retries` 分别生效。恢复阶段缩短已完成工具的结果，再尝试模型请求。具体判断见[摘要中间件](../../../dataagent/core/middleware/summarization.py)与[末尾工具结果裁剪](../../../dataagent/core/middleware/context/_overflow_clip.py)。

## 文件在哪里，怎样排查

默认目录如下，`<user>` 默认是 `default`，`<thread>` 是会话 ID。

```text
<home>/outputs/<user>/<thread>/artifacts/
  conversation_history/
    <内部摘要标识>.md
    <长用户消息UUID>.md
    media/<内容哈希>.<扩展名>
  large_tool_results/<工具调用ID>
```

`dataagent.output_root` 或 SDK 的 `output_dir` 会改变产物位置。实际目录以会话绑定为准，`artifacts/` 跟随该会话的产物目录。摘要前遇到内联 data URL 媒体时，会尝试按内容哈希保存到 `conversation_history/media/`，并把引用带入历史和摘要。[查找会话产物与恢复会话 · 产物目录的位置](../../zh/guides/sessions-and-outputs.md#output-directory)

TUI `/outputs` 和 REST 产物列表会跳过 `artifacts/conversation_history`、`artifacts/large_tool_results`。定位压缩行为时，到后端机器的实际会话产物目录查看文件，或在程序中检查图状态中的摘要事件。保存这些文件有助于按路径取回原始细节，清理产物时也要考虑历史消息中的文件引用。[路径解析与会话绑定](home-layout.md)

例如使用默认 Home 和产物根目录，可以在后端机器执行以下命令。将会话 ID 替换成实际值。

```bash
thread_id=replace-with-thread-id
session_outputs="${DATAAGENT_HOME:-$HOME/.dataagent}/outputs/default/$thread_id"
find "$session_outputs/artifacts/conversation_history" -type f
find "$session_outputs/artifacts/large_tool_results" -type f
```

| 现象 | 检查方式 |
| --- | --- |
| 模型回答引用了摘要或历史文件 | 查看摘要事件的 `file_path`，核对历史文件和保留消息 |
| `/outputs` 没列出历史正文 | 到实际产物目录查 `artifacts/`，列表会过滤上述内部文件 |
| 摘要明显变慢 | 查看模型 Trace 和后端日志，核对待摘要历史长度及模型服务耗时 |
| 仍报上下文溢出 | 核对实际模型 profile、输出 token 预留、系统提示、工具声明和最新输入大小 |
| 文件没有保存 | 检查产物目录权限及后端日志中的历史卸载失败警告 |

历史保存失败时，中间件会记录警告，摘要仍可能生成并继续执行，此时摘要消息没有可恢复正文的文件路径。内联媒体保存失败时，会留下失败占位和警告。自动摘要模型请求异常会向调用方传播。成功落盘的详细日志使用 DEBUG，默认 INFO 日志下应结合文件、图状态及 Trace 核对。日志位置和 Trace 查看方法见[可观测性](observability.md)与[执行轨迹与 OTLP 文件格式](execution-traces.md)。

## 配置与插件边界

产品 `config.yaml` 当前通过 `models`、执行限额和扩展选择间接影响运行，摘要阈值、保留窗口和文件卸载阈值由 core 构图时设置。上述数值用于解释现行实现，修改底层中间件时需同步检查配置模型和构图代码。[配置字段速查](../../zh/reference/configuration.md)

core 还提供 `SummarizationToolMiddleware` 和 `create_summarization_tool_middleware`，可显式注册 `compact_conversation` 工具。默认产品图安装自动摘要中间件。要使用该工具，需要自建图时显式装配相应工具中间件，其触发资格和错误返回以实现为准。[工具型摘要实现](../../../dataagent/core/middleware/summarization.py)

`nl2sql-react` 标准子代理会使用宿主的标准子代理上下文机制，同时通过 Hook 按 `dbexplore.max_context_chars` 限制首轮预取的表结构和样例数据。内部 `db_explore` Agent 另有业务字符预算。这些预算控制业务材料的采集范围，参数和行为见[插件说明](../../../dataagent/plugins/nl2sql-react/README.md)及[上下文预取 Hook](../../../dataagent/plugins/nl2sql-react/nl2sql_react/hooks/context.py)。

## 验证入口

现有集成测试使用可控模型和临时会话目录，覆盖摘要落盘后继续对话、大工具结果卸载后通过 `read_file` 读取，以及复用一个 SDK Agent 时各会话使用自己的摘要文件。可在已准备的项目环境中运行。

```bash
uv run --no-sync pytest -q tests/test_native_context.py tests/test_shared_agent.py::test_shared_summary_history_uses_current_artifacts
```

测试入口见[上下文集成测试](../../../tests/test_native_context.py)与[共享 Agent 会话测试](../../../tests/test_shared_agent.py)。文件归属与恢复还依赖[状态与存储 · 绑定](state-and-storage.md#session-binding)，Trace 保存的是运行观测数据，其用途见[执行轨迹与 OTLP 文件格式](execution-traces.md)。
