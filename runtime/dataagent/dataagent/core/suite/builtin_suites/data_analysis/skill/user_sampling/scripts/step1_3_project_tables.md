# step1_3：按训练集投影源表

`prelabeled` 和 `regular` 都执行本步。读取 schema 和 plan。先把当前仓的表清单与 `source_table_inventory.tables` 对齐：仓里多出的表补进 schema 和 plan；plan 里有而仓里没有的表，写阻塞说明并停下。

然后为 `projections[]` 的每一张源表，在 `output_database` 建立同名表。

**训练投影（默认）**：过滤用户时只读 `step1_temp_sampled_users`。

**Holdout 特征（下游要导出 `step2_4_wide_test.csv` 时）**：投影用户改为训练与测试的并集，且两段用户不交叠：

```sql
-- 在 {{output_database}} 中可先物化，或在 JOIN 处内联
SELECT user_key, label FROM {{output_database}}.step1_temp_sampled_users
UNION ALL
SELECT user_key, label FROM {{output_database}}.step1_test_users
```

将下面模板里的 `step1_temp_sampled_users` 换成上述并集（或等价子查询），使交付表同时覆盖测试用户，供特征工程按 `step2_4_export_test_holdout.md` 切出测试宽表。训练 CSV 导出时仍必须只 JOIN `step1_temp_sampled_users`。

Holdout 核对口径（建完后按这个核，不要再用默认的「只等于训练表行数」）：

- `user_table`：去重用户数 = `step1_temp_sampled_users` 行数 + `step1_test_users` 行数（两表 `train_overlap = 0` 时即并集行数）。
- 再分别 JOIN 训练表、测试表：训练段去重用户数 = `step1_temp_sampled_users` 行数；测试段去重用户数 = `step1_test_users` 行数。
- 交付表内训练用户与测试用户交叠为 0。
- `user_keyed`：去重用户数 ≤ 并集用户数；训练段、测试段分别不超过对应表行数，且两段不交叠。

下面三个模板按 `projections[].type` 选用，编译后再提交。

## user_table

`regular` 在源列之外追加训练集的 `label`，并按用户键保留一行：

```sql
<LOGICAL_MATERIALIZE target="{{output_database}}.<table>">
<LOGICAL_DEDUPLICATE keys="src.<user_key>" order_by="<源表的稳定排序>">
SELECT src.*, s.label
FROM {{source_database}}.<table> AS src
JOIN {{output_database}}.step1_temp_sampled_users AS s
  ON src.<user_key> = s.user_key
WHERE <valid_user>
```

`prelabeled` 用源表标签列的原始取值筛行，但交付表中的标签列统一归一化为 0/1，列名为 `label`（与 `step1_temp_sampled_users` 的口径一致，下游各阶段只认 0/1）：

```sql
<LOGICAL_MATERIALIZE target="{{output_database}}.<table>">
<LOGICAL_DEDUPLICATE keys="src.<user_key>" order_by="<源表的稳定排序>">
SELECT src.*,
  CASE WHEN src.<label_column> IN (<label_values.positive 各取值>) THEN 1
       WHEN src.<label_column> IN (<label_values.negative 各取值>) THEN 0
  END AS label
FROM {{source_database}}.<table> AS src
JOIN {{output_database}}.step1_temp_sampled_users AS s
  ON src.<user_key> = s.user_key
WHERE <valid_user>
  AND src.<label_column> IN (<label_values.negative>, <label_values.positive>)
```

取值是否加引号按该列在 schema 里的 `valueType` 判断。源标签列名恰为 `label` 时，用显式列清单（除 `label` 外的全部源列 + 归一化列）替换 `src.*`，避免同名列重复；列名不同时原标签列随 `src.*` 保留，归一化 `label` 列追加在最后。源标签取值本身已是 0/1 时，归一化结果与其一致。

## user_keyed

保留源表列。默认只留下训练用户的行；Holdout 模式下留下训练与测试并集用户的行：

```sql
<LOGICAL_MATERIALIZE target="{{output_database}}.<table>">
SELECT t.*
FROM {{source_database}}.<table> AS t
WHERE <valid_user>
  AND t.<user_key> IN (
    SELECT user_key FROM {{output_database}}.step1_temp_sampled_users
  )
```

## entity_keyed

用 plan 的 `sql_fragments.entity_filter` 保留目标实体的行：

```sql
<LOGICAL_MATERIALIZE target="{{output_database}}.<table>">
SELECT t.*
FROM {{source_database}}.<table> AS t
WHERE <sql_fragments.entity_filter>
  AND t.<entity_key> IS NOT NULL
```

## 建完后的核对

每张表建完就核对该表。默认用训练口径；Holdout 模式改用上面的并集口径。

| type | 默认通过条件 | Holdout 通过条件 |
|---|---|---|
| `user_table` | 去重用户数等于 `step1_temp_sampled_users` 的行数 | 去重用户数等于训练表与测试表并集行数；训练段、测试段分别等于对应表行数，且两段不交叠 |
| `user_keyed` | 去重用户数小于或等于训练用户数 | 去重用户数小于或等于并集用户数；训练段、测试段分别不超过对应表行数，且两段不交叠 |
| `entity_keyed` | 记录产出行数和源表行数 | 同左（不按用户过滤） |

全部建完后，用 `<LOGICAL_COUNT_TABLES>` 统计 `output_database` 里不带 `step1_` 前缀的表。这个数量等于 `inventory_check.table_count` 后，读取 `scripts/step1_4_stats.md`。
