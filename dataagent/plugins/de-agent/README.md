# de-agent：数据工程插件

将旧 `de_agent` Suite 的新建表和加列流程迁入 DataAgent。依赖内置 `nl2sql` 插件，通过原生 `task` 调用编译图，元数据召回使用标准子 Agent。

## 目录

```text
de-agent/
├── .plugin.yaml          # 工具、Hook、子 Agent 与依赖声明
├── tools/                # 元数据查询和交付检查的工具入口
├── utils/                # 共享证据、召回缓存、SQL 检查与语义调用辅助逻辑
├── hooks/                # 工具调用与 NL2SQL 运行 Hook
├── subagents/            # metadata-recall 声明
├── prompts/              # 主/子 Agent 提示词
└── skills/               # 新建表与加列工作流
```

入口使用插件内的相对文件路径；`tools/` 的位置不决定工具作用域，作用域仍由清单的 `scope` 和子 Agent 的工具列表控制。

## 启用

在完整 Agent 配置里加入：

```yaml
models:
  primary:
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
semantic:
  base_url: $env{SEMANTIC_BASE_URL}
plugins:
  enabled:
  - de-agent
  config:
    de-agent:
      allowed_databases: []
      model: primary
```

无需另外启用 `nl2sql`，无需 `setup()`。宿主管理 semantic client 和模型；插件通过 `runtime.context` 访问。切换模型别名时，同时覆盖 `plugins.config.nl2sql.model` 和 `plugins.config.de-agent.model`。

## 执行过程

```mermaid
flowchart LR
  A[主 Agent] -->|原生 task 前置 Hook| P[按原始用户问题预加载 / 命中缓存]
  P -->|精简候选表| M[metadata-recall 子 Agent]
  P --> S[宿主 semantic client]
  M -->|schema / UDF / Join| S
  M --> E[本会话 metadata 原始证据]
  A --> D[write_file / edit_file 写 DDL]
  D --> C[after_tool 返回 DDL 诊断]
  A -->|原生 task 携带 source_table| N[NL2SQL 编译子图]
  E --> B[prepare_input 按所选来源表筛选 / 注入 DDL 与规则]
  D --> B
  B --> N
  N --> R[after_run 保存 INSERT 文件]
  R --> V[程序 SQL 检查与有界修复]
```

默认节点：`perceptor → generator → validator → reflector`，不包含 executor 和 selector，因此不要求安装 Hive 执行驱动。SQL 安全检查默认关闭；旧 Suite 的 DDL/DML 方言规则作为交付检查保留。

语义粗召回不注册为模型工具。`prepare_recall` 在调用 `task(metadata-recall)` 前读取根 Agent 的原始用户消息，
按当前会话及 query 缓存成功结果，并把候选表名、描述、留存期注入委派内容；失败时返回工具错误，不启动无证据的召回子 Agent。
主 Agent 不持有 schema/UDF/Join 检索工具；召回子 Agent 使用四个元数据工具和原生 `ls/read_file`。
预加载放在 task 边界，是为了在默认隔离模式下仍使用原始用户问题，而不是把主 Agent 改写的委派当作粗召回 query。

`before_run` 从当前会话读取已有证据；必须先召回来源 schema、写入有效 `create_*.sql`。
主 Agent 调用原生 `task(subagent_type="nl2sql")` 时，`description` 使用以下 JSON 字符串：

```json
{"question": "完整生成需求，含唯一目标 temp.ads_example_ds", "source_table": ["warehouse.events", "warehouse.users"]}
```

这是 de-agent 的 `prepare_input` 输入约定；原生 task 工具和独立 NL2SQL 插件保持原接口。
`source_table` 必填，只含本次选定的来源表。Hook 按它筛选 Schema、候选表及两端均在列表内的 Join，
再将纯文本 `question` 交给 NL2SQL。缺少任何所选表 Schema 时，返回具体表名要求补查，不回退到全部证据。
有多份 DDL 时，`question` 必须包含唯一目标的完整 `db.table`。
`after_run` 校验返回的是一条 INSERT、目标与 DDL 一致，再保存文件。生成失败不会伪装成成功或空 CSV。`before_tool` 拒绝通过 write_file 首次创建 insert_*.sql，
以原生错误 ToolMessage 提示调用 NL2SQL；已有 INSERT 允许后续修订。

NL2SQL 上下文包含三个字段：`schema_str`（本次所选表的完整 schema，同表取最后一次）、
`evidence`（所选来源表列表、目标 DDL 路径与全文、筛选后的候选表、UDF、Join）和 `sql_rules`（完整 SQL_RULES 及仅生成限制）。
原始用户需求仍由工作流 `question` 承载。业务证据去除完全重复的记录，并递归去掉 diagnostic/diagnostics/toolTrace/reasoningTrace；
新证据按记录内的 `recorded_at_ns` 排序，避免文件修改时间相同时顺序不确定；去重保留最后一次出现。
粗召回只保留候选表信息，不把候选表的完整列副本、SQL 示例及后端轨迹整体塞入模型。交付检查复用同一证据投影。
保留所选表的全部字段及本会话已召回 UDF；不额外推断字段或 UDF 的取舍。原始会话证据不受本次筛选影响。

文件位置（相对于本会话 outputs）：

- `metadata/*.json`：工具调用的查询参数、类型和原始服务结果，保留完整数据库前缀。
- `.semantic/<query-hash>.json`：当前会话中原始问题的精简召回缓存，指向完整原始证据。
- `sql/create_<db.table>.sql`：主 Agent 创建的 DDL。
- `sql/insert_<db.table>.sql`：NL2SQL Hook 保存的生成结果。
- 加列流程按 skill 交付 `alter_*.sql` 和 `modified_insert_*.sql`。

## 本版边界

- 迁移元数据召回、表名/存在性检查、已有 INSERT 查询、DDL 反馈、SQL 生成与保存、交付检查、加列和特征工程 Skills。
- 已支持可选 DataTaskIR 与原生 HITL 口径复核，相关业务开关默认关闭；任务仍通过原生 `task` 与插件工具执行，没有独立的新任务协议。未迁入旧版禁用的 golden-schema 实验入口。
- 加列保留旧方式：读取已有 SQL 后由主 Agent 最小修改，不调用新建表 NL2SQL 流程。
- 静态检查继承原 Suite 的 Hive/平台规范；`check_and_repair_sql` 负责程序检查和有界模型修复；DataOps 验证受配置开关控制。
- 元数据错误返回可恢复的原生工具错误；不能将超时等同于“表不存在”。

默认 NL2SQL 链只生成 SQL，不代表插件所有工具都不会执行 SQL。DataOps 工具与 checker 的 DataOps 阶段默认启用；只验证文件生成和静态检查时，在产品配置中设置 `plugins.config.de-agent.dataops.enabled: false`，并可显式设置 `sql_checkers.dataops_validation_enabled: false`。完整使用步骤见[de-agent 数据工程案例](../../../docs/zh/guides/de-agent-tutorial.md)。

## 验证

配置与 Hook 契约：`uv run pytest tests/test_plugin_configuration.py -q`。

真实 Agent 验收（真实 DeepSeek、真实语义后端，不使用 fake LLM）：

```sh
DATAAGENT_DE_AGENT_LIVE_ENV=/absolute/path/to/.env \
DATAAGENT_DE_AGENT_LIVE_URL=http://semantic-host:31333 \
uv run pytest tests/test_de_agent_live.py -q
```

该用例使用已存在的测试源表 `temp.tmp_dwd_adv_1688_intentions_crowd_ds`，只生成 SQL，不执行目标写入。

## 2026-11-24 main 同步

- !586、!656：词根简称本地命中；模型只接收词根语义列，完整 CSV 记录仍保留在工具结果中。
- !572、!598、!565、!655：增加命名任务入口、`check-feature-developed` skill 和 SQL 规则更新。
- !679：数据校验改为显式调用 `dataops_validate_data`。INSERT 交付物走临时表试算、确定性校验、常识检查、回源比对和有界自修正；仅提供目标表时走只读校验。修正写回本会话交付文件，并保留备份。自动交付后试算 hook 已取消注册。
- !677、!681：IR 模板升级到 1.2.0，增加关联键/统计主体、透传/序列与小时分区语义检查；用户明确拒绝的数据源在本会话后续检索中被过滤，schema 对照仍允许并附拒绝注记。口径复核通过原生 HITL policy 执行，不依赖旧 Flex auto resolver。
- !648、!649：metadata-recall 默认温度 0.4，使用独立模型副本；新增会话 outputs 内的 `rename_file`，拒绝路径越界及覆盖。

IR 与交付约束按任务类型配置：`plugins.config.de-agent.data_task_ir.semantic_check_policy` 为 `warn`（默认）或 `enforce`；`enable_ir_caliber_review: true` 开启生成 SQL 前的一次口径复核。`plugins.config.de-agent.delivery.require_sql_pair: true` 开启成对 SQL 交付检查；`task_wall_budget_seconds`、`max_model_calls` 非零时开启对应预算收口。预算使用会话输出目录的任务标记；交付检查最多补充一轮模型请求，不会无限阻止结束。这些强制交付选项默认关闭，命名、查重或解释类任务可保持关闭。

metadata-recall 的模型槽位和温度在 `subagents/metadata-recall.yaml` 的 `model`、`temperature` 中声明；普通子 Agent 也支持这两个可选字段。它们不改变根 Agent 或其他子 Agent 的模型。修改内置声明后，现有持久化 runtime 需要刷新扩展才能接入新资源。


## HITL 自动答复

默认启用 HITL 并使用人工回答。运行参数只在主 `config.yaml` 的顶层 `hitl` 中配置；评测自动回答示例：

```yaml
hitl:
  enabled: true
  hitl_auto_resolve: true
  hitl_task_index_path: /eval/tasks.json
  hitl_budget: 8
```

主配置中 `enabled: false` 可统一关闭 HITL，索引相对路径以主配置文件所在目录为基准。插件 `.plugin.yaml` 的 `hitl` 仅声明 `instructions`、`answer_service` 和 `policies`，不再接受上述四个运行参数。多个插件的策略共用一个回答服务；auto 模式必须且只能有一个插件声明服务。

`false` 对应 human，`true` 对应 auto；auto 覆盖 policy 和模型主动发起的所有 HITL，不使用策略白名单，也不回退等待人工。未填写预算时为 4 轮；预算包含程序化答复、模型答复和历史答案复用。预算耗尽后自动提供收敛答复，不代表业务确认；最终 IR 口径检视保留一次预算外机会。每个评测任务独立运行，预算与去重直接使用当前工作流状态中的回答历史。

`tasks.json` 顶层为数组，`query` 与 `golden_sql_path` 必需，`task_id`、`name` 可选。匹配规则保持 main_legacy：精确、包含及关键词匹配；同分保留先出现的任务。SQL 相对路径基于索引文件所在目录解析。无需配置单题 SQL 路径或服务入口，也不实现旧注释中已失效的目录扫描方式。

```json
[
  {
    "task_id": "0",
    "name": "用户事件统计",
    "query": "统计每个用户的事件次数",
    "golden_sql_path": "golden/q01.sql"
  }
]
```

自动答复规则和 Prompt 迁移自 `main_legacy@7b2abeff`，保留程序化优先、复合问题补答、模型兜底、假确认纠正和标识符防泄露。模型使用宿主的 primary 槽位及其网络超时。源表确认和拒绝台账写入当前会话输出目录，拒绝记录同时接入当前召回过滤。

索引路径配置缺失或不存在会在装配时失败；没有匹配项、无法生成答案或普通服务异常则自动返回旧版降级答复。取消和图控制流异常正常传播。自动结果与模式选择通过 checkpoint 任务记录，恢复时复用；handler 只接收答案，人工和自动共用同一恢复逻辑。`hitl_answers` 记录来源、答复方式和原因，作为私有状态不向模型暴露 golden 路径或 SQL。
