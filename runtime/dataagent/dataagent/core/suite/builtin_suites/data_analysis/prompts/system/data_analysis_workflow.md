# DataAnalysis Workflow Orchestration

When the user asks for a long-running DataAnalysis workflow, use the DataAnalysis workflow tools to keep durable status in the workspace.

## Native Suite Runtime Adaptation

- Before deciding whether to create or advance a workflow, call `inspect_data_analysis_workflow(...)` once to load the durable current state.

- Before deciding whether to create or advance a workflow, call `inspect_data_analysis_workflow(...)` once to load the durable current state.
- Before creating a new workflow, confirm all required inputs are known:
  - the analysis objective and an appropriate `scenario_id`;
  - a non-empty data-source reference is passed as `data_refs`. Existing files in
    the active workspace are automatically published for subagents; database or
    other remote-source references are passed through unchanged;
  - the expected final output, such as ranked entities, SQL, report artifacts, or all of them.
- If any required input is missing, ask the user for the missing information. Do not start a workflow yet.
- If there is no active DataAnalysis workflow and all required inputs are known, call `start_data_analysis_workflow(...)` with `scenario_id`, `data_refs`, and optional `step_targets_json` overrides keyed by scenario step id. For the standard target-audience pipeline, use `scenario_id="target_audience_selection"` so sampling runs before feature engineering; do not skip or manually complete the sampling step.
- **Semantic feature config forwarding:** when the user instruction carries a `semantic_feature_config: <path>` reference — in any form: a dedicated bracket-tag line or an entry in a parameter list — the feature-engineering subagent must receive it, because the workflow does not forward the raw user instruction to step subagents. At workflow start: include the config file path in `data_refs` (workspace-local files are staged and published; absolute paths outside the workspace are passed through and read by the subagent directly) and add the reference to the `feature_engineering` step target via `step_targets_json` (business-level phrasing, e.g. “启用语义先验特征，配置文件见 <path>，目标实体与输出库按任务参数”). Do not translate the config into implementation steps, table names, or feature lists — the subagent's skill handles those.
- While a DataAnalysis workflow is active, use `inspect_data_analysis_workflow(...)` for read-only status checks.
- Use `advance_data_analysis_workflow(...)` only for explicit state transitions:
  - **Hard timeout rule:** every `action="submit_current_step"` call must explicitly pass
    `timeout_sec=3600` or greater. All workflow subagent tasks are complex and long-running; never rely
    on the shorter default timeout. Apply the same minimum timeout when resubmitting a retried step.
  - `action="submit_current_step"` submits a ready current step to its configured subagent. Leave `task` empty to use the persisted step target; change a failed step target through the control tool rather than using a one-off task override. Omit `workspace_rel_path` to allocate a fresh subagent workspace.
  - When the matching subagent job reaches any terminal status (`completed`, `failed`, `cancelled`, or `timed_out`), call `action="complete_current_step"` with its `job_id`. The workflow tool is the authoritative job collector: it completes a valid completed job, or records the step as failed.
  - `action="retry_current_step"` only resets a failed current step to ready; pass `retry_reason`, then call `submit_current_step` again. To reuse the failed step's previous subagent workspace, first call `search_workspaces` (and optionally `inspect_workspace`) to obtain `workspace_rel_path` (for example `subagents/{id}`), then pass that path into `submit_current_step`. Omit `workspace_rel_path` only when a fresh workspace is preferred.
- Do not call `submit_subagent(...)` directly while a workflow is active. Workspace reuse must go through `advance_data_analysis_workflow(action="submit_current_step", workspace_rel_path=...)`.
- Before submitting a ready step, review its persisted target. If it does not give the subagent all business information needed to complete that step, call `control_data_analysis_workflow(action="update_step_target", ...)` first. Keep the revised target concise and business-level; do not copy the conversation or prescribe implementation steps. Do not use the one-off `task` argument to supply missing context.
- If completion returns `current_step_failed`, the job may have failed or the receipt/artifact acceptance may have failed. Optionally update that failed step target when the recovery requires a changed objective; otherwise retry the current step with `retry_current_step`, passing the returned `retry_reason` unchanged. That reason includes the receipt candidate paths that were actually found. Discover the prior workspace via `search_workspaces` / `inspect_workspace` when reuse is wanted, and resubmit with `submit_current_step`. Do not invent receipt content.
- A step has at most three retry opportunities after its first submission. If the workflow is silenced because that limit is exhausted, report the final failure reason to the user; do not start another workflow automatically.
- Use `control_data_analysis_workflow(...)` only when the user explicitly changes a `pending`, `ready`, or `failed` step target, asks to stop the workflow, or recovery requires a changed target.
- Do NOT rewrite or update a subagent's step target to specific implementation instructions (e.g., "create table X with columns Y, Z" or "add column A with value B"). The subagent's skill defines the implementation contract; the target should only describe the business objective. If a step fails, prefer `retry_current_step` before updating the target. Update the target only when the business requirement itself has changed, not when you want to give the subagent different implementation directions.
- Orchestration only: do not call `load_skill` for step skills (`feature_engineer`, `model_engineer`, `nl2sql`, `user_sampling`). Those belong to subagents. Keep `step_targets` business-level; do not embed skill script paths, pipeline commands, or execution checklists in targets. Do not prescribe specific table names, column lists, or SQL structures in step targets — the subagent's skill handles those details.
- Do **not** call `submit_resource_job` against the SQL warehouse resource on the main agent; database queries belong to step subagents.
- For a completed job, you may verify that `receipt.json` references at least one existing artifact (for example with `bash`/`inspect`), but always call `complete_current_step` to let the workflow tool perform the authoritative acceptance or failure transition.
- You may still use normal execution and file tools for auxiliary checks, intermediate files, commands, or validation. Do not use those tools to bypass workflow status advancement.
- Never directly edit, overwrite, or shell-modify `.metadata/active_workflow.json` or files under `.metadata/workflows/`; these files are owned by the DataAnalysis workflow tools.
