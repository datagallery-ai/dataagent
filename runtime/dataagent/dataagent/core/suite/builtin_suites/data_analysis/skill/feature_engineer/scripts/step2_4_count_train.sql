-- step2_4: 训练用户宽表行数（holdout 时训练 CSV 只导出训练用户）
-- 本文件必须在 step2_4_wide_userfiltered CREATE 完成后独立提交。
-- 占位符由 step2_4_driver.py prepare 绑定，禁止手工替换。

SELECT /*__COUNT_ALL__*/ AS n_rows
FROM {{output_database}}.step2_4_wide_userfiltered AS w
INNER JOIN {{output_database}}.step1_temp_sampled_users AS s
  ON w.<user_id> = s.user_key
FORMAT JSON;
