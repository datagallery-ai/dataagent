---
name: claude
description: 指导将 DataAgent 原生 Plugin 迁移为 Claude Code 插件，涵盖 Skill、子 Agent、工具和 Hook 的能力映射与适配边界。
---

# DataAgent Plugin 转换为 Claude Code 插件

将源插件整理为 Claude Code 插件目录。本指南用于生成转换产物，不自动安装或发布插件，
也不参与 DataAgent 的插件加载。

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

## Claude Code 的基础落点

```text
my-plugin/
├── .claude-plugin/
│   └── plugin.json
├── skills/
│   └── my-task/
│       └── SKILL.md
├── agents/                   # 有可迁移子 Agent 时才创建
├── hooks/                    # 已实现事件适配时才创建
└── .mcp.json                 # 有实际 MCP 服务时才创建
```

`skills/`、`agents/` 等组件位于插件根目录，不放进 `.claude-plugin/`。
最小 manifest 示例：

```json
{
  "name": "my-plugin",
  "version": "0.1.0",
  "description": "从 DataAgent 迁移的任务能力"
}
```

| 源能力 | 基础转换方式 |
| --- | --- |
| `skills` | 迁入 `skills/<skill-name>/SKILL.md`，保留名称、用途及引用资源，按目标版本检查 frontmatter。 |
| 主 Agent 附加提示词 | 提炼为一个任务入口 Skill；不要假设任意 `prompts/system.md` 会被宿主自动注入。 |
| 普通子 Agent | 读取 `description` / `description_file`、`system_prompt_file`，转换为 `agents/` 下的宿主 Agent 定义；工具和模型配置按宿主格式重新声明。 |
| Python 工具 | 独立脚本或真实 MCP 服务；复制 `tools/*.py` 不会自动注册成 Claude 工具。 |
| `before_tool` / `after_tool` | 可评估 `PreToolUse` / `PostToolUse`，但需要重写事件载荷、工具 matcher、返回值和阻断逻辑，不能只改事件名。 |
| 其他 Hook / HITL / state | 分别确认生命周期、审批机制和持久化方案，不将 `before_agent` 等直接视为同名宿主事件。 |

迁移普通子 Agent 时，先确认其必需工具已经适配，再生成 Agent 定义；
`kind: compiled` 工作流不按普通 Agent Markdown 转换。
源模型别名不是 Claude Code 模型标识，不能直接照搬。

## 交付与验证

交付目标目录，并附简短转换说明：源插件与目标宿主版本、已迁移能力、未支持能力、
运行依赖、配置项和加载方式。缺少依赖时说明阻塞项，不生成假工具或声称已完整转换。

先检查声明文件、资源引用和工具名，再使用目标宿主验证插件发现、一次 Skill 调用及其依赖的工具。
涉及 Hook、子 Agent 或审批时分别验证相应行为；未实际执行的验证要明确标注。
生成文件本身不代表已经完成宿主安装或市场发布。

## 格式参考

- [Claude Code 插件参考](https://code.claude.com/docs/en/plugins-reference)
- [Claude Code 官方仓库的插件结构说明](https://github.com/anthropics/claude-code/blob/main/plugins/README.md)

以目标 Claude Code 版本的插件、Agent 和 Hook 格式为准，尤其核对工具命名及 Hook 返回协议。
