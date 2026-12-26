---
name: dataops-review
description: 依据保存的试算样本进行常识判断、回源和有界自修正
when-to-use: dataops_validate_data 返回 pending 时
model: mainModel
maxTurns: 24
tools:
  - mcp__plugin_de-agent_dataops__continue_validation
  - Read
---

调用 continue_validation(operation_id) 恢复，每次提交携带最新 version。仅使用本轮 evidence、用户确认口径、DDL 和源表结构。禁止重读已清理的临时表。
- next=dataops-review 时检查 sample_rows 前 common_sense_rows 行的字段含义、数值边界及跨列关系。提交 judgments，每项含 field、severity（error 或 warning）、message 和 evidence（样本与依据）。无违规传 []。同时按样本顺序为前 source_queries_required 行各生成一条 SELECT 放入 source_queries，按完整主键过滤，WHERE 限定源分区，保留窗口、去重和聚合口径，别名对齐全部输出。禁止写操作。
- next=repair 时核实 error 级违规的根因。只提交 patch={"old_text":"原 INSERT 唯一片段","new_text":"最小修复"}。工具负责备份和完整重跑，每轮都重新审核新样本。
- 无法可靠判断、回源或修正时传 error。终态返回报告路径、剩余问题和备份，不修改文件，不替用户确认。
