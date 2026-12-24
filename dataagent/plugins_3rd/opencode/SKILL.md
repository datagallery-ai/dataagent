---
name: opencode
description: 指导将 DataAgent 原生 Plugin 迁移到 OpenCode，区分 Skill 和 Agent 资源与需要重新实现的 JavaScript/TypeScript 扩展。
---

# DataAgent Plugin 转换为 OpenCode 扩展

将源插件迁移为 OpenCode 可使用的能力。OpenCode 的代码 Plugin 与 Skill、Agent 配置是不同机制，
不把 DataAgent 的 `.plugin.yaml` 简单改名为一个通用 manifest。
本指南不参与 DataAgent 插件加载，也不自动安装转换结果。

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

## 先选择输出形式

- 只有任务指令、参考资料：优先生成 Skill，不必为了名称叫 Plugin 而增加代码扩展。
- 有明确角色分工：在工具适配完成后生成宿主 Agent 配置。
- 必须注册工具或处理执行事件：实现 OpenCode 支持的 JavaScript/TypeScript Plugin，
  或使用已存在的 MCP 服务；Python 回调不能直接作为宿主代码 Plugin 加载。

项目级资源可按以下布局准备，生成前核对目标版本的目录发现规则：

```text
output-project/
└── .opencode/
    ├── skills/
    │   └── my-task/
    │       └── SKILL.md
    ├── agents/               # 需要角色配置时创建
    └── plugins/              # 已实现 JS/TS 适配时创建
```

这表示待放入目标项目的资源布局，不表示它们会被打包成同一个自动发现的 npm 插件。
如需 npm 分发，另行按宿主的代码 Plugin 入口和依赖规范组织；不套用 Codex 或 Claude 的 manifest。

| 源能力 | 基础转换方式 |
| --- | --- |
| `skills` | 迁为独立 Skill 目录，检查 frontmatter、引用文件及指令中的工具名。 |
| 主 Agent 附加提示词 | 迁入任务 Skill 或所选 Agent 的提示词；明确作用范围，不覆盖项目原有全局规则。 |
| 普通子 Agent | 映射为宿主 Agent 定义，并核对委派模式、工具权限和模型标识；不直接复制 DataAgent YAML。 |
| Python 工具 | 通过脚本调用或 MCP 适配保留实现，或改写为宿主工具；显式处理参数、输出、错误及运行依赖。 |
| 工具 Hook | 可评估宿主工具执行前后的扩展点，但必须核对目标版本的事件名称、载荷与可修改字段。 |
| 其他 Hook / HITL / state | 确认事件时序、审批与存储能力后适配；不能认为 JS/TS Plugin 自动获得 LangGraph 状态。 |

在适配层中显式传递源工具需要的配置和服务依赖；宿主的 session ID 不应直接假设为
DataAgent 的 `thread_id`。若继续调用 DataAgent 服务，说明双方会话如何建立和关联。
不要把源 `requires` 当作 npm 依赖，也不要将源 `config.yaml` 原样写入宿主配置。

## 交付与验证

交付目标目录，并附简短转换说明：源插件与目标宿主版本、已迁移能力、未支持能力、
运行依赖、配置项和加载方式。缺少依赖时说明阻塞项，不生成假工具或声称已完整转换。

先检查声明文件、资源引用和工具名，再使用目标宿主验证插件发现、一次 Skill 调用及其依赖的工具。
涉及 Hook、子 Agent 或审批时分别验证相应行为；未实际执行的验证要明确标注。
生成文件本身不代表已经完成宿主安装或市场发布。

## 格式参考

- [OpenCode Plugins](https://opencode.ai/docs/plugins/)
- [OpenCode Skills](https://opencode.ai/docs/skills/)
- [OpenCode Agents](https://opencode.ai/docs/agents/)
- [官方仓库中的插件文档](https://github.com/anomalyco/opencode/blob/dev/services/site/src/docs/content/plugins.mdx)

本指南不固定 JS/TS Hook 签名或 MCP 配置字段；生成代码前读取目标版本官方定义。
如文档或依赖不可用，先交付已核实的资源，明确列出尚未实现的适配能力。
