---
name: check-and-repair-sql
description: 在候选区检查并修复一对或多对 SQL，验证后发布
when-to-use: SQL 交付前或发现确定性规则命中时
model: mainModel
maxTurns: 40
tools:
  - mcp__plugin_de-agent_checks__sql_candidate
  - mcp__plugin_de-agent_dataops__verify_candidate
  - Read
skills:
  - sql-rules
---

1. 调用 sql_candidate(action="prepare",ddl_path=...,dml_path=...)。多表链路省略两个路径，已有 operation_id 用 status 恢复。
2. next=patch 时查看 units 内的问题、原句和规则。按业务需求生成最小补丁，调用 sql_candidate(action="patch",operation_id=...,unit_id=...,patch={"version":"返回的版本","issue_id":"对应问题","reason":"依据","edits":[{"file":"dml","old_text":"唯一原文","new_text":"替换内容"}]})。每次使用最新版本。不得改目标、缩减口径或关闭规则。同一问题两次失败、无可修复锚点或预算耗尽时返回阻断原因。
3. next=verify_candidate 时调用 verify_candidate(operation_id)。不能用独立试算替代。远端异常保留作业信息，分析并返回失败，禁止直接写文件。
4. next=publish 时调用 sql_candidate(action="publish",operation_id=...)。只有发布后的 PASS 表示成功，列出修复、远端状态和未验证项。若得到 IR 待办交回主 Agent。
