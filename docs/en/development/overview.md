<a name="developer-docs"></a>

# Developer documentation

Start here to write custom extensions or work on DataAgent source, tests, maintenance, and releases. To install and configure existing capabilities, start with [configuration basics](../guides/configuration.md); you do not need to read developer documentation first. A [Chinese developer entry](../../development/index.md) is also available.

| I want to | Start here |
| --- | --- |
| Write a plugin, Skill, tool, or runtime policy | [Choose an extension mechanism](../guides/integrate/extensions/overview.md), [write a plugin](../guides/integrate/extensions/plugins.md), [write a Skill](../guides/integrate/extensions/skills.md), [tools](../guides/integrate/extensions/tools.md), [Hooks](../guides/integrate/extensions/hooks.md), and [subagents](../guides/integrate/extensions/subagents.md) |
| Implement human feedback or clarification | [Human interaction and recovery](../guides/integrate/extensions/hitl.md) and the [de-agent policy example](../guides/integrate/extensions/de-agent-hitl.md) |
| Submit the first change | [Contributing](../../../CONTRIBUTING.md), [development setup](setup.md), and [testing](testing.md) |
| Find the module to change | [Architecture overview](architecture/overview.md), [bootstrap](architecture/bootstrap.md), [execution](architecture/execution.md), [extension lifecycle](architecture/extension-lifecycle.md), and [state and storage](architecture/state-and-storage.md) |
| Change HTTP or protocol adapters | [HTTP implementation and testing](reference/rest-api.md), [AG-UI protocol](../reference/events.md), and [A2A reference](../reference/a2a.md) |
| Debug the runtime | [Backend debugging](setup.md#debug-backend), [observability](architecture/observability.md), and [security boundaries](architecture/security-boundaries.md) |
| Understand long-conversation summaries, file offloading, and overflow recovery | [Context management](architecture/context-management.md) and [context compression](architecture/context-compression.md) |
| Maintain Core | [Core maintenance](core-maintenance.md) |
| Understand Home files, session state, and traces | [Home, workspaces, and paths](architecture/home-layout.md), [state and storage](architecture/state-and-storage.md), and [execution traces](architecture/execution-traces.md) |
| Build and verify deliverables | [Current build and release workflow](release.md) |
| Migrate configuration and tasks from the old version | [main_legacy and main migration comparison](archive/main-legacy-migration.md) |

For installation, configuration of Skills/MCP/plugins, API calls, or the SDK, see [Use and Integration](../index.md).
