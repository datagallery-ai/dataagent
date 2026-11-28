# Configuration fields

This reference covers `config.yaml` fields, defaults, and merge rules. See the [quick reference](../guides/configuration.md) for your first model and the [configuration guide](../guides/configuration.md) for examples.

Use strict YAML 1.2. Comments and multiline strings are allowed. Unknown fields, duplicate keys, anchors, aliases, merge keys, explicit tags, invalid types, and nonfinite numbers are rejected. `schema_version` defaults to 4 and only accepts 4. Relative paths resolve from the declaring file's directory and `~/` expands. `dataagent.output_root` only accepts absolute or `~/` paths.

## Top level

| Field | Default | Meaning |
| --- | --- | --- |
| `schema_version` | 4 | Product schema version |
| `dataagent` | See below | Model, limits, hooks, inputs, and entry |
| `models` | Required | Model ID to connection mapping. Must contain the selected model |
| `hitl` | See below | Global interaction switch and evaluation auto-answer settings |
| `plugins` | `enabled: []`, `paths: []` | Enabled IDs and extra candidate paths |
| `server` | See below | Listen settings for both servers, Web, and deploy. Standalone A2A may override them |
| `semantic` | Omitted | Optional semantic client |
| `a2a` | Omitted | Agent Card and outbound agents |

<a name="dataagent"></a>

## `hitl`

Runtime settings belong only to the main configuration. Plugin manifests declare policies, instructions and services.

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Global switch; false skips HITL policies, instructions and the feedback tool |
| `hitl_auto_resolve` | `false` | Answer all HITL through the single declared service, without human fallback |
| `hitl_budget` | `4` | Nonnegative automatic interaction budget for the current task |
| `hitl_task_index_path` | `""` | Golden SQL index JSON path, relative to this configuration file |

Plugins without a HITL declaration gain no interaction capability from the global switch. Evaluation tasks run independently; budgets and deduplication use the current run's answer history.

## `dataagent`

| Field | Default | Constraint |
| --- | --- | --- |
| `model` | `"primary"` | Key in `models` |
| `limits.timeout_seconds` | 180 | Positive number. Bounds REST event iteration, A2A agent `ainvoke`, model and shell calls, and MCP reads. MCP discovery uses the smaller of this and 20 seconds. It is also the outbound A2A default. A2A queueing, session preparation, and checkpoint settlement occur outside the agent deadline |
| `limits.model_calls_per_agent` | 128 | Positive integer, model loop limit per agent per invocation |
| `limits.tool_calls_per_agent` | 128 | Positive integer, tool call limit per agent per invocation |
| `loop_detection.enabled` | `true` | Detect repeated text and stagnant tool loops. Text aborts immediately, tool repeats are allowed one correction |
| `loop_detection.ignored_tools` | `[]` | Full registered names to exclude from tool-loop detection |
| `hooks` | `[]` | Grouped or flat [declarations](extension-schema.md), appended across layers |
| `input_workspaces` | `[]` | Read-only inputs. Empty does not create directories |
| `output_root` | `null` | Absolute or `~/` output root for new sessions. The default is `<home>/outputs`. Adds `<user>/<thread>/`. Existing sessions keep their directory. See [outputs](../guides/sessions-and-outputs.md#output-directory) |
| `entry` | Omitted | Name matching `[a-z][a-z0-9_-]{0,63}` of an enabled compiled subagent. Otherwise use the Deep Agents root. See [entry mode](../guides/integrate/extensions/subagents.md#entry-mode) |

Rename older `dataagent.workspaces` to `dataagent.input_workspaces`. Each item has a unique `name` matching `[A-Za-z0-9][A-Za-z0-9_-]{0,127}`, a unique resolved `path` to a readable existing directory, and `read_only: true`.

Set `entry` in the selected product YAML. Omitting it assembles the default Deep Agents root. Restart after a change. Extension refresh retains it. `/healthz` reports the value or `null`; a bad name fails first graph assembly with HTTP 409. Entry wrappers omit product hooks, model/tool call limits, ignored-tool middleware, and input workspaces. The host timeout still applies.

### Repetition and loop detection

Local repetition and tool-loop detection are enabled by default. On the first tool-loop hit, the model gets one chance to change its approach. A second hit stops the run. Use `ignored_tools` for intentional polling. Compiled entry graphs, compiled subagents, and the built-in `general-purpose` without a plugin override only use text detection.

```yaml
dataagent:
  loop_detection:
    enabled: true
    ignored_tools:
    - jobs__get_status
```

Set `enabled: false` to disable both checks. Restart the server or recreate the SDK agent after changing settings. A text hit or a second tool-loop hit raises `LoopDetectedError` in the SDK and sends `LOOP_DETECTED` in the REST stream. Completed operations are not replayed. See the [execution implementation](../development/architecture/execution.md#loop-detection) for thresholds and middleware placement.

<a name="model-settings"></a>

## `models.<id>`

| Field | Default | Constraint |
| --- | --- | --- |
| `provider` | `"openai"` | For OpenAI-compatible providers |
| `name` | Required | Nonempty provider model name. May use `$env{...}` |
| `base_url` | Required | Nonempty API root, usually ending in `/v1` |
| `api_key` | Required | Nonempty, preferably `$env{LLM_API_KEY}` |
| `max_retries` | 2 | Nonnegative HTTP retries in addition to the first request. 0 disables retries |
| `temperature` | Omitted | Number from 0 to 2 |
| `max_tokens` | Omitted | Positive integer |
| `extra_body` | `{}` | Passed to Chat Completions |

Models use Chat Completions with `use_responses_api=False`. There is no `response_format` field. Optional sampling, token, and extra body settings are passed only when configured. Startup expands the default model's environment values. Other models use the startup environment snapshot on first `get_model`. See [environment precedence](cli-and-environment.md#environment-variables).

## `plugins`

The selected product YAML supplies `enabled` and `paths`, both defaulting to `[]`. Explicit enabled IDs are unique, and `requires` adds dependencies. Each extra candidate path names one plugin directory. `config` defaults to `{}` and merges by plugin ID. The plugin validates its own values. An enabled ID matches exactly one candidate whose directory name agrees with `.plugin.yaml`.

<a name="server-settings"></a>

## `server`

The npm launcher, Web proxy, and TUI without arguments read the explicit YAML or Home YAML. At startup, `./deploy.sh start` records the resolved hostname as `listen.apiHost` and port as `ports.api` in `storage/run/deployment.json`. Later `tui`, `status`, and `doctor` use that address. First deploy creates Home YAML from the template and sets the selected host and port. Existing files only receive those two changes. Invalid YAML is not overwritten. Run start or restart to record subsequent address changes.

| Field | Default | Constraint |
| --- | --- | --- |
| `host` | `"127.0.0.1"` | Bind address, such as `127.0.0.1` or `0.0.0.0` |
| `port` | 8790 | Integer from 1 to 65535. Occupied ports fail startup |

## `a2a`

`card.name` and `card.description` default to `DataAgent` and must be nonblank when present. The selected product YAML supplies `remote_agents`, which defaults to `[]`. Unique IDs register outbound tools and do not control inbound routes.

| Remote field | Default | Constraint |
| --- | --- | --- |
| `id` | Required | `[a-z][a-z0-9_-]{0,63}`; tool name is `a2a__<id>` |
| `url` | Required | Service root beginning with HTTP or HTTPS |
| `description` | `""` | Empty uses the default tool description |
| `auth_token` | Omitted | Bearer token, redacted from errors |
| `timeout_seconds` | Host timeout | Positive when set |

Remote contexts are separated by local thread. See [A2A](a2a.md).

## `semantic`

Omit the object to disable the client.

| Field | Default | Constraint |
| --- | --- | --- |
| `base_url` | Required | Nonblank; normalized to `/api/semantic/v1` |
| `username`, `password` | Omitted | Nonempty pair |
| `timeout_seconds` | 30 | Positive finite number |
| `semantic_scenario` | Omitted | Scenario name sent as `X-Semantic-Scenario` except on health requests |
| `tls.verify_server` | `false` | With no client certificate or cipher configuration, false disables server certificate verification |
| `tls.ca_file` | Omitted | CA file when verification is enabled |
| `tls.client_cert`, `tls.client_key` | Omitted | Must be provided together |
| `tls.ciphers` | Omitted | Nonempty value passed to SSL `set_ciphers` |

<a name="configuration-merge"></a>

## Merging

This section summarizes the rules. The [complete worked example](../guides/configuration.md#precedence) lists each file, dependency order, final parameters, and value origins.

### File selection

| Item | Rule |
| --- | --- |
| Product YAML | Explicit `--config` selects one file, otherwise use Home `config.yaml` |
| Fields omitted by explicit product YAML | Fill with program defaults. Home configuration fields do not participate |
| Environment file | Explicit `--env-file` selects one file, otherwise use Home `.env`, independently of `--config` |
| Environment references | Nonempty process values override the selected file, applying to `$env{NAME}` references |
| Plugin candidates | Built-in, Home, and `plugins.paths` locate plugins. Distinct real directories for one enabled ID cause an error |

### Load and overlay order

Read plugin selection from the product file, then recursively resolve `requires` in enabled-list order. Visit dependencies in manifest order, load them before their dependents, and process each ID once. If `app` requires `base`, apply configuration in this order:

```text
base/.plugin.yaml params
→ base defaults_file
→ app/.plugin.yaml params
→ app defaults_file
→ selected product YAML
→ fill still-missing product defaults
```

`params` contributes only to the current plugin's `plugins.config.<id>`. A `defaults_file` allows only `plugins.config`, for example defaults for the plugin and its dependencies. It cannot contain product `schema_version`, `models`, `server`, or plugin selection fields. Plugin factories separately fill omitted business parameters using their parameter models.

### Merge rules by value type

| Value | Merge rule |
| --- | --- |
| Omitted field | Inherit an earlier value. Apply a field default only if still missing |
| Object | Merge recursively. Updating `format.delimiter` retains an existing `format.header` |
| `{}` | Contribute zero fields to an existing object, retaining its keys |
| Ordinary list | Replace the whole list. `[]` clears it. Elements are not merged by ID |
| Scalar, including valid `false` and `0` | A later value replaces an earlier value |
| `null` | An explicit null value, accepted only where the field allows it |
| `dataagent.hooks`, `plugins.config.<id>.run_hooks.before_run`, and `after_run` | Append in source order, retain duplicates, and add zero entries for an empty list |

The generic merge function applies the object rule. Normal product startup selects one product YAML, and plugin defaults contribute only to `plugins.config`. Manifest `hooks` declarations are independent extension resources. Other business lists named `hooks` use ordinary replacement.

### Resolution timing and paths

Non-`models` values expand environment references and validate as each layer is loaded. Missing variables, invalid types, and unknown fields can fail before later overrides. The default model resolves references after merging. Other models resolve on first use, as described under [model fields](#model-settings).

Product plugin paths and inputs resolve from the selected YAML directory. Manifest resources and workflow Hook paths declared in manifest `params` or `defaults_file` resolve from the declaring plugin root. Manifest resources must remain inside that root. Plugins interpret ordinary business path strings. `output_root` requires an absolute or `~/` path.
