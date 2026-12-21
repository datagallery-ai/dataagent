# step1_4：统计

读取 schema 和 plan。先查询，再按下面的条件核对，最后把查询结果写入 `step1_sample_stats.json`。库名、`target`、`mode` 和配置比例从 plan 原样抄入。

## 1. 训练用户

统计投影类型为 `user_table` 的那张交付表里的**训练用户**：总行数、去重用户数、正样本人数、负样本人数，以及正样本人数除以负样本人数。默认交付表只含训练集，可直接统计该表。若 step1_3 做了 Holdout 并集投影，必须先 `INNER JOIN step1_temp_sampled_users` 再统计，禁止把测试用户算进训练规模和正负比。

`regular` 的标签列是投影时追加的 `label`，正值是 1，负值是 0。`prelabeled` 的交付表同样带归一化后的 `label` 列（0/1，见 step1_3），统计也按 0/1 计数。

## 2. 交付表张数

用 `<LOGICAL_COUNT_TABLES>` 统计 `output_database` 中名称不匹配 `step1_%` 的表。期望值是 `inventory_check.table_count`。`step1_temp_*` 和 `step1_test_users` 都带 `step1_` 前缀，不计入这个数量。对不上的源表名写入 `missing_tables`。

## 3. 每张交付表的行数

对 `projections[]` 里每张表统计行数，记入 `projection_tables`。`user_table` 额外写 `has_label: true`。

`projection_tables` 必须是数组（禁止写成以表名为键的对象），每个元素：

```json
{
  "table": "<表名>",
  "type": "<projection 类型：user_table / user_keyed / entity_keyed>",
  "user_key": "<该表的键列（user_table / user_keyed 必填）>",
  "rows": "<行数>",
  "has_label": true
}
```

`type` 与 `user_key` 从 step1_3 的投影记录原样抄入；下游 step2_0 骨架生成器按
`table` / `type` / `user_key` 三个键解析。抄入前对照 `step1_0_table_schema.json`
核对每张 `user_keyed` 表的键列真实存在：键列不在该表列清单时，先回 step1_0 修正
plan 的 projections 再继续（下游 step2_0_1 会做同样的硬校验并拒绝生成画像 SQL）。

## 4. 测试集和重叠人数

统计 `step1_test_users` 的正样本人数、负样本人数和总人数。再统计它和训练集的共同用户数：

```sql
SELECT <LOGICAL_COUNT_DISTINCT(train.user_key)> AS train_overlap
FROM {{output_database}}.step1_temp_sampled_users AS train
JOIN {{output_database}}.step1_test_users AS test
  ON train.user_key = test.user_key
```

这四项写入 `test_set_stats`。数字来自查询结果。

## 5. 通过条件

同时满足这些条件才写 `step1_sample_stats.json`：

| 检查 | 通过条件 | 未通过时 |
|---|---|---|
| 用户去重 | 用户表的去重人数等于总行数 | 回到 step1_3 |
| 训练规模 | 训练用户数小于或等于 `sample_size`（Holdout 并集投影时训练用户数只计 JOIN 训练集后的人数） | 回到 step1_2 |
| 正样本 | 正样本人数大于 0 | 回到 step1_1 |
| 正负比 | 实际比例相对 `positive / negative` 的偏差不超过 `tolerance` | 回到 step1_1 |
| 明细表规模 | 先数源表行数。源表有行时，`user_keyed` 交付行数不超过源表行数的一半 | 回到 step1_3 |
| 交付表数 | `table_count_check.ok` 为 true，`missing_tables` 为空 | 回到 step1_3 |
| 训练和测试 | `test_set_stats.train_overlap` 为 0 | 回到 step1_2 |

`test_set_stats` 的结构：

```json
{
  "positive": "<测试集正样本人数>",
  "negative": "<测试集负样本人数>",
  "total": "<测试集总人数>",
  "train_overlap": 0
}
```

统计文件还包含 `scene_id`、`run_id`、`source_database`、`output_database`、`entity_scope.target`、`T0`、时间窗、`sample_size`、`actual_sample_size`、`mode`、配置与实际正负比、`label_stats`、`table_count_check`、`projection_tables` 和 `scene_binding`。`entity_scope.target` 和 `mode` 从 plan 原样抄入，`mode` 是 `regular` 或 `prelabeled`。

`scene_binding` 从工作区 `scene.yaml` 与 plan 抄入，供下游特征工程使用，缺一项省一项；但 `geo_columns` 必须整块照抄 `scene.yaml` 的同一对象，含 `exclude_patterns` 和 `output_suffix` 在内的全部子键，不得拆散或省略（下游用它区分原始城市列和哈希列，漏子键会把派生列误判成城市列）：

| 字段 | 来源 |
|---|---|
| `entity_key` | plan 的 `keys.entity_key_default`（实体键列名） |
| `entity_dim` | plan 的 `sampling_sources.entity_dim`（实体维表） |
| `label_column_aliases` | `scene.yaml` 的 `sampling.prelabeled.label_column_aliases` |
| `list_delimiters` | `scene.yaml` 的 `list_delimiters` |
| `geo_columns` | `scene.yaml` 的 `geo_columns` |

写好后读取 `scripts/step1_5_finalize.md`。
