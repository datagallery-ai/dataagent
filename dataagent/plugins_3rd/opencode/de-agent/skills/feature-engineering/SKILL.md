---
name: feature-engineering
description: |
  从零开发数仓特征表。适用于根据用户需求创建新的特征表，并生成配套的 DDL（建表）与 INSERT（插入）SQL 的场景。
  不适用于：给已有表新增列（走 add-columns skill）、纯 SQL 语法规范（见 sql-rules skill）。
---

# 特征开发

根据用户的需求进行特征开发，按以下步骤执行；缺少知识、元数据或发现 SQL 问题时，返回对应步骤补查或修正。

按主提示词先调用 `get_task_context` 判断任务关系。有歧义时委派 `de-agent:task-router`，仍不确定时用 `AskUserQuestion` 确认。以 `start_task` 返回的 workspace 为准，已初始化的本轮任务不重复创建。

## 步骤 1：理解需求并制定计划

- 仔细阅读用户 query，识别目标粒度、时间窗口、产出表、源表线索、原始 SQL/样例 SQL 及用户硬约束；无法确定的内容列为不确定项，不自行补造口径。
- 输出任务摘要、已知硬约束和不确定项清单，作为后续查询与用户澄清的依据。
- 如已安装 readbook，查看其中的 SKILL.md，并按需读取剩余文档，了解背景知识、命名规范等信息；确认源表后，检查并阅读其中对应的取数口径。
- 使用 `TaskCreate` / `TaskUpdate` 制定并输出计划。

## 步骤 2：查询并确认元数据

- 首次召回前读取 `references/source_selection.md`。按主提示词执行任务内的 HITL 确认和证据收集。

- 使用 `Agent(subagent_type="de-agent:metadata-recall", description="<短标签>", prompt="<完整检索需求及 workspace 绝对路径>")` 查询相关的元数据、表等信息
- **数据探查**（写 SQL 前确认字段真实存在 / 取值分布 / 空值情况）：
  - 何时调、调用硬约束（`partition_filter` / `columns` / 占位符）、返回结果解读、工具签名，详见 `../dataops-probe/SKILL.md`。
  - 调用入口：`dataops_probe_table`，仅 SELECT LIMIT，失败自动跳过不抛错。
  - 与 Agent(subagent_type="de-agent:metadata-recall", description="<短标签>", prompt="<完整检索需求及 workspace 绝对路径>") 的分工：Agent(subagent_type="de-agent:metadata-recall", description="<短标签>", prompt="<完整检索需求及 workspace 绝对路径>") 回答"表/列是什么"，dataops_probe_table 回答"字段实际长什么样"。
- **数据源选表纪律**：源表判别与锁定的全部规则（近变体逐 token 裁决、被拒后口径词反向核对、列级证据优先于表描述、跨域/取用层级/业务词取值/产生机制/对照字典六问自检、检索计划表、主 SQL 源表覆盖核对与主源列点名、输出列零冗余、各条降级出口）**以 `references/source_selection.md` 中的纪律 0/7/13-18 为准**，此处不重复——选表前逐条对照执行，任何一条与交付义务冲突时按纪律 0（优先级总纲：交付义务 > 口径正确性 > 合规流程 > 效率偏好，任何纪律不得导致零交付）降级执行。
- 维度表选表经验：
  - 事实表中已存在所需要的列时，默认无需关联对应的维度表，除非用户明确要求。例如事实表中已提供应用三级分类时，默认无需使用应用信息维表。

## 步骤 3：编写口径冻结表（SQL 前置契约）

- 启用 DataTaskIR 时，召回后、生成或检查 SQL 前、收到人工答复后调用 `read_ir`。按 `next` 和最新 `operation_id` 委派 `de-agent:ir-extract` 或 `de-agent:ir-review`，每次返回后重读。按 `hitl_queue` 澄清，收到答复后写回 `pending_answers`。遇到 `blocked` 时停止，`fallback_without_ir` 时披露降级。按已启用的 HITL 门禁登记 `mark_hitl_ready(stage="caliber")`。

- 使用 `Read` 读取本 skill 目录下的 `references/calibration_tables.md`，根据查询到的相关内容编写口径冻结表；表格只描述字段角色和业务规则，不绑定具体物理表名或具体字段名；每个适用任务都必须填写，不适用时写明“不适用 + 原因”。
- 口径冻结表只服务你自己编写/校对 SQL，**不得**当作 DataTaskIR 的输入或已确认口径来源；禁止把冻结表内容写入 query 的「已确认口径」段落去覆盖 IR。DataTaskIR 仅由常规 IR 刷新路径（如 `Agent(subagent_type="de-agent:metadata-recall", description="<短标签>", prompt="<完整检索需求及 workspace 绝对路径>")` 等证据）生成与更新。

## 步骤 4：读取 SQL 规范并生成 DDL

- 编写或修改任何 DDL、DML SQL 之前，必须先读取 `sql-rules` skill 的 SKILL.md，按要求加载对应的 SQL 编写规范（DDL 读 `ddl_rules.md`，DML 读 `dml_rules.md`）。
- DDL 文件使用 `Write` 写入当前任务的 `workspace` 目录，禁止写入 skill 目录。

### DDL 文件 `create_<table_name>.sql`（Hive 方言）

路径: `<workspace>/create_<table_name>.sql`（每张目标表一个文件）；
内容：仅包含一条 Hive 方言的建表语句，必须包含：
- `CREATE EXTERNAL TABLE IF NOT EXISTS {db}.{table_name} (...)`
- 库名{db}。如果库名难以确定，默认使用 biads 作为库名。
- 字段类型必须使用以下白名单；除分区列外，禁止使用 DOUBLE、FLOAT、REAL、BOOLEAN、DATE、TIMESTAMP、VARCHAR、CHAR、ARRAY、MAP、STRUCT、NUMERIC 等未列出的类型：
   | 字段类型 | 使用范围 |
   | --- | --- |
   | STRING | 字符串型 |
   | TINYINT | 数值型 |
   | SMALLINT | 数值型 |
   | INT | 数值型 |
   | BIGINT | 数值型 |
   | DECIMAL | 小数型，必须显式声明精度与小数位，未指定时，默认使用38位精度和6位小数位，如 `DECIMAL(38,6)`，百分数同样默认使用38位精度和6位小数位 |
- `COMMENT` 字段注释（中文业务含义）
- `PARTITIONED BY (pt_* string COMMENT ...)`（分区列不在 column list 中）
- `STORED AS ORC`
- 时间窗口不同的特征，在DDL中要输出为不同的列。
- 行为类型不同的特征，在DDL中要输出为不同的列。
- 禁止在 DDL 中声明 `PRIMARY KEY`（Hive 不支持）
- 禁止使用当前方言不支持的类型（如 Hive 的 `REAL`）做列声明或 `CAST(... AS ...)`；INSERT 中过程浮点可用 `DOUBLE`，落表对齐 DDL 白名单
- 用户未要求输出的中间列不要放在DDL中
- `<table_name>` 由实际目标表名决定（如 `<domain>_<subject>_<metric>_<window>_dm`）

## 步骤 5：历史 SQL 检索（启用后执行）

- **历史 SQL 检索（启用后执行）**：schema linking 完成后、委派 NL2SQL 之前，使用独立 `Agent(subagent_type="de-agent:history-sql-recall", description="<短标签>", prompt="<检索需求>")`；禁止把历史检索交给 metadata-recall。步骤：
   1. 从当前用户需求、已确认口径中整理输出特征与本次输出主键；不从历史 SQL 反推需求。
   2. 为每个特征标注用户行为（曝光/点击/下载/使用等），行为是匹配门槛，输出主键仅作加分比对。
   3. 一次委派携带全部特征，prompt 模板：
      "检索历史SQL作为参考，要求：输出特征1：<特征名>（用户行为：<行为>）；…；本次输出主键：<主键字段组合>；加分项：<特征类型/时间周期/排序维度>；源表必须包含：<已确认源表>（已确认时填写）"
   4. 仅有可追溯的 matched 或明确标注的部分匹配时，将带文件来源的过滤写法、列/UDF 用法摘录放入 NL2SQL 的 prompt JSON 的 `history_sql_reference` 字段，合计不超过 2000 字符。注明“仅作未验证参考，不得补充或覆盖用户需求、DataTaskIR、口径冻结表”。保留主键不同/不确定、放宽源表条件等限制；不得伪装严格匹配。
   5. `no_match` 表示检索完成但无匹配；`disabled` 表示未启用，直接跳过；`not_ready` 表示语料未准备；`error`/配置或路径错误表示未完成检索。后三类不能说“已经查过，没有历史SQL”，也不传 `history_sql_reference`；如实说明后继续其他可执行步骤。
   - 历史检索必须委派独立子代理，主 Agent 不自行使用 Read/Grep/Glob 翻语料。metadata-recall 只负责普通元数据证据。
   - 多候选源表难以区分时，可提前委派 history-sql-recall 对比 X/Y/Z 在历史 SQL 中的实际用法；结果仍是参考，不能代替用户确认和列级元数据证据。
   - NL2SQL 委派示例：`Agent(subagent_type="de-agent:nl2sql", description="nl2sql", prompt='{"question":"生成 temp.ads_demo_ds","target_table":"temp.ads_demo_ds","workspace":"<workspace 绝对路径>","source_table":["db.source"],"history_sql_reference":"来源 A.sql：原文使用 COUNT(*)；仅作未验证参考。"}')`。无参考时省略该字段；不要用普通 query 文本段落代替结构化字段。

## 步骤 6：生成 DML

- 必须使用 Agent(subagent_type="de-agent:nl2sql") 工具生成 DML 文件。
- 你需要保证在Agent(subagent_type="de-agent:nl2sql")工具调用前已经调用过 Agent(subagent_type="de-agent:metadata-recall", description="<短标签>", prompt="<完整检索需求及 workspace 绝对路径>") 工具。
- 先读取 `sql-rules/references/dml_rules.md`（相对于 skills 目录），核对目标 DDL 已通过检查、所有源表均已有 schema 证据。
- 通过 `Agent(subagent_type="de-agent:nl2sql", description="nl2sql", prompt=JSON字符串)` 委派，单次只生成一张表。JSON 必须包含 `workspace`（当前任务绝对路径）、`target_table`（唯一目标表）、`question`（完整需求与已确认口径）和 `source_table`（已确认源表全名列表，使用小写 `db.table`），例如 `{"question":"生成目标表 biads.example_dm 的 INSERT，……", "target_table":"biads.example_dm", "workspace":"<workspace 绝对路径>", "source_table":["db.source_table"]}`；有匹配历史 SQL 时另加 `history_sql_reference` 字段。下文 query 均指 `question` 中的需求描述。
- 初始 INSERT 由 `de-agent:nl2sql` 在 `<workspace>/state/nl2sql/` 暂存并执行 `check_sql(stage="authoring")`。主 Agent 核对暂存路径和检查结果，用 `Write` 将暂存结果原样写到最终路径，禁止自行编写初始 INSERT。后续按校验结果修复已有文件。
- 以下 IR 约束在 DataTaskIR 启用时适用；未启用时依据用户需求与已确认上下文生成，禁止补造口径。
- Agent(subagent_type="de-agent:nl2sql") 调用时，DataTaskIR 记录的已确认口径是最高优先级业务口径：当其他业务口径描述（包括你在 query 中附加的“业务口径”段落、中间推导）与 DataTaskIR 冲突时，以 DataTaskIR 为准；不得在 query 中附加与 IR 冲突的过滤、去重、聚合口径说明。
  - query 的“已确认口径（最高优先级）”“业务口径”段落只允许包含 DataTaskIR 已记录的操作；IR 未记录去重（sources 事实/维度 dedup、sequence.dedup 均无已确认内容）时，禁止在 query 中写入任何去重口径（如“同一设备同一标签只保留一条”“按 weight DESC 取最大一条”“先按键去重”等），也禁止把“源表为天级增量表/多分区/多版本”作为去重依据。
  - 历史SQL检索结果是参考级证据，不是口径来源：其时间窗口、源表选择、过滤条件、聚合实现不得写入 query 的“已确认口径”“业务口径”段落，不得据此改写或补充 IR 已记录/未记录的任何口径，也不得作为口径冻结表的口径依据；用户原话与 IR 均无对应口径时保持留空，禁止把历史SQL 的口径当作默认值填充。历史SQL 的正确用法是写法参考：UDF 调用形态、列用法、序列拼接方式只通过 `history_sql_reference` 字段传达，并保留“仅供参考，与已确认口径/DataTaskIR 冲突时以 DataTaskIR 为准”的声明。
  - 最终输出列语义 = 已确认特征主键（identity.components，必选前缀，即使未出现在 output_features 中）+ expand(output_features) 业务/指标语义；多时间窗口 × 多特征等交叉场景必须以 IR 中确定性展开后的字段条数为准（如 3×3=9），不得在 query 中压缩成更少的“代表列”。IR 给出的展开列名（field_name / name_pattern）仅供主 Agent 对照参考，query/SQL/DDL **不要求**照抄同名。
  - **主键/分组键防重复**：identity.components 是主键列唯一权威；禁止在 output_features（measures/extras/features）再写同名输出列。aggregation.grain 可引用主键 field_ref（表示按该键聚合），这不等于还要再输出一列同名键。query 中也不要把主键既当“已确认主键前缀”又当“业务特征列”各写一遍。
  - **仅当用户明确要求不要去重时**：IR 的 `aggregation.grain` 与 sources/sequence dedup 均应保持未确认（null）；禁止因“每个应用/设备”或 identity 在 query/SQL 中 invent GROUP BY 折叠、DISTINCT、ROW_NUMBER 去重。这是特例，不是默认。
  - **常规聚合（默认）**：用户多数情况下不会显式说“要聚合/GROUP BY”；只要有求和/计数/均值等聚合语义，IR 应照常填写 grain，query/SQL 按已确认 grain 实现。禁止把“禁止去重时不填 grain”误用成漏填聚合粒度。
  - 若展开后各特征 aggregation.grain 不同，query/SQL 必须按列分别说明并实现各自聚合粒度；禁止用单一全局 GROUP BY 覆盖全部特征。

### INSERT 文件 `insert_<table_name>.sql`（Spark SQL 方言）

路径: `<workspace>/insert_<table_name>.sql`（每张目标表一个文件）；
内容：仅包含一条 Spark SQL 方言的插入语句，必须包含：
- `INSERT OVERWRITE {db}.{table_name} PARTITION ...`
- SELECT 中**不输出分区列**（分区值在 PARTITION 子句指定）
- 可包含子查询（UNION ALL 预聚合模式）
- 比率字段统一分母保护：`IF(分母!=0, 分子/分母, 0)`
- 禁止使用 `INSERT OR REPLACE`（SQLite 方言，Hive/Spark 不支持）、`INSERT INTO`（非幂等）
- `CAST` 目标类型必须是 Spark/Hive 支持且符合规范的类型；禁止 `CAST(... AS REAL)` 等跨方言类型
- 字段类型必须与对应DDL一一对齐

## 步骤 7：校验并修复 SQL

- DDL 和 INSERT 写完后至少委派一次 `Agent(subagent_type="de-agent:check-and-repair-sql", description="<短标签>", prompt="<原始需求及交付范围>")`。单对传 `ddl_path` 和 `dml_path`，有上下游依赖的多表同时省略这两个参数，提交完整链路。
- **SQL checker**：子代理用 `sql_candidate` 建立候选、执行确定性检查、按返回的 issues 做有界最小修复并复检，遵守 `sql_checkers` 的修复预算（默认最多 6 次）。恢复候选时传 `operation_id`。禁止用自然语言判断替代规则。
- **DataOps 校验（checker 内部阶段）**：`dataops.enabled` 和 `sql_checkers.dataops_validation_enabled` 同时开启时，静态检查通过后调用 `verify_candidate`。按依赖顺序在临时表上验证，每对先执行 DDL，失败时不提交 DML。
  - 失败时保留作业信息及原因，按诊断修复后重新检查。同一文件对的 DDL、DML 各最多提交 10 次，修改 SQL 不重置预算。达到上限时报告已用次数和下一步，禁止盲目重试。
  - 需要远端验证时，服务缺失、mock、跳过均不能算通过。关闭验证时披露 `DISABLED`。独立试算不能替代候选验证。
  - 未通过时不得发布候选补丁。只有 `sql_candidate(action="publish")` 返回 `status=PASS` 才继续。`ready`、`BLOCKED` 和 `ERROR` 均不能当作通过。
- **插件交付门禁**：逐对委派 `de-agent:quality-review` 核对业务口径，通过 `write_quality_review` 保存结论。按 warnings 集中修正后重新发布并增量复评，同一对 SQL 最多评审 2 轮。仍未通过时报告未决问题。
- 远端验证通过并发布后，同一对 SQL 已有 DataOps 通过记录。用户要求试算或门禁缺少通过记录时，单对使用 `trial_compute_table`，多表使用 `trial_compute_plan`。试算成功不代表完整数据校验通过。

## 步骤 8：最终交付

- 交付 DDL 文件 `create_<table_name>.sql`（Hive 方言）与 INSERT 文件 `insert_<table_name>.sql`（Spark SQL 方言）。
- 校验通过后向用户展示最终 SQL，并按当前 HITL 规则确认是否完成任务。未答复的口径单列为 `pending_confirmations`。

在最后一个 step 中，必须：
1. 输出每个文件的完整路径
2. 简要总结交付内容（含审查报告摘要）
3. 不要在最终输出中重复展示任何中间版本的 SQL
4. 输出在整个特征任务开发过程中，你遇到的不确定的点，以及你做出了什么行动。要求分点说明，方便用户复核和纠正。
5. **最后一句必须提示用户可以执行数据校验**（数据质量校验不会自动跑，见下）。原样加上这一句：
   `如需校验数据质量，请输入"执行数据校验"。`

> **为什么要有第 5 条**：数据正确性校验（空值率 / 主键重复率 / 常识 / 回源比对）
> **不再在交付后自动执行** —— 试算要连 DataOps 跑一遍（可能几分钟），自动跑会把
> 每一轮交付都拖住。用户输入「执行数据校验」后，你调用 `dataops_validate_data`
> 工具走同一条试算 + 校验 + 自修正链路（详见 `dataops-validate-data` skill）。

## 其他说明

### SQL 规范

- **字符串类型空值判断 → `bicoredata.IsEmpty(field)`**（保留侧 `!bicoredata.IsEmpty(field)`）：仅针对字符串存储；禁止对 STRING 用 `IS NULL` / `IS NOT NULL` / `= ''` / `<> ''` 替代。**语义非字符串但按字符串存储**（时间/次数/金额等存 STRING）仍必须用 `bicoredata.IsEmpty`；**非字符串类型存储**（元数据为数值/时间戳等）不适用 `bicoredata.IsEmpty`，按该类型判空。
- **禁止方言不支持的类型**：DDL 列类型与 `CAST` 目标类型必须属于 Hive/Spark 白名单；禁止 `REAL`/`NUMERIC`/`TEXT` 等跨方言类型（过程浮点用 `DOUBLE`，落表用 `DECIMAL`）。
- **比较条件须符合列类型和业务语义**：STRING 列按数值语义比较时先转换为数值类型，并明确空值和非法值的处理方式（细则见 `sql-rules/references/dml_rules.md`）。
- **小数连算禁止中间 CAST 截断**：先算完整表达式再对最终值 CAST；禁止 `A * CAST(B/C AS DECIMAL(...))` 这类对中间结果提前 CAST，应写 `CAST(A * B / C AS DECIMAL(...))`（细则见 `dml_rules.md`）。

### 分表写入（Split-Table）规则

当出现以下任一情况时，可以将特征拆分到多张目标表，每张表各自配套独立的 DDL + INSERT 文件：
- 不同特征组的主键完全不同时，可以分到不同的目标表中
- 单表字段数过多（不超过80列时请勿拆分）
- 分表时，需说明不同表之间的区别。

以下情况应合并到同一张表：
- 特征维度不同但主键相同时，强制合到一张表
- 多个维度特征被同一业务场景同时使用时，强制合到一张表。
