# 多表链式交付的 DataOps 语法校验 —— 设计文档

> 状态：已实现并合入 `main1130`
> 相关提交：`53b63ca7` `a9d78704` `fb326631` `46fadf9f` `5bfa8583` `9eff2581`
> 涉及模块：`dataagent/plugins/de-agent/utils/sql_*.py`、`tools/sql_checkers.py`、`hooks/{nl2sql,delivery}.py`

---

## 1. 背景与问题

一次数据开发任务里，用户会分多轮要求生成多个 SQL。典型形态是**链式依赖**：

```
SQL1  CREATE TABLE biads.ads_agalg_feature_udid_oper_tag_weight_top10_dm
      INSERT OVERWRITE ... SELECT ... FROM dwd.src

SQL2  CREATE TABLE biads.ads_agalg_feature_udid_oper_tag_weight_stat_top10_dm
      INSERT OVERWRITE ... SELECT ... FROM biads.ads_agalg_feature_udid_oper_tag_weight_top10_dm

SQL3  CREATE TABLE biads.ads_agalg_feature_udid_oper_tag_weight_top10_cov_dm
      INSERT OVERWRITE ... SELECT ... FROM biads.ads_agalg_feature_udid_oper_tag_weight_top10_dm
```

SQL2 与 SQL3 都依赖 SQL1 的产出，但 SQL1 的表在生产环境**还不存在**。

原实现只支持"逐对校验"：agent 传一对 `ddl_path` / `dml_path`，各自独立提交到 DataOps。这会导致：

| 失败模式 | 现象 |
|---|---|
| 跨环境查询 | `Cross-environment query is not allowed ... table(s) biads.ads_x do not exist in production environment` |
| 临时表被提前删除 | 下游 `TableNotFoundException: adhoctemp.tmp_...` |
| 缓存复用导致表未创建 | 下游读不到上游临时表 |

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

非目标：不改变 DataOps 的语法语义；不校验数据正确性（数据质量是交付后的独立环节）。

---

## 3. 总体架构

```
                          ┌─────────────────────────────────────┐
   after_model            │  hooks/delivery.py:remind_validation  │  ← G7
   （每轮模型输出后）      │  读文件，列出待校验单元               │
                          └──────────────┬──────────────────────┘
                                         │ 提示 agent 调用
                                         ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │  tools/sql_checkers.py:check_and_repair_sql()                    │
   │  无参调用 = 全工作区链式校验；有参 = 单对（自动升级，见 6.3）    │
   └───────────────────────────────┬──────────────────────────────────┘
                                   │
   ┌───────────────────────────────▼──────────────────────────────────┐
   │  utils/sql_checkers.py:SQLCheckerPipeline.run_plan()             │
   │                                                                   │
   │   ① build_plan()          utils/sql_validation_plan.py           │
   │      discover_units       配对 create/insert → Unit              │
   │      derive_edges         AST 推导依赖                            │
   │      topological_order    确定性拓扑序 + 环检测                   │
   │      decide_upstream_mode  full / schema_only                    │
   │                                                                   │
   │   ② 逐单元执行（拓扑序）                                         │
   │      rewrite_unit_sql     utils/sql_validation_rewrite.py        │
   │        源表重写 + 分区对齐                                        │
   │      _validate_dataops     utils/dataops_validate_tool.py        │
   │        静态规则 → DataOps 提交                                  │
   │                                                                   │
   │   ③ 轮次收尾                                                    │
   │      逆拓扑序清理全部临时表                                       │
   │                                                                   │
   │   ④ 跨轮记账                                                    │
   │      utils/sql_validation_state.py  Ledger / UnitLedger          │
   └──────────────────────────────────────────────────────────────────┘
```

### 模块职责

| 模块 | 行数 | 职责 |
|---|---|---|
| `utils/sql_temp_names.py` | 76 | 临时表命名的**唯一真相源**（无外部依赖） |
| `utils/sql_validation_plan.py` | 535 | 单元发现、依赖推导、拓扑排序、执行模式决策 |
| `utils/sql_validation_rewrite.py` | 272 | 源表重写、分区谓词对齐、重写完整性检查 |
| `utils/sql_validation_plan_runner.py` | 203 | 计划执行辅助：替换映射、逆序清理 |
| `utils/sql_validation_state.py` | 160 | 跨轮 ledger：校验状态、脏状态传播 |
| `utils/sql_checkers.py` | 987 | 流水线编排：规则检查、修复预算、DataOps 提交 |
| `utils/dataops_validate_tool.py` | 3171 | DataOps 提交与临时表清理的实际执行者 |

---

## 4. 核心设计决策

### 4.1 临时表命名：单一真相源

命名规则：

```
adhoctemp.tmp_{sanitized_user}_{YYYYMMDD}_{last_segment(table)}[_{suffix}]
```

长度上限 100 字符。

**决策**：命名逻辑抽到 `utils/sql_temp_names.py`，不依赖 `langchain_core`。

**原因**：早期实现让 plan 侧惰性导入 `dataops_validate_tool._get_temp_table_name`，那条链路会拉起 `dataagent → langchain_core`，把一个纯字符串工具拖成重依赖。两侧必须从**同一个函数**取名，否则 plan 侧算出的名字与提交侧算出的不一致，下游读不到表。

### 4.2 依赖推导：AST 而非文件名或顺序

```python
def derive_edges(units) -> dict[str, tuple[str, ...]]:
    by_target = {last_segment(unit.target_table): unit_id for ...}
    for unit_id, unit in units.items():
        references = source_references(unit.dml_sql or "")   # ← AST 提取读表
        upstream = tuple(sorted({
            by_target[name] for name in references
            if name in by_target and by_target[name] != unit_id
        }))
```

**决策**：依赖由**源表引用**推导，与文件命名、产出顺序无关。

**原因**：实测中 SQL2 与 SQL3 依赖的是同一个上游（SQL1），而不是彼此。按文件名或时间顺序推导会得出错误依赖。

**关键实现细节**：`source_references` 必须排除写入目标。`INSERT OVERWRITE t` 的 `t` 是写表，不是读表。SQLGlot 的 `exp.Table` 遍历会把两者都算进去，需显式收集 `exp.Insert` 的目标并排除。

### 4.3 单元 ID：完整表名归一化

```python
def _unit_id(target: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", target.lower())
```

**原因**：早期用 `last_segment` 做 ID，导致 `biads.ads_x` 与 `other.ads_x` 互相覆盖 —— 而临时表名只保留最后一段，这两张表确实会冲突。发现阶段必须用完整名区分，冲突检测阶段再按最后一段告警（`find_duplicate_targets`）。

### 4.4 执行模式：`full` vs `schema_only`

```python
def decide_upstream_mode(units, edges) -> None:
    for unit_id, unit in units.items():
        consumers = [other for other, parents in edges.items() if unit_id in parents]
        if not consumers:
            unit.mode = MODE_FULL
            continue
        declared = declared_columns(unit.ddl_sql)
        projected = projected_columns(unit.dml_sql or "")
        for consumer_id in consumers:
            referenced = referenced_columns(consumer.dml_sql, last_segment(unit.target_table))
            if not referenced or "*" in referenced:
                needs_dml = True
                break
            if not referenced <= declared:
                needs_dml = True
                break
        unit.mode = MODE_FULL if needs_dml else MODE_SCHEMA_ONLY
```

**决策**：下游只读 DDL 已声明的列时，上游**只跑 DDL**。

**原因**：语法校验读的分区是 `today + 365` 天后（`_VALIDATION_PARTITION_OFFSET_DAYS = 365`），那张分区**永远没有数据**。上游 DML 灌不灌数据都不影响下游的语法校验结果。跑 DML 只是白白消耗 DataOps 资源。

**例外**：下游读了上游 DML 投影出的别名（DDL 未声明），此时上游必须 `full`，因为 DML 决定临时表的真实列名。

### 4.5 LATERAL VIEW 的别名不是上游列

```sql
SELECT udid, sum(x)
FROM biads.ads_up LATERAL VIEW explode(split(user_oper_tag_top10weightlist_seq10_by_weight_udid, ',')) x AS x
```

`referenced_columns` 原来取投影里的第一个 `exp.Column`，在这里拿到的是**视图输出别名 `x`**，而不是上游真列。

**后果链**：`x` 不在 DDL 声明里 → 上游被判 `full` → 上游跑 DML → 上游 DML 提交后被删除 → 下游读不到表。

**修复**：
- 把 LATERAL VIEW 的输出别名从上游列集合中剔除；
- 单独收集 LATERAL VIEW **内部**实际引用的列。

修复前后：

```
修复前 referenced = {'x', 'user_oper_tag_top10weightlist_seq10_by_weight_udid'}
修复后 referenced = {    'user_oper_tag_top10weightlist_seq10_by_weight_udid'}
```

上游回到 `schema_only`，**根本不提交 DML，那张表也就不会被删** —— 坏路径从源头断开。

### 4.6 源表重写：确定性 AST 切片

```python
def rewrite_source_references(sql, *, replacements) -> tuple[str, list[Rewrite]]:
```

**实现要点**：SQLGlot 的位置信息挂在 `exp.Identifier` 上，不在 `exp.Table` 上：

```python
def _table_span(table) -> tuple[int, int]:
    return table.parts[0].meta["start"], table.parts[-1].meta["end"]
```

**原因**：早期用 `exp.Table.meta` 拿位置，得到 `None`；改用 Identifier 后位置可用，但**必须用闭区间**（`end` 是最后一个字符的下标），开区间会丢掉表名最后一个字符。

重写保留原始格式，只替换标识符片段，不重新序列化整条 SQL。

### 4.7 分区日期：单次求值

```python
partition_date = self._plan_partition_date()  # ← 整轮只算一次
```

**决策**：plan 侧只计算一次分区日期，并向下传递。

**原因**：提交侧原本会自己再算一次。若跨过午夜，两侧会得到不同日期 → 临时表名不同 → 下游读不到表。同时下游 WHERE 里的分区过滤必须在源表重写**之前**与校验分区日期比对，否则表名已被替换，无法再判断。

### 4.8 失败闭合：重写完整性检查

```python
def check_rewrite_complete(sql, *, forbidden_sources) -> list[str]:
    """Verify that every planned source was rewritten away."""
```

**决策**：只校验 `forbidden_sources` 是否全部消失；**不**校验 DDL 自己的目标表。

**原因**：DDL 的 CREATE 目标由提交侧改写到 `adhoctemp` 命名空间，这是提交侧的职责，混在这里会误报。

**安全含义**：若某个源表没被重写，下游会去读**生产表**，而上游的临时表又不会被清理 —— 两头都错。因此这项检查必须失败闭合。

### 4.9 报告安全不变量

`report.json` 只记录 `error_type=type(exc).__name__`，**绝不**记录异常消息或 traceback。

**原因**：provider 异常消息里可能携带 API key、后端 token。调试时一度把 `error_detail` 和 `traceback` 写进报告，立刻被 `test_provider_error_does_not_publish_or_leak_error_text` 拦下。

---

## 5. 临时表生命周期（核心难点）

这是本设计中最容易出错的部分，也是多轮失败的主要来源。

### 5.1 三层清理

| 层 | 位置 | 清理时机 |
|---|---|---|
| L1 轮次收尾 | `sql_checkers.py:_cleanup_round_temp_tables` | 一轮结束后，按逆拓扑序 |
| L2 提交包装器 | `dataops_validate_tool.py:_cleanup_scratch_table` | **纯 DML 提交成功后立即删** |
| L3 单对校验 | `sql_checkers.py:_run_single_pair` | 逐对模式结束时 |

**L2 是最隐蔽的一层**：它只看 SQL 文本（`needs_cleanup = not _is_create_sql(sql)`），完全不知道"这个 DML 的目标表是下游要读的"。

### 5.2 修复：显式保留开关

```python
# dataops_validate_tool.py
async def dataops_validate_sql_with_log_analysis(
    ..., _keep_scratch_table: bool = False, context: AgentContext,
):
    needs_cleanup = not _is_create_sql(sql) and not _keep_scratch_table
```

```python
# sql_checkers.py
if not cleanup:
    extra["_keep_scratch_table"] = True
```

链式模式下每一轮提交都带 `keep_scratch=True`，L2 不再删，交给 L1 统一按逆拓扑序清理。

### 5.3 缓存复用与生命周期不匹配

DataOps 校验结果按 SQL 摘要跨轮缓存：

```python
if state.get("passed_sql_sha256") == _sql_digest(candidate):
    dataops.update(status="PASS", reused=True, ...)
    return True
```

**问题**：缓存说"这个 SQL 的**语法**是对的"，但那一轮创建的临时表**已经被清理了**。被复用的单元 → 不提交 → 不建表 → 下游读不到。

**修复**：把复用粒度从"轮次"降到"单元"。

```python
# Plan.units_to_execute() —— 按 DAG 算出本轮真正会提交的单元
def units_to_execute(self) -> set[str]:
    submitted: set[str] = set()
    for unit_id in self.order:
        unit = self.units.get(unit_id)
        if unit is None or not unit.is_complete:
            continue
        if all(parent in submitted for parent in unit.upstream):
            submitted.add(unit_id)
    return submitted
```

```python
# _run_plan —— 被消费的单元必须物化临时表
to_execute = plan.units_to_execute()
consumed = {
    parent
    for unit_id, unit in plan.units.items()
    if unit_id in to_execute
    for parent in unit.upstream
}
```

```python
# _validate_dataops —— consumed 的单元禁用复用
if reuse and state.get("passed_sql_sha256") == _sql_digest(candidate):
    ...
```

**行为对比**：

```
修复前  第 1 轮: CREATE-up, CREATE-down, INSERT-ok
        第 2 轮: CREATE-down, INSERT-FAIL   ← 上游被复用没建表 → TableNotFound

修复后  第 1 轮: CREATE-up, CREATE-down, INSERT-ok
        第 2 轮: CREATE-up                ← 上游重新提交，临时表重新物化
```

下游第 2 轮仍可复用 —— 它没有消费者，没人读它的表，不需要物化。**既修好了故障，又没浪费提交**。

### 5.4 清理顺序

```python
def scratch_tables_to_clean(plan, ...) -> list[str]:
    for unit_id in reversed(plan.order):   # ← 逆拓扑序
        ...
```

下游表先删，上游表后删 —— 消费者绝不会在自己的源表消失后才开始读。

---

## 6. 入口契约

### 6.1 工具签名

```python
async def check_and_repair_sql(
    ddl_path: str = "",
    dml_path: str = "",
    runtime: ToolRuntime[AgentContext] | None = None,
    repair: bool = True,
) -> dict:
```

无参调用 = 全工作区链式校验。有参 = 单对校验（向后兼容）。

### 6.2 结果结构

```json
{
  "status": "PASS | BLOCKED | ERROR",
  "mode": "plan | rules",
  "units": [
    {
      "id": "biads_ads_x",
      "target_table": "biads.ads_x",
      "mode": "full | schema_only",
      "status": "PASS | BLOCKED | NOT_EXECUTED",
      "note": "DML 未执行（无下游引用其新增列）"
    }
  ],
  "dataops": { "status": "...", "results": [...] }
}
```

### 6.3 自动升级：传了路径也可能变成链式

**决策**：传了 `ddl_path`/`dml_path` 时，先判断该单元是否读取了**本会话产出的表**。是 → 自动升级为链式模式。

**原因**：早期把"不要传路径"写进 skill 文档，但 agent 在最后几轮仍然传了 —— **靠文档约束 agent 是不可靠的**。文档约束失效的表现是下游去读生产表，报 `Cross-environment query is not allowed`。

```python
def unit_has_session_upstream(units, unit_id) -> bool:
    unit = units.get(unit_id)
    references = source_references(unit.dml_sql or "")
    produced = {last_segment(other.target_table) for other in units.values()}
    return bool(references & produced)
```

**行为**：

| 场景 | 结果 |
|---|---|
| 传路径 + 读会话上游 | `mode = plan`，下游读 `adhoctemp.tmp_...` |
| 传路径 + 独立单对 | `mode = rules`，保持逐对 |

---

## 7. 跨轮记账（Ledger）

### 7.1 数据结构

文件位置：`.runtime/sql_validation_ledger.json`（原子写入，`os.replace`）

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

### 7.2 脏状态传播

```python
def upstream_changed(self, unit_id: str) -> bool:
    for upstream_id in entry.upstream:
        upstream = self.units.get(upstream_id)
        validated = upstream.last_validated_digest
        if upstream.digest.get("ddl") != validated.get("ddl"):
            return True
        if upstream.mode == "full" and upstream.digest.get("dml") != validated.get("dml"):
            return True
    return False
```

**决策**：DDL 变更总是使下游失效；DML 变更**只在 `full` 模式下**使下游失效。

**原因**：`schema_only` 的上游不跑 DML，它的 DML 文本变化不影响临时表的真实列名，自然也不影响下游。

**为什么可跨轮复用**：语法校验只依赖 SQL **文本**，与数据无关。

---

## 8. Agent 协作

### 8.1 校验提醒钩子

```python
# hooks/delivery.py
def remind_validation(state, runtime, *, params):
    """Tell the agent which delivery units still need checking."""
```

注册于 `.plugin.yaml` 的 `after_model`。

**决策**：钩子**只读文件**，不触发 DataOps。

**原因**：钩子每轮模型输出后都跑，必须足够便宜。它检查三种情况：未校验过、校验后被修改、上游变更导致失效。结果去重后作为 `HumanMessage` 推给 agent。

**为什么需要它**：多轮对话里 SQL 是逐个生成的，agent 无法自己推断"现在该校验了"。没有这个钩子，agent 要么过早校验（上游还没生成），要么一直不校验。

### 8.2 NL2SQL 的 schema 回退

```python
# hooks/nl2sql.py
def _session_ddl_schemas(context, tables) -> dict[str, dict]:
    """Read the schema of tables this session created from their DDL files."""
```

配合 `utils/schema_ddl.py` 的 `ddl_to_schema_ir()`（把 CREATE TABLE 解析成元数据 IR）。

**原因**：本会话创建的表在元数据服务里还不存在，DDL 文件是它列信息的唯一来源。没有这个回退，下游生成 SQL 时拿不到上游表的 schema。

### 8.3 插件加载约束

`PythonLoader` 在隔离命名空间中执行插件模块，执行时临时把 runtime 目录加进 `sys.path`，执行完立刻移除。

**决策**：插件内部工具模块之间必须**顶层 eager import**。

**原因**：函数内的惰性 import 在运行时 `ModuleNotFoundError`。历史上 `_run_plan`、`_run_unit`、`remind_validation`、`_session_ddl_schemas` 都踩过这个坑。

---

## 9. 安全考量

| 面向 | 措施 |
|---|---|
| 凭据泄漏 | `report.json` 只存 `error_type`，不存异常消息/traceback |
| 跨环境访问 | 源表重写 + `check_rewrite_complete` 失败闭合，杜绝读生产表 |
| 资源泄漏 | 轮次收尾按逆拓扑序清理全部临时表 |
| 失败降级 | 任何安全检查失败 → BLOCKED，绝不"部分通过" |

---

## 10. 已知限制

1. **临时表名只保留最后一段**。`biads.ads_x` 与 `other.ads_x` 会冲突。发现阶段用完整名区分，冲突时明确 BLOCKED 并提示用户消除重名。
2. **临时表名含日期**。跨天重跑时旧名字不再匹配，需要重新跑完整链路。
3. **AUTO_INCREMENT / 自增列**等 Spark 特有语义未做专门校验，依赖 DataOps 侧判定。
4. **数据正确性不在本链路**。空值率、单一值比率等质量检查是交付后的独立环节（`hooks/dataops_quality_check_post.py`）。
5. **链路长度**未做硬性上限。理论上环会被 `topological_order` 的 `PlanError` 捕获，但超长链路的执行时间没有专门约束。

---

## 11. 验证

### 11.1 测试分布

| 文件 | 覆盖内容 |
|---|---|
| `tests/test_de_agent_sql_validation_plan.py` | 单元发现、依赖推导、拓扑排序、列提取、环检测、重写 span、ledger 持久化、manifest 覆盖 |
| `tests/test_de_agent_sql_validation_execution.py` | 计划执行、源表替换映射、逆拓扑清理顺序、分区不一致报告、无参工具调用、DDL→schema IR |
| `tests/test_de_agent_sql_validation_dependent.py` | 每个线上缺陷一个锚点（15 个） |
| `tests/test_de_agent_sql_checker_native.py` 等 | 既有校验器与安全套件（149 个），零回归 |

### 11.2 缺陷锚点

`test_de_agent_sql_validation_dependent.py` 逐条钉住真实事故：

| 缺陷 | 表现 |
|---|---|
| AST span 少最后一个字符 | 表名被截断 |
| `$date` 被误判分区不一致 | 合法过滤被判错 |
| 两侧各算一次分区日期 | 跨午夜时表名不一致 |
| 单元提交完就删表 | 下游读不到表 |
| 提交包装器自行删表 | 同上（更深一层） |
| LATERAL VIEW 别名当成上游列 | 上游被迫 `full`，进入坏路径 |
| 上游被缓存复用 | 上游临时表根本没建 |

### 11.3 验证结果

- de-agent 相关套件：**314 passed**
- ruff：5 errors（与基线一致，未新增）
- 全量 `tests/`：改动前后失败集合**完全一致**（各 121 项，均为预先存在的环境问题：`aiosqlite` 缺失、Windows GBK 编码、packaging 测试）

---

## 12. 运维指引

### 12.1 正常使用

agent 在 SQL 生成完成后调用 `check_and_repair_sql()`（**不传路径**）。工具自动发现单元、推导依赖、按拓扑序执行、清理。

### 12.2 排查

| 现象 | 检查点 |
|---|---|
| `Cross-environment query is not allowed` | 源表是否被重写；`report.json` 的 `units[].mode` |
| `TableNotFoundException: adhoctemp.tmp_*` | 上游是否 `reused=True`；上游是否真正提交 |
| `mode = rules` 但期望链式 | 该单元是否读取了会话产出的表 |
| 目标表名冲突 | `find_duplicate_targets` 的告警 |

### 12.3 状态文件

| 路径 | 内容 |
|---|---|
| `.runtime/sql_validation_ledger.json` | 跨轮记账 |
| `.runtime/sql_checkers/{report_id}/report.json` | 单次校验的完整报告 |
| `.runtime/sql_checkers/{report_id}/dataops_{digest}.json` | 按 SQL 摘要的 DataOps 尝试预算与缓存 |

**注意**：修复缓存复用缺陷后，旧状态文件会被重新校验并更新，但旧临时表名（含日期）不会自动对齐。重跑完整链路即可。
