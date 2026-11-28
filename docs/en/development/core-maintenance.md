<a name="core-maintenance"></a>

# Built-in core

`dataagent/core` ships with the repository; installation does not download another Deep Agents package. The product assembles its graph through `dataagent.core.graph.create_deep_agent`.

Subagent state keys align with deepagents 0.7.15. The repository provides no automatic synchronization script. Compare upstream behavior when upgrading, then run `tests`.

Both `dataagent.core.__version__` and graph metadata `dataagent_versions` are `0.1.0.dev0`; they do not read installation metadata. The Python distribution version is defined independently in [pyproject.toml](../../../pyproject.toml).

See [architecture overview](architecture/overview.md) for source boundaries. Host policies live in `build_native_middleware` and prompts; the execution loop uses `create_deep_agent`.

<a name="修改-core-之后"></a>

<a name="after-core-changes"></a>

## After changing core

1. Validate the changes using the [testing guide](testing.md). Start with Hook ordering, compilation contracts, filesystem behavior, and subagents.
2. If summary thresholds, offload paths, or Checkpoint state keys change, update [context compression](architecture/context-compression.md) and [release documentation](release.md).
3. Verify lazy imports through `import dataagent`, including that importing creates no Home files and accesses no network.
