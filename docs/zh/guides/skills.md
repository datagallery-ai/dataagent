<a name="use-skills"></a>

# Skill 安装与使用

Skill 为模型提供一份可按需阅读的操作说明。安装已有 Skill 通常只需要放好目录；模型先看到名称和描述，再通过文件工具读取正文。本页先用一份不依赖额外插件的 Skill 验证这条链路。编写复杂 Skill 时再看[编写 Skill](integrate/extensions/skills.md)。

<a name="prerequisites"></a>

## 需要准备什么

- 已完成[选择安装方式](deploy-source.md)，可以运行 Server 与 TUI；安装包用户使用对应的 `dataagent` 和 `dataagent-cli` 命令。
- 可用且支持工具调用的模型，以及包含 `LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_KEY` 的仓库根目录 `.env`。
- 一个独立的演示 Home。已有实例可以沿用自己的 Home，但应保留原来的模型、插件等配置。

Skill 不会安装它提到的工具、Python 包或外部服务。使用别人提供的 Skill 时，还需按该 Skill 的说明准备相应能力；下面的最小例子只使用主 Agent 已有的文件读取能力。

<a name="minimal-configuration"></a>

## 先启动一个最小实例

在仓库根目录选择一个新的 Home，并写入最小模型配置。若这个目录已有配置，保留原文件并合入所需字段，不要直接覆盖。

```bash
export DATAAGENT_HOME="$HOME/.dataagent-skill-demo"
mkdir -p "$DATAAGENT_HOME"
```

将以下内容保存为 `$DATAAGENT_HOME/config.yaml`：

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

`entry: null` 使用主 Agent；独立 Home Skill 不需要加入 `plugins.enabled`。配置选择及环境覆盖规则见[配置模型并验证首次调用](configuration.md)。

```bash
uv run --no-sync dataagent serve --env-file .env
```

另开终端连接这个 Server，先发送一句普通问题，确认模型能回复：

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

端口来自 YAML 的 `server.port`，省略时为 `8790`；端口已占用时同时修改监听配置和 TUI URL。TUI 的安装、构建及连接已有服务的命令见 [在终端使用 DataAgent · 连接已有 Server](tui.md#connect-server)。

<a name="install-skill"></a>

## 安装到 Server 的 Home

目录结构必须是：

```text
<home>/skills/
  report-summary/
    SKILL.md
```

已有 Skill 包时，把包含 `SKILL.md` 的整个目录复制到这里，并保留它附带的参考文件。下面是文件复制命令，不是 DataAgent 提供的安装子命令：

```bash
cp -R /absolute/path/to/report-summary "$DATAAGENT_HOME/skills/"
```

没有现成的包时，先创建目录：

```bash
mkdir -p "$DATAAGENT_HOME/skills/report-summary"
```

再将以下最小内容保存到 `$DATAAGENT_HOME/skills/report-summary/SKILL.md`：

```markdown
---
name: report-summary
description: Summarize a short progress report into facts, unknowns, and a next step.
---

# Report summary

Read the user's supplied progress report. Return exactly three bullet points:
- Facts: information explicitly stated in the report.
- Unknowns: missing information that prevents a firm conclusion.
- Next step: one action that follows from those facts and unknowns.
Do not invent measurements or claim to have executed any external action.
```

`name` 和 `description` 必须非空。建议名称使用小写字母、数字和连字符，并与目录名一致。Home 下按 `skills/<目录>/SKILL.md` 发现，`--config` 所在目录旁的 `skills/` 不会自动加载。同名 Skill 指向不同文件会导致编译失败；完整规则见 [插件与扩展配置参考 · Skill 元数据](../reference/extension-schema.md#skill-metadata)。

<a name="verify-loading"></a>

## 验证模型实际读取并使用了它

在连接同一 Server 的 TUI 中发起下一轮：

```text
请先读取 report-summary Skill，然后按它整理这份进度：
今天处理了 12 笔订单，退款金额还没有核实，明天需要核对退款明细。
```

预期回复分为 Facts、Unknowns、Next step 三项。验收时同时检查：

1. 展开 TUI 的工具调用，确认 `read_file` 读取了 Server Home 中的 `skills/report-summary/SKILL.md`。
2. 工具返回包含实际 Skill 正文；名称出现在描述中只代表发现，不等于正文已被读取。
3. 最终回复使用提供的事实，并将退款金额标为尚不确定，不能仅凭模型说“已加载”判断成功。

需要回看时，使用当前会话的 `<home>/runtime/users/<user>/sessions/<thread>/traces/`。在实际 OTLP 文件中查 `read_file` 的输入路径和返回内容，再关联主 Agent 后续的模型输出，见[用执行轨迹对接评测框架](trace-evaluation.md)。文件名使用原生运行 ID；TUI 的会话 ID 以当前实际会话为准。

<a name="update-and-remove"></a>

## 更新与停用

正式 Server 在下一轮准备 Agent 时检查扩展变化。添加、修改或移除 Skill 后重新提问即可验证；已经运行中的轮次继续使用原来的图。刷新失败时先修正文件，再重试。模型、Home 或 `dataagent.entry` 变更仍需重启。

直接使用 Python SDK 时，重新执行 `prepare_runtime` 和 `create_agent`，不要假设已有 Agent 自动刷新。停用独立 Skill 时，将整个目录移出 Home 的 `skills/` 扫描范围；仅改目录名仍可能被发现。由插件提供的 Skill 随插件启用，参见[插件安装、启用与配置](plugins.md)。

`dataagent.entry: nl2sql` 等直接编译型入口不装配主 Agent 的 Skill 中间件，不能用它验证本页的主 Agent Skill。子代理的继承及自定义范围见[编写 Skill](integrate/extensions/skills.md)。

<a name="troubleshooting"></a>

## 常见问题

| 现象 | 先检查 |
| --- | --- |
| 模型不知道 Skill | 是否放在 Server 使用的 Home、是否多套了一层目录、文件是否名为 `SKILL.md`、元数据是否有效 |
| 有名称但没读正文 | 名称和描述只负责发现；明确要求先读 Skill，并检查模型的工具调用支持及 `read_file` 结果 |
| `Invalid Skill metadata` | YAML frontmatter 是否完整，`name`、`description` 是否非空 |
| `Duplicate Skill name` | Home Skill 与启用插件是否提供了同名但不同文件的 Skill，保留一个明确来源 |
| 更新后仍是旧内容 | 是否连接了另一个 Server、是否还在同一轮执行；SDK 是否重建了运行时和 Agent |
| Skill 要求的工具找不到 | Skill 只是说明；按其前提启用对应插件、MCP 或其他服务 |

配置或加载失败查 Server 的 `runtime/logs/backend.log`；日志位置、检索与轮转见[查看日志并定位请求](logs.md)，Home 归属见 [查找 Home 目录与运行文件](home-layout.md)。
