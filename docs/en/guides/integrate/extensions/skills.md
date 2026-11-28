<a name="skills"></a>

<a name="write-skills"></a>

# Write a Skill

This page is for Skill authors: organize `SKILL.md`, declare its sources, and choose subagent scope. For installation, loading checks, and updates, see [Use Skills](../../skills.md).

<a name="minimal-file"></a>

## Write the minimal file

A Skill is a directory containing `SKILL.md`. The model initially sees its name and description and reads the body on demand. Match the directory name to the frontmatter `name`, for example `concise-analysis/SKILL.md`:

```markdown
---
name: concise-analysis
description: Explain supplied analysis results with their units, evidence, and limitations.
---

# Explain an analysis result

1. State the question, scope, and units of the supplied data.
2. Cite the actual results provided in the conversation or files.
3. Explain the main finding and identify missing evidence.
4. Do not invent values or claim that unperformed queries have run.
```

This example provides instructions without an additional tool dependency. Mentioning a tool in a Skill does not register that tool. The repository's [number-summary](../../../../../examples/plugins/common/skills/number-summary/SKILL.md) is a combined example: it calls `common__summarize_numbers`, so the `common` plugin supplying that tool must also be installed and enabled. Copying that Skill alone does not make the tool available.

See [Skill metadata](../../../reference/extension-schema.md#skill-metadata) for format, required fields, and size limits.

<a name="discovery"></a>

## Declare Skill sources

| Source | Author declaration |
| --- | --- |
| Standalone Skill | `<home>/skills/<name>/SKILL.md`; source label is `User` |
| Plugin Skill | Declare plugin-relative directories in manifest `skills`; source label is the plugin ID |
| `skills/` next to an explicit product YAML | Not automatically discovered; do not use it as a delivery convention |

Manifest fragment:

```yaml
skills:
- skills
```

This scans `skills/` under the plugin root, with a `SKILL.md` in each child directory. Home and enabled-plugin Skills compile together. Multiple sources may reference one real file; the same name pointing to different files fails compilation. See [Use Skills](../../skills.md) and [Use plugins](../../plugins.md) for installation and enabling.

<a name="scope"></a>

## Choose scope and verify behavior

The root Agent uses all compiled Skill sources. A subagent that omits `skills` inherits the root's compiled sources; a list selects those plugin-relative paths, and `skills: []` loads none. The built-in `general-purpose` inherits its parent's sources; a plugin declaration with that name uses the plugin's own settings.

Use the default root Agent, ask a question matching the `description`, check that the model reads this `SKILL.md`, and verify the actual result. Discovery does not mean the model necessarily uses the Skill in every turn. Verify that tools named in the instructions are registered and available to the current Agent. A compiled `dataagent.entry` does not load root Skills; see [entry mode](subagents.md#entry-mode).

Extension refresh scans metadata for the new revision, while the body is read from files on demand. Checkpoints do not version Skill source files; content already read by the model can appear in conversation messages. See [extension lifecycle](../../../development/architecture/extension-lifecycle.md) for refresh and restart boundaries during development.
