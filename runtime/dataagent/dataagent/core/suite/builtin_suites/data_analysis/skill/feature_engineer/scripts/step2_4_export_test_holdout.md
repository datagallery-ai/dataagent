# Step2_4 测试集宽表导出（供 model step3 holdout）

> 仅在采样阶段写出了 `step1_test_users` 且 `test_set_stats.train_overlap = 0` 时执行。
> 测试用户**不得**出现在 `step2_4_wide_userfiltered.csv`（训练导出须只含训练用户）。

## 前置

1. **step1_3** 投影时使用「训练 + 测试」用户并集（与 `step1_temp_sampled_users` 不交叠），见 `step1_3_project_tables.md` 的 holdout 说明。
2. 训练宽表 `step2_4_wide_userfiltered` 在仓内包含上述并集用户（年龄/性别清洗规则与训练相同）。
3. 训练 CSV `step2_4_wide_userfiltered.csv` 由驱动在 `export-plan` 阶段自动 `INNER JOIN step1_temp_sampled_users` 导出（勿把测试用户写入训练 CSV）。

## 训练 CSV（`export-plan`）

`step2_4_driver.py prepare` 在 holdout 模式下会多提交 `step2_4_count_train`，清单 `export` 字段改用 `raw_step2_4_count_train.json`。
训练批次 SQL 已带训练用户 JOIN；`after_collect` 的 `append-csv` 写出 `step2_4_wide_userfiltered.csv`。

## 仓内切表 + 测试 CSV（`step2_4_run.json` → `holdout`）

训练 CSV 完成后，按清单 **`holdout`** 段顺序执行（SQL 已在 prepare 展开为 `*_expanded.sql`）：

1. 按序提交 `holdout.materialize_jobs`（无 `CREATE OR REPLACE` 的仓会先 DROP 再 CREATE；最终写出 `step2_4_wide_test_holdout`）
2. 提交 `holdout.count_job` 并 `save-collect` 为 `raw_step2_4_holdout_count.json`
3. 运行 `holdout.export_plan`（`holdout-export-plan`）生成测试导出批次
4. 逐批 collect 后执行 `holdout.after_collect`（`append-csv --csv step2_4_wide_test.csv`）

`step2_5_receipt.py` 在 holdout 启用且文件存在时会自动登记 `step2_4_wide_test.csv`。

## 严禁

用训练 CSV 过滤出测试用户、或从 step3 回头连接仓（数据库）；holdout 宽表必须在特征工程阶段一次导出完成。