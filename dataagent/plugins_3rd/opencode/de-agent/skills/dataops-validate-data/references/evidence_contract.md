# Evidence 字段契约

`dataops_validate_data` 和 `trial_compute_table` 用 `evidence` 返回本轮数据证据。只有完整校验返回 `pending` 时才委派 `de-agent:dataops-review`。MCP 不调用模型。

| 字段 | 类型 | 用途 |
|---|---|---|
| `sample_rows` | `list[dict]` | 抽样到的真实行（主键 + 校验字段），用于常识判定 |
| `duplicate_keys` | `list[dict]` | 重复主键组及行数（`GROUP BY ... HAVING COUNT(1) > 1`） |
| `source_tables` | `list[str]` | INSERT 的源表（已排除 CTE 名与目标表），用于生成回源 SQL |
| `primary_key_columns` | `list[str]` | 实际参与校验的完整主键列组合，缺失时不得猜测 |
| `checks` | `list[str]` | 本轮启用的质量校验项 |
| `correctness_checks` | `list[str]` | 本轮启用的正确性校验项 |
| `violations` | `list[dict]` | 结构化违规：`rule` / `field` / `severity` / `message` / `evidence` / `suggestion` |
| `warnings` | `list[str]` | 人类可读告警（由 violations 派生） |
| `skipped_checks` | `dict[str, str]` | **没跑**的项及原因（信息不足） |
| `failed_checks` | `dict[str, str]` | **跑了但没跑完**的项及原因 |
| `metrics_computed` | `bool` | 是否真的执行了指标 SQL；mock 为 `false` |
| `sqls` | `dict[str, str]` | 各项实际提交的 SQL，供用户核对结论怎么算出来的 |

## 使用规则

1. `skipped_checks` 和 `failed_checks` 中的项没有结论，摘要必须点名。若 `metrics_computed=false`，不得引用具体指标值。
2. 子代理用 `continue_validation(operation_id)` 恢复状态。仅在 `next=dataops-review` 时提交 `continue_validation(operation_id, version, judgments=judgments, source_queries=source_queries)`。使用最新返回的 `version`，不重读已清理的临时表。
3. 只对 `sample_rows` 的前 `common_sense_rows` 行作常识判断。每条违规包含 `field`、`severity`（`error` 或 `warning`）、`message` 和 `evidence`（样本与判断依据）。没有违规时传空列表。
4. 按样本原序，为前 `source_queries_required` 行各生成一条只读 SELECT。用完整主键过滤，WHERE 限定源表分区，保留聚合、去重和窗口口径，别名与输出列对齐。要求 0 条时传空列表。
5. 缺少源表或完整主键时，回源比对在试算中记为未完成，在直连中记为跳过。无法可靠判断或生成查询时提交 `error` 说明原因。收到 `next=repair` 后按 `self_correct.md` 处理。
