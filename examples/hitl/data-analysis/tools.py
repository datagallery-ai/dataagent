"""工具负责计算和落盘，交互全部由 .plugin.yaml 声明的策略处理。"""

import csv
import json
import sqlite3
from contextlib import closing
from datetime import date
from typing import Literal
from uuid import uuid4

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langgraph.types import Command
from orders import SOURCES, clean_orders, pending_issue, profile

from dataagent import AgentContext, check_read_only_sql, read_plugin_state, update_plugin_state


def result(runtime, content, **changes):
    """让模型看到工具结果，也让后续策略可以直接读取结构化数据。"""
    message = ToolMessage(
        content=json.dumps(content, ensure_ascii=False), tool_call_id=runtime.tool_call_id
    )
    return Command(update={"messages": [message], **update_plugin_state("data-analysis", changes)})


def profile_orders(source: Literal["online", "offline"], runtime: ToolRuntime[AgentContext]):
    """检查单个数据源近 30 天的原始订单。两个来源可以并行调用。"""
    state = read_plugin_state(runtime.state, "data-analysis")
    scope = state.get("choices", {}).get("scope", "both")
    if scope not in {"both", source}:
        return "该来源不在用户本次选择的范围内。"
    summary = profile(source, date.today().isoformat())
    return result(runtime, {"source": source, **summary}, profiles={source: summary})


def run_sql(sql, state, include_outliers):
    """每次重建独立的内存库，模型只能执行一条只读查询。"""
    if check_read_only_sql(sql, dialect="sqlite").blocked:
        raise ValueError("仅允许一条 SQLite SELECT 查询。")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("""CREATE TABLE orders (
            source TEXT, order_id TEXT, paid_date TEXT, region TEXT, store_region TEXT,
            amount INTEGER, paid INTEGER, refund INTEGER, status TEXT, revision INTEGER,
            is_outlier INTEGER)""")
        # 在查询时记录清洗摘要，交付时仍能准确说明这一版数据的来源。
        summaries = []
        for source, profile_data in state["profiles"].items():
            cleaned = clean_orders(source, state, include_outliers=include_outliers)
            unknown = sum(row["region"] == "未知地区" for row in cleaned)
            summaries.append(
                f"{SOURCES[source]}原始 {profile_data['rows']} 条，清洗后 {len(cleaned)} 条，"
                f"其中 {unknown} 条地区未知。"
            )
            db.executemany(
                """INSERT INTO orders VALUES (
                    :source, :order_id, :paid_date, :region, :store_region, :amount,
                    :paid, :refund, :status, :revision, :is_outlier)""",
                cleaned,
            )
        db.execute("PRAGMA query_only = ON")
        # 防止误写笛卡尔积或无限递归查询。
        db.set_progress_handler(lambda: 1, 1_000_000)
        cursor = db.execute(sql)
        columns = [column[0] for column in cursor.description]
        rows = [list(row) for row in cursor.fetchmany(201)]
        if len(rows) > 200:
            raise ValueError("演示仅支持 200 行以内的结果，请先汇总。")
        json.dumps(rows, allow_nan=False)
        return {
            "columns": columns,
            "rows": rows,
            "sql": sql,
            "include_outliers": include_outliers,
            "summary": "\n".join(summaries),
        }


def query_orders(sql: str, runtime: ToolRuntime[AgentContext], include_outliers: bool = False):
    """对本轮已检查并清洗的 orders 表运行 SQLite SELECT，返回列名和行。仅在用户要求比较被排除的大额订单时设置 include_outliers=true。"""
    state = read_plugin_state(runtime.state, "data-analysis")
    if not state.get("profiles"):
        return result(runtime, {"error": "请先调用 profile_orders 检查所需来源。"}, query={})
    remaining = pending_issue(state)
    if remaining:
        return result(runtime, {"error": remaining}, query={})
    try:
        query = run_sql(sql, state, include_outliers)
    except (sqlite3.Error, ValueError, TypeError) as error:
        return result(runtime, {"error": str(error)}, query={})
    return result(runtime, query, query=query)


def write_report(analysis: str, runtime: ToolRuntime[AgentContext]):
    """交付最近一次成功查询的 CSV 和 Markdown 分析。analysis 须为基于查询结果的正文。"""
    state = read_plugin_state(runtime.state, "data-analysis")
    query = state.get("query")
    if not query or not analysis.strip():
        return "请先完成查询并根据结果撰写报告。"
    outputs = runtime.context.session.outputs
    outputs.mkdir(parents=True, exist_ok=True)
    version = uuid4().hex[:10]
    csv_path = outputs / f"orders-{version}.csv"
    report_path = outputs / f"report-{version}.md"
    with csv_path.open("x", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(query["columns"])
        writer.writerows(query["rows"])
    scope = "包含大额订单的对比分析" if query["include_outliers"] else "按清洗决定执行"
    with report_path.open("x", encoding="utf-8") as file:
        file.write(
            f"{analysis.strip()}\n\n## 数据清洗\n\n{query['summary']}\n\n## 查询 SQL\n\n{scope}\n\n~~~sql\n{query['sql']}\n~~~\n"
        )
    report = {
        "csv": csv_path.name,
        "markdown": report_path.name,
        "rows": len(query["rows"]),
        "summary": query["summary"],
    }
    return result(runtime, report, report=report)
