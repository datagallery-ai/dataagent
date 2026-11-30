"""Independent caller business options with shared MCP and native invocation scopes."""

import asyncio
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from dataagent.config.strict_yaml import read_yaml
from dataagent.extensions.loading import PythonLoader

ROOT = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"


@pytest.fixture
def domain(tmp_path):
    loader = PythonLoader()
    entry = loader.load(ROOT, "tools/dataops.py:dataops_validate_data")
    options = deepcopy(read_yaml(ROOT / ".plugin.yaml")["params"])
    options["dataops"]["integration_url"] = "http://shared/mcp"
    options["trial_compute_table"]["quality_check"]["sample_size"] = 1000
    options["dataops_validate_data"]["quality_check"]["sample_size"] = 10000
    options["trial_compute_table"]["model"] = "trial-model"
    options["dataops_validate_data"]["model"] = "validation-model"
    options["dataops_validate_data"]["enable_thinking"] = True
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path), get_plugin_config=lambda _: deepcopy(options)
    )
    scope = entry.__globals__["dataops_settings"]
    resolve = loader.load(ROOT, "utils/dataops_quality_check.py:resolve_config")
    effective = entry.__globals__["dataops_options"]
    return loader, context, options, scope, resolve, effective


def test_complete_manifest_defaults_match_code(domain):
    _, context, options, scope, resolve, _ = domain
    defaults = read_yaml(ROOT / ".plugin.yaml")["params"]
    for name in ("trial_compute_table", "dataops_validate_data"):
        options[name] = defaults[name]
        with scope(context, name):
            actual, fallback = resolve(context), resolve(None)
            actual_values, fallback_values = asdict(actual), asdict(fallback)
            actual_values.pop("thresholds")
            fallback_values.pop("thresholds")
            assert actual_values == fallback_values
            for checker in (*actual.checkers, *actual.correctness_checkers):
                assert actual.threshold_for(checker) == fallback.threshold_for(checker)
            qc = options[name]["quality_check"]
            aliases = {"checker_names": "checks", "correctness_checker_names": "correctness_checks"}
            assert set(qc) == {aliases.get(key, key) for key in asdict(fallback)}
            assert len(qc["thresholds"]) == 6
    assert "dataops_probe_table" not in defaults
    assert "quality_check" not in defaults["dataops"]


def test_scopes_do_not_inherit_sibling_or_legacy_shared_business(domain):
    _, context, options, scope, resolve, effective = domain
    options["dataops"]["quality_check"] = {"sample_size": 77}
    options["dataops"]["model"] = "legacy"
    options["trial_compute_table"]["integration_url"] = "http://not-a-tool-setting/mcp"
    with scope(context, "trial_compute_table"):
        assert resolve(context).sample_size == 1000
        assert effective(context)["model"] == "trial-model"
        assert effective(context)["integration_url"] == "http://shared/mcp"
        with scope(context, "dataops_validate_data"):
            assert resolve(context).sample_size == 10000
            assert effective(context)["enable_thinking"] is True
            # Internal calls do not change the caller scope.
            with scope(context):
                assert resolve(context).sample_size == 10000
        assert resolve(context).sample_size == 1000
    options.pop("dataops_validate_data")
    with scope(context, "dataops_validate_data"):
        assert resolve(context).sample_size == 10000  # Code default, not sibling 1000 or old 77.


@pytest.mark.asyncio
async def test_parallel_scopes_and_cancellation_cleanup(domain):
    _, context, _, scope, resolve, effective = domain

    async def run(name, expected):
        with scope(context, name):
            await asyncio.sleep(0)
            assert resolve(context).sample_size == expected
            assert effective(context)["integration_url"] == "http://shared/mcp"

    await asyncio.gather(run("trial_compute_table", 1000), run("dataops_validate_data", 10000))
    with pytest.raises(asyncio.CancelledError):
        with scope(context, "dataops_validate_data"):
            raise asyncio.CancelledError()
    assert resolve(context).sample_size == 1000


@pytest.mark.asyncio
async def test_public_entry_and_internal_rechecks_keep_validation_configuration(
    domain, tmp_path, monkeypatch
):
    loader, context, _, _, resolve, effective = domain
    entry = loader.load(ROOT, "tools/dataops.py:dataops_validate_data")
    internal = entry.__globals__["_validate_data"]
    module = internal.__globals__
    (tmp_path / "insert_result.sql").write_text("INSERT INTO db.result SELECT id FROM db.source")
    seen = []

    async def trial(*args, **kwargs):
        seen.append((resolve(context).sample_size, effective(context)["model"]))
        return {"passed": True, "quality_check": {"ok": True, "violations": [], "sampled": True}}

    async def correction(**kwargs):
        # Exercise the same internal entry used by the actual repair callbacks twice.
        await module["_invoke_trial_compute"](
            sql="SELECT 1", target_table="db.result", context=context
        )
        await module["_invoke_trial_compute"](
            sql="SELECT 2", target_table="db.result", context=context
        )
        return kwargs["result"]

    monkeypatch.setitem(module, "trial_compute_table", trial)
    monkeypatch.setitem(module, "_maybe_self_correct", correction)
    await entry(
        SimpleNamespace(context=context, state={}), dml_path=str(tmp_path / "insert_result.sql")
    )
    assert seen == [(10000, "validation-model")] * 3
    assert effective(context)["model"] == "trial-model"


@pytest.mark.asyncio
async def test_public_trial_uses_its_own_options_and_probe_has_no_business_block(
    domain, tmp_path, monkeypatch
):
    loader, context, _, _, resolve, effective = domain
    trial_entry = loader.load(ROOT, "tools/dataops.py:trial_compute_table")
    probe_entry = loader.load(ROOT, "tools/dataops.py:dataops_probe_table")
    path = tmp_path / "insert_result.sql"
    path.write_text("INSERT INTO db.result SELECT id FROM db.source")

    async def trial(*args, **kwargs):
        assert resolve(context).sample_size == 1000
        assert effective(context)["model"] == "trial-model"
        assert effective(context)["integration_url"] == "http://shared/mcp"
        return {"passed": True}, False

    async def probe(*args, **kwargs):
        assert "quality_check" not in effective(context)
        assert kwargs["sample_size"] == 5  # Existing call default, no new config parameter.
        assert effective(context)["integration_url"] == "http://shared/mcp"
        return {"ok": True}

    monkeypatch.setitem(trial_entry.__globals__, "_trial", trial)
    monkeypatch.setitem(probe_entry.__globals__, "_probe", probe)
    runtime = SimpleNamespace(context=context, state={})
    assert (await trial_entry(runtime, dml_path=str(path)))["passed"]
    assert (await probe_entry("db.source", runtime, columns=["id"]))["ok"]
