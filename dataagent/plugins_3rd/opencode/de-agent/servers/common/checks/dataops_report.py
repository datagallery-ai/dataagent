"""Render the fixed-shape data-quality report.

The report always has the same eleven sections in the same order.  An empty
section says "（无内容）" instead of disappearing: "the section is absent" and
"the section ran and found nothing" must not look the same.

The renderer is the only place that decides report shape.  Callers pass a
structured ``data`` dict; model-driven judgements (common sense, reconciliation,
self-correction) are already inside it as text/values.
"""

from __future__ import annotations

from typing import Any

from .dataops_examples import format_row
from .dataops_quality import render_metrics_table, render_table_metrics

SECTION_TITLES = (
    "校验概况",
    "校验项执行情况",
    "字段级指标",
    "表级指标",
    "数据示例",
    "各校验项数据示例",
    "正确性违规明细",
    "告警明细",
    "流程型校验明细",
    "自修正结果",
    "交付结论",
)

_CHECK_LABELS = {
    "null_rate": "空值覆盖率",
    "single_value_ratio": "单一值覆盖率",
    "outlier_ratio": "异常值占比",
    "row_count": "数据行数",
    "pk_duplicate_rate": "主键重复率",
    "negative_count": "计数型字段负值占比",
    "common_sense": "常识违规检测",
    "source_reconciliation": "抽样回源比对",
}


def _label(name: str) -> str:
    return _CHECK_LABELS.get(name, name)


def _table(header: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def _section(title: str, body: str) -> str:
    return f"### {title}\n{body.strip() or '（无内容）'}"


def _status_of(name: str, qc: dict[str, Any]) -> tuple[str, str]:
    if name in (qc.get("skipped_checks") or {}):
        return "⚪ 已跳过", str((qc.get("skipped_checks") or {}).get(name) or "")
    if name in (qc.get("failed_checks") or {}):
        return "❌ 未完成", str((qc.get("failed_checks") or {}).get(name) or "")
    return "✅ 完成", ""


def _check_examples_section(qc: dict[str, Any]) -> str:
    examples = qc.get("check_examples") or {}
    sqls = qc.get("sqls") or {}
    if not examples and not sqls:
        return ""
    blocks: list[str] = []
    for name in list(examples) + [n for n in sqls if n not in examples]:
        blocks.append(f"**{_label(name)}**（`{name}`）")
        values = examples.get(name)
        if values:
            blocks.append(f"- 实际查出来的值：{values}")
        sql = sqls.get(name)
        if sql:
            blocks.append("该校验项实际提交的 SQL：\n```sql\n" + str(sql).strip() + "\n```")
    return "\n\n".join(blocks)


def _violation_rows(qc: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for violation in qc.get("violations") or []:
        if not isinstance(violation, dict):
            continue
        rows.append(
            [
                violation.get("rule", ""),
                violation.get("field", ""),
                violation.get("severity", ""),
                violation.get("message", ""),
                violation.get("evidence", ""),
                violation.get("suggestion", ""),
            ]
        )
    return rows


def _flow_section(qc: dict[str, Any]) -> str:
    notes = qc.get("flow_notes") or {}
    if not notes:
        return ""
    blocks: list[str] = []
    for name, note in notes.items():
        if not isinstance(note, dict):
            blocks.append(f"- {_label(name)}：{note}")
            continue
        status = note.get("status") or "unknown"
        parts = [f"- **{_label(name)}**：状态={status}"]
        for key in ("sampled_rows", "violations", "matched_rows", "compared_fields", "note"):
            if key in note:
                parts.append(f"  - {key}：{note[key]}")
        rows = note.get("rows") or []
        if rows:
            parts.append("  - 抽样到的实际数据：")
            for index, row in enumerate(rows[:20], start=1):
                parts.append(f"    - 第 {index} 行：{format_row(row)}")
        comparisons = note.get("comparisons") or []
        if comparisons:
            parts.append("  - 逐行比对明细：")
            for index, comparison in enumerate(comparisons[:10], start=1):
                parts.append(f"    - 第 {index} 行：{comparison}")
        blocks.append("\n".join(parts))
    return "\n".join(blocks)


def _self_correct_section(data: dict[str, Any]) -> str:
    self_correct = data.get("self_correct") or {}
    if not self_correct:
        return "（未执行自修正）"
    if self_correct.get("converged"):
        return f"- ✅ 自修正成功（第 {self_correct.get('rounds', 1)} 轮）"
    if self_correct.get("ran"):
        return (
            f"- ⚠️ 自修正未收敛（已执行 {self_correct.get('rounds', 0)} 轮）\n"
            f"- 原因：{self_correct.get('message') or '复检仍有 error 级违规'}"
        )
    return f"- 未执行：{self_correct.get('message') or '没有可写回的交付文件'}"


def _conclusion_section(data: dict[str, Any], qc: dict[str, Any]) -> str:
    lines: list[str] = []
    skipped = qc.get("skipped_checks") or {}
    failed = qc.get("failed_checks") or {}
    violations = [item for item in (qc.get("violations") or []) if isinstance(item, dict)]
    errors = [item for item in violations if item.get("severity") == "error"]

    if failed:
        lines.append(f"- ❌ {len(failed)} 项校验未跑完：{'、'.join(failed)}")
    if skipped:
        lines.append(f"- ⚪ {len(skipped)} 项校验因信息不足被跳过：{'、'.join(skipped)}")
    if not failed and not skipped and qc.get("metrics_computed"):
        lines.append("- ✅ 校验项全部跑完")
    if errors:
        lines.append(f"- ❌ 仍有 {len(errors)} 处 **error 级违规**未解决")
        lines.append("- **本表不建议直接交付**：请先修正上述 error 级违规并重新执行数据校验")
    elif not failed and qc.get("metrics_computed"):
        lines.append("- ✅ 未发现 error 级违规")

    if data.get("needs_manual_review"):
        lines.append("- ⚠️ 需要人工复核")
    if data.get("persisted_report"):
        lines.append(f"- 结论已落盘：`{data['persisted_report']}`")
    return "\n".join(lines)


def _summary(data: dict[str, Any], qc: dict[str, Any]) -> str:
    mode = "直连真实表" if data.get("mode") == "direct_table" else "试算临时表"
    ok = qc.get("ok")
    head = "数据正确性校验全部通过" if ok else "数据正确性校验存在告警/违规"
    if qc.get("failed_checks") or qc.get("partial") or qc.get("metrics_computed") is False:
        head = "校验未完成" if qc.get("metrics_computed") else "未产出质量结论"
    elif ok is None:
        head = "数据正确性校验未执行（mock 或跳过）"
    parts = [f"【数据校验】{mode}，{head}。"]
    checks = qc.get("checks") or data.get("checks") or []
    if checks:
        parts.append(
            f"（校验项：{'、'.join(checks)}；采样 {qc.get('sample_size') or data.get('sample_size') or '—'} 行）"
        )
    skipped = qc.get("skipped_checks") or {}
    failed = qc.get("failed_checks") or {}
    if skipped:
        parts.append(
            f"{len(skipped)} 项校验因信息不足被跳过（{'、'.join(skipped)}）"
            "—— 这些项没有产出任何结论。"
        )
    if failed:
        parts.append(
            f"{len(failed)} 项校验未跑完（{'、'.join(failed)}）"
            "—— 未跑完的校验项没有产出结论，不等于校验通过。"
        )
    return " ".join(parts)


def render_fixed_report(data: dict[str, Any]) -> str:
    """Render the eleven fixed sections from a structured result dict."""
    qc = data.get("quality_check") or {}
    details = qc.get("details") or {}
    table_metrics = qc.get("table_metrics") or {}
    sample_rows = qc.get("sample_rows") or []
    checks = qc.get("checks") or data.get("checks") or []
    correctness = data.get("correctness_checks") or []

    target = data.get("target_table") or "—"
    temp_table = data.get("temp_table")
    mode = "直连真实表（只读）" if data.get("mode") == "direct_table" else "试算临时表"
    object_line = f"目标表 `{target}`"
    if temp_table and data.get("mode") != "direct_table":
        object_line += f"（试算临时表 `{temp_table}`）"

    overview_rows = [
        ["校验对象", object_line],
        ["校验方式", mode],
        ["采样行数", qc.get("sample_size") or data.get("sample_size") or "—"],
        ["分区条件", data.get("partition_filter") or "—"],
        ["主键列", "、".join(data.get("primary_key_columns") or []) or "未提供"],
        ["质量校验项", "、".join(checks) or "—"],
        ["正确性校验项", "、".join(correctness) or "—"],
        [
            "违规统计",
            f"{sum(1 for v in (qc.get('violations') or []) if isinstance(v, dict) and v.get('severity') == 'error')} 处 error 级、"
            f"{sum(1 for v in (qc.get('violations') or []) if isinstance(v, dict) and v.get('severity') == 'warning')} 处 warning 级",
        ],
    ]

    execution_rows: list[list[Any]] = []
    for name in list(checks) + [n for n in correctness if n not in checks]:
        status, reason = _status_of(name, qc)
        example = (qc.get("check_examples") or {}).get(name) or ""
        execution_rows.append([f"{_label(name)}（`{name}`）", status, example or "—", reason])

    sample_table = ""
    if sample_rows:
        columns = list(sample_rows[0].keys())
        sample_table = _table(
            ["行"] + columns,
            [
                [index] + [row.get(column, "") for column in columns]
                for index, row in enumerate(sample_rows[:20], start=1)
            ],
        )

    sections = [
        _section("校验概况", _table(["项", "值"], overview_rows)),
        _section(
            "校验项执行情况",
            _table(["校验项", "状态", "实际查出来的值", "说明"], execution_rows),
        ),
        _section(
            "字段级指标",
            render_metrics_table(details, qc.get("warnings") or []),
        ),
        _section("表级指标", render_table_metrics(table_metrics)),
        _section("数据示例", sample_table),
        _section("各校验项数据示例", _check_examples_section(qc)),
        _section(
            "正确性违规明细",
            _table(
                ["规则", "字段", "级别", "结论", "证据", "修正建议"],
                _violation_rows(qc),
            )
            if _violation_rows(qc)
            else "",
        ),
        _section(
            "告警明细",
            "\n".join(f"- {warning}" for warning in (qc.get("warnings") or [])),
        ),
        _section("流程型校验明细", _flow_section(qc)),
        _section("自修正结果", _self_correct_section(data)),
        _section("交付结论", _conclusion_section(data, qc)),
    ]

    return "\n\n".join([_summary(data, qc), *sections])
