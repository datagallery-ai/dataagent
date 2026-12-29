"""Column enumerations exposed by the de-agent schema tools and DataTaskIR."""

import json
import re
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dataagent.config.strict_yaml import read_yaml
from dataagent.extensions.loading import PythonLoader

PLUGIN = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"
TABLE = "db.orders"
STATUS = "db.orders.status"
CHANNEL = "db.orders.channel"


@pytest.fixture
def recall(tmp_path):
    loader = PythonLoader()
    columns = {
        STATUS: {
            "value_type": "string",
            "column_short_description": "支付状态",
            "column_properties": {"is_primary_key": False},
            "examples": [{"value": "P", "description": "已支付"}],
        },
        CHANNEL: {"value_type": "string", "examples": ["web", {"value": "app"}]},
        "db.orders.id": {"value_type": "bigint"},
    }
    options = {}
    config = {"metadata_recall": options}
    fetch = Mock(return_value=columns)
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path),
        semantic_client=SimpleNamespace(get_table_columns_info=fetch),
        get_plugin_config=lambda _: config,
    )
    runtime = SimpleNamespace(context=context)
    collect = loader.load(PLUGIN, "utils/data_task_ir/inputs.py:collect_evidence")
    project = loader.load(PLUGIN, "utils/evidence.py:model_evidence")

    def lookup(name="get_table_schema", *, table=TABLE):
        return loader.load(PLUGIN, f"tools/metadata.py:{name}").func(table, runtime)

    return SimpleNamespace(
        lookup=lookup,
        config=config,
        options=options,
        columns=columns,
        fetch=fetch,
        ir=lambda: collect(context, {}),
        model=lambda: project(context),
    )


def test_inline_enum_values_and_raw_evidence(recall, tmp_path):
    defaults = read_yaml(PLUGIN / ".plugin.yaml")["params"]["metadata_recall"]
    assert defaults == {"enum_values_enabled": True, "enum_values_max_length": 500}
    original = deepcopy(recall.columns)
    result = recall.lookup()
    recall.fetch.assert_called_once_with(TABLE, limit=1000)
    assert result["data"][STATUS]["enum_values"] == original[STATUS]["examples"]
    assert result["data"][CHANNEL]["enum_values"] == original[CHANNEL]["examples"]
    assert "examples" not in result["data"][STATUS]
    assert result["data"][STATUS]["column_properties"] == {"is_primary_key": False}
    assert result["data"]["db.orders.id"] == {"value_type": "bigint"}
    assert "enum_values_path" not in result
    assert not list(tmp_path.rglob("*.txt"))
    assert json.loads(Path(result["evidence_path"]).read_text())["payload"] == original
    assert recall.columns == original
    assert recall.ir()[0]["output"] == result["data"]


def test_threshold_sums_json_characters_across_columns(recall, tmp_path):
    total = sum(
        len(json.dumps(info["examples"], ensure_ascii=False))
        for info in recall.columns.values()
        if info.get("examples")
    )
    recall.options.update(enum_values_enabled=" TRUE ", enum_values_max_length=str(total))
    assert "enum_values" in recall.lookup()["data"][STATUS]
    recall.options["enum_values_max_length"] = total - 1
    result = recall.lookup("check_table_existence")
    assert result["exists"] is True
    assert f"共 {total} 字符，超过阈值 {total - 1}" in result["enum_values_note"]
    assert "read_file" in result["enum_values_note"]
    path = Path(result["enum_values_path"])
    assert path.parent == tmp_path / "metadata"
    assert path.parent == Path(result["evidence_path"]).parent
    assert re.fullmatch(r"get_table_schema_enum_values_db_orders_[0-9a-f]{8}\.txt", path.name)
    text = path.read_text(encoding="utf-8")
    assert f"序列化总长 {total} 字符" in text
    for column in (STATUS, CHANNEL):
        section = text.split(f"[{column.split('.')[-1]} (string)]\n")[1].split("\n\n")[0]
        assert [json.loads(line) for line in section.splitlines()] == recall.columns[column][
            "examples"
        ]
    assert "[id (" not in text
    assert "已支付" not in json.dumps(result, ensure_ascii=False)
    assert json.loads(Path(result["evidence_path"]).read_text())["payload"] == recall.columns


def test_dump_round_trips_each_typed_entry_on_one_line(recall):
    entries = [
        "A：B",
        {"value": "A", "description": "B"},
        'A\n  - B\r\n[other (string)]\n"quoted"',
        {"value": "1：2", "description": "含义\n  - 第二行", "extra": [1, "1"]},
        "unicode\u2028line\u2029break",
        "0",
        0,
        False,
        None,
    ]
    sample = "foo\n  - bar"
    recall.options["enum_values_max_length"] = 1
    recall.fetch.return_value = {
        STATUS: {"value_type": "string", "examples": entries, "value_description": sample}
    }
    path = Path(recall.lookup()["enum_values_path"])
    lines = path.read_text(encoding="utf-8").split("[status (string)]\n")[1].splitlines()
    assert len(lines) == len(entries) + 1
    restored = [json.loads(line) for line in lines[:-1]]
    assert restored == entries
    assert list(map(type, restored)) == list(map(type, entries))
    assert json.loads(lines[-1].removeprefix("  取值样例：")) == sample


def test_default_offload_reused_by_ir_and_unique_across_calls(recall, tmp_path):
    recall.columns[CHANNEL]["examples"] = [f"channel_{i}" for i in range(100)]
    first = recall.lookup()
    second = recall.lookup()
    paths = {Path(r["enum_values_path"]) for r in (first, second)}
    assert len(paths) == 2
    for result, record in zip((first, second), recall.ir(), strict=True):
        assert record["output"]["enum_values_path"] == result["enum_values_path"]
        assert "channel_99" not in json.dumps(record)
        assert "channel_99" in Path(result["enum_values_path"]).read_text()
    assert set(tmp_path.glob("metadata/*.txt")) == paths
    assert not list(tmp_path.glob("*.txt"))


@pytest.mark.parametrize("enabled", [True, False])
def test_value_description_only_replay(recall, tmp_path, enabled):
    table = "bio_lab.neutralization_data"
    fixture = Path(__file__).parent / "e2e/bio_lab/fixtures/config/metavisor_responses.json"
    columns = json.loads(fixture.read_text(encoding="utf-8"))[f"columns:{table}"]
    recall.fetch.return_value = columns
    samples = [info["value_description"] for info in columns.values()]
    assert sum(map(len, samples)) == 980
    recall.options["enum_values_enabled"] = enabled
    result = recall.lookup(table=table)
    saved = json.loads(Path(result["evidence_path"]).read_text())
    stripped = {
        name: {key: value for key, value in info.items() if key != "value_description"}
        for name, info in columns.items()
    }
    assert result["data"] == stripped
    assert recall.model()[0]["payload"] == stripped
    if enabled:
        assert saved["payload"] == columns
        assert "共 980 字符，超过阈值 500" in result["enum_values_note"]
        path = result["enum_values_path"]
        text = Path(path).read_text(encoding="utf-8")
        assert all(json.dumps(sample, ensure_ascii=False) in text for sample in samples)
        assert recall.ir()[0]["output"] == {"data": stripped, "enum_values_path": path}
    else:
        assert saved["payload"] == recall.ir()[0]["output"] == stripped
        assert "enum_values_path" not in result
        assert not list(tmp_path.rglob("*.txt"))


def test_samples_and_enumerations_share_budget_but_keep_distinct_meanings(recall):
    sample = "P:付款成功|X:"
    recall.columns[STATUS]["value_description"] = sample
    total = len(sample) + sum(
        len(json.dumps(info["examples"], ensure_ascii=False))
        for info in recall.columns.values()
        if "examples" in info
    )
    recall.options["enum_values_max_length"] = total
    inline = recall.lookup()["data"]
    assert inline[STATUS]["enum_values"] == recall.columns[STATUS]["examples"]
    assert inline[STATUS]["value_description"] == sample
    assert recall.ir()[0]["output"] == inline

    recall.options["enum_values_max_length"] = total - 1
    result = recall.lookup("check_table_existence")
    assert "value_description" not in result["data"][STATUS]
    assert "enum_values" not in result["data"][STATUS]
    assert f"共 {total} 字符" in result["enum_values_note"]
    text = Path(result["enum_values_path"]).read_text(encoding="utf-8")
    assert (
        json.loads(text.split("[status (string)]\n")[1].splitlines()[0])
        == recall.columns[STATUS]["examples"][0]
    )
    assert f"取值样例：{json.dumps(sample, ensure_ascii=False)}" in text
    assert recall.ir()[-1]["output"]["data"] == result["data"]
    assert recall.model()[-1]["payload"] == result["data"]


def test_zero_and_false_are_valid_samples(recall):
    recall.fetch.return_value = {
        STATUS: {"value_description": 0},
        CHANNEL: {"value_description": False},
    }
    assert recall.lookup()["data"] == recall.fetch.return_value
    recall.options["enum_values_max_length"] = 5
    result = recall.lookup()
    assert "共 6 字符" in result["enum_values_note"]
    text = Path(result["enum_values_path"]).read_text(encoding="utf-8")
    assert "取值样例：0" in text
    assert "取值样例：false" in text


@pytest.mark.parametrize("enabled", [False, "false", " FALSE "])
def test_disabled_omits_enumerations_from_new_evidence(recall, tmp_path, enabled):
    recall.columns[STATUS]["value_description"] = "P:付款成功"
    recall.options.update(enum_values_enabled=enabled, enum_values_max_length=1)
    result = recall.lookup()
    saved = json.loads(Path(result["evidence_path"]).read_text())
    assert saved["payload"] == result["data"] == recall.ir()[0]["output"]
    assert "examples" not in result["data"][STATUS]
    assert "enum_values" not in result["data"][STATUS]
    assert "value_description" not in result["data"][STATUS]
    assert result["data"][STATUS]["column_short_description"] == "支付状态"
    assert recall.columns[STATUS]["examples"]
    assert not list(tmp_path.rglob("*.txt"))


@pytest.mark.parametrize("tool", ["get_table_schema", "check_table_existence"])
@pytest.mark.parametrize("config", [True, False, None, "enabled", 1, []])
def test_non_mapping_metadata_recall_warns_and_uses_defaults(recall, caplog, tool, config):
    recall.config["metadata_recall"] = config
    result = recall.lookup(tool)
    assert result["data"][STATUS]["enum_values"] == recall.columns[STATUS]["examples"]
    assert "Invalid metadata_recall" in caplog.text
    recall.columns[CHANNEL]["examples"] = ["x" * 500]
    assert "超过阈值 500" in recall.lookup(tool)["enum_values_note"]


@pytest.mark.parametrize("limit", [0, -1, True, False, 2.9, 2.0, "2.9", "1_0", "bad", None])
def test_bad_settings_warn_and_use_defaults(recall, limit, caplog):
    recall.options.update(enum_values_enabled="no", enum_values_max_length=limit)
    recall.fetch.return_value = {STATUS: {"examples": ["x" * 496]}}
    assert "enum_values" in recall.lookup()["data"][STATUS]  # Exactly 500 JSON characters.
    recall.fetch.return_value[STATUS]["examples"] = ["x" * 497]
    assert "共 501 字符，超过阈值 500" in recall.lookup()["enum_values_note"]
    assert "enum_values_enabled" in caplog.text
    assert "enum_values_max_length" in caplog.text


def test_empty_examples_and_missing_table_do_not_offload(recall, tmp_path):
    recall.options["enum_values_max_length"] = 1
    recall.columns[CHANNEL]["examples"] = []
    recall.columns[STATUS]["examples"] = None
    result = recall.lookup()
    assert "enum_values" not in result["data"][STATUS]
    assert "enum_values" not in result["data"][CHANNEL]
    recall.columns.clear()
    assert recall.lookup("check_table_existence")["exists"] is False
    assert not list(tmp_path.rglob("*.txt"))


def test_failed_offload_falls_back_inline(recall, tmp_path, monkeypatch):
    recall.options["enum_values_max_length"] = 1
    original_open = Path.open

    def fail_dump(path, *args, **kwargs):
        if path.suffix == ".txt":
            raise OSError("unwritable")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_dump)
    result = recall.lookup()
    assert "enum_values_path" not in result
    assert result["data"][STATUS]["enum_values"] == recall.columns[STATUS]["examples"]
    assert recall.ir()[0]["output"] == result["data"]
    assert not list(tmp_path.rglob("*.txt"))
