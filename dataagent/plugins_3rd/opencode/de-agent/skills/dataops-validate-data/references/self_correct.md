# 自修正规则

完整校验由 `dataops_validate_data` 启动。`status=pending` 时委派 `de-agent:dataops-review`，由子代理判断原因、提出局部修正，MCP 负责备份、写回和复检。

## 触发条件

- 只在工具返回 `next=repair` 时提交修正。必须存在 `severity=error` 的违规，已启用自修正，且试算有可写回的原始 INSERT 文件和剩余轮次。
- `warning` 只报告。仅有 SQL 文本、直连真实表或独立试算时不改文件。

## 执行步骤

1. 用 `continue_validation(operation_id)` 读取当前状态。每次提交带最新 `version`，按本轮 `evidence.violations` 和原始 SQL 定位原因。
2. 用 `continue_validation(operation_id, version, patch={"old_text":"原文唯一片段","new_text":"最小修复"})` 提交一个补丁。原文须在当前 INSERT 中恰好出现一次，新旧文本不能相同，禁止改变写入目标。
3. MCP 将原文件备份到 `<workspace>/state/validation_backups/<operation_id>/<轮次>`，写回后完整复检。禁止自行用 Edit 写回。再次返回 `next=dataops-review` 时，按 `evidence_contract.md` 重新审核新样本。
4. 默认最多 3 轮，由 `self_correct_max_rounds` 控制。无法可靠修正时通过 `continue_validation(operation_id, version, error="原因")` 说明，不得删校验项、放宽阈值或修改真实目标表。
5. 以终态的 `self_correct.converged`、`needs_manual_review` 和 `self_correct.history` 报告结果、备份及差异。部分复检不能算收敛。交付 SQL 有改动时，重新委派 `de-agent:check-and-repair-sql` 和 `de-agent:quality-review` 完成发布与评审。
