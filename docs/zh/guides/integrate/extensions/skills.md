<a name="skill"></a>

<a name="write-skills"></a>

# 编写 Skill

本页面向 Skill 作者，说明怎样组织 `SKILL.md`、声明来源和控制子代理的使用范围。安装已有 Skill、确认是否加载和日常更新，见[Skill 安装与使用](../../skills.md)。

<a name="_1"></a>

<a name="minimal-file"></a>

## 编写最小文件

Skill 是一个包含 `SKILL.md` 的目录。模型先看到名称和描述，需要时再读取正文。目录名与 frontmatter 的 `name` 保持一致，例如 `concise-analysis/SKILL.md`：

```markdown
---
name: concise-analysis
description: Explain supplied analysis results with their units, evidence, and limitations.
---

# Explain an analysis result

1. State the question, scope, and units of the supplied data.
2. Cite the actual results provided in the conversation or files.
3. Explain the main finding and identify missing evidence.
4. Do not invent values or claim that unperformed queries have run.
```

这个示例只提供写作流程，不依赖额外工具。Skill 正文中提到一个工具不会自动注册该工具。仓库中的 [number-summary](../../../../../examples/plugins/common/skills/number-summary/SKILL.md) 是组合示例：它调用 `common__summarize_numbers`，因此必须同时安装并启用包含该工具的 `common` 插件；不能只复制这份 Skill 就预期工具可用。

文件格式、必需字段和大小限制见 [插件与扩展配置参考 · Skill 元数据](../../../reference/extension-schema.md#skill-metadata)。

<a name="_2"></a>

<a name="discovery"></a>

## 声明 Skill 来源

| 来源 | 作者需要声明的内容 |
| --- | --- |
| 独立 Skill | `<home>/skills/<name>/SKILL.md`；来源标签为 `User` |
| 插件 Skill | 在插件 `.plugin.yaml` 的 `skills` 中声明插件根内的目录；来源标签为插件 ID |
| 显式产品 YAML 旁的 `skills/` | 不会自动发现；不要把它作为交付约定 |

插件清单片段：

```yaml
skills:
- skills
```

它扫描插件根下的 `skills/`，每个子目录包含一份 `SKILL.md`。Home 和已启用插件的 Skill 一起编译；同一个真实文件可被多个来源引用，同名却对应不同文件时编译失败。安装和启用步骤统一见[Skill 安装与使用](../../skills.md)和[插件安装、启用与配置](../../plugins.md)。

<a name="_3"></a>

<a name="scope"></a>

## 设置作用域并验证

根 Agent 使用编译后的全部 Skill 来源。子代理省略 `skills` 时继承根已编译的来源；写出路径列表时只使用这些插件相对路径，`skills: []` 表示不加载 Skill。框架提供的默认 `general-purpose` 继承父级来源；插件声明同名子代理后使用插件自己的配置。

使用默认根 Agent，让模型处理一个符合 `description` 的任务，检查它是否读取了这份 `SKILL.md`，再核对实际结果；只看到文件已被发现不等于本轮一定采用了其中的说明。确认正文涉及的工具已经注册且在当前 Agent 的工具范围内。`dataagent.entry` 指向编译型入口时不会装入根 Skill，边界见[开发子代理 · 入口模式](subagents.md#entry-mode)。

扩展刷新后按新修订号扫描 Skill 元数据，正文按需从文件读取。Checkpoint 不负责保存 Skill 源文件的版本；模型已经读取的内容可能出现在会话消息中。开发时的刷新与重启边界见[扩展生命周期](../../../../development/architecture/extension-lifecycle.md)。
