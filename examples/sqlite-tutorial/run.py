"""Run the SQLite tutorial and verify the CSV written by DataAgent."""

import argparse
import asyncio
import csv
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import mkdtemp

from dataagent import LaunchOptions, create_agent, prepare_runtime

SCHEMA = """
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    region TEXT NOT NULL,
    amount_cents INTEGER NOT NULL
);
""".strip()
ORDERS = [("north", 1200), ("south", 1700), ("north", 3300), ("south", 600), ("east", 800)]
EXPECTED_CSV = [
    ["region", "total_cents"],
    ["north", "4500"],
    ["south", "2300"],
    ["east", "800"],
]
QUESTION = (
    "Using orders, group by region and sum amount_cents for all orders. "
    "Return exactly two columns named region and total_cents, in that order. "
    "Sort by total_cents descending and region ascending."
)


def prepare_case(env_file: Path | None, *, config_name: str, thread_id: str):
    """Prepare shared sample data and an isolated Home for either documented case."""
    directory = Path(mkdtemp(prefix="dataagent-sqlite-")).resolve()
    database = directory / "orders.sqlite"
    schema = directory / "orders-schema.md"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(SCHEMA)
        connection.executemany("INSERT INTO orders (region, amount_cents) VALUES (?, ?)", ORDERS)
    schema.write_text(SCHEMA + "\n", encoding="utf-8")

    os.environ.update(
        DATAAGENT_HOME=str(directory / "home"),
        DATAAGENT_TUTORIAL_SQLITE=str(database),
        DATAAGENT_TUTORIAL_SCHEMA=str(schema),
    )
    source_config = Path(__file__).parent / config_name
    import importlib.util
    import json

    from dataagent import read_yaml

    helper_spec = importlib.util.spec_from_file_location(
        "example_copy_plugin", Path(__file__).parents[1] / "copy_plugin.py"
    )
    helper = importlib.util.module_from_spec(helper_spec)
    helper_spec.loader.exec_module(helper)
    data = read_yaml(source_config)
    plugin_id = data["plugins"]["enabled"][0]
    source_root = source_config.parent / data["plugins"]["paths"][0]
    target = directory / "plugins" / plugin_id
    target.mkdir(parents=True)
    (target / ".plugin.yaml").write_text((source_root / ".plugin.yaml").read_text())
    import dataagent

    helper.copy_plugin(Path(dataagent.__file__).parent / "plugins/nl2sql", target)
    data["plugins"]["paths"] = [str(target)]
    config = directory / "config.yaml"
    config.write_text(json.dumps(data))
    print(f"Home: {directory / 'home'}")
    print(f"Database: {database}")
    print(f"Schema: {schema}")
    print(f"Config: {config}")
    print(f"Thread: {thread_id}")
    runtime = prepare_runtime(
        LaunchOptions(
            config=config,
            env_file=env_file,
            init_home=True,
        )
    )
    session = runtime.paths.for_session(thread_id)
    print(f"Outputs: {session.outputs}")
    print(f"Traces: {session.traces}")
    return runtime, session


def verify_result_file(result_file: Path) -> None:
    """Read the actual NL2SQL output and compare its rows with the sample totals."""
    meta_file = result_file.with_suffix(".meta.json")
    metadata = json.loads(meta_file.read_text(encoding="utf-8"))
    with result_file.open(encoding="utf-8", newline="") as file:
        rows = list(csv.reader(file))
    if rows != EXPECTED_CSV:
        raise SystemExit(f"Unexpected result in {result_file}: {rows}")

    print(f"SQL: {metadata['sql']}")
    print(f"CSV: {result_file}")
    print(f"Metadata: {meta_file}")
    print(result_file.read_text(encoding="utf-8").rstrip())
    print("Verified: 3 region totals")


async def main(env_file: Path | None) -> None:
    runtime, _ = prepare_case(env_file, config_name="config.yaml", thread_id="sqlite-tutorial")
    async with create_agent(runtime) as agent:
        result = await agent.ainvoke(
            {"messages": [("user", QUESTION)]},
            config={"configurable": {"thread_id": "sqlite-tutorial"}},
        )
    answer = json.loads(result["messages"][-1].content)
    if answer.get("error") or answer.get("result_file_error") or not answer.get("result_file"):
        raise SystemExit(f"DataAgent did not return a CSV: {answer}")
    verify_result_file(Path(answer["result_file"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Env file containing LLM_* settings")
    asyncio.run(main(parser.parse_args().env_file))
