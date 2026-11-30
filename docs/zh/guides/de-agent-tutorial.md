<a name="de-agent-tutorial"></a>

# 根据元数据生成建表与加列 SQL

在已有企业元数据上完成一项数据工程任务：召回来源表证据，确认业务口径，生成建表与 INSERT 文件；或读取已存在表及其 INSERT，生成加列修改。相比[比较各地区销售额并生成报告](nl2sql-parent.md)，本案例交付的是 SQL 文件，不以 CSV 查询结果为目标。

<a name="prerequisites"></a>

## 运行前提与边界

需要可用的模型、已经部署的 SemanticLayer，以及该服务中已登记且可召回的来源表、字段与业务描述。新建表任务还需要目标库的命名规范；加列任务需要**已存在目标表的元数据和原 INSERT**，原 SQL 缺失时由使用者提供。

本页使用现有服务，不提供虚构的元数据导入接口，也不自动创建源表。先按 [连接语义层服务](integrate/extensions/semantic-service.md)确认连接。下面的 `source_db.source_table`、`target_db`、目标表及新列名称都是示例标识，使用前替换为部署中真实且有权限使用的对象。示例日期、字段和目标表名均为虚构值；不要在文档、截图或共享轨迹中填写真实凭据、内部地址或业务数据。

de-agent 的默认 NL2SQL 链为 `perceptor → generator → validator → reflector`，只生成 SQL，没有 `executor` / `selector`，不要求安装 Spark/Hive 执行驱动。但 de-agent 另有 DataOps 探查、试算和校验工具，不能据此把整个插件视为永不执行 SQL。本案例显式关闭 DataOps，聚焦生成文件与静态检查；生产试算需另行配置和验证。

<a name="configuration"></a>

## 准备独立 Home 与配置

按[手动源码部署](deploy-source-manual.md)安装 Python 依赖。在仓库根目录，为本例选一个新 Home，并从已有样例开始：

```bash
export DATAAGENT_HOME="$(mktemp -d)"
cp examples/de-agent.yaml "$DATAAGENT_HOME/config.yaml"
```

把这份配置编辑为以下内容，`allowed_databases` 中的 `target_db` 改为实际目标库：

```yaml
schema_version: 4
dataagent:
  model: primary
  entry: null
  limits:
    timeout_seconds: 600
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
semantic:
  base_url: $env{SEMANTIC_BASE_URL}
plugins:
  enabled: [de-agent]
  config:
    de-agent:
      model: primary
      allowed_databases: [target_db]
      dataops:
        enabled: false
      sql_checkers:
        dataops_validation_enabled: false
      data_task_ir:
        enabled: false
        enable_ir_caliber_review: false
server:
  host: 127.0.0.1
  port: 8790
```

| 配置 | 本例作用与默认行为 |
| --- | --- |
| `dataagent.entry: null` | 保留主 Agent 编排；不要改成直接 `nl2sql`，否则不会运行 de-agent 的根工具、Skill 和 Hook |
| `plugins.enabled: [de-agent]` | 加载数据工程插件及它声明的 `nl2sql` 本地依赖，无需重复启用 |
| `plugins.config.de-agent.model` | 数据工程插件使用的模型别名；本例与根 Agent、默认 NL2SQL 和元数据子代理均使用 `primary` |
| `allowed_databases` | 供 `validate_table_name` 检查表名中的库名；默认 `[]` 不额外限制，不是 SemanticLayer 召回范围或数仓授权策略 |
| `dataops.enabled: false` | 本例关闭 DataOps 工具执行及 SQL checker 的 DataOps 阶段；插件默认是 `true` |
| `sql_checkers.dataops_validation_enabled: false` | 明确只做本例的静态交付检查；默认是 `true`，DataOps 总开关关闭时也会禁用该阶段 |
| `data_task_ir` | 两个开关默认均为 `false`，不是完成基本建表任务的必需条件；按需启用见后文 |

模型连接放在根 `models`，语义连接放在根 `semantic`；产品文件覆盖插件业务默认值。不要手工把 NL2SQL 改成执行链。默认链、Hook 和参数来源见[插件说明](../../../dataagent/plugins/de-agent/README.md)及[配置模型并验证首次调用 · 配置合并与优先级](configuration.md#优先级)。

在仓库根目录 `.env` 中准备 `LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_KEY`、`SEMANTIC_BASE_URL`。服务要求 Basic 认证或专用场景时，按 [连接语义层服务 · 配置](integrate/extensions/semantic-service.md#配置)补充对应字段。启动进程中非空的同名环境变量优先于此文件。

<a name="start"></a>

## 启动并连接 TUI

在刚才的终端运行：

```bash
uv run --no-sync dataagent serve \
  --config "$DATAAGENT_HOME/config.yaml" --env-file .env
```

监听地址来自 YAML 的 `server`；端口被占用时修改这份配置并同步调整客户端 URL。在另一个终端按 [在终端使用 DataAgent · 连接已有 Server](tui.md#connect-server)准备客户端，然后连接：

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

使用 `/clear` 或新会话开始本案例。Server 就绪不等于 SemanticLayer 中已有正确的业务证据；任务中的真实元数据返回还要逐项核对。

<a name="create-table"></a>

## 新建表：从证据到成对 SQL

将以下库表标识替换成真实值后发送。这个问题使用 `COUNT(*)`，不假定来源表额外存在某个业务字段：

```text
唯一来源是已登记的 source_db.source_table。请先用 metadata-recall 获取它的实际 schema；
若无法确认这张表，请说明缺失并停止，不要换用猜测的数据源。
统计全表 COUNT(*)，不加过滤或 join，生成 target_db.example_row_count 的 Hive SQL。
目标使用 EXTERNAL TABLE，输出 row_total BIGINT COMMENT '总行数'，
分区 partition_date STRING COMMENT '日期分区'，静态分区值 '20250101'，STORED AS ORC。
先保存有效 CREATE DDL，再通过原生 task 委派 nl2sql 生成 INSERT，最后做静态交付检查。
请只生成文件，不执行 SQL、不调用 DataOps；如果命名或业务口径需要确认，请明确提问。
交付时给出 CREATE、INSERT、检查报告和元数据证据的路径，并说明尚未验证的内容。
```

正常流程为：

```text
主 Agent 规划、读取相关 Skill
  → task(metadata-recall) 与已有 SemanticLayer 获取表列等证据
  → 主 Agent 保存并修正 CREATE DDL
  → task(nl2sql)，de-agent Hook 注入所选来源 schema、目标 DDL 和 SQL 规则
  → Hook 保存 INSERT
  → check_and_repair_sql 检查文件，主 Agent说明结果并请求必要的交付确认
```

当前原生 `task` 仍使用 `subagent_type` 和 `description`。在 de-agent 的 NL2SQL 任务边界，`description` 是含 `question`、`source_table` 的 JSON 字符串；来源必须有本会话实际召回的 schema，`question` 须明确唯一完整目标表名。主 Agent负责组织这些调用，使用者不必自己拼接 JSON。缺少来源证据或 DDL 时应补查或修正，而不是直接生成一份看似成功的 INSERT。

<a name="add-columns"></a>

## 加列：从已有表与 INSERT 做最小修改

上一步只生成文件，**不会在数仓建表，也不会把新表自动登记到语义服务**。加列请选择另一张确已存在的目标表；如要使用上一步的表，须先按你们现有流程完成执行和元数据登记。

例子假定已有目标表与其 INSERT 真实包含 `row_total`，并且允许增加副本指标。请将表名、字段名和新增指标定义替换为自己的实际需求：

```text
给已存在的 target_db.existing_summary 增加 row_total_copy BIGINT COMMENT '总行数副本'。
先查目标表 schema 与现有 INSERT，确认它原本已生成 row_total；缺少任一项时请先向我说明并索取。
新列直接沿用现有 row_total 的计算口径，不增加数据源，不改已有列的定义、顺序和业务逻辑。
请按加列流程输出 ALTER 和 modified INSERT，并给出逐项变更说明；只生成文件，不执行。
若示例列名不符合部署中的命名规则，先提出需要确认的替代名。
```

加列通过 `check_table_existence`、`query_sql_process` 获取现有证据，由主 Agent 最小修改已有 SQL；不复用新建表的 NL2SQL 生成流程，也不把 CREATE/INSERT 成对检查器当作 ALTER 的校验入口。目标表不存在时先确认是否改走新建表，不能自动声称完成了加列。

<a name="verify-artifacts"></a>

## 核对证据、SQL 与检查结果

从回复中的绝对产物路径和 TUI `/outputs` 找到当前会话。默认位于 `<home>/outputs/default/<thread>/`，以下路径相对该目录：

| 文件 | 核对什么 |
| --- | --- |
| `metadata/*.json` | `kind`、`query`、`payload`、`recorded_at_ns`：表名带完整库前缀，实际列与请求匹配，Join/UDF 有服务证据 |
| `.semantic/<query-hash>.json` | 本会话原始问题的候选表缓存，指向对应原始证据；不是额外业务数据库 |
| `sql/create_<db.table>.sql` | 主 Agent 写出的目标 DDL；目标名、列与分区和用户确认一致。实际保存路径以回复为准 |
| `sql/insert_<db.table>.sql` | NL2SQL 完成 Hook 保存的 INSERT；目标须与有效 DDL 一致，来源只能使用本次选定的证据 |
| `alter_*.sql`、`modified_insert_*.sql` | 加列交付物；检查新增列顺序、原列保留及 INSERT 对应变化，实际子目录由任务的保存路径决定 |
| `.runtime/sql_checkers/<id>/report.json` | CREATE/INSERT 检查报告，也可直接使用工具返回的 `report_path` |

新建表重点确认 `task` 的 `metadata-recall` 和 `nl2sql` 调用都真实发生，NL2SQL 返回 `artifact_path`、`ddl_path` 且无 `error`，SQL checker 的 `status` 为 `PASS`、`passed` 为 `true`。`BLOCKED` / `ERROR` 和服务失败都不能当成通过。本例关闭执行阶段，所以静态通过不证明实际数仓执行或业务数值正确；也不应期待 NL2SQL CSV。

<a name="ir-and-feedback"></a>

## 按需启用 IR 与人工反馈

需要记录结构化任务口径时，在所选产品配置中将 `plugins.config.de-agent.data_task_ir.enabled` 改成 `true`；需要生成 SQL 前口径复核时，再启用 `enable_ir_caliber_review: true`。这些是现有可选能力，默认关闭。

de-agent 清单已经启用 HITL 策略，基本案例也可能在澄清问题或交付确认处暂停；在 TUI 回答当前问题后继续，不要把等待输入当成运行失败。业务开关、清单策略与恢复方式统一见 [示例：为 de-agent 的 SQL 任务加入人工复核](integrate/extensions/de-agent-hitl.md)，本例不重复整套参数。

<a name="logs-and-traces"></a>

## 查看日志与轨迹

后端诊断在本次 Home 的 `runtime/logs/backend.log`；轨迹在 `runtime/users/default/sessions/<thread>/traces/*.json`。用本轮会话 ID 和日志中的关联 ID 查找，文件名是原生根运行 ID，不是 SQL 文件名。

沿 `dataagent` 根执行检查 `task(metadata-recall)`、元数据工具、DDL 文件工具、`task(nl2sql)` 和检查器的先后关系；从工具结果定位证据和产物。加列案例应看到已有 SQL 的查询与文件修改，不强求新建表的 NL2SQL 委派。具体字段和检索方法见[查看日志并定位请求](logs.md)与[用执行轨迹对接评测框架](trace-evaluation.md)。

| 现象 | 处理 |
| --- | --- |
| 元数据预加载失败或来源 schema 缺失 | 检查语义服务连接、已登记真实表名及返回证据；超时不等于表不存在 |
| DDL 或 INSERT 被拒绝 | 读取具体规则诊断，确认目标表与来源选择，再修正；不靠重复写文件掩盖失败 |
| 模型尝试旧的 `wrapped_*` 工具名 | 按当前工具清单和上述原生 `task` / `nl2sql` 约定定位，不把旧名称当可用配置或成功调用 |
| 检查器要求 DataOps | 确认本例关闭了 `dataops.enabled` 及检查器对应阶段；不要宣称完成了未运行的生产校验 |
| 加列缺少原 INSERT | 补齐已登记的 `sql_process` 或让使用者提供原 SQL，不能凭表结构猜出完整计算逻辑 |

本页按当前实现及离线契约测试整理，没有完成真实模型、SemanticLayer 或 DataOps 联调。现有配置及 Hook 验证见 [test_plugin_configuration.py](../../../tests/test_plugin_configuration.py)、[test_de_agent_contracts.py](../../../tests/test_de_agent_contracts.py)，需要真实环境时使用已有[显式 live 用例](../../../tests/test_de_agent_live.py)。
