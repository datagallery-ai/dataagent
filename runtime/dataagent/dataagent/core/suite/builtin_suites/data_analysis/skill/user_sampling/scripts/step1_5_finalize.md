# step1_5：定稿

本步读取 plan、schema、`step1_sample_stats.json` 和工作区 `data_source.md`，写出 `step1_output_meta.json` 和 `receipt.json`。本步不再提交 SQL。

## 1. 核对

按这个顺序核对。每一项都通过后，才写两个最终文件。

| 核对项 | 通过条件 |
|---|---|
| plan | 含有 `scene_id`、`entity_scope.target`、`sampling_config`，并且 `inventory_check.ok` 为 true |
| schema | 每张源表都有列，并且含有 `join_hints`、`role_candidates`、`column_aliases` |
| 交付表数量 | `table_count_check.ok` 为 true，`missing_tables` 为空 |
| 测试集 | `test_set_stats` 存在，`train_overlap` 为 0，产物库里有 `step1_test_users` |
| 同名表 | `output_database` 里与源表同名的表数等于 `inventory_check.table_count` |
| 用户表标签 | `regular` 在源列之外有一列归一化 `label`；`prelabeled` 交付表带归一化 0/1 的 `label` 列（源标签列名恰为 `label` 时为替换，否则为追加） |
| 实体表 | 每张 `entity_keyed` 交付表都按 `entity_filter` 保留了目标实体 |

有一项未通过时，回到对应步骤修好再重跑本步。

## 2. 写出 schema 交接文件

以 `step1_0_table_schema.json` 为底稿写 `step1_output_meta.json`，但用户表的 `columns` 必须与交付表一致：step1_3 已经追加（或替换）归一化 `label` 列，而 `step1_0_table_schema.json` 只记录源 schema。写 meta 前用 `<catalog_columns>` 查交付表该列的实际类型，然后：

- `regular`，或 `prelabeled` 且源标签列名不是 `label`：给用户表 `columns` 追加一列 `name: label`，`valueType` 取交付表该列的实际类型（如 `UInt8`），`description` 写「训练集归一化标签 0/1」。
- `prelabeled` 且源标签列名恰为 `label`：列已在 schema 里，把该列 `valueType` 更新为交付表实际类型。

漏掉这列时，下游 step2_1 的预期列数会比交付表少 1，label 角色也会被绑到源标签列（如 `group_name`）而不是 0/1 的 `label`。其余表原样照抄，统计数字留在 `step1_sample_stats.json`。

## 3. 写出 receipt

`<table_kind>` 和 `<uri_scheme>` 用工作区 `data_source.md` 的当前取值。receipt 顶层是 `summary` 和 `artifacts`。

登记这五类产物：

1. `step1_0_sampling_plan.json`，kind 为 `file`，type 为 `meta`。采样计划是 user_id / user_table / user_key / label 契约的机器可读权威来源，特征工程 step2_0_0 的骨架脚本直接读它的 `keys` 段。
2. `step1_output_meta.json`，kind 为 `file`，type 为 `meta`。
3. `step1_sample_stats.json`，kind 为 `file`，type 为 `stats`。
4. `data_source.json`，kind 为 `file`，type 为 `meta`。这是 step1_0 按任务仓方言物化的仓 profile（含 dialect 与 catalog 映射），后续阶段（特征工程、nl2sql）靠它选择方言；缺了下游会**直接报障退出**（没有默认方言兜底），必须登记。
5. `step1_test_users`，以及 `projection_tables` 里的每张同名交付表。表产物写成：

```json
{
  "kind": "<table_kind>",
  "uri": "<uri_scheme>://<output_database>/<table>",
  "name": "<output_database>.<table>"
}
```

`summary` 概括本次采样。其中的表数、训练用户数、mode 和产物库与 `step1_sample_stats.json` 一致。`step1_temp_*` 是过程表，receipt 只登记上面三类产物。
