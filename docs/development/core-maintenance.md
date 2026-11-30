# Core 维护

`dataagent/core` 随仓库发布，安装时不再下载另一份 Deep Agents 包。产品通过 `dataagent.core.graph.create_deep_agent` 装配图。

子代理状态键与 deepagents 0.7.15 对齐。仓库不提供自动同步脚本。升级时对照上游行为，再运行 `tests`。

`dataagent.core.__version__` 和图元数据中的 `dataagent_versions` 都是 `0.1.0.dev0`，不读取安装元数据。Python 发行版本独立定义在 [pyproject.toml](../../pyproject.toml)。

源码边界见[源码架构总览](architecture/overview.md)。宿主策略放在 `build_native_middleware` 和提示中，执行循环使用 `create_deep_agent`。

## 修改 core 之后

1. 按[测试](testing.md)验证改动。优先检查 Hook 顺序、编译契约、文件系统和子代理。
2. 摘要阈值、卸载路径或 Checkpoint 状态键有变化时，同步更新[上下文压缩机制](architecture/context-compression.md)和[构建与发布](release.md)。
3. 验证 `import dataagent` 的惰性导入边界，以及导入过程中不会创建 Home 或访问网络。
