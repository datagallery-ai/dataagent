# DataTaskIR 结构与规则索引

本文件是 DataTaskIR 字段写入前的路由索引。完整模板、规则和 few-shot 在同目录
`data_task_ir_templates.yaml`（1639 行，template_version 1.2.0）。**不要一次读完
整个 YAML**，按字段只读对应区间。

## 何时读取

- 准备调用 `mcp__plugin_de-agent_checks__update_ir_fields` 之前；
- 收到用户对 IR 问题的答复、需要把结论写回字段之前；
- `read_ir` 返回 `schema_status=warnings`，需要修正字段结构时。

## 按字段读取区间

| field_id | 标题 | YAML 行区间 | 必须提取 |
| --- | --- | --- | --- |
| 公共契约 | contract / consistency / predicate_protocol / output_contract | 1-108 | 全局规则、谓词协议 |
| `identity` | 统计主键 | 109-205 | `components`、`uniqueness_scope` |
| `sources` | 数据来源与关联 | 206-492 | facts/dimensions、过滤、JOIN、dedup |
| `time_context` | 时间范围 | 493-682 | 窗口、方向、边界、分区 |
| `output_features` | 输出指标 | 683-1490 | measures/extras/features、grain、聚合 |
| `pipeline` | 计算步骤 | 1491-1559 | 有序执行步骤 |
| `sequence` | 排序与截断 | 1560-1639 | ordering、truncation、序列聚合 |

只读当前要写的字段区间；跨字段一致性规则见文件开头的
`consistency_contract`（1-24 行）和 `contract`（25-40 行）。

## 写入协议

```json
{
  "field_id": "sources",
  "value": { "...": "遵循 writable_template" },
  "unresolved": ["影响当前实现的未确认项"],
  "question": "面向用户的业务问题，带【数据来源与关联】标题",
  "rationale": "依据用户原话或工具证据说明为什么这样填"
}
```

- `value` 结构以对应字段的 `writable_template` / `value_schema` 为准；
- 没有证据的子字段保持 `null` 或空数组，不要为了填满模板编造口径；
- 只有影响当前任务正确实现的缺失/冲突才写 `unresolved`/`question`；
- 同一口径只写在权威字段，其他字段引用，不重复；
- 禁止把“通常/默认/建议”写成已确认口径；
- few-shot 只演示协议，禁止复制其中的业务值。

## 必须保持的跨字段规则（摘自 consistency_contract）

- 最终输出 = `identity.components` 主键前缀 + `output_features` 业务列；主键不得在
  `output_features` 双写。
- JOIN key 默认不是统计主键；`query/app_cn_name` 只描述匹配方式。
- 用户明确要求不去重时，`aggregation.grain` 与 sources/sequence dedup 保持未确认；
  常规聚合有汇总语义时仍要填 grain。
- `aggregation.kind=passthrough` 表示透传标量列，不得无证据 invent
  `collect_list/collect_set`。
- 小时分区表：单小时切片与“当天全部小时聚合”是不同口径，未确认不得默认。
- 字符串空值判断用 `bicoredata.IsEmpty`；非字符串存储才用 `is_null/is_not_null`。
- 过滤谓词的操作符、`operands`、`null_semantics`、`filter_scope` 遵循
  `predicate_protocol`，不得新增协议外的键。

## 结构校验

`update_ir_fields` 默认返回 `schema_warnings`（不阻断）；传 `strict=true` 时结构
不符合模板会返回 `ok=false` 并列出字段路径。`read_ir` 的 `schema_status` 会标记
`ok` / `warnings` / `unchecked`。
