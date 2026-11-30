# 选择数据来源

先区分业务数据的位置与访问它的能力。文件可通过只读工作区提供；数据库、远端工具和语义元数据分别按对应插件或服务配置。首次对话只需[配置模型并验证首次调用](configuration.md)，其他数据类型按任务需要接入。

<a name="supported-inputs"></a>

## 支持的输入

| 数据来源 | 怎么配置与验证 |
| --- | --- |
| 本机文件或目录 | 所选 YAML 的 `dataagent.input_workspaces`；让 Agent 读取一份已知文件并核对内容 |
| 业务数据库 | 启用 NL2SQL 等插件，在 `plugins.config.<id>.database` 中配置连接；先按 [用自然语言查订单并导出 CSV](sqlite-tutorial.md)核对实际 CSV |
| 远端服务提供的数据或工具 | 按 [连接 MCP 服务](integrate/extensions/mcp.md)配置现成服务，验证工具发现和一次已知结果调用 |
| 表、列、关联及业务口径等语义元数据 | 根级 `semantic` 配置，按 [连接语义层服务](integrate/extensions/semantic-service.md)验证元数据查询；它不替代业务数据库连接 |

[Skill 安装与使用](skills.md)提供操作说明，[插件安装、启用与配置](plugins.md)组织可调用能力，它们本身不是另一种业务数据源。已实现的数据库连接、驱动与场景条件见[内置插件与参数 · 当前实际执行适配](../reference/builtin-plugins.md#engine-matrix)。

查询数据库、数仓或表格文件需要启用相应插件，并在该插件的配置中声明数据。控制面没有数据源注册表，也不提供 `GET /api/v1/datasource-types`。网页和 TUI 按服务端配置访问数据。

<a name="read-only-workspaces"></a>

## 只读工作区

要让模型读取本机文件，把目录写进所选 YAML。目录必须已存在，并且服务进程可以读取和进入。

```yaml
dataagent:
  input_workspaces:
  - name: input
    path: /data/reports
    read_only: true
```

启动 Server 时可以用 `--config` 选择 YAML。相对路径按该 YAML 所在目录解析。工作区名称是逻辑标签，必须唯一。`read_only` 只接受 `true`。

修改列表后，重启服务并新建会话以使用新输入。已有会话恢复时仍沿用创建时的列表。生成文件写到会话的产物目录，默认是 `<home>/outputs/<user>/<thread>/`。产物与恢复规则见[查找会话产物与恢复会话](sessions-and-outputs.md)。

系统提示要求模型把工作区当作只读。文件工具与 shell 仍使用服务进程已有的系统权限。详见[安全说明](../concepts/security.md)。
