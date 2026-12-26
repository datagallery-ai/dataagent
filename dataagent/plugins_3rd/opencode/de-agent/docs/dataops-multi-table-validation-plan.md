# 多表链式交付的 DataOps 试算校验 —— 设计文档

> 状态：已实现（CodeAgent 插件 `de-agent`）
> 涉及模块：`servers/common/validation/*`、`servers/checks_server.py`、`servers/dataops_server.py`、`hooks/validation.py`

---

## 1. 背景与问题

一次数据开发任务里，用户会分多轮要求生成多个 SQL。典型形态是**链式依赖**：

```
SQL1  CREATE TABLE a
      INSERT OVERWRITE ... SELECT ... FROM b

SQL2  CREATE TABLE c
      INSERT OVERWRITE ... SELECT ... FROM d

SQL3  CREATE TABLE e
      INSERT OVERWRITE ... SELECT ... FROM f
```

SQL2 与 SQL3 都依赖 SQL1 的产出，但 SQL1 的表在生产环境**还不存在**。

原实现只支持"逐对校验"：agent 传一对 `ddl_path` / `dml_path`，各自独立提交到 DataOps。这会导致：

| 失败模式 | 现象 |
|---|---|
| 跨环境查询 | `Cross-environment query is not allowed ... table(s) biads.ads_x do not exist in production environment` |
| 临时表被提前删除 | 下游 `TableNotFoundException: adhoctemp.tmp_...` |
| 下游读到空表 | 上游只建表没灌数，质量检查因"无数据"而失败 |

核心矛盾：**上游表的生命周期（单轮内）与校验结果的缓存生命周期（跨轮）不一致**。

---

## 2. 设计目标

| 目标 | 说明 |
|---|---|
| G1 自动发现 | agent 无需手工编排，工具自动发现并配对 `create_*.sql` 与 `insert_*.sql` |
| G2 依赖感知 | 从 SQL 文本的 AST 推导单元间依赖，拓扑排序执行 |
| G3 源表重写 | 下游读上游时，读的是本轮的临时表，不是生产表 |
| G4 生命周期一致 | 临时表的存活期覆盖其全部消费者 |
| G5 跨轮可追溯 | 跨轮记录每个单元的校验状态，能识别"上游变了导致下游失效" |
| G6 失败闭合 | 安全相关的检查不通过时必须中止，不得降级放行 |
| G7 零开销提醒 | agent 不知道自己该校验时，钩子负责提醒 |

非目标：不改变 DataOps 的试算语义；不替代交付后的数据质量治理。

---

## 3. 与 deepagent 版（语法校验链）的差异

本插件是从 deepagent 的多表链式**语法校验**迁移而来的。两者的关键差异决定了实现不同：

| 维度 | deepagent 版 | 本插件 |
|---|---|---|
| DataOps 用途 | 语法校验，分区取 `today + 365`，永远无数据 | 数据试算，分区取 `partition_offset_days`（默认 7）天前，**有数据**并跑质量检查 |
| 上游执行模式 | `full` / `schema_only` 二选一 | **一律 `full`**（DDL + DML） |
| 跨轮缓存复用 | 复用校验通过的 SQL 摘要 | **不复用**，每轮都执行全部完整单元 |
| 入口 | `check_and_repair_sql()` 无参自动升级 | `check_sql_plan()` + `trial_compute_plan()` 两个显式工具 |

**为什么不再区分 `schema_only`**：语法校验不依赖数据，上游跑不跑 DML 不影响下游的语法结果，所以能省则省。试算则要跑质量检查——上游不灌数，下游读到空表，质量检查会因"无数据"失败，失败原因与 SQL 本身无关。因此链式模式下每个完整单元都执行 `full`。

**为什么不做跨轮 verdict 复用**：复用的前提是"上一轮建的临时表还在"。试算的临时表在轮末按逆拓扑序清理，跨轮复用会让上游不提交、不建表，下游直接读不到表——这正是 deepagent 版修复过的缺陷（缓存复用导致临时表未创建）。本插件从源头上不实现复用，`Ledger` 只用于提醒钩子与报告，不参与执行决策。

---

## 4. 总体架构

```
   PostToolUse(Write|Edit)   ┌──────────────────────────────────────┐
   （写完 SQL 文件后）        │  hooks/validation.py:remind_plan      │  ← G7
                             │  读文件，列出待校验单元               │
                             └──────────────┬───────────────────────┘
                                            │ 提示 agent 调用
                                            ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │  servers/checks_server.py:check_sql_plan()                         │
   │    静态规则逐单元检查（拓扑序）                                    │
   │  servers/dataops_server.py:trial_compute_plan()                    │
   │    逐单元 DDL+DML 试算（拓扑序），轮末逆序清理                      │
   └───────────────────────────────┬────────────────────────────────────┘
                                   │
   ┌───────────────────────────────▼────────────────────────────────────┐
   │  servers/common/validation/                                        │
   │                                                                    │
   │   ① plan.py      build_plan()                                      │
   │      discover_units        配对 create/insert → Unit               │
   │      derive_edges          AST 推导依赖                            │
   │      topological_order     确定性拓扑序 + 环检测                   │
   │      find_duplicate_targets 目标表最后一段冲突检测                 │
   │                                                                    │
   │   ② rewrite.py   rewrite_source_references()                       │
   │      源表重写 + 分区谓词对齐 + 重写完整性检查                       │
   │                                                                    │
   │   ③ runner.py    run_plan()                                        │
   │      替换映射、逐单元执行、失败后 NOT_EXECUTED、逆序清理            │
   │                                                                    │
   │   ④ state.py     Ledger / UnitLedger                               │
   │      跨轮记账（提醒钩子与报告使用）                                │
   │                                                                    │
   │   ⑤ schema_ir.py ddl_to_schema_ir() / session_ddl_schemas()        │
   │      本会话 DDL → 元数据 IR（NL2SQL schema 回退）                  │
   └────────────────────────────────────────────────────────────────────┘
```

### 模块职责

| 模块 | 职责 |
|---|---|
| `servers/common/validation/plan.py` | 单元发现、依赖推导、拓扑排序、冲突检测、manifest 合并 |
| `servers/common/validation/rewrite.py` | 源表重写、分区谓词对齐、重写完整性检查 |
| `servers/common/validation/runner.py` | 计划执行：替换映射、逐单元重写、状态汇总、逆序清理 |
| `servers/common/validation/state.py` | 跨轮 ledger：校验状态、脏状态传播 |
| `servers/common/validation/schema_ir.py` | DDL → schema IR；扫描工作区 DDL 供 NL2SQL 回退 |
| `servers/checks_server.py` | `check_sql_plan()`：静态规则链式检查 |
| `servers/dataops_server.py` | `trial_compute_plan()`：DataOps 链式试算与清理 |

---

## 5. 核心设计决策

### 5.1 临时表命名：单一真相源

命名规则：

```
adhoctemp.tmp_{sanitized_user}_{YYYYMMDD}_{last_segment(table)}[_{suffix}]
```

长度上限 100 字符。

**决策**：复用 `servers/common/dataops/rewrite.py:temp_table_name()`，plan 侧与提交侧从**同一个函数**取名。

**原因**：两侧各算一次，一旦不一致，下游读不到上游的表。安全闸门 `is_adhoctemp_temp_table`（正则 `^adhoctemp\.tmp_[A-Za-z0-9_]+$`）保证清理时不会误删非临时表。

### 5.2 依赖推导：AST 而非文件名或顺序

```python
def derive_edges(units) -> dict[str, tuple[str, ...]]:
    by_target = {last_segment(unit.target_table): unit_id for unit_id, unit in units.items()}
    for unit_id, unit in units.items():
        references = source_references(unit.dml_sql or "")  # ← AST 提取读表
        upstream = tuple(
            sorted(
                {
                    by_target[name]
                    for name in references
                    if name in by_target and by_target[name] != unit_id
                }
            )
        )
```

**决策**：依赖由**源表引用**推导，与文件命名、产出顺序无关。

**原因**：实测中 SQL2 与 SQL3 依赖的是同一个上游（SQL1），而不是彼此。按文件名或时间顺序推导会得出错误依赖。

**关键实现细节**：`source_references` 必须排除写入目标。`INSERT OVERWRITE t` 的 `t` 是写表，不是读表。SQLGlot 的 `exp.Table` 遍历会把两者都算进去，需显式收集 `exp.Insert` 的目标并排除。

### 5.3 单元 ID：完整表名归一化

```python
def _unit_id(target: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", target.lower())
```

**原因**：早期用 `last_segment` 做 ID，导致 `biads.ads_x` 与 `other.ads_x` 互相覆盖 —— 而临时表名只保留最后一段，这两张表确实会冲突。发现阶段必须用完整名区分，冲突检测阶段再按最后一段告警（`find_duplicate_targets`），并在 `build_plan` 中直接 `PlanError`，不允许带着冲突去执行。

### 5.4 执行模式：一律 `full`

```python
for unit_id in order:
    unit = plan.unit(unit_id)
    unit.upstream = edges.get(unit_id, ())
    unit.mode = MODE_FULL
```

**决策**：每个完整单元都执行 DDL + DML。

**原因**：试算读取的分区**有数据**，质量检查是交付门槛的一部分。上游若只建表不灌数，下游质量检查会因为"无数据"失败，失败原因与 SQL 本身无关，会误导修复方向。

### 5.5 源表重写：确定性 AST 切片

```python
def rewrite_source_references(sql, *, replacements) -> tuple[str, list[Rewrite]]:
```

**实现要点**：SQLGlot 的位置信息挂在 `exp.Identifier` 上，不在 `exp.Table` 上：

```python
def _table_span(table) -> tuple[int, int]:
    return int(table.parts[0].meta["start"]), int(table.parts[-1].meta["end"]) + 1
```

**原因**：早期用 `exp.Table.meta` 拿位置，得到 `None`；改用 Identifier 后位置可用，但**必须用闭区间**（`end` 是最后一个字符的下标），开区间会丢掉表名最后一个字符。

重写保留原始格式，只替换标识符片段，不重新序列化整条 SQL。

### 5.6 分区日期：单次求值

```python
partition_date = default_partition_date(config.dataops_partition_offset_days)
```

**决策**：`trial_compute_plan` 只计算一次分区日期，并向下传给每个单元。

**原因**：若每个单元各自再算一次，跨过午夜时两侧会得到不同日期 → 临时表名不同 → 下游读不到表。同时下游 `WHERE` 里的分区过滤必须在源表重写**之前**与校验分区日期比对，否则表名已被替换，无法再判断。

**调度宏**：`$date` / `${date}` 视为与校验分区同一天，不算分区不一致；硬编码成其他日期则报不一致。

### 5.7 失败闭合：重写完整性检查

```python
def check_rewrite_complete(sql, *, forbidden_sources) -> list[str]:
    """Verify that every planned source was rewritten away."""
```

**决策**：只校验 `forbidden_sources` 是否全部消失；**不**校验 DDL 自己的目标表。

**原因**：DDL 的 CREATE 目标由提交侧改写到 `adhoctemp` 命名空间，这是提交侧的职责，混在这里会误报。

**安全含义**：若某个源表没被重写，下游会去读**生产表**，而上游的临时表又不会被清理 —— 两头都错。因此这项检查必须失败闭合：`rewrite_unit_sql` 返回 `problems` 时该单元直接 `BLOCKED`。

---

## 6. 临时表生命周期（核心难点）

这是本设计中最容易出错的部分，也是多轮失败的主要来源。

### 6.1 清理层次

| 层 | 位置 | 清理时机 |
|---|---|---|
| L1 轮次收尾 | `trial_compute_plan` 末尾 | 整轮结束后，按**逆拓扑序** |
| L2 提交包装器 | `dataops/validate.py:run_trial_validation(cleanup=...)` | 由调用方决定 |

**L2 是最隐蔽的一层**：它默认在 DML 提交成功后立即删临时表，完全不知道"这个 DML 的目标表是下游要读的"。

### 6.2 修复：链式模式显式保留

```python
result = run_trial_validation(..., cleanup=False)
```

链式模式下每一轮提交都带 `cleanup=False`，L2 不删；交给 L1 在整轮结束后按逆拓扑序统一清理：

```python
for table in scratch_tables_to_clean(plan, ...):  # reversed(plan.order)
    if is_adhoctemp_temp_table(table):
        client.query(rewrite.drop_sql(table))
```

下游表先删，上游表后删 —— 消费者绝不会在自己的源表消失后才开始读。

### 6.3 为什么不做跨轮缓存复用

deepagent 版按 SQL 摘要跨轮缓存校验结果，随后发现：**缓存说"这个 SQL 的语法是对的"，但那一轮创建的临时表已经被清理了**。被复用的单元 → 不提交 → 不建表 → 下游读不到。

本插件的修复不是"把复用粒度降到单元"，而是**直接取消执行层的复用**：

- `trial_compute_plan` 每轮对每个完整单元都调用 `_run_unit`；
- `Ledger` 只在轮末 `_record_ledger` 写入，供提醒钩子判断"未校验 / 被修改 / 上游变更"，不参与执行决策；
- 预算（`dataops_budget.json`）仍按 SQL 内容记账，用于限制重复提交次数，而不是跳过提交。

**行为对比**：

```
deepagent 修复前  第 2 轮: CREATE-down, INSERT-FAIL   ← 上游被复用没建表 → TableNotFound
deepagent 修复后  第 2 轮: CREATE-up（重新物化）
本插件            第 2 轮: CREATE-up, INSERT-up, CREATE-down, INSERT-down（全量执行）
```

代价是每轮多花几次提交；收益是不存在"临时表没建"这类路径。

---

## 7. 入口契约

### 7.1 工具签名

```python
# servers/checks_server.py
def check_sql_plan(
    stage: str = "authoring",
    disabled_rules: list[str] | None = None,
    unit_ids: list[str] | None = None,
) -> dict: ...


# servers/dataops_server.py
def trial_compute_plan(
    unit_ids: list[str] | None = None,
    partition_date: str = "",
) -> dict: ...
```

`unit_ids` 只保留指定单元及其传递依赖。单对校验继续用 `check_sql` / `trial_compute_table`。

### 7.2 结果结构

```json
{
  "ok": true,
  "status": "PASS | BLOCKED | NOT_EXECUTED",
  "passed": true,
  "order": ["biads_ads_up", "biads_ads_down"],
  "units": [
    {
      "id": "biads_ads_up",
      "target_table": "biads.ads_up",
      "upstream": [],
      "mode": "full",
      "status": "PASS | BLOCKED | NOT_EXECUTED",
      "note": "DML 未执行（上游失败）"
    }
  ]
}
```

试算额外返回 `partition_date`、`temp_schema`、`mock`、`summary`。

### 7.3 状态语义

| 状态 | 含义 |
|---|---|
| `PASS` | 该单元执行并通过 |
| `BLOCKED` | 该单元执行但失败（静态规则 / DataOps / 质量检查） |
| `NOT_EXECUTED` | 未执行：缺配对的一半，或上游失败 |

`passed` 只有全部单元 `PASS` 时才为真。

---

## 8. 跨轮记账（Ledger）

### 8.1 数据结构

文件位置：`<workspace>/state/sql_validation_ledger.json`（原子写入）

```python
@dataclass
class UnitLedger:
    id: str
    target_table: str
    ddl: str
    dml: str
    digest: dict[str, str]  # 当前 SQL 摘要
    last_validated_turn: int
    last_validated_digest: dict[str, str]  # 上次通过时的摘要
    status: str
    mode: str
    upstream: list[str]
```

### 8.2 脏状态传播

```python
def upstream_changed(self, unit_id: str) -> bool:
    for upstream_id in entry.upstream:
        upstream = self.units.get(upstream_id)
        validated = upstream.last_validated_digest
        if upstream.digest.get("ddl") != validated.get("ddl"):
            return True
        if upstream.digest.get("dml") != validated.get("dml"):
            return True
    return False
```

**决策**：DDL 或 DML 任一变更都使下游失效（因为本插件一律 `full`，上游 DML 决定临时表的真实列名）。

**用途**：只驱动 `hooks/validation.py:remind_plan` 的提醒与报告，不决定是否执行。

---

## 9. Agent 协作

### 9.1 校验提醒钩子

```python
# hooks/validation.py
def remind_plan(payload):
    """Tell the agent which delivery units still need checking."""
```

注册于 `hooks/hooks.json` 的 `PostToolUse`（`Write|Edit`）。

**决策**：钩子**只读文件**，不触发 DataOps。

**原因**：钩子每次写完 SQL 文件都跑，必须足够便宜。它只处理 `create_*.sql` / `insert_*.sql`；`build_plan` 后完整单元少于 2 个则不提；检查三种情况：未校验过、校验后被修改、上游变更导致失效。结果按签名去重写入 `state/validation_reminder.json`，并作为 `additional_context` 提示调用 `check_sql_plan()` / `trial_compute_plan()`。

**为什么需要它**：多轮对话里 SQL 是逐个生成的，agent 无法自己推断"现在该校验了"。没有这个钩子，agent 要么过早校验（上游还没生成），要么一直不校验。

### 9.2 NL2SQL 的 schema 回退

```python
# hooks/history_sql.py
def prepare_nl2sql(...):
    # source_table 是 list 且没有 session_ddl_schema 时，扫描工作区 DDL 注入
```

配合 `schema_ir.py` 的 `session_ddl_schemas()` / `ddl_to_schema_ir()`。

**原因**：本会话创建的表在元数据服务里还不存在，DDL 文件是它列信息的唯一来源。没有这个回退，下游生成 SQL 时拿不到上游表的 schema。回退只在元数据缺失时使用，且 IR 不含分区列。

### 9.3 Stop 门禁一致性

`trial_compute_plan` 的预算按**原始** DDL/DML 内容记账（`identity(unit.ddl_sql, unit.dml_sql)`），与 Stop hook `delivery_gate` 读取的 `dataops_budget.json` 一致。若改用重写后的 SQL 记账，门禁会找不到对应记录而误判未试算。

---

## 10. 安全考量

| 面向 | 措施 |
|---|---|
| 凭据泄漏 | 报告只存 `error_type` 与摘要，不存异常消息/traceback |
| 跨环境访问 | 源表重写 + `check_rewrite_complete` 失败闭合，杜绝读生产表 |
| 资源泄漏 | 轮次收尾按逆拓扑序清理全部临时表；`is_adhoctemp_temp_table` 兜底 |
| 失败降级 | 任何安全检查失败 → `BLOCKED`，绝不"部分通过" |
| 路径越界 | `write_check_report` 拒绝工作区之外的路径 |

---

## 11. 已知限制

1. **临时表名只保留最后一段**。`biads.ads_x` 与 `other.ads_x` 会冲突。发现阶段用完整名区分，`build_plan` 遇到冲突直接 `PlanError` 并提示用户消除重名。
2. **临时表名含日期**。跨天重跑时旧名字不再匹配，需要重新跑完整链路。
3. **DDL 与 INSERT 必须用相同的目标表写法配对**。发现以完整目标表为键；`biads.ads_x` 的 DDL 与 `ads_x` 的 INSERT 不会配对，会各自报"缺一半"。
4. **数据正确性只做试算级质量检查**。空值率、单一值比率等更完整的治理是交付后的独立环节。
5. **链路长度**未做硬性上限。环会被 `topological_order` 的 `PlanError` 捕获，但超长链路的执行时间没有专门约束。

---

## 12. 验证

### 12.1 测试

`tests/test_validation_plan.py`（unittest）覆盖：

| 测试类 | 覆盖内容 |
|---|---|
| `PlanDiscoveryTest` | 配对、依赖推导、环检测、缺半、显式单元闭包、最后一段冲突、manifest 冲突、full 模式 |
| `RewriteTest` | AST span 保留全名、双字母结尾、`$date` 不误报、硬编码日期误报、未改写 fail-closed、临时表命名与 DataOpsClient 一致 |
| `RunnerTest` | 执行顺序、失败后 `NOT_EXECUTED`、每轮全执行、逆序清理、安全闸门 |
| `SchemaIrTest` | DDL → schema IR、分区列排除、坏 SQL、按最后段匹配工作区 DDL |
| `CheckSqlPlanToolTest` | 逐单元静态检查、缺半不执行、delivery 登记 |
| `TrialComputePlanToolTest` | 执行顺序、`cleanup=False`、统一 `partition_date`、预算 identity、mock 模式 |
| `ReminderHookTest` | 去重提醒、单对不提醒 |

运行：

```bash
.venv/Scripts/python.exe -m unittest tests.test_validation_plan -v
```

### 12.2 缺陷锚点

| 缺陷 | 表现 |
|---|---|
| AST span 少最后一个字符 | 表名被截断 |
| `$date` 被误判分区不一致 | 合法过滤被判错 |
| 两侧各算一次分区日期 | 跨午夜时表名不一致 |
| 单元提交完就删表 | 下游读不到表 |
| 上游被缓存复用 | 上游临时表根本没建 |
| 目标表最后一段冲突 | 两个单元共用一张临时表、互相覆盖 |

---

## 13. 运维指引

### 13.1 正常使用

agent 在 SQL 生成完成后调用 `check_sql_plan()` 与 `trial_compute_plan()`（**不传路径**，由工作区自动发现）。工具自动发现单元、推导依赖、按拓扑序执行、清理。

### 13.2 排查

| 现象 | 检查点 |
|---|---|
| `Cross-environment query is not allowed` | 源表是否被重写；返回的 `units[].rewrites` |
| `TableNotFoundException: adhoctemp.tmp_*` | 上游单元是否 `PASS`；`cleanup` 是否被误设为 `True` |
| 下游质量检查因"无数据"失败 | 上游是否真的执行了 DML（`mode` 应为 `full`） |
| 期望链式却只校验了一对 | 是否误用了 `check_sql` / `trial_compute_table` |
| 目标表名冲突 | `build_plan` 的 `PlanError` 提示 |

### 13.3 状态文件

| 路径 | 内容 |
|---|---|
| `state/sql_validation_ledger.json` | 跨轮记账 |
| `state/dataops_budget.json` | 按 SQL 摘要的 DataOps 尝试预算 |
| `state/validation_reminder.json` | 提醒钩子的去重签名 |
| `reports/{digest}.json` | 单次校验的完整报告 |
