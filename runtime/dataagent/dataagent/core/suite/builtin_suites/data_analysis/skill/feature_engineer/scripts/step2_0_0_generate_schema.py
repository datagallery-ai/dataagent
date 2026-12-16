#!/usr/bin/env python3
"""Build the ``schema_resolution.json`` skeleton for step2_0_0.

Resolves roles from ``step1_0_sampling_plan.json`` (the machine-readable authority for
the user table / user key / label contract) plus ``step1_output_meta.json`` +
``step1_sample_stats.json``: ``source_tables`` (with per-table ``table_type`` /
``user_key``), ``user_table``, ``user_id``, ``label``, ``age``, ``gender`` and the
user-id alias set. Roles that require profiling stay unresolved until step2_0_2
completes the file.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent

_DEFAULT_USER_ID_ALIASES = ("user_id", "user_key", "userid", "uid", "cust_id", "customer_id")
_AGE_ALIASES = ("age", "age_range", "user_age", "年龄", "年龄段")
_GENDER_ALIASES = ("gender", "sex", "user_gender", "性别")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"无法读取 {path}：{exc}") from exc
    if not isinstance(value, dict):
        raise SystemExit(f"{path} 必须包含一个 JSON 对象")
    return value


def _add_alias(aliases: list[str], seen: set[str], value: Any) -> None:
    name = str(value or "").strip()
    if name and name not in seen:
        seen.add(name)
        aliases.append(name)


def _role_aliases(meta: dict[str, Any], role: str, scene_binding: dict[str, Any] | None = None) -> list[str]:
    """Return ordered, de-duplicated aliases for a role (meta → scene binding → built-in)."""
    binding = scene_binding if isinstance(scene_binding, dict) else {}
    aliases: list[str] = []
    seen: set[str] = set()

    if role == "user_id":
        for item in (meta.get("column_aliases") or {}).get("user_id_columns") or []:
            _add_alias(aliases, seen, item)
        for item in binding.get("user_id_aliases") or []:
            _add_alias(aliases, seen, item)
        for item in _DEFAULT_USER_ID_ALIASES:
            _add_alias(aliases, seen, item)
    elif role == "label":
        _add_alias(aliases, seen, "label")
        for item in binding.get("label_column_aliases") or []:
            _add_alias(aliases, seen, item)
    elif role == "age":
        for item in _AGE_ALIASES:
            _add_alias(aliases, seen, item)
    elif role == "gender":
        for item in _GENDER_ALIASES:
            _add_alias(aliases, seen, item)
    return aliases


def _user_id_aliases(meta: dict[str, Any]) -> list[str]:
    return _role_aliases(meta, "user_id")


def _projection_table_items(stats: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize ``stats.projection_tables`` to a list of dicts.
    """
    raw = stats.get("projection_tables")
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        items: list[dict[str, Any]] = []
        for name, info in raw.items():
            item: dict[str, Any] = {"table": str(name)}
            if isinstance(info, dict):
                item.update(info)
            elif info is not None:
                item["rows"] = info
            items.append(item)
        return items
    return []


def _columns(meta: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for table in meta.get("tables") or []:
        if not isinstance(table, dict) or not table.get("name"):
            continue
        result[str(table["name"]).strip()] = [
            col for col in (table.get("columns") or []) if isinstance(col, dict) and col.get("name")
        ]
    return result


def _column_alias(names: set[str], aliases: tuple[str, ...] | list[str]) -> str | None:
    lowered = {name.lower(): name for name in names}
    for alias in aliases:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    return None


def build_skeleton(
    meta: dict[str, Any],
    stats: dict[str, Any],
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the schema skeleton.

    Authority order for the key roles — the sampling plan first, alias matching second:

    * ``user_table`` ← ``plan.sampling_sources.user_table`` (fallback: projection type
      ``user_table``, then the first meta table)
    * ``user_id`` ← ``plan.keys.user_key`` (validated against the meta column list),
      else the alias match (meta ``column_aliases.user_id_columns`` → scene binding →
      built-in defaults — ``usid``-style keys are NOT in the defaults, which is exactly
      why the plan is the primary source)
    * ``source_tables[].user_key`` ← per-table stats value, else ``plan.keys.user_key``
      for ``user_table`` / ``user_keyed`` tables
    * ``label`` ← alias match on the delivered user table's columns (the delivered
      table always carries the normalized ``label`` column per the step1_3/1_5
      contract); the plan's ``keys.label_column`` is the RAW source label column and
      must never be bound here.
    """
    plan = plan if isinstance(plan, dict) else {}
    keys = plan.get("keys") if isinstance(plan.get("keys"), dict) else {}
    plan_user_table = str((plan.get("sampling_sources") or {}).get("user_table") or "").strip()
    plan_user_key = str(keys.get("user_key") or "").strip()

    columns_by_table = _columns(meta)
    scene_binding = stats.get("scene_binding") if isinstance(stats.get("scene_binding"), dict) else {}

    projection_tables = _projection_table_items(stats)
    source_tables: list[dict[str, Any]] = []
    user_table: str | None = None

    for item in projection_tables:
        table_name = str(item.get("table") or "").strip()
        if not table_name:
            continue
        table_type = str(item.get("type") or "").strip()
        source_tables.append(
            {
                "table_name": table_name,
                "table_type": table_type,
                "user_key": str(item.get("user_key") or "").strip() or None,
            }
        )
        if table_type == "user_table" and user_table is None:
            user_table = table_name

    if plan_user_table:
        user_table = plan_user_table
    if user_table is None:
        user_table = next(iter(columns_by_table), None)

    user_columns = columns_by_table.get(user_table or "", [])
    column_names = {str(col.get("name") or "").strip() for col in user_columns}

    user_id = _column_alias(column_names, _user_id_aliases(meta)) if column_names else None
    if plan_user_key:
        user_id = plan_user_key
    label = _column_alias(column_names, _role_aliases(meta, "label", scene_binding)) if column_names else None
    age = _column_alias(column_names, _role_aliases(meta, "age", scene_binding)) if column_names else None
    gender = _column_alias(column_names, _role_aliases(meta, "gender", scene_binding)) if column_names else None

    for table in source_tables:
        if not table.get("user_key") and plan_user_key and table.get("table_type") in (
            "user_table",
            "user_keyed",
        ):
            table["user_key"] = plan_user_key

    for table in source_tables:
        if table["table_name"] == user_table and not table.get("user_key"):
            table["user_key"] = user_id

    user_id_aliases = _user_id_aliases(meta)
    if plan_user_key and plan_user_key not in user_id_aliases:
        user_id_aliases = [plan_user_key, *user_id_aliases]

    return {
        "scene_id": stats.get("scene_id") or plan.get("scene_id") or "",
        "source_database": stats.get("source_database") or plan.get("source_database"),
        "output_database": stats.get("output_database") or plan.get("output_database"),
        "scene_binding": scene_binding,
        "user_table": user_table,
        "user_id": user_id,
        "label": label,
        "age": age,
        "gender": gender,
        "entity_key": None,
        "user_id_columns": user_id_aliases,
        "source_tables": source_tables,
        "key_validation": {},
    }


def _resolve_plan_path(value: str | Path | None) -> Path | None:
    if value is None:
        return None
    path = Path(value)
    return path if path.is_file() else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the schema_resolution.json skeleton for step2_0_0")
    parser.add_argument("--meta", type=Path, required=True, help="path to step1_output_meta.json")
    parser.add_argument("--stats", type=Path, required=True, help="path to step1_sample_stats.json")
    parser.add_argument("--schema", type=Path, required=True, help="path to schema_resolution.json")
    parser.add_argument(
        "--plan",
        type=Path,
        default=None,
        help="path to step1_0_sampling_plan.json（user_id/label/user_key 的权威来源）",
    )
    args = parser.parse_args()

    meta = _read_json(args.meta)
    stats = _read_json(args.stats)
    plan_path = _resolve_plan_path(args.plan)
    if plan_path is None:
        raise SystemExit(
            "缺 step1_0_sampling_plan.json（--plan）：采样计划是 user_id / user_table / "
            "user_key 的权威来源（keys 段机器可读），没有它骨架只能靠语义列别名猜，"
            "语义服务缺失时必塌。先从 Sampling 阶段产物区复制 step1_0_sampling_plan.json "
            "到当前工作区再重跑。"
        )
    plan = _read_json(plan_path)
    schema = build_skeleton(meta, stats, plan)

    tables = len(schema.get("source_tables") or [])
    todo_roles = [
        role
        for role in ("user_table", "user_id", "label", "age", "gender")
        if not schema.get(role)
    ]
    if not schema.get("user_table") or not schema.get("user_id") or not schema.get("label"):
        raise SystemExit(
            "骨架缺少必需角色"
            f"（未解析：{', '.join(todo_roles)}）；已核对 plan/meta/stats 三份输入。"
            "label 未解析通常是 step1_output_meta.json 缺少交付表追加的归一化 label 列"
            "（step1_5 应按 step1_3 的投影补列）：回到 step1_5 补列后重跑本脚本。"
            "禁止凭取值把其他列（如源标签列）绑成 label 角色；本次未写出 "
            f"{args.schema}，避免半成品文件流入后续步骤。"
        )

    args.schema.parent.mkdir(parents=True, exist_ok=True)
    args.schema.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"已写出 {args.schema}：tables={tables} "
        f"user_table={schema.get('user_table')} user_id={schema.get('user_id')} label={schema.get('label')}"
    )


if __name__ == "__main__":
    main()
