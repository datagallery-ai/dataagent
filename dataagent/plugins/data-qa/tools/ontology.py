"""Database schema tool backed by the host-owned semantic client."""

import asyncio

from langchain.tools import ToolRuntime
from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlparse import lexer, tokens

from dataagent import AgentContext


class OntologyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    database: str = Field(min_length=1)

    @field_validator("database")
    @classmethod
    def nonblank_database(cls, value):
        if not value.strip():
            raise ValueError("ontology database must not be blank")
        return value


def _join_description(expression, database):
    # Only shorten a database qualifier in a three-part identifier. Keep SQL literals intact.
    parts = list(lexer.tokenize(expression))
    for index in range(len(parts) - 4):
        kind, value = parts[index]
        if (
            kind in (tokens.Name, tokens.Literal.String.Symbol, tokens.Keyword)
            and value.strip('"`[]') == database
            and parts[index + 1][1] == "."
            and parts[index + 3][1] == "."
        ):
            parts[index] = parts[index + 1] = (None, "")
    return "".join(value for _, value in parts)


def _table_relations(candidates, tables, database):
    grouped = {}
    for item in candidates or []:
        if not isinstance(item, dict):
            continue
        source = (item.get("src") or "").rpartition(".")[0]
        if source not in tables:
            continue
        condition = _join_description((item.get("expression") or "").strip(), database)
        for column in item.get("target_column") or []:
            target = column.rpartition(".")[0]
            if target not in tables or source == target:
                continue
            pair = (tables[source], tables[target])
            _, conditions = grouped.setdefault(pair, (item.get("rel_type") or "", []))
            if condition and condition not in conditions:
                conditions.append(condition)
    return [
        {
            "source": source,
            "relation": f"{source}关联到{target}",
            "target": target,
            "cardinality": cardinality,
            "description": "；".join(conditions),
        }
        for (source, target), (cardinality, conditions) in sorted(grouped.items())
    ]


@tool
async def get_ontology_description_tool(runtime: ToolRuntime[AgentContext]) -> dict:
    """Get the configured database's tables, columns and join relationships."""
    database = OntologyConfig.model_validate(runtime.context.get_plugin_config("data-qa")).database
    client = runtime.context.semantic_client
    if client is None:
        raise ValueError("get_ontology_description_tool requires a semantic client")
    tables = await asyncio.to_thread(client.get_table_list, database, limit=1000)
    if tables is None:
        tables = []
    if not isinstance(tables, list):
        raise ToolException("Semantic service table list must be a list")
    table_metadata = {
        name: meta for item in tables if isinstance(item, dict) for name, meta in item.items()
    }
    names = {name: name.removeprefix(f"{database}.") for name in sorted(table_metadata)}
    descriptions = []
    columns = {}
    for name, short_name in names.items():
        meta = table_metadata[name]
        description = (
            meta.get("table_description_enhanced") or meta.get("table_description", "")
            if isinstance(meta, dict)
            else meta
        )
        descriptions.append({short_name: description})
        fields = await asyncio.to_thread(client.get_table_columns_info, name, limit=1000)
        columns[short_name] = {
            f"{short_name}.{column.rsplit('.', 1)[-1]}": (
                field.get("column_short_description") or field.get("column_description", "")
                if isinstance(field, dict)
                else field
            )
            for column, field in sorted((fields or {}).items())
        }
    candidates = await asyncio.to_thread(client.get_joinable_tables, list(names)) if names else []
    return {
        "tables": descriptions,
        "columns": columns,
        "joins": _table_relations(candidates, names, database),
    }
