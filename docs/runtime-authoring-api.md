# Runtime authoring HTTP API

Independent clients must not import DataAgent to interpret native configuration.
The Runtime app exposes these endpoints alongside instance/run/session APIs:

| Method | Path | Result (`data` envelope) |
| --- | --- | --- |
| GET | `/api/v1/runtime/resources` | contract_version=1, runtime_version, catalog_revision, plugins with original manifest and README text |
| POST | `/api/v1/runtime/validate-plugin` | valid, diagnostics; on success preview with plugin id and tool/Skill counts |
| POST | `/api/v1/runtime/validate` | valid, diagnostics; on success contract/runtime/catalog versions and selected plugins |

Validation body: `{ "yaml": "...", "plugin_manifests": { "nl2sql": "..." } }`.
Validation runs registration preparation with the Runtime environment, without
registering an instance, invoking a model, importing plugin Python, or writing
instance state. Invalid native configuration returns `valid: false`; malformed
HTTP input returns 422. Diagnostics do not expose YAML values or resolved secrets.
Successful validation is not proof that a model endpoint/database is reachable.

Plugins are installed on Runtime. Workspace manifests are optional assertions of
the original installed declarations for the Agent's enabled plugins and their
transitive dependencies. Validation ignores declarations outside that set. For
used plugins, validation rejects type-sensitive differences and permits changes
to comments and key ordering.
No arbitrary workspace Python or Skill files are installed by this API. Catalog
revision includes public metadata and nonhidden implementation files (excluding
symlinks/caches). This detects ordinary deployment changes, not an atomic lock on
a mutable plugin installation; deploy immutable Runtime artifacts and avoid
changing plugins while registration/runs are in progress.

The existing local single-user Runtime trust boundary applies. Keep these APIs
on the private service network; user authorization and multi-tenant isolation are
not introduced by this API. Preflight and registration share static entry and prompt-resource checks through
`host.check_static_agent_configuration`; preflight does not import plugin Python.
Registration additionally enforces dynamic runtime dependencies. Runtime model credentials and plugin installation remain Runtime
operator responsibilities.

## Implementation boundary

The REST adapter in `server/authoring.py` only handles HTTP input, thread dispatch
and responses. `dataagent.host` exports the helpers implemented in
`bootstrap/authoring.py`. Shared static entry/resource checks live alongside
instance preparation in `bootstrap/instance_config.py` and are used by both
preflight and registration. Registration passes its already parsed plugin and
subagent declarations into the static checks, so each subagent YAML is read once
per native assembly. Standalone HTTP preflight resolves its own declarations.
The original REST public/host-only import rule is
restored without an authoring-specific exception.

## Current resource contract

At the product owner's request, resources returns the original `.plugin.yaml` and
README text, including literal values and unexpanded environment references.
There is no public projection, sensitive-field filtering or manifest_kind gate.
Sensitive-information access controls are deferred to a future design. This does
not add configuration write-back or plugin publishing to Runtime; validation still
compares workspace declarations to the installed originals using typed equality.

Discovery validates each manifest independently without resolving unrelated plugin
dependencies. Malformed/ambiguous plugins are omitted with generic diagnostics.
Only selected plugin dependency failures invalidate an Agent configuration.

## Verification

Regression coverage retains preflight/registration agreement, missing dependencies,
boolean/integer/float distinctions, comment/key-order equivalence, original
manifest/README round trips, and the unchanged REST layering boundary.

## Uploaded plugin validation

`POST /api/v1/runtime/validate-plugin` accepts `{"files": {".plugin.yaml": "id: example\n", "assets/image.png": null}}`.
Keys are package-relative filenames, values are UTF-8 text or null for binary
attachments. The endpoint validates the native PluginSpec/SubAgentSpec, referenced
files (relative to the plugin root), and Python syntax without executing code or
writing files. Requests allow at most 20,000 entries and 32 MiB of text. Native
validation failures return `valid: false`; oversized text returns HTTP 413.
X owns archive/path checks, import conflict policy and publication to a shared
Runtime Home. It calls this endpoint before preview/commit, then publishes before
calling Agent `/validate`. The resources catalog now marks each plugin's `source`
as `builtin` or `home`, allowing X to reject imports that overwrite built-ins.
This contract preserves the incoming plugin-import feature without installing the
DataAgent Python package in X. It does not introduce a Schema endpoint.
