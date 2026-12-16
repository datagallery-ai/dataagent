# 数据源

仓方言（`dialect`）在 `sql_dialect.py` 的 profile 里登记。采样开始时，`materialize_scene.py --warehouse <dialect>` 按 profile 把 `data_source.json` 和 `data_source.md` 渲染到任务工作区，后续步骤读取工作区副本。任务启动时用 `--warehouse` 选择仓，不改任何文档。

采样子代理按副本里的 `<resource_id>` 提交 SQL，按 `resources/logical_sql.md` 把逻辑算子编译成当前仓方言。receipt 里的表产物使用 `<table_kind>`，地址写成 `<uri_scheme>://<output_database>/<table>`。

新增仓：在 `sql_dialect.py` 登记 profile（能力开关、catalog 映射、方言渲染函数）并补单测，然后即可用 `--warehouse` 启用。`{{source_database}}` 和 `{{output_database}}` 来自任务参数。
