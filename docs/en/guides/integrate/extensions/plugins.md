<a name="plugins"></a>

<a name="write-plugins"></a>

# Write a plugin

This page is for plugin authors: declare resources, dependencies, and business parameters, then verify changes during development. For installation, candidate directories, and enabling existing plugins, see [Use plugins](../../plugins.md).

<a name="manifest"></a>

## Organize the directory and minimal manifest

A plugin is a directory with `.plugin.yaml` at its root. The directory name, manifest `id`, and ID in `plugins.enabled` must match. This minimal manifest registers one Python tool:

```yaml
schema_version: 3
id: common
tools:
  summarize_numbers:
    entrypoint: tools/statistics.py:summarize_numbers
```

`tools/statistics.py` resolves relative to the plugin root; see [Write tools](tools.md) for the function. Resolved resource paths must remain inside that root. See the [plugin and extension configuration reference](../../../reference/extension-schema.md#plugin-manifest) for fields, tool scope, and schema versions. The complete [common example](../../../../../examples/plugins/common/README.md) combines tools, Skills, a subagent, and hooks; it is not included in the wheel or enabled by default.

<a name="install-and-enable"></a>

<a name="load-and-verify"></a>

## Load and verify during development

Follow [Use plugins](../../plugins.md) to add your development directory as a candidate and enable its ID, then start Server or create an SDK Agent with the same product configuration. `plugins.paths` names the plugin's own directory; discovery alone does not enable it. Avoid two enabled sources with the same ID, such as a Home copy and a separate development directory.

The model sees the sample tool as `common__summarize_numbers`. Test with the default root Agent and an empty `dataagent.entry`; compiled direct entries do not load root tools. See [entry mode](subagents.md#entry-mode). Invoke it and verify the actual returned values, then inspect session outputs, [logs](../../logs.md), and [traces](../../trace-evaluation.md). See [Choose an extension](overview.md) for resource combinations.

<a name="dependencies-and-parameters"></a>

## Declare dependencies and parameter defaults

Manifest `requires` declares local dependencies. The host resolves existing candidates and loads dependencies first, once per ID. Missing dependencies, duplicate sources, and cycles fail loading. It does not install from the network or add Python import paths across plugins.

```yaml
schema_version: 3
id: de-agent
requires:
- nl2sql
defaults_file: config.yaml
```

`params` declares defaults for the plugin's own business parameters. A `defaults_file` contains only `plugins.config` and can supply defaults for the plugin and its declared dependencies. Users override those values in their selected product YAML. See the [merge reference](../../../reference/configuration.md#configuration-merge) and [worked example](../../configuration.md#precedence).

Tools and hooks obtain a copy of effective settings through `runtime.context.get_plugin_config("de-agent")` and access session outputs through `runtime.context.session.outputs`. Use host-managed `get_model(alias)` and `semantic_client` rather than rereading `.env` or recreating shared clients for the same configuration. See [Python API](../../../reference/python-api.md#agent-context) for types and ownership.

<a name="discovery-and-refresh"></a>

## Verify changes and refresh

Server checks local extension fingerprints when preparing the next turn and attempts refresh; in-flight turns keep their original graphs. After changing declarations or Python code, verify with a task that actually invokes the modified tool or hook. Correct a failed refresh before retrying.

SDK callers rerun `prepare_runtime` and `create_agent`; custom long-lived hosts use the [dataagent.host API](../../../reference/python-api.md#host-api). Model, Home, listener, and `dataagent.entry` changes require restart rather than extension refresh. See [extension lifecycle](../../../development/architecture/extension-lifecycle.md) for fingerprints, caches, and publication boundaries.
