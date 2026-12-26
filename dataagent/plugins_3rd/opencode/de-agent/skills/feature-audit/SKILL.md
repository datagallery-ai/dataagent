---
name: feature-audit
description: 独立命名或词根验证。核查特征是否已开发时使用 check-feature-developed。
---

- 独立命名遵循 `sql-rules/references/ddl_rules.md`，本地提供 `readbook` 时查阅对应命名规范。仅按用户要求输出名称或 DDL，无需生成 INSERT。
- 仅查词根时按同一规范拆分复合名、补充中文描述并分批调用 `validate_word_roots`。按原字段还原结果，对未命中项结合业务语义给出候选和理由。推荐不代表通过，跳过时说明缺失的词典。
