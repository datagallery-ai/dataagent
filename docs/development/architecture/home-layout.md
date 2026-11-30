<a name="home"></a>

# 路径解析与会话绑定

本页说明开发者维护的路径解析、初始化权限与工作区边界。查找配置、日志、数据库或轨迹文件，请先看运维指南 [查找 Home 目录与运行文件](../../zh/guides/home-layout.md)；数据库查询见[用 SQLite 检查会话记录](../../zh/guides/session-storage.md)。

<a name="home-layout"></a>

## 目录布局

运行时使用一个 Home，默认是 `~/.dataagent`，通过进程环境的 `DATAAGENT_HOME` 选择其他位置；相对路径以启动工作目录解析。解析路径不会自行创建文件。配置和环境文件的选择规则见[配置字段速查](../../zh/reference/configuration.md)与[命令与环境变量 · 环境变量](../../zh/reference/cli-and-environment.md#environment-variables)。完整目录树与逐项用途统一维护在[查找 Home 目录与运行文件 · 目录总览](../../zh/guides/home-layout.md#home-layout)。

| 实现入口 | 维护的约定 |
| --- | --- |
| [`home_path`、`RuntimePaths`](../../../dataagent/bootstrap/paths.py) | Home 定位、工作区校验、状态目录与默认输出根目录的解析 |
| 同文件 `SessionPaths`、`open_session` | 区分 Home 内的会话状态与独立产物路径，登记和复用会话绑定 |
| 同文件 `initialize_home`、`ensure_session` | 显式初始化 Home 模板与首次打开会话时的目录创建 |
| [`Sessions`](../../../dataagent/server/sessions.py) | 后端会话索引与运行状态；表结构及与 checkpointer 的关系见[状态与存储](state-and-storage.md) |

`serve`、`serve-a2a` 默认初始化缺少的 Home 目录和模板；`history-sql` 不执行整套模板初始化。SDK 调用方可通过 `LaunchOptions(init_home=True)` 启用初始化。显式指定配置文件时，Home 初始化跳过 `config.yaml`。新目录以 `0700` 创建，模板以 `0600` 创建，既有文件原样保留。运行时目录和产物目录的权限规则见[状态与存储 · 权限与归属](state-and-storage.md#permissions-and-ownership)。

资源定位和加载顺序见[服务启动流程](bootstrap.md)与[扩展生命周期](extension-lifecycle.md)。

<a name="workspaces-and-sessions"></a>

## 工作区与会话

工作区是所选 YAML 的 `dataagent.input_workspaces` 指定的输入目录。目录须存在，并且进程能读取和进入。逻辑名称不会成为路径的一部分。使用步骤见[选择数据来源](../../zh/guides/inputs.md)，恢复会话时的绑定规则见[查找会话产物与恢复会话](../../zh/guides/sessions-and-outputs.md)。

运行状态位于 Home 的 `runtime/`，会话产物位于独立的业务目录。文件工具和 shell 使用宿主进程拥有的 OS 权限，默认工作目录为会话产物目录。[安全边界实现](security-boundaries.md)说明应用层路径校验与系统权限各自的作用。
