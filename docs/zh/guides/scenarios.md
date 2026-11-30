<a name="scenarios"></a>

# 选择案例并准备示例数据

从业务任务选择路径，再按“准备数据 → 选择 YAML → 启动 Server / TUI → 提问 → 核对产物和轨迹”跑通完整任务。前两个案例共用同一个 `nl2sql` 插件和五笔订单样例；de-agent 案例使用已有企业元数据生成工程 SQL。

<a name="choose-a-scenario"></a>

## 选择执行路径

| 场景 | 适合的问题 | 配置与执行方式 | 阅读入口 |
| --- | --- | --- | --- |
| NL2SQL 专用查询 | 问题已经明确，需要 SQL 与结构化查询结果 | `dataagent.entry: nl2sql`，直接运行编译型 SQL 工作流 | [用自然语言查订单并导出 CSV](sqlite-tutorial.md) |
| 主子代理数据分析 | 查询后还要读数据、比较结果并写报告 | `entry: null` 或省略，主 Agent 通过 `task` 委派 `nl2sql` 后继续分析 | [比较各地区销售额并生成报告](nl2sql-parent.md) |
| de-agent 数据工程 | 根据已登记元数据生成建表、INSERT 或加列 SQL 文件 | 启用 `de-agent`，由主 Agent 编排元数据召回、SQL 生成和检查 | [根据元数据生成建表与加列 SQL](de-agent-tutorial.md) |

前两种路径都启用 `plugins.enabled: [nl2sql]`，业务参数都在 `plugins.config.nl2sql`。`nl2sql-react` 是另一插件，不是这里主子结构的名称。de-agent 的默认 SQL 链只生成工程 SQL，不能套用下面的 CSV 预期；它的服务与执行边界以对应案例为准。

<a name="shared-data"></a>

## 公共 SQLite 数据与预期结果

两个 NL2SQL 案例使用 `orders(id, region, amount_cents)`：

| 订单 | 地区 | 金额，分 |
| --- | --- | --- |
| 1 | north | 1200 |
| 2 | south | 1700 |
| 3 | north | 3300 |
| 4 | south | 600 |
| 5 | east | 800 |

模型执行地区汇总后，实际 CSV 应为：

```csv
region,total_cents
north,4500
south,2300
east,800
```

总额为 `7600` 分，`north` 排第一。下面的数据准备只核对样例库，不调用模型，也不生成 DataAgent 的 CSV 或 Trace；案例运行后的真实产物需要另外检查。

<a name="prepare-sample-data"></a>

## 不调用模型，先准备公共数据

在源码仓库根目录的 Bash 终端执行，只使用 `python3` 标准库。每次执行都创建新的临时数据目录，导出独立 Home 与数据库、schema 的绝对路径：

```bash
export DATAAGENT_CASE_ROOT="$(mktemp -d)"
export DATAAGENT_HOME="$DATAAGENT_CASE_ROOT/home"
export DATAAGENT_TUTORIAL_SQLITE="$DATAAGENT_CASE_ROOT/orders.sqlite"
export DATAAGENT_TUTORIAL_SCHEMA="$DATAAGENT_CASE_ROOT/orders-schema.md"
python3 - <<'PYDATA'
import os
import sqlite3
from contextlib import closing
from pathlib import Path

schema = """CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    region TEXT NOT NULL,
    amount_cents INTEGER NOT NULL
);"""
orders = [("north", 1200), ("south", 1700), ("north", 3300), ("south", 600), ("east", 800)]
database = Path(os.environ["DATAAGENT_TUTORIAL_SQLITE"])
schema_file = Path(os.environ["DATAAGENT_TUTORIAL_SCHEMA"])
with closing(sqlite3.connect(database)) as connection, connection:
    connection.execute(schema)
    connection.executemany("INSERT INTO orders (region, amount_cents) VALUES (?, ?)", orders)
    totals = connection.execute(
        "SELECT region, SUM(amount_cents) AS total_cents FROM orders "
        "GROUP BY region ORDER BY total_cents DESC, region ASC"
    ).fetchall()
assert totals == [("north", 4500), ("south", 2300), ("east", 800)]
schema_file.write_text(schema + "\n", encoding="utf-8")
print("Home:", os.environ["DATAAGENT_HOME"])
print("Database:", database)
print("Schema:", schema_file)
print("Verified sample totals:", totals)
PYDATA
```

保留这个终端，后续在**同一个终端**启动 Server，使它继承这些变量。`DATAAGENT_TUTORIAL_SQLITE` 与 `DATAAGENT_TUTORIAL_SCHEMA` 正是两份样例 YAML 引用的值；Home 在 Server 启动时按需初始化。数据目录必须保留到任务完成并保存所需产物之后。

Python / TUI 依赖与模型连接按[完成第一次提问](../quick-start.md)、[手动源码部署](deploy-source-manual.md)准备。模型变量可放在仓库根 `.env`，启动时用 `--env-file .env`；进程中非空同名值优先。数据准备本身不需要这些模型变量。

<a name="run-and-inspect"></a>

## 启动、提问与查证

准备完数据后，进入[用自然语言查订单并导出 CSV · 启动 Server、连接 TUI 并提问](sqlite-tutorial.md#server-and-tui)或[比较各地区销售额并生成报告 · 启动 Server、连接 TUI 并提问](nl2sql-parent.md#server-and-tui)，使用对应 YAML 启动 Server，另开终端用 TUI 的 `--runtime-url` 连接。按当前 Server/TUI 会话的实际线程 ID 定位产物，不套用 SDK 演示的固定线程名。

从一种入口切换到另一种时，停止原 Server 并重新执行数据准备以选择新的 Home，或使用独立 Home 和空闲端口。不要在两种图之间恢复同一条 Checkpoint。

| 想确认什么 | 查看依据 |
| --- | --- |
| 生效的入口与字段合并 | 启动使用的 `--config`，结合[配置加载顺序与覆盖规则 · 先确定读取哪些文件](configuration-merge.md#select-participating-files) |
| 查询是否正确 | 当前会话实际 CSV 的表头、排序和三条汇总值 |
| 是否真的委派并继续分析 | `task(nl2sql)`、子代理返回、主代理读取 CSV 和写报告的证据 |
| 哪一步失败 | 当前 Server Home 的 `runtime/logs/backend.log` 与[故障排查](troubleshooting.md) |
| 模型和工具的调用关系 | 当前会话的[用执行轨迹对接评测框架](trace-evaluation.md) |

两篇案例末尾另有可选 SDK 自动验证脚本，它们会独立准备数据并实际运行模型，不是正常 Server/TUI 流程的数据准备前置步骤。Server 与 SDK 的持久化差异见[用 SQLite 检查会话记录](session-storage.md)。
