---
name: codex
description: 指导将 DataAgent 原生 Plugin 的提示词、Skill 和可适配能力迁移为 Codex 插件；用于编写转换产物，不负责自动安装。
---

# DataAgent Plugin 转换为 Codex 插件

将源插件转换为 Codex 可加载的插件资源。本指南是基础人工转换流程，不是自动转换器，
也不参与 DataAgent 的插件加载。先确认目标 Codex 版本支持的插件格式。

## 先读取源插件

1. 确认源插件目录、输出目录和目标宿主版本；在独立输出目录生成结果，保留源插件。
2. 从 `.plugin.yaml` 开始读取实际声明，不靠目录名猜测功能。当前 DataAgent 使用
   `schema_version: 3`；以源项目的声明版本及解析实现为准。
3. 读取 `system_prompt_file`、`skills`、`subagents`、`tools`、`hooks`，以及
   `requires`、`defaults_file`、`params`、`state`、`hitl`。这些文件引用按源插件根目录解析。
4. 对每项能力标记“直接迁移 / 需要适配 / 暂不支持”，并检查其引用的依赖插件、文件和服务。
   工具的 `entrypoint` 指向 Python 实现，参数结构应从函数或工具定义读取，不能从名字推断。

## 迁移时保留的语义

- 插件的 `system_prompt_file` 是主 Agent 的附加指令；子 Agent 的提示词属于子 Agent。
  转为按需加载的 Skill 后，触发时机与原主 Agent 提示词不同，需明确这一差异。
- Skill 应连同实际引用的 `references/`、`scripts/`、`assets/` 迁移，修正相对路径；
  将源提示词中的工具名改为目标环境实际暴露的名称，不能保留失效调用。
- Python 工具依赖的 `ToolRuntime[AgentContext]`、模型、会话、文件 Backend 和服务客户端
  不会由第三方宿主自动注入。独立逻辑可封装为脚本；需要宿主可调用工具时再实现适配层，
  或接入已经存在的 MCP 服务。不要把 DataAgent REST/A2A 地址直接当作 MCP 地址。
- 保留 `scope: subagents`、子 Agent 工具白名单及权限边界；不能为方便转换而把所有工具开放给主 Agent。
- `kind: compiled` 子 Agent 的 `entrypoint` 返回可执行工作流，不等价于一段提示词。
  需要保留工作流运行依赖并提供调用接口，或明确列为未支持。
- Hook、HITL 和 `state` 中的校验、审批、状态持久化不能仅改写为提示词后宣称等价。
  目标宿主无对应能力时说明缺口，尤其不能静默丢弃阻断行为。
- 只迁移必要配置，保持环境变量引用；不复制实际密钥、本地会话、checkpoint 或日志。

## Codex 的基础落点

支持插件的 Codex 环境可按下面的最小布局组织产物；具体 manifest 字段须按目标版本校验。
如果目标环境只支持 Skill，则交付 Skill 资源并说明插件包装尚未支持。

```text
my-plugin/
├── .codex-plugin/
│   └── plugin.json
└── skills/
    └── my-task/
        ├── SKILL.md
        └── references/        # 仅在被引用时创建
```

最小 manifest 示例（名称替换为目标插件 ID）：

```json
{
  "name": "my-plugin",
  "version": "0.1.0",
  "description": "从 DataAgent 迁移的任务能力",
  "skills": "./skills/"
}
```

| 源能力 | 基础转换方式 |
| --- | --- |
| `skills` | 每个 Skill 保持独立目录，保留 `SKILL.md` 的 `name`、`description` 及引用资源。 |
| 主 Agent 附加提示词 | 提炼成任务 Skill 的适用条件、步骤和约束；长材料放入被引用的资源文件。不要直接覆盖目标项目的全局指令。 |
| 普通子 Agent | 保留其职责、提示词和工具边界；确认目标版本提供的委派机制后再接入。若降级为 Skill，标明不再具有独立上下文和工具隔离。 |
| Python 工具 | 先解耦 DataAgent 运行依赖，再选用脚本或 MCP 适配；只有真实可用的能力才写入 Skill。 |
| Hook / HITL / state | 逐项确认宿主能力；不要把 DataAgent Hook 名称直接写进 manifest，或假设能够复用 Python 回调。 |

先完成纯指令与 Skill 的迁移，再处理需要执行环境的能力。对于一个仅含提示词和 Skill 的插件，
不需要创建空的 MCP、Hook 或子 Agent 配置。

## 交付与验证

交付目标目录，并附简短转换说明：源插件与目标宿主版本、已迁移能力、未支持能力、
运行依赖、配置项和加载方式。缺少依赖时说明阻塞项，不生成假工具或声称已完整转换。

先检查声明文件、资源引用和工具名，再使用目标宿主验证插件发现、一次 Skill 调用及其依赖的工具。
涉及 Hook、子 Agent 或审批时分别验证相应行为；未实际执行的验证要明确标注。
生成文件本身不代表已经完成宿主安装或市场发布。

## 格式参考

- [Codex Skills](https://developers.openai.com/codex/skills/)
- [Codex Plugins](https://developers.openai.com/codex/plugins/)

宿主格式随版本变化；如无法访问文档，使用目标版本自带的模板或校验器确认字段，
将未核实项写入转换说明，不凭其他宿主的格式补齐。
