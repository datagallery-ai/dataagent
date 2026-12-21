-- step2_4: 从训练宽表切出 step1 测试用户 holdout（列与 step2_4_wide_userfiltered 一致）
-- 前提：step1_3 已按「训练 ∪ 测试」用户投影，step2_4_wide_userfiltered 中含测试用户行。
-- 由 FE 在 gate 通过后提交；导出 CSV 见 step2_4_export_test_holdout.md
-- 本模板只由 step2_4_driver.py prepare 展开绑定，禁止手工替换占位符。

/*__HOLDOUT_MATERIALIZE_HEAD__*/
SELECT w.*
FROM {{output_database}}.step2_4_wide_userfiltered AS w
INNER JOIN {{output_database}}.step1_test_users AS t
  ON w.<user_id> = t.user_key;
