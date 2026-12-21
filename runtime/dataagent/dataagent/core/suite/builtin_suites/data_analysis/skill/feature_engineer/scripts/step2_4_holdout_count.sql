-- step2_4: holdout 宽表总行数（供测试 CSV 分批导出）
-- 须在 step2_4_holdout_materialize.sql 执行成功后提交。
-- 占位符由 step2_4_driver.py prepare 绑定，禁止手工替换。

SELECT /*__COUNT_ALL__*/ AS n_rows
FROM {{output_database}}.step2_4_wide_test_holdout
FORMAT JSON;
